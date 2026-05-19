"""
VPOS — Schema Retriever (Fase 4.5)
======================================
Dada una pregunta del usuario, recupera del catálogo semántico:
- Las 2-3 tablas más relevantes (con sus columnas y reglas)
- 1-2 métricas que coincidan con la intención
- 1-2 golden examples (pregunta-SQL validados previamente) que sean parecidos

Devuelve un bloque de texto compacto listo para insertar en el prompt del LLM.
"""

import logging
from dataclasses import dataclass

from app.core.supabase_client import SupabaseClient
from app.services.catalog_enrichment_service import CatalogEnrichmentService

logger = logging.getLogger("vpos.retriever")


@dataclass
class RetrievedContext:
    """Contexto recuperado y listo para inyectar en el prompt."""

    tables_block: str          # Schema de tablas relevantes
    metrics_block: str         # Patrones de métricas sugeridas
    examples_block: str        # Golden examples (few-shot)
    entry_ids: list[str]       # IDs para telemetría (usage_count)

    def to_prompt_section(self) -> str:
        """Texto formateado listo para concatenar al system prompt."""
        sections = []
        if self.tables_block:
            sections.append("=== TABLAS RELEVANTES ===\n" + self.tables_block)
        if self.metrics_block:
            sections.append("=== MÉTRICAS SUGERIDAS ===\n" + self.metrics_block)
        if self.examples_block:
            sections.append("=== EJEMPLOS DE QUERIES SIMILARES ===\n" + self.examples_block)
        return "\n\n".join(sections)


class SchemaRetrieverService:
    """
    Búsqueda híbrida sobre analytics_semantic_catalog.
    - Para 'table' y 'metric' devuelve top-3 (queremos cobertura amplia)
    - Para 'golden_example' devuelve top-2 (queremos pocos ejemplos pero precisos)
    """

    TOP_K_TABLES = 3
    TOP_K_METRICS = 3
    TOP_K_EXAMPLES = 2

    # Umbral mínimo de similitud para incluir una entrada.
    # Bajo este score asumimos que no es relevante y la ignoramos.
    MIN_SIMILARITY = 0.30

    def __init__(
        self,
        db: SupabaseClient,
        enrichment: CatalogEnrichmentService,
    ) -> None:
        self.db = db
        self.enrichment = enrichment

    async def retrieve(
        self,
        *,
        question: str,
        store_id: str,
    ) -> RetrievedContext:
        """
        Pipeline completo:
        1. Embed la pregunta del usuario
        2. Llama 3 veces a vpos_catalog_search (una por entry_type)
        3. Construye los bloques de texto
        4. Devuelve el contexto + ids para telemetría
        """
        # 1. Embed de la pregunta
        try:
            query_vec = self.enrichment.embed_text(question)
        except Exception as e:
            logger.error(f"Embed de pregunta falló: {e}")
            return RetrievedContext("", "", "", [])

        # 2. Tres búsquedas paralelas en el catálogo
        tables = await self._search(query_vec, store_id, ["table"], self.TOP_K_TABLES)
        metrics = await self._search(query_vec, store_id, ["metric"], self.TOP_K_METRICS)
        examples = await self._search(
            query_vec, store_id, ["golden_example"], self.TOP_K_EXAMPLES
        )

        # 3. Construir bloques
        tables_block = self._format_tables(tables)
        metrics_block = self._format_metrics(metrics)
        examples_block = self._format_examples(examples)

        # 4. Recolectar IDs para telemetría
        all_ids = [
            *(t["id"] for t in tables),
            *(m["id"] for m in metrics),
            *(e["id"] for e in examples),
        ]

        logger.info(
            f"Retriever: {len(tables)} tablas, {len(metrics)} métricas, "
            f"{len(examples)} ejemplos para '{question[:50]}...'"
        )

        return RetrievedContext(
            tables_block=tables_block,
            metrics_block=metrics_block,
            examples_block=examples_block,
            entry_ids=all_ids,
        )

    async def _search(
        self,
        query_vec: list[float],
        store_id: str,
        entry_types: list[str],
        top_k: int,
    ) -> list[dict]:
        """Llamada a la RPC vpos_catalog_search filtrada por tipo."""
        try:
            result = await self.db.rpc(
                "vpos_catalog_search",
                {
                    "p_query_embedding": query_vec,
                    "p_store_id": store_id,
                    "p_top_k": top_k,
                    "p_entry_types": entry_types,
                },
            )
            if not result:
                return []
            # Filtrar por score mínimo
            return [r for r in result if r.get("score", 0) >= self.MIN_SIMILARITY]
        except Exception as e:
            logger.warning(f"Catalog search ({entry_types}) falló: {e}")
            return []

    def _format_tables(self, entries: list[dict]) -> str:
        """Concatena las descriptions de tablas recuperadas."""
        if not entries:
            return ""
        parts = []
        for e in entries:
            parts.append(f"[{e['name']}] (relevancia: {e['score']:.2f})\n{e['description']}")
        return "\n\n".join(parts)

    def _format_metrics(self, entries: list[dict]) -> str:
        """Concatena las definiciones de métricas."""
        if not entries:
            return ""
        parts = []
        for e in entries:
            parts.append(f"[{e['name']}] (relevancia: {e['score']:.2f})\n{e['description']}")
        return "\n\n".join(parts)

    def _format_examples(self, entries: list[dict]) -> str:
        """Few-shot: muestra pregunta + SQL validado."""
        if not entries:
            return ""
        parts = []
        for e in entries:
            meta = e.get("metadata") or {}
            question = meta.get("question", e.get("description", ""))
            sql = meta.get("sql", "")
            if not sql:
                continue
            parts.append(
                f"Pregunta similar: {question}\nSQL validado:\n{sql}"
            )
        return "\n\n---\n\n".join(parts)

    async def register_usage(self, entry_ids: list[str]) -> None:
        """Marca las entradas recuperadas como usadas (telemetría)."""
        if not entry_ids:
            return
        try:
            await self.db.rpc(
                "vpos_catalog_register_usage",
                {"p_entry_ids": entry_ids},
            )
        except Exception as e:
            logger.debug(f"register_usage falló (no crítico): {e}")
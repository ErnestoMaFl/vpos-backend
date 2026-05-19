"""
VPOS — Catalog Enrichment Service (Fase 4.5)
================================================
Genera embeddings para las entradas del analytics_semantic_catalog.

Misma técnica que Fase 1 (productos): sentence-transformers en local
con el modelo paraphrase-multilingual-MiniLM-L12-v2 (384 dim).

Uso:
- Al arranque del backend, opcionalmente correr enrich_pending() para
  asegurar que las nuevas entradas estén indexadas.
- En tiempo de runtime, cuando el feedback loop inserta un golden_example,
  llamamos enrich_single(entry_id) para generarle el embedding inmediato.
"""

import logging
from typing import Any

from sentence_transformers import SentenceTransformer

from app.core.supabase_client import SupabaseClient

logger = logging.getLogger("vpos.catalog")

MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
EMBEDDING_DIM = 384


class CatalogEnrichmentService:
    """
    Wrapper sobre sentence-transformers para enriquecer entradas del catálogo.

    El modelo se carga lazy en la primera llamada porque pesa ~120MB y
    queremos arranque rápido del backend.
    """

    _model: SentenceTransformer | None = None

    def __init__(self, db: SupabaseClient) -> None:
        self.db = db

    @classmethod
    def _get_model(cls) -> SentenceTransformer:
        if cls._model is None:
            logger.info(f"Cargando modelo de embeddings: {MODEL_NAME}")
            cls._model = SentenceTransformer(MODEL_NAME)
            logger.info("Modelo cargado")
        return cls._model

    def embed_text(self, text: str) -> list[float]:
        """Genera un embedding 384-dim para un texto."""
        model = self._get_model()
        vec = model.encode(text, normalize_embeddings=True)
        return vec.tolist()

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        """Genera embeddings para un lote de textos (más eficiente que loop)."""
        model = self._get_model()
        vecs = model.encode(
            texts,
            normalize_embeddings=True,
            batch_size=32,
            show_progress_bar=False,
        )
        return vecs.tolist()

    async def enrich_pending(self) -> int:
        """
        Procesa todas las entradas pending del catálogo.
        Retorna cuántas entradas actualizó.
        """
        # 1. Recuperar pendientes
        response = await (
            self.db.client.table("analytics_semantic_catalog")
            .select("id, embedding_text")
            .eq("embedding_status", "pending")
            .limit(500)
            .execute()
        )

        if not response.data:
            logger.info("Catálogo: no hay entradas pending")
            return 0

        entries = response.data
        texts = [e["embedding_text"] for e in entries]
        logger.info(f"Catálogo: enriqueciendo {len(entries)} entradas")

        # 2. Embeddings en lote
        try:
            vectors = self.embed_batch(texts)
        except Exception as e:
            logger.error(f"Embedding batch falló: {e}")
            return 0

        # 3. Actualizar uno por uno (Supabase REST no soporta vector upsert masivo)
        updated = 0
        for entry, vec in zip(entries, vectors):
            try:
                await self.db.client.table("analytics_semantic_catalog").update({
                    "embedding_vector": vec,
                    "embedding_status": "completed",
                }).eq("id", entry["id"]).execute()
                
                updated += 1
            except Exception as e:
                logger.error(f"Update embedding falló para {entry['id']}: {e}")
                # Marcar como failed
                try:
                    await self.db.client.table("analytics_semantic_catalog").update({
                        "embedding_status": "failed",
                    }).eq("id", entry["id"]).execute()
                except Exception:
                    pass

        logger.info(f"Catálogo: {updated}/{len(entries)} entradas enriquecidas")
        return updated

    async def enrich_single(self, entry_id: str) -> bool:
        """
        Enriquece una sola entrada por id. Útil cuando el feedback loop
        inserta un golden_example y queremos indexarlo de inmediato.
        """
        response = await (
            self.db.client.table("analytics_semantic_catalog")
            .select("id, embedding_text")
            .eq("id", entry_id)
            .single()
            .execute()
        )
        
        if not response.data:
            return False

        vec = self.embed_text(response.data["embedding_text"])
        try:
            await self.db.client.table("analytics_semantic_catalog").update({
                "embedding_vector": vec,
                "embedding_status": "completed",
            }).eq("id", entry_id).execute()
            
            return True
        except Exception as e:
            logger.error(f"enrich_single falló para {entry_id}: {e}")
            return False
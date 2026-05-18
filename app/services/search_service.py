"""
VPOS — Search Service (Fase 1.2)
==================================
Servicio de búsqueda con arbitraje.

Toma una query de texto (y opcionalmente un vector de embeddings), consulta
Meilisearch, y aplica reglas de arbitraje basadas en los umbrales configurados
por tienda para decidir:

  - winner   : un solo candidato claro → frontend agrega directo al carrito
  - ambiguous: varios candidatos similares → frontend abre DisambiguationPanel
  - no_match : ninguno suficientemente bueno → frontend muestra "no encontrado"

La configuración vive en stores.search_config (JSONB), así que cada tienda
puede afinar la sensibilidad sin redeploy.

Algoritmo de arbitraje:
    Sea top1 = score del mejor candidato, top2 = del segundo.

    1. Si top1 < ambiguous_threshold     → no_match
    2. Si top1 >= winner_threshold AND
       (top2 < ambiguous_threshold OR top1 - top2 >= 0.10)  → winner
    3. En cualquier otro caso            → ambiguous

La regla del "gap de 10 puntos" evita que dos productos con scores 0.82 y 0.80
sean tratados como winner: aunque ambos pasen el umbral, son demasiado parecidos.
"""

import logging
import time
import json
from typing import Any
from app.core.meili_client import MeiliClient
from app.core.supabase_client import SupabaseClient
from app.models.search_schemas import StoreSearchConfig, SearchArbitrationResult

logger = logging.getLogger("vpos.search")


class SearchService:
    """
    Servicio de búsqueda con arbitraje configurable por tienda.
    """

    # Diferencia mínima entre top1 y top2 para considerar al ganador "claro".
    WINNER_GAP = 0.10

    def __init__(self, meili: MeiliClient, db: SupabaseClient) -> None:
        self.meili = meili
        self.db = db
        # Cache simple en memoria de configs por tienda (TTL implícito por reinicio).
        # En Fase 7 lo movemos a Redis con TTL real.
        self._config_cache: dict[str, StoreSearchConfig] = {}

    # =============================================
    # API pública
    # =============================================

    async def search_products(
        self,
        *,
        store_id: str,
        query: str,
        vector: list[float] | None = None,
        category_filter: str | None = None,
    ) -> SearchArbitrationResult:
        """
        Busca productos y aplica arbitraje.

        Args:
            store_id: UUID de la tienda.
            query: Texto a buscar (después de pasar por AI_Cleaner si vino por voz).
            vector: Embedding opcional para búsqueda híbrida.
            category_filter: UUID de categoría para restringir resultados.

        Returns:
            SearchArbitrationResult con status y candidatos.
        """
        start = time.perf_counter()

        # 1. Obtener config de la tienda
        config = await self._get_store_config(store_id)

        # 2. Construir filtro de Meilisearch
        filter_str = None
        if category_filter:
            filter_str = f'category_id = "{category_filter}"'

        # 3. Decidir si usar búsqueda híbrida
        use_vector = vector is not None and config.use_semantic_search

        # 4. Ejecutar búsqueda
        try:
            results = await self.meili.search(
                store_id=store_id,
                query=query,
                vector=vector if use_vector else None,
                limit=config.max_ambiguous_results,
                filter_str=filter_str,
                semantic_ratio=config.semantic_ratio,
            )
        except Exception as e:
            logger.error(f"Error en Meilisearch para '{query}' en {store_id}: {e}")
            return SearchArbitrationResult(
                status="no_match",
                query=query,
                processing_time_ms=int((time.perf_counter() - start) * 1000),
                thresholds_used=config.model_dump(),
            )

        # 5. Aplicar arbitraje
        arbitration = self._arbitrate(
            query=query,
            hits=results.hits,
            config=config,
        )
        arbitration.processing_time_ms = int((time.perf_counter() - start) * 1000)
        arbitration.thresholds_used = {
            "winner_threshold": config.winner_threshold,
            "ambiguous_threshold": config.ambiguous_threshold,
            "winner_gap": self.WINNER_GAP,
        }

        logger.info(
            f"Search '{query}' → {arbitration.status} "
            f"(top1={self._get_score(arbitration.candidates[0]) if arbitration.candidates else 0:.3f}, "
            f"n={len(arbitration.candidates)}, t={arbitration.processing_time_ms}ms)"
        )
        return arbitration

    # =============================================
    # Arbitraje
    # =============================================

    def _arbitrate(
        self,
        *,
        query: str,
        hits: list,
        config: StoreSearchConfig,
    ) -> SearchArbitrationResult:
        """
        Lógica pura de arbitraje. Sin I/O.

        hits es una lista de dicts (o modelos pydantic del SDK Meili) que contienen
        al menos: id, name, _rankingScore.
        """
        # Normalizar hits a lista de dicts.
        hit_dicts: list[dict[str, Any]] = []
        for h in hits:
            if hasattr(h, "model_dump"):
                hit_dicts.append(h.model_dump())
            elif isinstance(h, dict):
                hit_dicts.append(h)

        if not hit_dicts:
            return SearchArbitrationResult(
                status="no_match",
                query=query,
                candidates=[],
            )

        top1 = self._get_score(hit_dicts[0])
        top2 = self._get_score(hit_dicts[1]) if len(hit_dicts) > 1 else 0.0

        # Regla 1: top1 muy bajo → no_match.
        if top1 < config.ambiguous_threshold:
            return SearchArbitrationResult(
                status="no_match",
                query=query,
                candidates=[],
            )

        # Regla 2: top1 alto y separado de top2 → winner.
        if top1 >= config.winner_threshold and (
            top2 < config.ambiguous_threshold or (top1 - top2) >= self.WINNER_GAP
        ):
            winner = hit_dicts[0]
            return SearchArbitrationResult(
                status="winner",
                query=query,
                winner_id=str(winner.get("id")),
                candidates=[winner],
            )

        # Regla 3: ambiguo. Devolver candidatos cuyo score supere ambiguous_threshold.
        candidates = [
            h for h in hit_dicts
            if self._get_score(h) >= config.ambiguous_threshold
        ]
        return SearchArbitrationResult(
            status="ambiguous",
            query=query,
            candidates=candidates,
        )

    @staticmethod
    def _get_score(hit: dict) -> float:
        """Extrae el ranking score de un hit de Meilisearch."""
        # Meilisearch v1.12 usa _rankingScore; algunas versiones devuelven rankingScore.
        return float(hit.get("_rankingScore") or hit.get("rankingScore") or 0.0)

    # =============================================
    # Config por tienda
    # =============================================

    async def _get_store_config(self, store_id: str) -> StoreSearchConfig:
        """
        Lee stores.search_config para la tienda.
        Cachea en memoria para evitar query repetida por cada búsqueda.
        """
        if store_id in self._config_cache:
            return self._config_cache[store_id]

        try:
            response = (
                await self.db.client
                .table("stores")
                .select("search_config")
                .eq("id", store_id)
                .limit(1)
                .execute()
            )
            rows = response.data or []
            if rows and rows[0].get("search_config"):
                raw = rows[0]["search_config"]
                # Si Supabase devolvió string JSON, parsearlo.
                if isinstance(raw, str):
                    raw = json.loads(raw)
                config = StoreSearchConfig(**raw)
            else:
                logger.warning(f"Store {store_id} sin search_config, usando defaults")
                config = StoreSearchConfig()
        except Exception as e:
            logger.warning(f"Error leyendo search_config de {store_id}: {e}, usando defaults")
            config = StoreSearchConfig()

        self._config_cache[store_id] = config
        return config

    def invalidate_config(self, store_id: str) -> None:
        """Forzar reload del config en la próxima búsqueda."""
        self._config_cache.pop(store_id, None)

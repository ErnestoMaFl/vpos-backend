"""
VPOS — Cliente Async de Meilisearch (v7.1.0)
=============================================
Wrapper sobre el SDK oficial async.
Métodos: gestión de índices por tienda, indexación, búsqueda híbrida,
borrado, sinónimos y health check.

Cada tienda tiene su propio índice: products_{store_id_short}
"""

import logging
import meilisearch_python_sdk as meili
from meilisearch_python_sdk.models.search import Hybrid, SearchResults
from meilisearch_python_sdk.models.settings import MeilisearchSettings
from meilisearch_python_sdk.models.task import TaskInfo
from app.config import Settings

logger = logging.getLogger("vpos.meilisearch")


# Configuración estricta del índice de productos.
# Pydantic Settings de la v7.1.0 exige snake_case en todos los keys.
PRODUCT_INDEX_SETTINGS = MeilisearchSettings(
    searchable_attributes=[
        "name",
        "synonyms",
        "voice_aliases",
        "brand",
        "natural_description",
        "category_name",
        "sku",
        "barcode",
    ],
    filterable_attributes=[
        "category_id",
        "is_active",
        "is_bulk",
        "unit_of_measure",
        "store_id",
    ],
    sortable_attributes=[
        "price_sale",
        "stock_quantity",
        "name",
    ],
    ranking_rules=[
        "words",
        "typo",
        "proximity",
        "attribute",
        "sort",
        "exactness",
    ],
    typo_tolerance={
        "enabled": True,
        "min_word_size_for_typos": {
            "one_typo": 3,
            "two_typos": 6,
        },
    },
    pagination={
        "max_total_hits": 100,
    },
    # Embedder placeholder para búsqueda híbrida (vectores generados en el frontend).
    embedders={
        "default": {
            "source": "userProvided",
            "dimensions": 384,
        }
    },
)


class MeiliClient:
    def __init__(self, settings: Settings) -> None:
        self._url = settings.meili_url
        self._master_key = settings.meili_master_key
        self._client: meili.AsyncClient | None = None

    async def connect(self) -> None:
        self._client = meili.AsyncClient(self._url, self._master_key)
        health = await self._client.health()
        if health.status == "available":
            logger.info("✓ Meilisearch conectado correctamente (SDK v7.1.0)")
        else:
            raise ConnectionError(f"Meilisearch no disponible: {health.status}")

    async def disconnect(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None
            logger.info("Meilisearch desconectado")

    @property
    def client(self) -> meili.AsyncClient:
        if not self._client:
            raise RuntimeError("MeiliClient no inicializado. Llama connect() primero.")
        return self._client

    # ============================================
    # Gestión de índices
    # ============================================

    def _index_uid(self, store_id: str) -> str:
        """Nombre del índice para una tienda dada (primeros 8 chars del UUID)."""
        short_id = store_id.replace("-", "")[:8]
        return f"products_{short_id}"

    async def ensure_index(self, store_id: str) -> None:
        """
        Crea el índice si no existe y aplica MeilisearchSettings.
        Idempotente: si el índice ya existe, solo actualiza settings.
        """
        uid = self._index_uid(store_id)
        try:
            await self.client.create_index(uid=uid, primary_key="id")
        except Exception as e:
            # Si ya existe, Meilisearch retorna error 4xx; lo ignoramos.
            logger.debug(f"Índice {uid} probablemente ya existe: {e}")

        index = self.client.index(uid)
        await index.update_settings(PRODUCT_INDEX_SETTINGS)
        logger.info(f"Índice '{uid}' listo (settings aplicados)")

    # ============================================
    # Indexación de documentos
    # ============================================

    async def index_products(
        self,
        store_id: str,
        documents: list[dict],
    ) -> TaskInfo:
        """
        Indexa (upsert) una lista de documentos. La primary key es 'id'.
        Meilisearch sustituye documentos completos con el mismo id.
        """
        uid = self._index_uid(store_id)
        index = self.client.index(uid)
        task = await index.add_documents(documents)
        logger.debug(
            f"{len(documents)} docs enviados a '{uid}' (task: {task.task_uid})"
        )
        return task

    async def delete_product(self, store_id: str, product_id: str) -> TaskInfo:
        """Elimina un documento del índice por id."""
        uid = self._index_uid(store_id)
        index = self.client.index(uid)
        task = await index.delete_document(product_id)
        return task

    # ============================================
    # Búsqueda
    # ============================================

    async def search(
        self,
        store_id: str,
        query: str | None = None,
        *,
        vector: list[float] | None = None,
        limit: int = 5,
        filter_str: str | None = None,
        semantic_ratio: float = 0.5,
    ) -> SearchResults:
        """
        Búsqueda en el índice de la tienda.

        - Si solo se pasa query: keyword search (típico fast-path por voz).
        - Si se pasa vector + query: hybrid search (mezcla keyword + semántico).
        - Si solo vector: semantic-only (raro pero soportado).
        """
        uid = self._index_uid(store_id)
        index = self.client.index(uid)

        base_filter = "is_active = true"
        if filter_str:
            base_filter = f"{base_filter} AND {filter_str}"

        search_kwargs: dict = {
            "limit": limit,
            "filter": base_filter,
            "show_ranking_score": True,
        }

        if vector:
            search_kwargs["hybrid"] = Hybrid(
                semantic_ratio=semantic_ratio,
                embedder="default",
            )
            search_kwargs["vector"] = vector

        return await index.search(query, **search_kwargs)

    # ============================================
    # Sinónimos
    # ============================================

    async def update_synonyms(
        self,
        store_id: str,
        synonyms: dict[str, list[str]],
    ) -> TaskInfo:
        """
        Actualiza el mapa de sinónimos del índice.
        Ejemplo: {"coca": ["coca cola", "coquita"], "papas": ["sabritas"]}
        """
        uid = self._index_uid(store_id)
        index = self.client.index(uid)
        task = await index.update_synonyms(synonyms)
        logger.info(f"Sinónimos actualizados en '{uid}' ({len(synonyms)} grupos)")
        return task

    # ============================================
    # Health
    # ============================================

    async def health_check(self) -> bool:
        try:
            health = await self.client.health()
            return health.status == "available"
        except Exception:
            return False
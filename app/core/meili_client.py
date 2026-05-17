"""
VPOS — Cliente Async de Meilisearch (v7.1.0)
=============================================
Implementa tipado estricto (Pydantic), búsqueda híbrida nativa
y configuración de índices mediante MeilisearchSettings.
"""

import meilisearch_python_sdk as meili
from meilisearch_python_sdk.models.search import Hybrid, SearchResults
from meilisearch_python_sdk.models.settings import MeilisearchSettings
from app.config import Settings
import logging

logger = logging.getLogger("vpos.meilisearch")

# Transformado al modelo estricto de Pydantic exigido por la v7.1.0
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
    embedders={
        "default": {
            "source": "userProvided",
            "dimensions": 384
        }
    }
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

    def _index_uid(self, store_id: str) -> str:
        """Genera el nombre del índice para una tienda."""
        short_id = store_id.replace("-", "")[:8]
        return f"products_{short_id}"

    async def ensure_index(self, store_id: str) -> None:
        """
        Crea el índice (si no existe) y le inyecta tu configuración estricta.
        Se debe llamar cuando se inicializa una nueva tienda.
        """
        uid = self._index_uid(store_id)
        
        try:
            # Crea el índice (Meilisearch lo ignora si ya existe)
            await self.client.create_index(uid=uid, primary_key="id")
            
            # Aplica todos los settings con el modelo oficial validado
            index = self.client.index(uid)
            await index.update_settings(PRODUCT_INDEX_SETTINGS)
            
            logger.info(f"Índice '{uid}' configurado correctamente con MeilisearchSettings")
        except Exception as e:
            logger.error(f"Error configurando el índice '{uid}': {e}")
            raise

    async def search(
        self,
        store_id: str,
        query: str | None = None,
        *,
        vector: list[float] | None = None,
        limit: int = 5,
        filter_str: str | None = None,
    ) -> SearchResults:
        uid = self._index_uid(store_id)
        index = self.client.index(uid)

        base_filter = "is_active = true"
        if filter_str:
            base_filter = f"{base_filter} AND {filter_str}"

        # Configuración de búsqueda asíncrona estricta 7.x
        search_kwargs = {
            "limit": limit,
            "filter": base_filter,
            "show_ranking_score": True,
        }

        # Magia Híbrida tipada: Se instancia la clase Hybrid en snake_case
        if vector:
            search_kwargs["hybrid"] = Hybrid(semantic_ratio=0.7, embedder="default")
            search_kwargs["vector"] = vector

        # Ejecución
        results = await index.search(query, **search_kwargs)
        return results

    async def health_check(self) -> bool:
        try:
            health = await self.client.health()
            return health.status == "available"
        except Exception:
            return False
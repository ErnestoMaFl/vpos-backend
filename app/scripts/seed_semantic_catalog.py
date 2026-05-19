"""
VPOS — Script: seed analytics_semantic_catalog
===================================================
Corre el enriquecimiento del catálogo semántico (genera embeddings
para todas las entradas pending).

Uso:
    docker compose exec api python -m app.scripts.seed_semantic_catalog

Idempotente: si todas las entradas ya están 'completed', no hace nada.
"""

import asyncio
import logging

from app.core.supabase_client import SupabaseClient
from app.services.catalog_enrichment_service import CatalogEnrichmentService
from app.config import Settings

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)-20s | %(levelname)-7s | %(message)s",
)


async def main() -> None:
    # 1. Instanciamos la configuración (lee el .env)
    settings = Settings()

    # 2. Pasamos el objeto settings completo, tal como lo pide el __init__
    db = SupabaseClient(settings=settings)
    
    # 3. Llamamos a connect() en lugar de initialize()
    await db.connect()

    service = CatalogEnrichmentService(db=db)
    count = await service.enrich_pending()

    print(f"\n✅ Catálogo enriquecido: {count} entradas\n")

    # Opcional pero recomendado: cerrar la conexión al terminar
    await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
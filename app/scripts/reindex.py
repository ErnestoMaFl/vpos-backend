"""
VPOS — CLI: Reindex Meilisearch
=================================
Uso:
    docker compose exec api python -m app.scripts.reindex --store-id <UUID>
    docker compose exec api python -m app.scripts.reindex --store-id <UUID> --no-full
    docker compose exec api python -m app.scripts.reindex --all

Útil para:
- Setup inicial después de importar productos vía SQL.
- Recuperación si el índice se corrompió.
- Reindex masivo en mantenimiento.
"""

import argparse
import asyncio
import logging
import sys

from app.config import Settings
from app.core import SupabaseClient, MeiliClient
from app.services import MeiliSyncService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)-20s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vpos.cli.reindex")


async def reindex_one(store_id: str, full: bool) -> None:
    settings = Settings()
    db = SupabaseClient(settings)
    meili = MeiliClient(settings)

    await db.connect()
    await meili.connect()

    try:
        service = MeiliSyncService(db=db, meili=meili)
        result = await service.reindex_store(store_id, full=full)
        logger.info("=" * 60)
        logger.info(f"  Reindex completado: store={store_id}")
        logger.info(f"  Productos:    {result['total_products']}")
        logger.info(f"  Indexados:    {result['indexed']}")
        logger.info(f"  Duración:     {result['duration_ms']} ms")
        logger.info(f"  Task UID:     {result['task_uid']}")
        logger.info("=" * 60)
    finally:
        await db.disconnect()
        await meili.disconnect()


async def reindex_all(full: bool) -> None:
    """Lee la lista de stores y reindexa cada una."""
    settings = Settings()
    db = SupabaseClient(settings)
    meili = MeiliClient(settings)
    await db.connect()
    await meili.connect()

    try:
        response = await db.client.table("stores").select("id, name").execute()
        stores = response.data or []
        logger.info(f"Encontradas {len(stores)} tiendas")

        service = MeiliSyncService(db=db, meili=meili)
        for store in stores:
            sid = store["id"]
            logger.info(f"--- Reindexando tienda: {store.get('name', sid)} ---")
            try:
                result = await service.reindex_store(sid, full=full)
                logger.info(
                    f"  ✓ {result['indexed']} productos en {result['duration_ms']}ms"
                )
            except Exception as e:
                logger.error(f"  ✗ Falló para {sid}: {e}")
    finally:
        await db.disconnect()
        await meili.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Reindex VPOS Meilisearch")
    parser.add_argument("--store-id", help="UUID de la tienda a reindexar")
    parser.add_argument("--all", action="store_true", help="Reindexar todas las tiendas")
    parser.add_argument(
        "--no-full",
        action="store_true",
        help="Modo incremental (no borra el índice antes)",
    )
    args = parser.parse_args()

    full = not args.no_full

    if args.all:
        asyncio.run(reindex_all(full=full))
    elif args.store_id:
        asyncio.run(reindex_one(args.store_id, full=full))
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()

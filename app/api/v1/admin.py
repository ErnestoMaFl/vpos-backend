"""
VPOS API — Endpoints de Administración
==========================================
Operaciones reservadas para el dueño/administrador de la tienda.
En Fase 7 estos endpoints se protegerán con JWT con role='admin'.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException
from app.dependencies import get_db, get_meili
from app.core import SupabaseClient, MeiliClient
from app.services import MeiliSyncService
from app.models.search_schemas import ReindexRequest, ReindexResponse

router = APIRouter(prefix="/admin", tags=["admin"])
logger = logging.getLogger("vpos.admin")


def _get_sync_service(
    db: SupabaseClient = Depends(get_db),
    meili: MeiliClient = Depends(get_meili),
) -> MeiliSyncService:
    return MeiliSyncService(db=db, meili=meili)


@router.post("/reindex/{store_id}", response_model=ReindexResponse)
async def reindex_store(
    store_id: str,
    request: ReindexRequest = ReindexRequest(),
    service: MeiliSyncService = Depends(_get_sync_service),
) -> ReindexResponse:
    """
    Reindexa todos los productos de una tienda en Meilisearch.

    Use cases:
    - Setup inicial de una tienda nueva.
    - Después de un import masivo de productos via SQL.
    - Recuperación si el índice se corrompió.

    - **full=true** (default): borra el índice y reindexa desde cero.
    - **full=false**: solo agrega/actualiza, conserva docs huérfanos.
    """
    try:
        result = await service.reindex_store(store_id, full=request.full)
        return ReindexResponse(
            store_id=store_id,
            **result,
        )
    except Exception as e:
        logger.error(f"Error reindexando tienda {store_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Reindex falló: {e}")
"""
VPOS API — Endpoints de Inventario (Fase 3.2)
================================================
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import get_db
from app.core import SupabaseClient
from app.services.inventory_service import InventoryService, InventoryError
from app.models.sale_schemas import ApplyAuditRequest, ApplyAuditResponse

router = APIRouter(prefix="/inventory", tags=["inventory"])
logger = logging.getLogger("vpos.api.inventory")


def _get_inventory_service(db: SupabaseClient = Depends(get_db)) -> InventoryService:
    return InventoryService(db=db)


@router.post("/audit/apply", response_model=ApplyAuditResponse)
async def apply_audit(
    request: ApplyAuditRequest,
    service: InventoryService = Depends(_get_inventory_service),
):
    try:
        return await service.apply_audit(
            store_id=request.store_id,
            user_id=request.user_id,
            counts=request.counts,
            session_id=request.session_id,
        )
    except InventoryError as e:
        raise HTTPException(
            status_code=500, detail={"code": e.code, "message": e.message}
        )
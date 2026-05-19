"""
VPOS API — Endpoints de Ventas (Fase 3.1)
============================================
REST para CRUD de ventas. El WebSocket también puede invocarlos,
pero el contrato es el mismo.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import get_db
from app.core import SupabaseClient
from app.services.sale_service import SaleService, SaleError
from app.models.sale_schemas import (
    CreateSaleRequest,
    AddItemRequest,
    RemoveItemRequest,
    UpdateItemQuantityRequest,
    CompleteSaleRequest,
    CompleteSaleResponse,
    CancelSaleRequest,
    SaleResponse,
    SaleItemResponse,
)

router = APIRouter(prefix="/sales", tags=["sales"])
logger = logging.getLogger("vpos.api.sales")


def _get_sale_service(db: SupabaseClient = Depends(get_db)) -> SaleService:
    return SaleService(db=db)


def _handle_sale_error(e: SaleError) -> HTTPException:
    """Traduce SaleError a HTTPException con status apropiado."""
    status_map = {
        "SALE_NOT_FOUND": 404,
        "PRODUCT_NOT_FOUND": 404,
        "ITEM_NOT_FOUND": 404,
        "INSUFFICIENT_STOCK": 409,
        "SALE_WRONG_STATE": 409,
        "INSUFFICIENT_PAYMENT": 402,
        "NO_OPEN_CASH_SESSION": 409,
        "INVALID_SESSION_STATUS": 400,
        "DATABASE_ERROR": 500,
    }
    return HTTPException(
        status_code=status_map.get(e.code, 400),
        detail={"code": e.code, "message": e.message, "details": e.details},
    )


@router.post("", status_code=201)
async def create_sale(
    request: CreateSaleRequest,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.create_sale(
            store_id=request.store_id,
            cashier_user_id=request.cashier_user_id,
            cash_register_session_id=request.cash_register_session_id,
            voice_session_id=request.voice_session_id,
            customer_id=request.customer_id,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.post("/items", response_model=SaleItemResponse)
async def add_item(
    request: AddItemRequest,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.add_item(
            sale_id=request.sale_id,
            product_id=request.product_id,
            quantity=request.quantity,
            store_id=request.store_id,
            voice_input_raw=request.voice_input_raw,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.delete("/items/{item_id}")
async def remove_item(
    item_id: str,
    sale_id: str,
    store_id: str,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.remove_item(
            sale_id=sale_id,
            item_id=item_id,
            store_id=store_id,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.put("/items/quantity")
async def update_quantity(
    request: UpdateItemQuantityRequest,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.update_item_quantity(
            sale_id=request.sale_id,
            item_id=request.item_id,
            new_quantity=request.new_quantity,
            store_id=request.store_id,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.post("/complete", response_model=CompleteSaleResponse)
async def complete_sale(
    request: CompleteSaleRequest,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.complete_sale(
            sale_id=request.sale_id,
            store_id=request.store_id,
            payment_method=request.payment_method,
            amount_tendered=request.amount_tendered,
            user_id=request.user_id,
            reference_number=request.reference_number,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.post("/cancel")
async def cancel_sale(
    request: CancelSaleRequest,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.cancel_sale(
            sale_id=request.sale_id,
            store_id=request.store_id,
            reason=request.reason,
        )
    except SaleError as e:
        raise _handle_sale_error(e)


@router.get("/{sale_id}", response_model=SaleResponse)
async def get_sale(
    sale_id: str,
    store_id: str,
    service: SaleService = Depends(_get_sale_service),
):
    try:
        return await service.get_sale(sale_id=sale_id, store_id=store_id)
    except SaleError as e:
        raise _handle_sale_error(e)
"""
VPOS — Sale Service (Fase 3.1)
================================
Wrapper sobre las RPCs de PostgreSQL. NO contiene lógica de negocio
crítica (esa vive en las RPCs para atomicidad); aquí solo traducimos
errores PostgreSQL a excepciones Python con códigos limpios.

Códigos de error del backend:
- SALE_NOT_FOUND       (P0001)
- PRODUCT_NOT_FOUND    (P0002)
- INSUFFICIENT_STOCK   (P0003)
- ITEM_NOT_FOUND       (P0004)
- SALE_WRONG_STATE     (P0005)
- INSUFFICIENT_PAYMENT (P0006)
"""

import logging
from typing import Any

from postgrest import APIError

from app.core.supabase_client import SupabaseClient
from app.models.sale_schemas import (
    SaleResponse,
    SaleItemResponse,
    CompleteSaleResponse,
)

logger = logging.getLogger("vpos.sale")


class SaleError(Exception):
    """Error de negocio en operaciones de venta."""

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


# Mapeo de SQLSTATE → código de aplicación
_PG_ERROR_MAP = {
    "P0001": "SALE_NOT_FOUND",
    "P0002": "PRODUCT_NOT_FOUND",
    "P0003": "INSUFFICIENT_STOCK",
    "P0004": "ITEM_NOT_FOUND",
    "P0005": "SALE_WRONG_STATE",
    "P0006": "INSUFFICIENT_PAYMENT",
    "P0007": "NO_OPEN_CASH_SESSION",
    "P0008": "INVALID_SESSION_STATUS",
}


def _translate_pg_error(e: APIError) -> SaleError:
    """Convierte un error de PostgREST en SaleError limpio."""
    sqlstate = getattr(e, "code", None) or ""
    message = e.message or str(e)
    
    # Intentar extraer el SQLSTATE del mensaje si no viene en .code
    # PostgREST a veces lo encapsula como "code": "P0007" dentro del JSON
    if not sqlstate or sqlstate not in _PG_ERROR_MAP:
        for state_code in _PG_ERROR_MAP:
            if state_code in message:
                sqlstate = state_code
                break
    
    code = _PG_ERROR_MAP.get(sqlstate, "DATABASE_ERROR")
    return SaleError(code=code, message=message)


class SaleService:
    def __init__(self, db: SupabaseClient) -> None:
        self.db = db

    # ============================================
    # CRUD de Venta
    # ============================================
    async def create_sale(
        self,
        *,
        store_id: str,
        cashier_user_id: str,
        cash_register_session_id: str | None = None,
        voice_session_id: str | None = None,
        customer_id: str | None = None,
    ) -> dict[str, Any]:
        """Crea una venta nueva en estado en_progreso."""
        try:
            result = await self.db.rpc(
                "vpos_sale_create",
                {
                    "p_store_id": store_id,
                    "p_cashier_user_id": cashier_user_id,
                    "p_cash_register_session_id": cash_register_session_id,
                    "p_voice_session_id": voice_session_id,
                    "p_customer_id": customer_id,
                },
            )
            logger.info(f"Venta creada: {result['sale_number']} (id={result['id']})")
            return result
        except APIError as e:
            raise _translate_pg_error(e)

    async def add_item(
        self,
        *,
        sale_id: str,
        product_id: str,
        quantity: float,
        store_id: str,
        voice_input_raw: str | None = None,
    ) -> SaleItemResponse:
        try:
            result = await self.db.rpc(
                "vpos_sale_add_item",
                {
                    "p_sale_id": sale_id,
                    "p_product_id": product_id,
                    "p_quantity": quantity,
                    "p_store_id": store_id,
                    "p_voice_input_raw": voice_input_raw,
                },
            )
            return SaleItemResponse.model_validate(result)
        except APIError as e:
            raise _translate_pg_error(e)

    async def remove_item(
        self, *, sale_id: str, item_id: str, store_id: str
    ) -> dict:
        try:
            return await self.db.rpc(
                "vpos_sale_remove_item",
                {
                    "p_sale_id": sale_id,
                    "p_item_id": item_id,
                    "p_store_id": store_id,
                },
            )
        except APIError as e:
            raise _translate_pg_error(e)

    async def update_item_quantity(
        self,
        *,
        sale_id: str,
        item_id: str,
        new_quantity: float,
        store_id: str,
    ) -> dict:
        try:
            return await self.db.rpc(
                "vpos_sale_update_item_quantity",
                {
                    "p_sale_id": sale_id,
                    "p_item_id": item_id,
                    "p_new_quantity": new_quantity,
                    "p_store_id": store_id,
                },
            )
        except APIError as e:
            raise _translate_pg_error(e)

    async def complete_sale(
        self,
        *,
        sale_id: str,
        store_id: str,
        payment_method: str,
        amount_tendered: float,
        user_id: str,
        reference_number: str | None = None,
    ) -> CompleteSaleResponse:
        try:
            result = await self.db.rpc(
                "vpos_sale_complete",
                {
                    "p_sale_id": sale_id,
                    "p_store_id": store_id,
                    "p_payment_method": payment_method,
                    "p_amount_tendered": amount_tendered,
                    "p_user_id": user_id,
                    "p_reference_number": reference_number,
                },
            )
            return CompleteSaleResponse.model_validate(result)
        except APIError as e:
            raise _translate_pg_error(e)

    async def cancel_sale(
        self, *, sale_id: str, store_id: str, reason: str | None = None
    ) -> dict:
        try:
            return await self.db.rpc(
                "vpos_sale_cancel",
                {
                    "p_sale_id": sale_id,
                    "p_store_id": store_id,
                    "p_reason": reason,
                },
            )
        except APIError as e:
            raise _translate_pg_error(e)

    async def get_sale(self, *, sale_id: str, store_id: str) -> SaleResponse:
        try:
            result = await self.db.rpc(
                "vpos_sale_get_full",
                {"p_sale_id": sale_id, "p_store_id": store_id},
            )
            # El RPC devuelve la venta con items embebidos
            return SaleResponse.model_validate(result)
        except APIError as e:
            raise _translate_pg_error(e)
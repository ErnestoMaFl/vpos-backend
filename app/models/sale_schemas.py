"""
VPOS — Schemas Pydantic para Ventas e Inventario (Fase 3)
============================================================
Contratos de los endpoints REST/WS de transacciones.
"""

from datetime import datetime
from pydantic import BaseModel, Field
from typing import Literal


# ============================================
# Sales
# ============================================

class SaleItemResponse(BaseModel):
    id: str
    product_id: str
    product_name: str
    line_number: int
    quantity: float
    unit_price: float
    unit_cost: float
    subtotal: float
    discount_amount: float = 0.0
    tax_amount: float = 0.0


class SaleTotals(BaseModel):
    subtotal: float = 0.0
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    total: float = 0.0


class SaleResponse(BaseModel):
    id: str
    sale_number: str
    status: Literal[
        "en_progreso", "completada", "cancelada", "reembolsada", "a_crédito"
    ]
    subtotal: float = 0.0
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    total: float = 0.0
    items: list[SaleItemResponse] = Field(default_factory=list)
    customer_id: str | None = None
    cashier_id: str | None = None
    created_at: str
    completed_at: str | None = None


class CreateSaleRequest(BaseModel):
    store_id: str
    cashier_user_id: str
    cash_register_session_id: str | None = None
    voice_session_id: str | None = None
    customer_id: str | None = None


class AddItemRequest(BaseModel):
    sale_id: str
    product_id: str
    quantity: float = Field(gt=0)
    store_id: str
    voice_input_raw: str | None = None


class RemoveItemRequest(BaseModel):
    sale_id: str
    item_id: str
    store_id: str


class UpdateItemQuantityRequest(BaseModel):
    sale_id: str
    item_id: str
    new_quantity: float = Field(gt=0)
    store_id: str


class CompleteSaleRequest(BaseModel):
    sale_id: str
    store_id: str
    payment_method: Literal[
        "efectivo", "tarjeta", "transferencia_bancaria", "crédito_tienda", "vale"
    ]
    amount_tendered: float = Field(ge=0)
    user_id: str
    reference_number: str | None = None


class CompleteSaleResponse(BaseModel):
    sale_id: str
    sale_number: str
    total: float
    amount_tendered: float
    change: float
    status: str


class CancelSaleRequest(BaseModel):
    sale_id: str
    store_id: str
    reason: str | None = None


# ============================================
# Inventory
# ============================================

class InventoryCountItem(BaseModel):
    product_id: str
    physical_count: float = Field(ge=0)


class ApplyAuditRequest(BaseModel):
    store_id: str
    user_id: str
    counts: list[InventoryCountItem]
    session_id: str | None = None


class ApplyAuditResponse(BaseModel):
    applied: int
    total_delta: float


# ============================================
# Voice Sessions
# ============================================

class SaveSessionRequest(BaseModel):
    user_id: str
    store_id: str
    sco_state: dict
    global_context: dict
    active_process_type: str | None = None
    stack_depth: int = 0


class SaveSessionResponse(BaseModel):
    session_id: str


class RecoverSessionResponse(BaseModel):
    session_id: str
    sco_state: dict
    global_context: dict
    active_process_type: str | None
    last_activity_at: str
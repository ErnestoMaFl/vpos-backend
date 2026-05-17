"""
VPOS — Schemas Pydantic
========================
Contratos de datos para toda la API.
Estos schemas se comparten entre endpoints REST y WebSocket.
"""

from pydantic import BaseModel, Field
from enum import Enum
from datetime import datetime


# ============================================
# Enums compartidos
# ============================================

class ConnectionState(str, Enum):
    ONLINE = "online"
    LOCAL = "local"
    OFFLINE = "offline"


class VoiceOrbState(str, Enum):
    STANDBY = "standby"
    LISTENING = "listening"
    PROCESSING = "processing"
    SUCCESS = "success"
    ERROR = "error"
    AMBIGUITY = "ambiguity"


class SearchMatchStatus(str, Enum):
    WINNER = "winner"
    AMBIGUOUS = "ambiguous"
    NO_MATCH = "no_match"


class IntentType(str, Enum):
    TRANSACTION_SALE = "TRANSACTION_SALE"
    INVENTORY_OP = "INVENTORY_OP"
    BUSINESS_INTEL = "BUSINESS_INTEL"
    NAVIGATION = "NAVIGATION"
    UNKNOWN = "UNKNOWN"


class SaleStatus(str, Enum):
    EN_PROGRESO = "en_progreso"
    COMPLETADA = "completada"
    CANCELADA = "cancelada"
    REEMBOLSADA = "reembolsada"
    A_CREDITO = "a_crédito"


class PaymentMethod(str, Enum):
    EFECTIVO = "efectivo"
    TARJETA = "tarjeta"
    TRANSFERENCIA = "transferencia_bancaria"
    CREDITO = "crédito_tienda"
    VALE = "vale"
    MIXTO = "mixto"


# ============================================
# Health & System
# ============================================

class HealthResponse(BaseModel):
    status: str = "ok"
    version: str
    services: dict[str, bool]


# ============================================
# Búsqueda de Productos
# ============================================

class ProductSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=200)
    store_id: str
    limit: int = Field(default=5, ge=1, le=20)
    category_filter: str | None = None


class ProductHit(BaseModel):
    id: str
    name: str
    sku: str | None = None
    barcode: str | None = None
    brand: str | None = None
    category_name: str | None = None
    price_sale: float
    price_cost: float
    stock_quantity: float
    unit_of_measure: str
    is_bulk: bool = False
    image_url: str | None = None
    ranking_score: float = Field(default=0.0, description="Score de Meilisearch 0-1")


class ProductSearchResponse(BaseModel):
    status: SearchMatchStatus
    query: str
    hits: list[ProductHit]
    winner: ProductHit | None = None
    processing_time_ms: int = 0


# ============================================
# Voice Pipeline (WebSocket Messages)
# ============================================

class WSClientMessage(BaseModel):
    """Mensaje del cliente al servidor vía WebSocket."""
    event: str  # TEXT_COMMAND, AUDIO_STREAM, INTERRUPT_SIGNAL
    payload: dict = Field(default_factory=dict)


class WSServerMessage(BaseModel):
    """Mensaje del servidor al cliente vía WebSocket."""
    event: str  # PARTIAL_TRANSCRIPT, CONTEXT_REFRESH, COMMAND_RESULT, ERROR
    payload: dict = Field(default_factory=dict)
    timestamp: float = Field(default_factory=lambda: datetime.now().timestamp())


class ExtractedItem(BaseModel):
    """Un ítem extraído del lenguaje natural por AI_Cleaner."""
    product_query: str
    quantity: float | None = None
    unit: str | None = None
    characteristics: dict = Field(default_factory=dict)
    action: str | None = None  # add, remove, query


class EntityExtractionResult(BaseModel):
    """Resultado completo de la extracción de entidades."""
    raw_input: str
    items: list[ExtractedItem]
    detected_intent: IntentType = IntentType.UNKNOWN
    confidence: float = 0.0


# ============================================
# Ventas
# ============================================

class AddItemRequest(BaseModel):
    sale_id: str
    product_id: str
    quantity: float = Field(gt=0)


class SaleItemResponse(BaseModel):
    id: str
    product_id: str
    product_name: str
    quantity: float
    unit_price: float
    unit_cost: float
    subtotal: float
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    line_number: int


class SaleTotals(BaseModel):
    subtotal: float = 0.0
    discount_amount: float = 0.0
    tax_amount: float = 0.0
    total: float = 0.0


class SaleResponse(BaseModel):
    id: str
    sale_number: str
    status: SaleStatus
    items: list[SaleItemResponse] = []
    totals: SaleTotals = Field(default_factory=SaleTotals)
    customer_id: str | None = None
    created_at: str


# ============================================
# Inventario
# ============================================

class InventoryCountRequest(BaseModel):
    product_id: str
    physical_count: float = Field(ge=0)


class InventoryCountResult(BaseModel):
    product_id: str
    product_name: str
    stock_before: float
    physical_count: float
    delta: float
    unit_cost: float
    monetary_impact: float


# ============================================
# Analytics
# ============================================

class AnalyticsQueryRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)
    store_id: str
    quick: bool = False  # True = respuesta corta para modal rápido


class AnalyticsQueryResponse(BaseModel):
    narrative: str
    variant: str = "text"  # text, table, bar-chart
    payload: dict | None = None
    sql_generated: str | None = None  # Solo en debug mode

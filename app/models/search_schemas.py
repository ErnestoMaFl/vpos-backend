"""
VPOS — Schemas Pydantic (Extensiones Fase 1)
==============================================
Contratos adicionales para SearchService, sincronización y webhooks.
"""

from pydantic import BaseModel, Field
from typing import Literal, Any


# ============================================
# Configuración de búsqueda por tienda
# ============================================

class StoreSearchConfig(BaseModel):
    """
    Configuración de arbitraje de búsqueda almacenada en stores.search_config (JSONB).
    Cada tienda puede ajustar sus umbrales sin redeploy.
    """
    winner_threshold: float = Field(default=0.75, ge=0.0, le=1.0)
    ambiguous_threshold: float = Field(default=0.40, ge=0.0, le=1.0)
    max_ambiguous_results: int = Field(default=5, ge=1, le=20)
    use_semantic_search: bool = False
    semantic_ratio: float = Field(default=0.5, ge=0.0, le=1.0)


# ============================================
# Sincronización de productos
# ============================================

class MeiliProductDocument(BaseModel):
    """
    Forma de un documento de producto en Meilisearch.
    Es plano, no anidado: aplanamos categories y supplier por performance.
    """
    id: str
    store_id: str
    name: str
    sku: str | None = None
    barcode: str | None = None
    brand: str | None = None
    natural_description: str | None = None
    category_id: str | None = None
    category_name: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    voice_aliases: list[str] = Field(default_factory=list)
    price_sale: float
    price_cost: float
    stock_quantity: float
    unit_of_measure: str
    is_bulk: bool = False
    is_active: bool = True
    image_url: str | None = None


class ReindexRequest(BaseModel):
    """Request body para POST /admin/reindex/{store_id}."""
    full: bool = Field(
        default=True,
        description="Si True, borra el índice y reindexa todo. Si False, solo agrega faltantes."
    )


class ReindexResponse(BaseModel):
    """Respuesta del proceso de reindexación."""
    store_id: str
    total_products: int
    indexed: int
    task_uid: int | None = None
    duration_ms: int


# ============================================
# Webhook de Supabase
# ============================================

class SupabaseWebhookPayload(BaseModel):
    """
    Payload estándar enviado por Supabase Database Webhooks.
    Documentación: https://supabase.com/docs/guides/database/webhooks
    """
    type: Literal["INSERT", "UPDATE", "DELETE"]
    table: str
    schema_: str = Field(alias="schema")
    record: dict[str, Any] | None = None
    old_record: dict[str, Any] | None = None

    model_config = {"populate_by_name": True}


# ============================================
# Resultado de Búsqueda con Arbitraje
# ============================================

class SearchArbitrationResult(BaseModel):
    """
    Resultado del SearchService después de aplicar arbitraje.
    El status le dice al frontend qué UI mostrar:
      - winner: agregar directo al carrito
      - ambiguous: mostrar DisambiguationPanel
      - no_match: mostrar "no encontrado"
    """
    status: Literal["winner", "ambiguous", "no_match"]
    query: str
    winner_id: str | None = None
    candidates: list[dict[str, Any]] = Field(default_factory=list)
    processing_time_ms: int = 0
    thresholds_used: dict[str, float] = Field(default_factory=dict)

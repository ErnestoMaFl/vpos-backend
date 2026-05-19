"""
VPOS — Schemas Pydantic para el Pipeline de Voz (Fase 2)
==========================================================
Contratos estrictos para Entity Extraction, Intent Routing
y respuestas del pipeline completo.

Estos schemas se serializan a JSON Schema para Structured Outputs
de Groq con strict=true.
"""

from pydantic import BaseModel, Field
from typing import Literal


# ============================================
# Entity Extraction (Etapa 2.2)
# ============================================

class ExtractedItem(BaseModel):
    """
    Un ítem extraído del lenguaje natural.

    Notas para el LLM:
    - product_query: texto limpio para buscar en Meilisearch.
      Sin muletillas, sin números (esos van en quantity).
    - quantity: número detectado. Si no hay, dejar en 0.
    - unit: pieza/kilo/litro/etc. Vacío si no se detecta.
    - action: qué hacer con este ítem.
    """
    product_query: str = Field(
        ...,
        description="Nombre limpio del producto para buscar (sin números ni muletillas)",
    )
    quantity: float = Field(
        ...,
        description="Cantidad numérica. Usar 0 si no se especificó.",
    )
    unit: str = Field(
        ...,
        description="Unidad detectada (pieza, kilo, litro, ml, gramos) o cadena vacía",
    )
    action: Literal["add", "remove", "update", "query"] = Field(
        ...,
        description=(
            "add: agregar producto. "
            "remove: eliminar del carrito. "
            "update: cambiar cantidad. "
            "query: solo consultar (¿cuántas cocas quedan?)"
        ),
    )


class EntityExtractionResult(BaseModel):
    """Resultado de AI_Cleaner: la transcripción limpia y los ítems extraídos."""
    items: list[ExtractedItem] = Field(
        ...,
        description="Lista de ítems extraídos. Vacía si el texto es ruido.",
    )
    is_noise: bool = Field(
        ...,
        description="True si el texto es basura/ruido (no contiene comandos válidos)",
    )
    detected_command: Literal[
        "none",
        "charge",          # cobrar / pagar
        "cancel",          # cancelar venta
        "finalize",        # finalizar / terminar
        "apply_discount",  # aplicar descuento
    ] = Field(
        ...,
        description="Comando global detectado al final del enunciado (si lo hay)",
    )


# ============================================
# Intent Routing (Etapa 2.3)
# ============================================

class IntentClassification(BaseModel):
    """Clasificación de intención de alto nivel."""
    intent: Literal[
        "TRANSACTION_SALE",
        "INVENTORY_OP",
        "BUSINESS_INTEL",
        "NAVIGATION",
        "UNKNOWN",
    ] = Field(..., description="Categoría principal de la intención")
    confidence: float = Field(
        ...,
        description="Confianza 0.0 a 1.0",
        ge=0.0,
        le=1.0,
    )
    reasoning: str = Field(
        ...,
        description="Justificación breve (1 oración) en español",
    )


# ============================================
# Pipeline Result (Etapa 2.4)
# ============================================

class ProcessedItem(BaseModel):
    """Un ítem extraído + el resultado de su búsqueda en Meilisearch."""
    extracted: ExtractedItem
    search_status: Literal["winner", "ambiguous", "no_match"]
    winner_id: str | None = None
    candidates: list[dict] = Field(default_factory=list)


class VoicePipelineResult(BaseModel):
    """
    Resultado completo del pipeline de voz.
    Esto es lo que viaja por el WebSocket al frontend para alimentar
    el "Monitor de Verdad" del Voice Panel.
    """
    transcript: str
    transcript_model: str | None = None
    is_silence: bool = False
    detected_intent: str = "UNKNOWN"
    intent_confidence: float = 0.0
    items: list[ProcessedItem] = Field(default_factory=list)
    command: str = "none"
    total_latency_ms: int = 0
    error: str | None = None
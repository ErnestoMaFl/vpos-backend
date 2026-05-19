"""
VPOS — Schemas Pydantic para Analytics (Fase 4)
==================================================
Contratos del motor Text-to-SQL conversacional.
"""

from pydantic import BaseModel, Field
from typing import Literal, Any


# ============================================
# Request / Response del endpoint público
# ============================================

class AnalyticsQueryRequest(BaseModel):
    question: str = Field(..., min_length=3, max_length=500)
    store_id: str
    quick: bool = Field(
        default=False,
        description=(
            "Si True, respuesta optimizada para modal flotante: narrativa corta, "
            "sin tablas grandes ni gráficas complejas. Para uso desde el POS."
        ),
    )


class ChartPayload(BaseModel):
    labels: list[str]
    values: list[float]
    accent: Literal["sage", "navy", "plum"] = "sage"


class TablePayload(BaseModel):
    headers: list[str]
    rows: list[list[Any]]  # mezclas de str/number permitidas


class AnalyticsQueryResponse(BaseModel):
    narrative: str = Field(..., description="Texto humano que el usuario leerá")
    variant: Literal["text", "table", "bar-chart"] = "text"
    payload: dict | None = None
    sql_generated: str | None = Field(
        None, description="Solo en debug mode; None en producción"
    )
    row_count: int = 0
    cached: bool = False
    latency_ms: int = 0


# ============================================
# Schemas para Structured Outputs del LLM
# ============================================

class SqlGenerationResult(BaseModel):
    """
    Schema estricto para la primera llamada al LLM: generar SQL.
    """
    sql: str = Field(..., description="Query SELECT que responde la pregunta")
    intent_summary: str = Field(
        ..., description="Resumen de qué intenta calcular la query"
    )
    expected_variant: Literal["text", "table", "bar-chart"] = Field(
        ...,
        description=(
            "Cómo se debería mostrar el resultado: "
            "text si es 1 número, table si son varias filas, "
            "bar-chart si compara categorías"
        ),
    )


class NarrativeResult(BaseModel):
    """
    Schema para la segunda llamada al LLM: narrar resultados.
    """
    narrative: str = Field(..., description="Resumen ejecutivo en español MX")
    variant: Literal["text", "table", "bar-chart"]
    payload: dict | None = Field(
        None,
        description="null si variant=text; dict con labels/values/etc si table o chart",
    )
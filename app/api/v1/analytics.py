"""
VPOS API — Endpoint de Analytics conversacional (Fase 4)
============================================================
POST /api/v1/analytics/query

Recibe una pregunta en lenguaje natural y devuelve narrativa + payload visual.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import get_db, get_groq, get_redis
from app.core import SupabaseClient, GroqClient, RedisClient
from app.services.analytics_service import AnalyticsService
from app.models.analytics_schemas import (
    AnalyticsQueryRequest,
    AnalyticsQueryResponse,
)

router = APIRouter(prefix="/analytics", tags=["analytics"])
logger = logging.getLogger("vpos.api.analytics")


def _get_analytics_service(
    groq: GroqClient = Depends(get_groq),
    redis: RedisClient = Depends(get_redis),
    db: SupabaseClient = Depends(get_db),
) -> AnalyticsService:
    return AnalyticsService(groq=groq, redis=redis, db=db)


@router.post("/query", response_model=AnalyticsQueryResponse)
async def query(
    request: AnalyticsQueryRequest,
    service: AnalyticsService = Depends(_get_analytics_service),
):
    if not request.question.strip():
        raise HTTPException(
            status_code=400,
            detail={"code": "EMPTY_QUESTION", "message": "Pregunta vacía"},
        )

    try:
        result = await service.answer(
            question=request.question,
            store_id=request.store_id,
            quick=request.quick,
        )
        return result
    except Exception as e:
        logger.exception(f"Analytics endpoint error: {e}")
        # Nunca exponemos detalles internos del LLM o SQL al cliente
        raise HTTPException(
            status_code=500,
            detail={
                "code": "ANALYTICS_ERROR",
                "message": "Error procesando la consulta",
            },
        )
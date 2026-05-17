"""
VPOS API — Health & System Status
===================================
"""

from fastapi import APIRouter, Depends
from app.dependencies import get_db, get_meili, get_redis
from app.core import SupabaseClient, MeiliClient, RedisClient
from app.models.schemas import HealthResponse
from app.config import Settings

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthResponse)
async def health_check(
    db: SupabaseClient = Depends(get_db),
    meili: MeiliClient = Depends(get_meili),
    redis: RedisClient = Depends(get_redis),
) -> HealthResponse:
    """
    Endpoint de salud del sistema.
    Verifica conectividad con todos los servicios externos.
    El frontend puede consultarlo periódicamente para el indicador de conexión.
    """
    supabase_ok = await db.health_check()
    meili_ok = await meili.health_check()
    redis_ok = await redis.health_check()

    all_ok = supabase_ok and meili_ok and redis_ok

    return HealthResponse(
        status="ok" if all_ok else "degraded",
        version="0.1.0",
        services={
            "supabase": supabase_ok,
            "meilisearch": meili_ok,
            "redis": redis_ok,
        },
    )

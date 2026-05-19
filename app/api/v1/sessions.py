"""
VPOS API — Endpoints de Voice Sessions (Fase 3.3)
====================================================
Persistencia y recuperación del estado SCO.
"""

import logging
from fastapi import APIRouter, Depends, HTTPException

from app.dependencies import get_db, get_redis
from app.core import SupabaseClient, RedisClient
from app.services.session_service import SessionService
from app.models.sale_schemas import (
    SaveSessionRequest,
    SaveSessionResponse,
    RecoverSessionResponse,
)

router = APIRouter(prefix="/sessions", tags=["sessions"])
logger = logging.getLogger("vpos.api.sessions")


def _get_session_service(
    db: SupabaseClient = Depends(get_db),
    redis: RedisClient = Depends(get_redis),
) -> SessionService:
    return SessionService(db=db, redis=redis)


@router.post("/save", response_model=SaveSessionResponse)
async def save_session(
    request: SaveSessionRequest,
    service: SessionService = Depends(_get_session_service),
):
    session_id = await service.save(
        user_id=request.user_id,
        store_id=request.store_id,
        sco_state=request.sco_state,
        global_context=request.global_context,
        active_process_type=request.active_process_type,
        stack_depth=request.stack_depth,
    )
    return SaveSessionResponse(session_id=session_id)


@router.get("/recover", response_model=RecoverSessionResponse | None)
async def recover_session(
    user_id: str,
    store_id: str,
    service: SessionService = Depends(_get_session_service),
):
    result = await service.recover(user_id=user_id, store_id=store_id)
    if result is None:
        return None
    return RecoverSessionResponse(
        session_id=result.get("session_id", ""),
        sco_state=result["sco_state"] or {},
        global_context=result["global_context"] or {},
        active_process_type=result.get("active_process_type"),
        last_activity_at=str(result.get("last_activity_at", "")),
    )


@router.post("/end")
async def end_session(
    user_id: str,
    session_id: str,
    service: SessionService = Depends(_get_session_service),
):
    await service.end_session(user_id=user_id, session_id=session_id)
    return {"ended": True}
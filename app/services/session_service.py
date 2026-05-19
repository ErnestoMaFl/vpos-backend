"""
VPOS — Voice Session Service (Fase 3.3)
==========================================
Persistencia del estado del SCO.

Doble nivel:
- Redis: hot cache (lectura <10ms) con TTL de 1 hora.
- Supabase voice_sessions: durabilidad (sobrevive a crashes).

Cada save actualiza ambos. Cada read intenta Redis primero,
y solo va a DB si hay miss.
"""

import json
import logging
from typing import Any

from postgrest import APIError

from app.core.redis_client import RedisClient
from app.core.supabase_client import SupabaseClient

logger = logging.getLogger("vpos.session")

# TTL del hot cache: si el cajero no toca el sistema en 1h, vamos a DB.
REDIS_TTL_SECONDS = 3600


class SessionService:
    def __init__(self, db: SupabaseClient, redis: RedisClient) -> None:
        self.db = db
        self.redis = redis

    def _redis_key(self, user_id: str) -> str:
        return f"voice_session:{user_id}"

    async def save(
        self,
        *,
        user_id: str,
        store_id: str,
        sco_state: dict,
        global_context: dict,
        active_process_type: str | None = None,
        stack_depth: int = 0,                    # NUEVO
    ) -> str:
        """
        Guarda el snapshot del SCO. Devuelve el session_id.

        Si la operación a DB falla, todavía guardamos en Redis para
        que el cajero pueda seguir trabajando localmente.
        """
        # 1. Hot cache (siempre primero porque es más rápido)
        snapshot = {
            "user_id": user_id,
            "store_id": store_id,
            "sco_state": sco_state,
            "global_context": global_context,
            "active_process_type": active_process_type,
            "stack_depth": stack_depth,
        }
        await self.redis.save_voice_session(
            user_id, json.dumps(snapshot), ttl_seconds=REDIS_TTL_SECONDS
        )

        # 2. Durabilidad en DB (puede ser async-fire-and-forget en producción)
        try:
            result = await self.db.rpc(
                "vpos_voice_session_save",
                {
                    "p_user_id": user_id,
                    "p_store_id": store_id,
                    "p_sco_state": sco_state,
                    "p_global_context": global_context,
                    "p_active_process": active_process_type,
                    "p_stack_depth": stack_depth,
                },
            )
            session_id = result if isinstance(result, str) else str(result)
            logger.debug(f"Sesión {session_id} persistida (user={user_id[:8]}...)")
            return session_id
        except APIError as e:
            logger.warning(
                f"DB persistence falló para sesión {user_id}: {e.message}. "
                "Redis snapshot guardado, recovery degradado."
            )
            return ""

    async def recover(
        self, *, user_id: str, store_id: str
    ) -> dict[str, Any] | None:
        """
        Intenta recuperar la sesión más reciente.

        Estrategia: Redis primero (hot), DB después (fallback durable).
        """
        # 1. Redis hit
        cached = await self.redis.get_voice_session(user_id)
        if cached:
            try:
                data = json.loads(cached)
                if data.get("store_id") == store_id:
                    logger.debug(f"Session recover HIT (Redis) user={user_id[:8]}")
                    return data
            except Exception:
                pass  # Redis corrupto, ir a DB

        # 2. DB fallback
        try:
            result = await self.db.rpc(
                "vpos_voice_session_recover",
                {"p_user_id": user_id, "p_store_id": store_id},
            )
            if result is None:
                return None

            # Rehidratar Redis para próximas lecturas
            snapshot = {
                "user_id": user_id,
                "store_id": store_id,
                "sco_state": result["sco_state"],
                "global_context": result["global_context"],
                "active_process_type": result.get("active_process_type"),
            }
            await self.redis.save_voice_session(
                user_id, json.dumps(snapshot), ttl_seconds=REDIS_TTL_SECONDS
            )
            logger.info(f"Session recover HIT (DB) session={result['session_id'][:8]}")
            return result
        except APIError as e:
            logger.error(f"Recover falló: {e.message}")
            return None

    async def end_session(self, *, user_id: str, session_id: str) -> None:
        """Marca la sesión como terminada (no recuperable)."""
        try:
            await self.db.rpc(
                "vpos_voice_session_end", {"p_session_id": session_id}
            )
        except APIError as e:
            logger.warning(f"End session DB falló: {e.message}")

        await self.redis.delete_voice_session(user_id)
"""
VPOS — Cliente Async de Redis
===============================
Tres responsabilidades:
1. Caché de sesiones de voz (estado SCO, contexto global)
2. Rate limiting de Groq API (contadores por ventana)
3. Caché de búsquedas y respuestas analíticas
"""

import redis.asyncio as redis
from app.config import Settings
import logging

logger = logging.getLogger("vpos.redis")


class RedisClient:
    """
    Wrapper sobre redis.asyncio con connection pooling.
    Se instancia UNA vez en el lifespan de la app.
    """

    def __init__(self, settings: Settings) -> None:
        self._url = settings.redis_url
        self._pool: redis.ConnectionPool | None = None
        self._client: redis.Redis | None = None

    async def connect(self) -> None:
        """Crea el pool de conexiones y verifica conectividad."""
        self._pool = redis.ConnectionPool.from_url(
            self._url,
            max_connections=20,
            decode_responses=True,  # Strings en lugar de bytes
        )
        self._client = redis.Redis(connection_pool=self._pool)

        # Verificar conexión
        pong = await self._client.ping()
        if pong:
            logger.info("✓ Redis conectado correctamente")
        else:
            raise ConnectionError("Redis no respondió al PING")

    async def disconnect(self) -> None:
        """Cierra el pool de conexiones."""
        if self._client:
            await self._client.aclose()
        if self._pool:
            await self._pool.aclose()
        self._client = None
        self._pool = None
        logger.info("Redis desconectado")

    @property
    def client(self) -> redis.Redis:
        if not self._client:
            raise RuntimeError("RedisClient no inicializado. Llama connect() primero.")
        return self._client

    # -------------------------------------------------
    # Operaciones de caché genéricas
    # -------------------------------------------------

    async def get(self, key: str) -> str | None:
        """Obtiene un valor por key."""
        return await self.client.get(key)

    async def set(
        self,
        key: str,
        value: str,
        ttl_seconds: int | None = None,
    ) -> bool:
        """Guarda un valor con TTL opcional."""
        if ttl_seconds:
            return await self.client.setex(key, ttl_seconds, value)
        return await self.client.set(key, value)

    async def delete(self, key: str) -> int:
        """Elimina una key. Retorna 1 si existía, 0 si no."""
        return await self.client.delete(key)

    async def exists(self, key: str) -> bool:
        """Verifica si una key existe."""
        return bool(await self.client.exists(key))

    # -------------------------------------------------
    # Rate Limiting (ventana deslizante simple)
    # -------------------------------------------------

    async def increment_rate(
        self,
        key: str,
        window_seconds: int = 60,
    ) -> int:
        """
        Incrementa un contador con expiración por ventana.
        Retorna el conteo actual.

        Uso:
            count = await redis.increment_rate("groq:whisper:rpm", 60)
            if count > settings.groq_whisper_rpm:
                raise RateLimitExceeded()
        """
        pipe = self.client.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds)
        results = await pipe.execute()
        return results[0]  # El conteo actual

    async def get_rate(self, key: str) -> int:
        """Obtiene el conteo actual de un rate limiter."""
        value = await self.client.get(key)
        return int(value) if value else 0

    # -------------------------------------------------
    # Sesiones de Voz (JSON serializado)
    # -------------------------------------------------

    async def save_voice_session(
        self,
        user_id: str,
        session_data: str,
        ttl_seconds: int = 3600,
    ) -> bool:
        """Guarda el snapshot de una sesión de voz."""
        key = f"voice_session:{user_id}"
        return await self.set(key, session_data, ttl_seconds)

    async def get_voice_session(self, user_id: str) -> str | None:
        """Recupera el snapshot de una sesión de voz."""
        key = f"voice_session:{user_id}"
        return await self.get(key)

    async def delete_voice_session(self, user_id: str) -> int:
        """Elimina una sesión de voz."""
        key = f"voice_session:{user_id}"
        return await self.delete(key)

    # -------------------------------------------------
    # Health
    # -------------------------------------------------

    async def health_check(self) -> bool:
        try:
            return await self.client.ping()
        except Exception:
            return False

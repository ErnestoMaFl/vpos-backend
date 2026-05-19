"""
VPOS — Rate Limiter (Fase 2.1)
================================
Ventana deslizante simple sobre Redis para respetar los límites de Groq.

Trackea por modelo:
- RPM (requests por minuto)
- ASH (audio seconds per hour) — solo Whisper
- TPM (tokens por minuto) — solo LLMs

Patrón: ventana deslizante simplificada (fixed window con expiración por TTL).
Suficiente para esta fase; en 7.1 lo migramos a sliding window con Lua scripts.

Uso:
    can_proceed = await limiter.check_and_increment("whisper-large-v3-turbo", "rpm", 1)
    if not can_proceed:
        # cambiar a fallback
"""

import logging
from app.core.redis_client import RedisClient

logger = logging.getLogger("vpos.rate_limiter")


# Límites por modelo. Conservadores; ajustables vía settings en producción.
GROQ_LIMITS: dict[str, dict[str, int]] = {
    "whisper-large-v3-turbo": {
        "rpm": 20,       # requests por minuto
        "rph": 7200,     # audio seconds per hour (ASH)
    },
    "whisper-large-v3": {
        "rpm": 20,
        "rph": 7200,
    },
    "openai/gpt-oss-20b": {
        "rpm": 30,
        "tpm": 6000,     # tokens per minute
    },
    "openai/gpt-oss-120b": {
        "rpm": 30,
        "tpm": 6000,
    },
}


class RateLimiter:
    """Gestor centralizado de cuotas Groq sobre Redis."""

    # Ventanas en segundos
    WINDOWS = {
        "rpm": 60,
        "tpm": 60,
        "rph": 3600,
    }

    def __init__(self, redis: RedisClient) -> None:
        self.redis = redis

    def _key(self, model: str, metric: str) -> str:
        # Sanitizamos el slash de los modelos de OpenAI
        safe_model = model.replace("/", "_")
        return f"ratelimit:groq:{safe_model}:{metric}"

    async def check_and_increment(
        self,
        model: str,
        metric: str,
        amount: int = 1,
    ) -> tuple[bool, int, int]:
        """
        Verifica si hay presupuesto disponible y, si lo hay, lo consume.

        Returns:
            (can_proceed, current_usage, limit)

        Si can_proceed=False, el caller debe cambiar a modelo de fallback.
        """
        limits = GROQ_LIMITS.get(model)
        if not limits:
            logger.warning(f"Modelo desconocido {model}, asumiendo sin límite")
            return True, 0, 0

        limit = limits.get(metric)
        if limit is None:
            return True, 0, 0

        window = self.WINDOWS.get(metric, 60)
        key = self._key(model, metric)

        # Lectura previa para decidir si proceder
        current = await self.redis.get_rate(key)

        if current + amount > limit:
            logger.info(
                f"Rate limit alcanzado: {model}/{metric} "
                f"({current}+{amount} > {limit}). Activando fallback."
            )
            return False, current, limit

        # Consumir
        new_value = await self.redis.increment_rate(key, window_seconds=window)
        # increment_rate puede haber sido llamado por otro request en paralelo;
        # si excede el límite, deshacemos el incremento NO de forma exacta
        # (no podemos decremenetar trivialmente sin race). Aceptamos pequeño overshoot.
        if new_value > limit:
            logger.warning(
                f"Overshoot detectado en {model}/{metric}: {new_value}/{limit}. "
                "Aceptado por race condition; próxima request hará fallback."
            )

        return True, new_value, limit

    async def get_usage(self, model: str) -> dict[str, dict[str, int]]:
        """Devuelve el estado actual de todas las métricas de un modelo."""
        limits = GROQ_LIMITS.get(model, {})
        result: dict[str, dict[str, int]] = {}
        for metric, limit in limits.items():
            current = await self.redis.get_rate(self._key(model, metric))
            result[metric] = {"current": current, "limit": limit}
        return result
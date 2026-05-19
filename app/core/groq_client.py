"""
VPOS — Cliente Async de Groq API (v1.0.0)
===========================================
Wrapper con:
- Fallback automático entre modelos primary/fallback
- Rate limiting centralizado vía Redis
- Soporte de Structured Outputs (strict mode)
- Métricas de uso

Modelos clasificados por tier:
- WHISPER: turbo (primary) → v3 (fallback)
- LLM_FAST: gpt-oss-20b (extracción, routing)
- LLM_POWER: gpt-oss-120b (text-to-sql, reasoning complejo)
"""

import logging
import math
import time
from typing import Any

from groq import AsyncGroq, RateLimitError, APIStatusError

from app.config import Settings
from app.core.rate_limiter import RateLimiter

logger = logging.getLogger("vpos.groq")

# ============================================
# Catálogo de modelos
# ============================================
WHISPER_MODELS = ["whisper-large-v3-turbo", "whisper-large-v3"]
LLM_FAST_MODELS = ["openai/gpt-oss-20b"]
LLM_POWER_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


class GroqClient:
    """
    Cliente Groq con fallback y rate limiting.

    El rate_limiter se inyecta después de connect() porque depende de Redis,
    que se conecta en paralelo en el lifespan.
    """

    def __init__(self, settings: Settings) -> None:
        self.client = AsyncGroq(api_key=settings.groq_api_key, max_retries=2)
        self._rate_limiter: RateLimiter | None = None

    async def connect(self) -> None:
        logger.info("✓ Groq client inicializado (SDK Oficial v1.0.0)")

    async def disconnect(self) -> None:
        await self.client.close()
        logger.info("Groq client desconectado")

    def set_rate_limiter(self, limiter: RateLimiter) -> None:
        """Inyecta el rate limiter después del startup."""
        self._rate_limiter = limiter

    # -------------------------------------------------
    # Transcripción de Audio
    # -------------------------------------------------
    async def transcribe(
        self,
        audio_data: bytes,
        *,
        filename: str = "audio.webm",
        language: str = "es",
        prompt: str | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        """
        Transcribe audio con fallback automático entre modelos Whisper.

        Args:
            audio_data: Bytes del archivo de audio (webm, mp3, wav, etc.).
            filename: Para que Groq detecte el mime type.
            language: ISO-639-1.
            prompt: Texto que orienta al modelo (vocabulario del negocio).
            model: Forzar un modelo específico (skip fallback).

        Returns:
            {"text": str, "model_used": str, "duration_s": float, "error": str | None}
        """
        models_to_try = [model] if model else WHISPER_MODELS
        last_error: str | None = None

        # Estimación grosera de duración para tracking ASH:
        estimated_duration_s = max(1, math.ceil(len(audio_data) / 2000))

        for m in models_to_try:
            # Verificar rate limit antes de gastar la llamada
            if self._rate_limiter:
                rpm_ok, _, _ = await self._rate_limiter.check_and_increment(m, "rpm", 1)
                if not rpm_ok:
                    last_error = f"RPM exhausted for {m}"
                    continue

                ash_ok, _, _ = await self._rate_limiter.check_and_increment(
                    m, "rph", estimated_duration_s
                )
                if not ash_ok:
                    last_error = f"ASH exhausted for {m}"
                    continue

            try:
                file_payload = (filename, audio_data, "audio/webm")
                t0 = time.perf_counter()

                kwargs: dict[str, Any] = {
                    "model": m,
                    "file": file_payload,
                    "language": language,
                    "response_format": "json",
                    "temperature": 0.0,  # Determinismo
                }
                if prompt:
                    # Whisper acepta hasta 224 tokens en prompt como guía
                    kwargs["prompt"] = prompt[:800]

                transcription = await self.client.audio.transcriptions.create(**kwargs)
                latency_ms = int((time.perf_counter() - t0) * 1000)

                logger.info(
                    f"Transcripción OK: model={m}, latency={latency_ms}ms, "
                    f"chars={len(transcription.text)}"
                )

                return {
                    "text": transcription.text.strip(),
                    "model_used": m,
                    "latency_ms": latency_ms,
                    "duration_s": estimated_duration_s,
                    "error": None,
                    "fallback_to_webspeech": False,
                }
            except RateLimitError as e:
                logger.warning(f"Rate limit (Groq side) en {m}: {e.message}")
                last_error = f"Rate limit: {e.message}"
                continue
            except APIStatusError as e:
                logger.error(f"API error {e.status_code} en {m}: {e.message}")
                last_error = e.message
                continue
            except Exception as e:
                logger.error(f"Error inesperado en {m}: {e}")
                last_error = str(e)
                continue

        # Toda la tubería falló → el frontend debe usar WebSpeech
        logger.error(f"Toda la cadena Whisper falló. Último error: {last_error}")
        return {
            "text": "",
            "model_used": None,
            "latency_ms": 0,
            "duration_s": estimated_duration_s,
            "error": last_error,
            "fallback_to_webspeech": True,
        }

    # -------------------------------------------------
    # Chat Completions con Structured Outputs
    # -------------------------------------------------
    async def chat_completion(
        self,
        messages: list[dict],
        *,
        model: str | None = None,
        tier: str = "fast",
        temperature: float = 0.1,
        max_tokens: int = 1024,
        response_format: dict | None = None,
        reasoning_effort: str | None = None,
    ) -> dict[str, Any]:
        """
        Chat completion con fallback y soporte de Structured Outputs.

        Args:
            messages: Formato OpenAI.
            model: Forzar modelo específico.
            tier: "fast" (gpt-oss-20b) o "power" (gpt-oss-120b).
            response_format: Dict con {"type": "json_schema", "json_schema": {...}}
                            Para strict, incluir "strict": true en el json_schema.
            reasoning_effort: "low" | "medium" | "high" (solo gpt-oss).

        Returns:
            {"content": str, "model_used": str, "usage": {...}, "error": str | None}
        """
        if model:
            models_to_try = [model]
        elif tier == "power":
            models_to_try = LLM_POWER_MODELS
        else:
            models_to_try = LLM_FAST_MODELS

        last_error: str | None = None

        for m in models_to_try:
            # Pre-check rate limit
            if self._rate_limiter:
                rpm_ok, _, _ = await self._rate_limiter.check_and_increment(m, "rpm", 1)
                if not rpm_ok:
                    last_error = f"RPM exhausted for {m}"
                    continue

            try:
                payload: dict[str, Any] = {
                    "model": m,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if response_format:
                    payload["response_format"] = response_format
                if reasoning_effort and m.startswith("openai/gpt-oss"):
                    payload["reasoning_effort"] = reasoning_effort

                t0 = time.perf_counter()
                response = await self.client.chat.completions.create(**payload)
                latency_ms = int((time.perf_counter() - t0) * 1000)

                choice = response.choices[0]
                usage = response.usage

                # Track TPM si tenemos limiter
                if self._rate_limiter and usage:
                    await self._rate_limiter.check_and_increment(
                        m, "tpm", usage.total_tokens
                    )

                # ==================================================
                # NUEVO: Cálculo y Log de Prompt Caching Ratio
                # ==================================================
                total_prompt_tokens = usage.prompt_tokens if usage else 0
                total_tokens = usage.total_tokens if usage else 0
                cached_tokens = 0

                if usage:
                    # Obtenemos los detalles de forma segura (el SDK devuelve objetos)
                    details = getattr(usage, "prompt_tokens_details", None)
                    if details:
                        # Dependiendo de la versión del SDK, puede ser un dict o un objeto
                        if isinstance(details, dict):
                            cached_tokens = details.get("cached_tokens", 0)
                        else:
                            cached_tokens = getattr(details, "cached_tokens", 0)

                if cached_tokens > 0 and total_prompt_tokens > 0:
                    cache_ratio = (cached_tokens / total_prompt_tokens) * 100
                    logger.info(
                        f"Chat OK: model={m}, latency={latency_ms}ms, "
                        f"tokens={total_tokens}, "
                        f"cache={cached_tokens}/{total_prompt_tokens} ({cache_ratio:.0f}%)"
                    )
                else:
                    logger.info(
                        f"Chat OK: model={m}, latency={latency_ms}ms, "
                        f"tokens={total_tokens}"
                    )

                return {
                    "content": choice.message.content,
                    "model_used": m,
                    "latency_ms": latency_ms,
                    "usage": {
                        "prompt_tokens": usage.prompt_tokens if usage else 0,
                        "completion_tokens": usage.completion_tokens if usage else 0,
                        "total_tokens": usage.total_tokens if usage else 0,
                    },
                    "finish_reason": choice.finish_reason,
                    "error": None,
                }
            except RateLimitError as e:
                logger.warning(f"Rate limit (Groq) en {m}: {e.message}")
                last_error = f"Rate limit: {e.message}"
                continue
            except APIStatusError as e:
                logger.error(f"API error {e.status_code} en {m}: {e.message}")
                last_error = e.message
                continue
            except Exception as e:
                logger.error(f"Error inesperado en {m}: {e}")
                last_error = str(e)
                continue

        return {
            "content": "",
            "model_used": None,
            "latency_ms": 0,
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            "error": last_error,
        }
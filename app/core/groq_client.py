"""
VPOS — Cliente Async de Groq API (v1.0.0)
===========================================
Equivalencia funcional al 100% con el cliente antiguo.
Mantiene el patrón de fallback por modelo, tiers y firma de métodos exacta.
"""

import logging
from typing import Any
from groq import AsyncGroq
from groq import RateLimitError, APIStatusError
from app.config import Settings

logger = logging.getLogger("vpos.groq")

WHISPER_MODELS = ["whisper-large-v3-turbo", "whisper-large-v3"]
LLM_FAST_MODELS = ["llama-3.1-8b-instant"]
LLM_POWER_MODELS = ["llama-3.3-70b-versatile"]


class GroqClient:
    def __init__(self, settings: Settings) -> None:
        # Groq v1.0.0: Inicialización asíncrona oficial
        self.client = AsyncGroq(
            api_key=settings.groq_api_key,
            max_retries=3,  # Reintentos exponenciales automáticos para errores de red
        )

    async def connect(self) -> None:
        logger.info("✓ Groq client inicializado (SDK Oficial v1.0.0)")

    async def disconnect(self) -> None:
        await self.client.close()
        logger.info("Groq client desconectado")

    # -------------------------------------------------
    # Transcripción de Audio (Whisper con Fallback Real)
    # -------------------------------------------------
    async def transcribe(
        self,
        audio_data: bytes,
        *,
        filename: str = "audio.webm",
        language: str = "es",
        model: str | None = None,
    ) -> dict[str, Any]:
        """Transcribe flujos binarios con fallback completo en caso de Rate Limit o errores."""
        models_to_try = [model] if model else WHISPER_MODELS
        last_error = None

        for m in models_to_try:
            try:
                # Contenedor multipart en memoria exigido por Pydantic en la v1.0.0
                file_payload = (filename, audio_data, "audio/webm")
                
                transcription = await self.client.audio.transcriptions.create(
                    model=m,
                    file=file_payload,
                    language=language,
                    response_format="json"
                )
                return {"text": transcription.text, "model_used": m}

            except RateLimitError as e:
                logger.warning(f"Rate limit en {m}, intentando fallback... Detalles: {e.message}")
                last_error = f"Rate limit: {e.message}"
                continue
            except APIStatusError as e:
                logger.error(f"Error de estado API {e.status_code} en {m}: {e.message}")
                last_error = e.message
                continue
            except Exception as e:
                logger.error(f"Error inesperado en {m}: {e}")
                last_error = str(e)
                continue

        # Si toda la tubería falla, se activa la contingencia local del frontend
        return {
            "text": "",
            "model_used": None,
            "error": last_error,
            "fallback_to_webspeech": True,
        }

    # -------------------------------------------------
    # Chat Completions (LLMs con Tiers y Fallback Real)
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
    ) -> dict[str, Any]:
        """Generación de texto con soporte nativo de Tiers y conmutación por errores."""
        if model:
            models_to_try = [model]
        else:
            models_to_try = LLM_FAST_MODELS if tier == "fast" else LLM_POWER_MODELS

        last_error = None
        for m in models_to_try:
            try:
                payload: dict[str, Any] = {
                    "model": m,
                    "messages": messages,
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                }
                if response_format:
                    payload["response_format"] = response_format

                response = await self.client.chat.completions.create(**payload)
                choice = response.choices[0]
                
                return {
                    "content": choice.message.content,
                    "model_used": m,
                    "usage": {
                        "prompt_tokens": response.usage.prompt_tokens,
                        "completion_tokens": response.usage.completion_tokens,
                    },
                    "finish_reason": choice.finish_reason,
                }

            except RateLimitError as e:
                logger.warning(f"Rate limit en {m}, intentando fallback... Detalles: {e.message}")
                last_error = f"Rate limit: {e.message}"
                continue
            except APIStatusError as e:
                logger.error(f"Error de estado API {e.status_code} en {m}: {e.message}")
                last_error = e.message
                continue
            except Exception as e:
                logger.error(f"Error inesperado en {m}: {e}")
                last_error = str(e)
                continue

        return {
            "content": "",
            "model_used": None,
            "error": last_error,
        }
"""
VPOS — Voice Transcription Service (Fase 2.1)
================================================
Servicio de transcripción que envuelve a GroqClient con:
- Prompt biasing (vocabulario del negocio en español MX)
- Validación de audio mínimo (rechaza silencio o audios <0.3s)
- Métricas de latencia

El servicio NO procesa intención. Solo audio → texto.
La extracción de entidades vive en ai_cleaner_service.
"""

import logging
from typing import Any

from app.core.groq_client import GroqClient

logger = logging.getLogger("vpos.transcription")

# Prompt de vocabulario común en micro-retail MX. Bias contra alucinaciones
# y mejora la transcripción de marcas y unidades regionales.
DEFAULT_TRANSCRIPTION_PROMPT = (
    "Acciones: agrega, cobra, cancela, descuento, total, cambio."
)

# Audios muy cortos suelen ser ruido o falsos disparos del VAD
MIN_AUDIO_BYTES = 4_000  # ~0.25s a 16kbps


class TranscriptionService:
    def __init__(self, groq: GroqClient) -> None:
        self.groq = groq

    async def transcribe_audio(
        self,
        audio_data: bytes,
        *,
        language: str = "es",
        context_prompt: str | None = None,
    ) -> dict[str, Any]:
        """
        Transcribe audio a texto.

        Args:
            audio_data: Bytes del blob de audio.
            language: ISO-639-1.
            context_prompt: Prompt adicional con contexto del estado actual
                          (ej. "Estamos en una venta. Productos en carrito: coca, sabritas").

        Returns:
            {
                "text": str,
                "model_used": str,
                "latency_ms": int,
                "is_silence": bool,
                "fallback_to_webspeech": bool,
                "error": str | None,
            }
        """
        if len(audio_data) < MIN_AUDIO_BYTES:
            logger.debug(f"Audio demasiado corto ({len(audio_data)} bytes), rechazado")
            return {
                "text": "",
                "model_used": None,
                "latency_ms": 0,
                "is_silence": True,
                "fallback_to_webspeech": False,
                "error": None,
            }

        # Construir prompt combinado
        prompt = DEFAULT_TRANSCRIPTION_PROMPT
        if context_prompt:
            prompt = f"{prompt} {context_prompt}"

        result = await self.groq.transcribe(
            audio_data,
            language=language,
            prompt=prompt,
        )

        # Detectar silencio detectado por Whisper (devuelve texto vacío o muy corto)
        is_silence = not result["text"] or len(result["text"].strip()) < 2

        return {
            "text": result["text"],
            "model_used": result["model_used"],
            "latency_ms": result["latency_ms"],
            "is_silence": is_silence,
            "fallback_to_webspeech": result["fallback_to_webspeech"],
            "error": result["error"],
        }
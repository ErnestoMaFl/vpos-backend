"""
VPOS — Voice Pipeline Service (Fase 2.4)
==========================================
Orquesta el flujo completo: audio → texto → entidades → búsqueda → respuesta.

Diseño:
- Cada etapa es awaitable e independiente, fácil de testear aisladamente.
- Las etapas que dependen entre sí (búsquedas por ítem) corren en paralelo
  con asyncio.gather.
- El resultado final es un VoicePipelineResult que el WebSocket reenvía.

Latencia objetivo end-to-end: <1.5 segundos.
Desglose esperado:
- Whisper:       ~400-600ms
- AI Cleaner:    ~200-300ms
- Búsquedas N:   ~50-150ms (paralelas)
- Total:         ~700-1100ms
"""

import asyncio
import logging
import time

from app.models.voice_schemas import (
    EntityExtractionResult,
    ProcessedItem,
    VoicePipelineResult,
)
from app.services.ai_cleaner_service import AICleanerService
from app.services.intent_router_service import IntentRouterService
from app.services.search_service import SearchService
from app.services.voice_transcription_service import TranscriptionService

logger = logging.getLogger("vpos.voice_pipeline")


class VoicePipelineService:
    """Coordinador del pipeline completo de voz."""

    def __init__(
        self,
        *,
        transcription: TranscriptionService,
        ai_cleaner: AICleanerService,
        intent_router: IntentRouterService,
        search: SearchService,
    ) -> None:
        self.transcription = transcription
        self.ai_cleaner = ai_cleaner
        self.intent_router = intent_router
        self.search = search

    async def process_audio(
        self,
        audio_data: bytes,
        *,
        store_id: str,
        context: str | None = None,
    ) -> VoicePipelineResult:
        """
        Pipeline completo desde bytes de audio hasta resultado estructurado.

        Args:
            audio_data: Bytes del blob de audio (webm/opus típico).
            store_id: UUID de la tienda para búsquedas multi-tenant.
            context: Estado actual del SCO para informar al AI Cleaner.

        Returns:
            VoicePipelineResult listo para enviar por WebSocket.
        """
        t0 = time.perf_counter()

        # 1. Transcripción
        transcription_result = await self.transcription.transcribe_audio(
            audio_data,
            context_prompt=context,
        )

        if transcription_result["fallback_to_webspeech"]:
            return VoicePipelineResult(
                transcript="",
                error="GROQ_UNAVAILABLE",
                total_latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        if transcription_result["is_silence"]:
            return VoicePipelineResult(
                transcript="",
                is_silence=True,
                total_latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        transcript = transcription_result["text"]

        return await self.process_text(
            text=transcript,
            store_id=store_id,
            context=context,
            transcription_model=transcription_result["model_used"],
            elapsed_t0=t0,
        )

    async def process_text(
        self,
        *,
        text: str,
        store_id: str,
        context: str | None = None,
        transcription_model: str | None = None,
        elapsed_t0: float | None = None,
    ) -> VoicePipelineResult:
        """
        Procesa texto ya transcrito (TEXT_COMMAND desde WebSocket).

        Es el camino que usan los tests y los comandos por teclado.
        """
        t0 = elapsed_t0 or time.perf_counter()

        # 2. Extracción de entidades + 3. Clasificación de intención (en paralelo)
        extraction_task = self.ai_cleaner.extract(text, context=context)
        intent_task = self.intent_router.classify(text)
        extraction, intent = await asyncio.gather(extraction_task, intent_task)

        # 4. Si es ruido, terminamos aquí
        if extraction.is_noise:
            return VoicePipelineResult(
                transcript=text,
                transcript_model=transcription_model,
                detected_intent=intent.intent,
                intent_confidence=intent.confidence,
                items=[],
                command=extraction.detected_command,
                total_latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        # 5. Búsqueda paralela de todos los ítems con product_query
        processed_items: list[ProcessedItem] = []
        if extraction.items:
            processed_items = await self._search_all_items(
                extraction, store_id
            )

        total_latency = int((time.perf_counter() - t0) * 1000)
        logger.info(
            f"Pipeline completo: '{text}' → {len(processed_items)} items, "
            f"intent={intent.intent}, latency={total_latency}ms"
        )

        return VoicePipelineResult(
            transcript=text,
            transcript_model=transcription_model,
            detected_intent=intent.intent,
            intent_confidence=intent.confidence,
            items=processed_items,
            command=extraction.detected_command,
            total_latency_ms=total_latency,
        )

    async def _search_all_items(
        self, extraction: EntityExtractionResult, store_id: str
    ) -> list[ProcessedItem]:
        """Ejecuta búsquedas Meilisearch para cada ítem en paralelo."""

        async def search_one(item) -> ProcessedItem:
            if not item.product_query.strip():
                return ProcessedItem(
                    extracted=item,
                    search_status="no_match",
                    candidates=[],
                )
            result = await self.search.search_products(
                store_id=store_id,
                query=item.product_query,
            )
            return ProcessedItem(
                extracted=item,
                search_status=result.status,
                winner_id=result.winner_id,
                candidates=result.candidates,
            )

        return await asyncio.gather(*[search_one(it) for it in extraction.items])
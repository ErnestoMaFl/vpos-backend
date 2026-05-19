"""
VPOS — Tests Fase 2: Pipeline de Voz
=======================================
Validan:
1. AI Cleaner extrae entidades de frases sucias.
2. Intent Router clasifica correctamente.
3. Voice Pipeline integra todo y devuelve resultado coherente.
4. WebSocket procesa TEXT_COMMAND y devuelve VoicePipelineResult.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from app.models.voice_schemas import (
    EntityExtractionResult,
    ExtractedItem,
    IntentClassification,
)
from app.models.search_schemas import SearchArbitrationResult


# =====================================================
# TestAICleaner — extracción mockeando Groq
# =====================================================
class TestAICleaner:
    @pytest.fixture
    def groq_mock(self):
        groq = MagicMock()
        groq.chat_completion = AsyncMock()
        return groq

    @pytest.mark.asyncio
    async def test_extracts_simple_item(self, groq_mock):
        from app.services.ai_cleaner_service import AICleanerService
        import json

        groq_mock.chat_completion.return_value = {
            "content": json.dumps(
                {
                    "items": [
                        {
                            "product_query": "coca cola 600",
                            "quantity": 5,
                            "unit": "pieza",
                            "action": "add",
                        }
                    ],
                    "is_noise": False,
                    "detected_command": "none",
                }
            ),
            "model_used": "openai/gpt-oss-20b",
            "latency_ms": 200,
            "usage": {"total_tokens": 50, "prompt_tokens": 30, "completion_tokens": 20},
            "error": None,
        }

        service = AICleanerService(groq=groq_mock)
        result = await service.extract("ehhh son 5 coca colas de 600")

        assert isinstance(result, EntityExtractionResult)
        assert len(result.items) == 1
        assert result.items[0].quantity == 5
        assert "coca cola" in result.items[0].product_query.lower()
        assert result.is_noise is False
        assert result.detected_command == "none"

    @pytest.mark.asyncio
    async def test_extracts_multiple_items_with_command(self, groq_mock):
        from app.services.ai_cleaner_service import AICleanerService
        import json

        groq_mock.chat_completion.return_value = {
            "content": json.dumps(
                {
                    "items": [
                        {
                            "product_query": "coca",
                            "quantity": 3,
                            "unit": "pieza",
                            "action": "add",
                        },
                        {
                            "product_query": "sabritas",
                            "quantity": 2,
                            "unit": "pieza",
                            "action": "add",
                        },
                    ],
                    "is_noise": False,
                    "detected_command": "charge",
                }
            ),
            "model_used": "openai/gpt-oss-20b",
            "latency_ms": 200,
            "usage": {"total_tokens": 60, "prompt_tokens": 35, "completion_tokens": 25},
            "error": None,
        }

        service = AICleanerService(groq=groq_mock)
        result = await service.extract("dame 3 cocas, 2 sabritas y cobra")

        assert len(result.items) == 2
        assert result.detected_command == "charge"

    @pytest.mark.asyncio
    async def test_detects_noise(self, groq_mock):
        from app.services.ai_cleaner_service import AICleanerService
        import json

        groq_mock.chat_completion.return_value = {
            "content": json.dumps(
                {"items": [], "is_noise": True, "detected_command": "none"}
            ),
            "model_used": "openai/gpt-oss-20b",
            "latency_ms": 150,
            "usage": {"total_tokens": 30, "prompt_tokens": 20, "completion_tokens": 10},
            "error": None,
        }

        service = AICleanerService(groq=groq_mock)
        result = await service.extract("ummm no sé")
        assert result.is_noise is True
        assert result.items == []

    @pytest.mark.asyncio
    async def test_graceful_on_groq_error(self, groq_mock):
        from app.services.ai_cleaner_service import AICleanerService

        groq_mock.chat_completion.return_value = {
            "content": "",
            "model_used": None,
            "latency_ms": 0,
            "usage": {"total_tokens": 0, "prompt_tokens": 0, "completion_tokens": 0},
            "error": "Connection timeout",
        }

        service = AICleanerService(groq=groq_mock)
        result = await service.extract("dame una coca")
        # No crashea; trata como ruido
        assert result.is_noise is True
        assert result.items == []


# =====================================================
# TestIntentRouter
# =====================================================
class TestIntentRouter:
    @pytest.fixture
    def mocks(self):
        groq = MagicMock()
        groq.chat_completion = AsyncMock()
        redis = MagicMock()
        redis.get = AsyncMock(return_value=None)  # Sin cache por defecto
        redis.set = AsyncMock()
        return groq, redis

    @pytest.mark.asyncio
    async def test_classifies_sale(self, mocks):
        from app.services.intent_router_service import IntentRouterService
        import json

        groq, redis = mocks
        groq.chat_completion.return_value = {
            "content": json.dumps(
                {
                    "intent": "TRANSACTION_SALE",
                    "confidence": 0.97,
                    "reasoning": "Pide agregar producto",
                }
            ),
            "model_used": "openai/gpt-oss-20b",
            "latency_ms": 150,
            "usage": {"total_tokens": 40, "prompt_tokens": 25, "completion_tokens": 15},
            "error": None,
        }

        service = IntentRouterService(groq=groq, redis=redis)
        result = await service.classify("agrega dos cocas")

        assert result.intent == "TRANSACTION_SALE"
        assert result.confidence > 0.9
        redis.set.assert_called_once()  # cacheado

    @pytest.mark.asyncio
    async def test_cache_hit(self, mocks):
        from app.services.intent_router_service import IntentRouterService
        import json

        groq, redis = mocks
        cached_data = {
            "intent": "BUSINESS_INTEL",
            "confidence": 0.95,
            "reasoning": "Cached",
        }
        redis.get = AsyncMock(return_value=json.dumps(cached_data))

        service = IntentRouterService(groq=groq, redis=redis)
        result = await service.classify("cuánto vendí hoy")

        assert result.intent == "BUSINESS_INTEL"
        groq.chat_completion.assert_not_called()  # No tocó Groq


# =====================================================
# TestVoicePipeline — integración con mocks
# =====================================================
class TestVoicePipeline:
    @pytest.fixture
    def pipeline_with_mocks(self):
        from app.services.voice_pipeline_service import VoicePipelineService

        transcription = MagicMock()
        ai_cleaner = MagicMock()
        intent_router = MagicMock()
        search = MagicMock()

        return (
            VoicePipelineService(
                transcription=transcription,
                ai_cleaner=ai_cleaner,
                intent_router=intent_router,
                search=search,
            ),
            transcription,
            ai_cleaner,
            intent_router,
            search,
        )

    @pytest.mark.asyncio
    async def test_text_to_result_happy_path(self, pipeline_with_mocks):
        pipeline, _, ai_cleaner, intent_router, search = pipeline_with_mocks

        ai_cleaner.extract = AsyncMock(
            return_value=EntityExtractionResult(
                items=[
                    ExtractedItem(
                        product_query="coca cola",
                        quantity=3,
                        unit="pieza",
                        action="add",
                    )
                ],
                is_noise=False,
                detected_command="none",
            )
        )
        intent_router.classify = AsyncMock(
            return_value=IntentClassification(
                intent="TRANSACTION_SALE",
                confidence=0.95,
                reasoning="venta",
            )
        )
        search.search_products = AsyncMock(
            return_value=SearchArbitrationResult(
                status="winner",
                query="coca cola",
                winner_id="p1",
                candidates=[{"id": "p1", "name": "Coca Cola 600ml"}],
                processing_time_ms=50,
                thresholds_used={},
            )
        )

        result = await pipeline.process_text(
            text="dame 3 cocas",
            store_id="store-1",
        )

        assert result.transcript == "dame 3 cocas"
        assert result.detected_intent == "TRANSACTION_SALE"
        assert len(result.items) == 1
        assert result.items[0].search_status == "winner"
        assert result.items[0].winner_id == "p1"

    @pytest.mark.asyncio
    async def test_noise_short_circuits(self, pipeline_with_mocks):
        pipeline, _, ai_cleaner, intent_router, search = pipeline_with_mocks

        ai_cleaner.extract = AsyncMock(
            return_value=EntityExtractionResult(
                items=[], is_noise=True, detected_command="none"
            )
        )
        intent_router.classify = AsyncMock(
            return_value=IntentClassification(
                intent="UNKNOWN", confidence=0.99, reasoning="ruido"
            )
        )

        result = await pipeline.process_text(text="ummm", store_id="store-1")

        assert result.items == []
        # No debe haber llamado a search en absoluto
        search.search_products.assert_not_called()

    @pytest.mark.asyncio
    async def test_audio_silence_returns_early(self, pipeline_with_mocks):
        pipeline, transcription, _, _, _ = pipeline_with_mocks

        transcription.transcribe_audio = AsyncMock(
            return_value={
                "text": "",
                "model_used": None,
                "latency_ms": 0,
                "is_silence": True,
                "fallback_to_webspeech": False,
                "error": None,
            }
        )

        result = await pipeline.process_audio(b"x" * 5000, store_id="store-1")
        assert result.is_silence is True
        assert result.transcript == ""
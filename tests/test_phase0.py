"""
VPOS — Tests Fase 0, Etapa 0.1
=================================
Validan:
1. Que la configuración se carga correctamente.
2. Que el servidor arranca y el health check responde.
3. Que el WebSocket hace echo correctamente.
4. Que el protocolo de mensajes WebSocket es correcto.
"""

import pytest
from unittest.mock import AsyncMock, patch, MagicMock
from httpx import ASGITransport, AsyncClient
from app.main import app
from app.config import Settings
import orjson


# ============================================
# Test 1: Configuración se carga correctamente
# ============================================

class TestConfig:
    """Verifica que Pydantic Settings parsea correctamente las variables."""

    def test_default_values(self):
        """Los defaults deben funcionar sin .env (excepto supabase requeridos)."""
        with patch.dict("os.environ", {
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "test-key",
            "SUPABASE_JWT_SECRET": "test-jwt-secret",
        }):
            settings = Settings(_env_file=None)
            assert settings.app_env == "development"
            assert settings.app_name == "VPOS"
            assert settings.redis_url == "redis://localhost:6379/0"
            assert settings.meili_url == "http://localhost:7700"
            assert settings.is_development is True
            assert settings.is_production is False

    def test_cors_origins_parsing_json(self):
        """CORS_ORIGINS como JSON string se parsea a lista."""
        with patch.dict("os.environ", {
            "SUPABASE_URL": "https://test.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "test-key",
            "SUPABASE_JWT_SECRET": "test-jwt-secret",
            "CORS_ORIGINS": '["http://localhost:5173","http://localhost:3000"]',
        }):
            settings = Settings(_env_file=None)
            assert len(settings.cors_origins) == 2
            assert "http://localhost:5173" in settings.cors_origins

    def test_required_fields_fail(self):
        """Sin SUPABASE_URL, Settings debe fallar."""
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(Exception):
                Settings(_env_file=None)


# ============================================
# Test 2: Health Check (con mocks de servicios)
# ============================================

class TestHealthCheck:
    """Verifica que /api/v1/health responde correctamente."""

    @pytest.fixture(autouse=True)
    def mock_dependencies(self):
        """Mockea todos los clientes para no depender de servicios reales."""
        mock_db = MagicMock()
        mock_db.health_check = AsyncMock(return_value=True)
        mock_db.connect = AsyncMock()
        mock_db.disconnect = AsyncMock()

        mock_meili = MagicMock()
        mock_meili.health_check = AsyncMock(return_value=True)
        mock_meili.connect = AsyncMock()
        mock_meili.disconnect = AsyncMock()

        mock_redis = MagicMock()
        mock_redis.health_check = AsyncMock(return_value=True)
        mock_redis.connect = AsyncMock()
        mock_redis.disconnect = AsyncMock()

        mock_groq = MagicMock()
        mock_groq.connect = AsyncMock()
        mock_groq.disconnect = AsyncMock()

        with patch("app.dependencies._db", mock_db), \
             patch("app.dependencies._meili", mock_meili), \
             patch("app.dependencies._redis", mock_redis), \
             patch("app.dependencies._groq", mock_groq):
            yield {
                "db": mock_db,
                "meili": mock_meili,
                "redis": mock_redis,
                "groq": mock_groq,
            }

    @pytest.mark.asyncio
    async def test_health_all_ok(self, mock_dependencies):
        """Cuando todos los servicios están OK, status = 'ok'."""
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/health")
            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "ok"
            assert data["services"]["supabase"] is True
            assert data["services"]["meilisearch"] is True
            assert data["services"]["redis"] is True

    @pytest.mark.asyncio
    async def test_health_degraded(self, mock_dependencies):
        """Si un servicio falla, status = 'degraded'."""
        mock_dependencies["redis"].health_check = AsyncMock(return_value=False)
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/health")
            data = response.json()
            assert data["status"] == "degraded"
            assert data["services"]["redis"] is False


# ============================================
# Test 3: WebSocket Echo (Protocolo Básico)
# ============================================

class TestWebSocket:
    """Verifica el protocolo WebSocket C2S/S2C."""

    @pytest.fixture(autouse=True)
    def mock_dependencies(self):
        """Mockea los clientes Y el lifespan para evitar conexiones reales."""
        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.disconnect = AsyncMock()
        mock_db.health_check = AsyncMock(return_value=True)

        mock_meili = MagicMock()
        mock_meili.connect = AsyncMock()
        mock_meili.disconnect = AsyncMock()
        mock_meili.health_check = AsyncMock(return_value=True)

        mock_redis = MagicMock()
        mock_redis.connect = AsyncMock()
        mock_redis.disconnect = AsyncMock()
        mock_redis.health_check = AsyncMock(return_value=True)

        mock_groq = MagicMock()
        mock_groq.connect = AsyncMock()
        mock_groq.disconnect = AsyncMock()

        with patch("app.dependencies._db", mock_db), \
             patch("app.dependencies._meili", mock_meili), \
             patch("app.dependencies._redis", mock_redis), \
             patch("app.dependencies._groq", mock_groq), \
             patch.dict("os.environ", {
                 "SUPABASE_URL": "https://test.supabase.co",
                 "SUPABASE_SERVICE_ROLE_KEY": "test-key",
                 "SUPABASE_JWT_SECRET": "test-jwt-secret",
             }), \
             patch("app.main.SupabaseClient", return_value=mock_db), \
             patch("app.main.MeiliClient", return_value=mock_meili), \
             patch("app.main.RedisClient", return_value=mock_redis), \
             patch("app.main.GroqClient", return_value=mock_groq):
            yield

    @pytest.mark.asyncio
    async def test_ws_connect_and_receive_welcome(self):
        """Al conectar, el servidor envía CONNECTED."""
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/voice") as ws:
                welcome_raw = ws.receive_text()
                welcome = orjson.loads(welcome_raw)
                assert welcome["event"] == "CONNECTED"
                assert "connection_id" in welcome["payload"]

    @pytest.mark.asyncio
    async def test_text_command_echo(self):
        """TEXT_COMMAND recibe echo en COMMAND_RESULT."""
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/voice") as ws:
                ws.receive_text()  # welcome

                command = {"event": "TEXT_COMMAND", "payload": {"text": "agrega 3 cocas"}}
                ws.send_text(orjson.dumps(command).decode())

                result_raw = ws.receive_text()
                result = orjson.loads(result_raw)
                assert result["event"] == "COMMAND_RESULT"
                assert result["payload"]["original_text"] == "agrega 3 cocas"
                assert result["payload"]["processed"] is True

    @pytest.mark.asyncio
    async def test_invalid_message_returns_error(self):
        """Mensaje mal formado recibe ERROR."""
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/voice") as ws:
                ws.receive_text()  # welcome

                ws.send_text("esto no es json válido {{{")
                error_raw = ws.receive_text()
                error = orjson.loads(error_raw)
                assert error["event"] == "ERROR"
                assert error["payload"]["code"] == "INVALID_MESSAGE"

    @pytest.mark.asyncio
    async def test_unknown_event_returns_error(self):
        """Evento desconocido recibe ERROR con UNKNOWN_EVENT."""
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/voice") as ws:
                ws.receive_text()  # welcome

                command = {"event": "EVENTO_INVENTADO", "payload": {}}
                ws.send_text(orjson.dumps(command).decode())

                result_raw = ws.receive_text()
                result = orjson.loads(result_raw)
                assert result["event"] == "ERROR"
                assert result["payload"]["code"] == "UNKNOWN_EVENT"

    @pytest.mark.asyncio
    async def test_ping_pong(self):
        """PING recibe PONG con timestamp del servidor."""
        from starlette.testclient import TestClient

        with TestClient(app) as client:
            with client.websocket_connect("/api/v1/ws/voice") as ws:
                ws.receive_text()  # welcome

                command = {"event": "PING", "payload": {}}
                ws.send_text(orjson.dumps(command).decode())

                result_raw = ws.receive_text()
                result = orjson.loads(result_raw)
                assert result["event"] == "PONG"
                assert "server_time" in result["payload"]


# ============================================
# Test 4: Schemas Pydantic
# ============================================

class TestSchemas:
    """Verifica que los schemas validan correctamente."""

    def test_product_search_request_valid(self):
        from app.models.schemas import ProductSearchRequest
        req = ProductSearchRequest(query="coca cola", store_id="abc-123")
        assert req.limit == 5  # Default

    def test_product_search_request_empty_query_fails(self):
        from app.models.schemas import ProductSearchRequest
        with pytest.raises(Exception):
            ProductSearchRequest(query="", store_id="abc")

    def test_extracted_item(self):
        from app.models.schemas import ExtractedItem
        item = ExtractedItem(
            product_query="coca cola 600",
            quantity=5,
            unit="pieza",
            action="add",
        )
        assert item.quantity == 5
        assert item.characteristics == {}  # Default dict vacío

    def test_ws_client_message(self):
        from app.models.schemas import WSClientMessage
        msg = WSClientMessage(event="TEXT_COMMAND", payload={"text": "hola"})
        assert msg.event == "TEXT_COMMAND"

    def test_ws_server_message_has_timestamp(self):
        from app.models.schemas import WSServerMessage
        msg = WSServerMessage(event="PONG", payload={})
        assert msg.timestamp > 0

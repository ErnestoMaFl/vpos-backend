"""
VPOS — Tests Fase 1: Búsqueda y Sincronización
=================================================
Validan:
1. Arbitraje del SearchService (winner / ambiguous / no_match).
2. Conversión Supabase row → Meili document (MeiliSyncService).
3. Endpoint POST /products/search responde con el shape correcto.
4. Webhook acepta INSERT/UPDATE/DELETE y propaga.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from app.models.search_schemas import StoreSearchConfig, SearchArbitrationResult
from app.services.search_service import SearchService
from app.services.meili_sync_service import MeiliSyncService


# =====================================================
# TestSearchService — Arbitraje (lógica pura, sin I/O)
# =====================================================

class TestSearchArbitration:
    """Tests para la lógica de arbitraje winner/ambiguous/no_match."""

    @pytest.fixture
    def service(self):
        meili = MagicMock()
        db = MagicMock()
        return SearchService(meili=meili, db=db)

    @pytest.fixture
    def balanced_config(self):
        return StoreSearchConfig(
            winner_threshold=0.75,
            ambiguous_threshold=0.40,
            max_ambiguous_results=5,
        )

    def test_no_match_when_no_hits(self, service, balanced_config):
        result = service._arbitrate(query="xyz", hits=[], config=balanced_config)
        assert result.status == "no_match"
        assert result.candidates == []

    def test_no_match_when_top1_below_ambiguous_threshold(self, service, balanced_config):
        hits = [{"id": "p1", "name": "Producto", "_rankingScore": 0.30}]
        result = service._arbitrate(query="xyz", hits=hits, config=balanced_config)
        assert result.status == "no_match"

    def test_winner_when_clear_top(self, service, balanced_config):
        """top1 alto y top2 muy bajo → winner."""
        hits = [
            {"id": "p1", "name": "Coca Cola 600", "_rankingScore": 0.92},
            {"id": "p2", "name": "Coca Light", "_rankingScore": 0.30},
        ]
        result = service._arbitrate(query="coca", hits=hits, config=balanced_config)
        assert result.status == "winner"
        assert result.winner_id == "p1"
        assert len(result.candidates) == 1

    def test_winner_when_top1_passes_threshold_and_gap_large(self, service, balanced_config):
        """top1=0.85, top2=0.70 → gap=0.15 >= WINNER_GAP → winner."""
        hits = [
            {"id": "p1", "name": "Coca 600ml", "_rankingScore": 0.85},
            {"id": "p2", "name": "Coca Light", "_rankingScore": 0.70},
        ]
        result = service._arbitrate(query="coca", hits=hits, config=balanced_config)
        assert result.status == "winner"
        assert result.winner_id == "p1"

    def test_ambiguous_when_top1_passes_but_top2_too_close(self, service, balanced_config):
        """top1=0.85, top2=0.82 → gap=0.03 < WINNER_GAP → ambiguous."""
        hits = [
            {"id": "p1", "name": "Coca 600ml", "_rankingScore": 0.85},
            {"id": "p2", "name": "Coca Light", "_rankingScore": 0.82},
            {"id": "p3", "name": "Pepsi", "_rankingScore": 0.20},  # filtrado
        ]
        result = service._arbitrate(query="coca", hits=hits, config=balanced_config)
        assert result.status == "ambiguous"
        # Solo deben aparecer los que pasen ambiguous_threshold (0.40)
        assert len(result.candidates) == 2
        ids = [c["id"] for c in result.candidates]
        assert "p3" not in ids

    def test_ambiguous_when_top1_between_thresholds(self, service, balanced_config):
        """top1=0.60 (entre 0.40 y 0.75) → ambiguous."""
        hits = [
            {"id": "p1", "name": "Algo", "_rankingScore": 0.60},
            {"id": "p2", "name": "Otro", "_rankingScore": 0.50},
        ]
        result = service._arbitrate(query="x", hits=hits, config=balanced_config)
        assert result.status == "ambiguous"

    def test_score_extraction_supports_both_keys(self, service):
        """Meilisearch usa _rankingScore; defensivo contra rankingScore sin underscore."""
        assert service._get_score({"_rankingScore": 0.7}) == 0.7
        assert service._get_score({"rankingScore": 0.8}) == 0.8
        assert service._get_score({}) == 0.0


# =====================================================
# TestMeiliSyncService — Conversión de rows
# =====================================================

class TestRowToDocument:
    """Conversión Supabase row → MeiliProductDocument."""

    def test_basic_row(self):
        row = {
            "id": "uuid-1",
            "store_id": "store-uuid",
            "name": "Coca Cola 600ml",
            "sku": "CC600",
            "barcode": "7501055300013",
            "brand": "Coca-Cola",
            "natural_description": "Refresco de cola",
            "price_sale": 18.50,
            "price_cost": 12.00,
            "stock_quantity": 100,
            "unit_of_measure": "pieza",
            "is_bulk": False,
            "is_active": True,
            "categories": {"id": "cat-1", "name": "Bebidas"},
            "synonyms": ["coca", "coquita"],
            "voice_aliases": ["coca cola grande"],
            "image_url": None,
        }
        doc = MeiliSyncService._row_to_document(row)
        assert doc.id == "uuid-1"
        assert doc.name == "Coca Cola 600ml"
        assert doc.category_name == "Bebidas"
        assert doc.synonyms == ["coca", "coquita"]
        assert doc.price_sale == 18.50

    def test_null_synonyms_become_empty_list(self):
        row = {
            "id": "uuid-2",
            "store_id": "store-uuid",
            "name": "X",
            "price_sale": 10,
            "price_cost": 5,
            "stock_quantity": 0,
            "unit_of_measure": "pieza",
            "synonyms": None,
            "voice_aliases": None,
            "categories": None,
        }
        doc = MeiliSyncService._row_to_document(row)
        assert doc.synonyms == []
        assert doc.voice_aliases == []
        assert doc.category_name is None

    def test_category_as_array(self):
        """A veces PostgREST retorna la relación como array (1:N inversa)."""
        row = {
            "id": "uuid-3",
            "store_id": "store-uuid",
            "name": "Test",
            "price_sale": 10,
            "price_cost": 5,
            "stock_quantity": 0,
            "unit_of_measure": "pieza",
            "categories": [{"id": "c1", "name": "Test Cat"}],
        }
        doc = MeiliSyncService._row_to_document(row)
        assert doc.category_name == "Test Cat"


# =====================================================
# TestEndpoints — Búsqueda y Admin
# =====================================================

class TestSearchEndpoint:
    """POST /api/v1/products/search."""

    @pytest.fixture(autouse=True)
    def mock_deps(self):
        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.disconnect = AsyncMock()
        mock_db.health_check = AsyncMock(return_value=True)

        mock_meili = MagicMock()
        mock_meili.connect = AsyncMock()
        mock_meili.disconnect = AsyncMock()
        mock_meili.health_check = AsyncMock(return_value=True)

        # Simular respuesta de Meilisearch
        mock_search_results = MagicMock()
        mock_search_results.hits = [
            {"id": "p1", "name": "Coca Cola 600", "_rankingScore": 0.92},
        ]
        mock_meili.search = AsyncMock(return_value=mock_search_results)

        mock_redis = MagicMock()
        mock_redis.connect = AsyncMock()
        mock_redis.disconnect = AsyncMock()
        mock_redis.health_check = AsyncMock(return_value=True)

        mock_groq = MagicMock()
        mock_groq.connect = AsyncMock()
        mock_groq.disconnect = AsyncMock()

        # Mock para el SELECT de stores.search_config
        # service._get_store_config llama a db.client.table(...).select(...).eq(...).limit(...).execute()
        mock_response = MagicMock()
        mock_response.data = [
            {
                "search_config": {
                    "winner_threshold": 0.75,
                    "ambiguous_threshold": 0.40,
                    "max_ambiguous_results": 5,
                    "use_semantic_search": False,
                    "semantic_ratio": 0.5,
                }
            }
        ]
        chain = MagicMock()
        chain.execute = AsyncMock(return_value=mock_response)
        chain.limit = MagicMock(return_value=chain)
        chain.eq = MagicMock(return_value=chain)
        chain.select = MagicMock(return_value=chain)
        chain.table = MagicMock(return_value=chain)
        mock_db.client = chain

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
    async def test_search_returns_winner(self):
        from httpx import ASGITransport, AsyncClient
        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/products/search",
                json={
                    "query": "coca cola",
                    "store_id": "00000000-0000-0000-0000-000000000001",
                },
            )
            assert response.status_code == 200
            data = response.json()
            assert data["status"] == "winner"
            assert data["winner_id"] == "p1"

    @pytest.mark.asyncio
    async def test_search_rejects_empty_query(self):
        from httpx import ASGITransport, AsyncClient
        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/products/search",
                json={
                    "query": "",
                    "store_id": "00000000-0000-0000-0000-000000000001",
                },
            )
            # Pydantic rechaza por min_length=1
            assert response.status_code == 422


# =====================================================
# TestWebhook — POST /api/v1/webhooks/products
# =====================================================

class TestProductsWebhook:
    """Recepción de Database Webhooks de Supabase."""

    WEBHOOK_SECRET = "cSNgJWK9gA9Np06F2BGdaXc2PtsNhK9H8kbdLeh9NLgg5jpUno" 

    @pytest.fixture(autouse=True)
    def mock_deps(self):
        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.disconnect = AsyncMock()
        mock_db.health_check = AsyncMock(return_value=True)

        mock_meili = MagicMock()
        mock_meili.connect = AsyncMock()
        mock_meili.disconnect = AsyncMock()
        mock_meili.health_check = AsyncMock(return_value=True)
        mock_meili.index_products = AsyncMock(return_value=MagicMock(task_uid=1))
        mock_meili.delete_product = AsyncMock(return_value=MagicMock(task_uid=2))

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
                 "SUPABASE_WEBHOOK_SECRET": self.WEBHOOK_SECRET,
             }), \
             patch("app.main.SupabaseClient", return_value=mock_db), \
             patch("app.main.MeiliClient", return_value=mock_meili), \
             patch("app.main.RedisClient", return_value=mock_redis), \
             patch("app.main.GroqClient", return_value=mock_groq):
            yield {"meili": mock_meili}

    @pytest.mark.asyncio
    async def test_insert_propagates_to_meili(self, mock_deps):
        from httpx import ASGITransport, AsyncClient
        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/webhooks/products",
                headers={"X-Vpos-Webhook-Secret": self.WEBHOOK_SECRET},
                json={
                    "type": "INSERT",
                    "table": "products",
                    "schema": "public",
                    "record": {
                        "id": "uuid-1",
                        "store_id": "store-uuid",
                        "name": "Producto Nuevo",
                        "price_sale": 25.0,
                        "price_cost": 15.0,
                        "stock_quantity": 50,
                        "unit_of_measure": "pieza",
                    },
                },
            )
            assert response.status_code == 200
            assert response.json()["processed"] is True
            # Verificar que se llamó a index_products
            mock_deps["meili"].index_products.assert_called_once()

    @pytest.mark.asyncio
    async def test_delete_calls_meili_delete(self, mock_deps):
        from httpx import ASGITransport, AsyncClient
        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/webhooks/products",
                headers={"X-Vpos-Webhook-Secret": self.WEBHOOK_SECRET},
                json={
                    "type": "DELETE",
                    "table": "products",
                    "schema": "public",
                    "old_record": {
                        "id": "uuid-x",
                        "store_id": "store-uuid",
                    },
                },
            )
            assert response.status_code == 200
            assert response.json()["processed"] is True
            mock_deps["meili"].delete_product.assert_called_once()

    @pytest.mark.asyncio
    async def test_ignores_other_tables(self, mock_deps):
        from httpx import ASGITransport, AsyncClient
        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/api/v1/webhooks/products",
                headers={"X-Vpos-Webhook-Secret": self.WEBHOOK_SECRET},
                json={
                    "type": "INSERT",
                    "table": "customers",  # No es products
                    "schema": "public",
                    "record": {"id": "1"},
                },
            )
            assert response.status_code == 200
            assert response.json().get("ignored") is True
            mock_deps["meili"].index_products.assert_not_called()

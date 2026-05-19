"""
VPOS — Tests Fase 3: Lógica Transaccional
=============================================
Validan los servicios de ventas, inventario y sesiones con mocks de Supabase.

Los tests de RPC en Supabase real se hacen manualmente en SQL Editor.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from postgrest import APIError

from app.services.sale_service import SaleService, SaleError, _translate_pg_error
from app.services.inventory_service import InventoryService
from app.services.session_service import SessionService
from app.models.sale_schemas import InventoryCountItem


# =====================================================
# TestSaleService
# =====================================================
class TestSaleService:
    @pytest.fixture
    def db_mock(self):
        db = MagicMock()
        db.rpc = AsyncMock()
        return db

    @pytest.mark.asyncio
    async def test_create_sale(self, db_mock):
        db_mock.rpc.return_value = {
            "id": "sale-uuid-1",
            "sale_number": "SALE-20260517-0001",
            "status": "en_progreso",
        }
        service = SaleService(db=db_mock)
        result = await service.create_sale(
            store_id="store-1", cashier_user_id="cashier-1"
        )
        assert result["sale_number"] == "SALE-20260517-0001"
        db_mock.rpc.assert_called_once_with(
            "vpos_sale_create",
            {
                "p_store_id": "store-1",
                "p_cashier_user_id": "cashier-1",
                "p_session_id": None,
                "p_customer_id": None,
            },
        )

    @pytest.mark.asyncio
    async def test_add_item(self, db_mock):
        db_mock.rpc.return_value = {
            "id": "item-1",
            "product_id": "prod-1",
            "product_name": "Coca Cola 600ml",
            "line_number": 1,
            "quantity": 3,
            "unit_price": 18.50,
            "unit_cost": 12.00,
            "subtotal": 55.50,
            "discount_amount": 0,
            "tax_amount": 0,
        }
        service = SaleService(db=db_mock)
        item = await service.add_item(
            sale_id="sale-1",
            product_id="prod-1",
            quantity=3,
            store_id="store-1",
        )
        assert item.quantity == 3
        assert item.subtotal == 55.50

    @pytest.mark.asyncio
    async def test_insufficient_stock_translates(self, db_mock):
        err = APIError(
            {"message": "Insufficient stock: available=2, requested=5", "code": "P0003"}
        )
        db_mock.rpc.side_effect = err

        service = SaleService(db=db_mock)
        with pytest.raises(SaleError) as exc_info:
            await service.add_item(
                sale_id="s", product_id="p", quantity=5, store_id="store-1"
            )
        assert exc_info.value.code == "INSUFFICIENT_STOCK"

    @pytest.mark.asyncio
    async def test_complete_sale(self, db_mock):
        db_mock.rpc.return_value = {
            "sale_id": "sale-1",
            "sale_number": "SALE-20260517-0001",
            "total": 55.50,
            "amount_tendered": 100.00,
            "change": 44.50,
            "status": "completada",
        }
        service = SaleService(db=db_mock)
        result = await service.complete_sale(
            sale_id="sale-1",
            store_id="store-1",
            payment_method="efectivo",
            amount_tendered=100.00,
            user_id="user-1",
        )
        assert result.change == 44.50
        assert result.status == "completada"


# =====================================================
# TestInventoryService
# =====================================================
class TestInventoryService:
    @pytest.fixture
    def db_mock(self):
        db = MagicMock()
        db.rpc = AsyncMock()
        return db

    @pytest.mark.asyncio
    async def test_apply_audit_empty_short_circuits(self, db_mock):
        service = InventoryService(db=db_mock)
        result = await service.apply_audit(
            store_id="s", user_id="u", counts=[]
        )
        assert result.applied == 0
        db_mock.rpc.assert_not_called()

    @pytest.mark.asyncio
    async def test_apply_audit_sends_counts(self, db_mock):
        db_mock.rpc.return_value = {"applied": 2, "total_delta": -3.0}
        service = InventoryService(db=db_mock)
        counts = [
            InventoryCountItem(product_id="p1", physical_count=10, old_count=12),
            InventoryCountItem(product_id="p2", physical_count=5, old_count=6),
        ]
        result = await service.apply_audit(
            store_id="store-1",
            user_id="user-1",
            counts=counts,
        )
        assert result.applied == 2
        assert result.total_delta == -3.0
        call_args = db_mock.rpc.call_args
        assert call_args[0][0] == "vpos_inventory_apply_audit"
        assert len(call_args[0][1]["p_counts"]) == 2


# =====================================================
# TestSessionService
# =====================================================
class TestSessionService:
    @pytest.fixture
    def mocks(self):
        db = MagicMock()
        db.rpc = AsyncMock()
        redis = MagicMock()
        redis.save_voice_session = AsyncMock(return_value=True)
        redis.get_voice_session = AsyncMock(return_value=None)
        redis.delete_voice_session = AsyncMock(return_value=1)
        return db, redis

    @pytest.mark.asyncio
    async def test_save_persists_to_both_layers(self, mocks):
        db, redis = mocks
        db.rpc.return_value = "session-uuid-1"

        service = SessionService(db=db, redis=redis)
        session_id = await service.save(
            user_id="user-1",
            store_id="store-1",
            sco_state={"stack": []},
            global_context={"cart": []},
        )
        assert session_id == "session-uuid-1"
        redis.save_voice_session.assert_called_once()
        db.rpc.assert_called_once()

    @pytest.mark.asyncio
    async def test_recover_uses_redis_first(self, mocks):
        import json

        db, redis = mocks
        cached = json.dumps(
            {
                "user_id": "user-1",
                "store_id": "store-1",
                "sco_state": {"stack": ["VENTA"]},
                "global_context": {"cart": [{"id": "x"}]},
                "active_process_type": "venta",
            }
        )
        redis.get_voice_session = AsyncMock(return_value=cached)

        service = SessionService(db=db, redis=redis)
        result = await service.recover(user_id="user-1", store_id="store-1")

        assert result is not None
        assert result["sco_state"]["stack"] == ["VENTA"]
        db.rpc.assert_not_called()  # No tocó DB

    @pytest.mark.asyncio
    async def test_recover_falls_back_to_db(self, mocks):
        db, redis = mocks
        db.rpc.return_value = {
            "session_id": "sess-1",
            "sco_state": {"stack": ["VENTA"]},
            "global_context": {"cart": []},
            "active_process_type": "venta",
            "last_activity_at": "2026-05-17T00:00:00Z",
        }

        service = SessionService(db=db, redis=redis)
        result = await service.recover(user_id="user-1", store_id="store-1")
        assert result is not None
        assert result["session_id"] == "sess-1"
        # Rehidrató Redis
        redis.save_voice_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_recover_returns_none_when_nothing(self, mocks):
        db, redis = mocks
        db.rpc.return_value = None
        service = SessionService(db=db, redis=redis)
        result = await service.recover(user_id="user-1", store_id="store-1")
        assert result is None
"""
VPOS — Inventory Service (Fase 3.2)
=====================================
Operaciones de auditoría de inventario.

Filosofía: el dictado por voz construye una lista en memoria del cliente,
y solo al "Aplicar Ajustes" enviamos toda la lista al backend que la procesa
en una sola RPC atómica. Esto evita N round-trips durante el escaneo
y permite descartes baratos.
"""

import logging

from postgrest import APIError

from app.core.supabase_client import SupabaseClient
from app.models.sale_schemas import (
    InventoryCountItem,
    ApplyAuditResponse,
)

logger = logging.getLogger("vpos.inventory")


class InventoryError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class InventoryService:
    def __init__(self, db: SupabaseClient) -> None:
        self.db = db

    async def apply_audit(
        self,
        *,
        store_id: str,
        user_id: str,
        counts: list[InventoryCountItem],
        session_id: str | None = None,
    ) -> ApplyAuditResponse:
        """
        Aplica todos los conteos físicos al stock en una transacción.

        El backend NO valida el delta contra el stock antiguo; confía en
        la lista que el cliente dictó. La auditoría queda registrada en
        inventory_operations con el delta exacto.
        """
        if not counts:
            return ApplyAuditResponse(applied=0, total_delta=0.0)

        try:
            payload = [c.model_dump() for c in counts]
            result = await self.db.rpc(
                "vpos_inventory_apply_audit",
                {
                    "p_store_id": store_id,
                    "p_user_id": user_id,
                    "p_counts": payload,
                    "p_session_id": session_id,
                },
            )
            logger.info(
                f"Auditoría aplicada: {result['applied']} productos, "
                f"delta total={result['total_delta']}"
            )
            return ApplyAuditResponse.model_validate(result)
        except APIError as e:
            logger.error(f"Error en apply_audit: {e.message}")
            raise InventoryError(code="AUDIT_FAILED", message=e.message)
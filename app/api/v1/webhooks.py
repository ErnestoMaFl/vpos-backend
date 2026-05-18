"""
VPOS API — Webhook Receiver para Supabase Database Webhooks
=============================================================
Endpoint que recibe notificaciones de INSERT/UPDATE/DELETE de la tabla products
y propaga el cambio a Meilisearch.

Configuración en Supabase Dashboard:
1. Database → Webhooks → Create a new hook
2. Name: vpos_products_sync
3. Table: products
4. Events: ✓ INSERT, ✓ UPDATE, ✓ DELETE
5. Type: HTTP Request
6. Method: POST
7. URL: https://tu-backend.com/api/v1/webhooks/products
8. HTTP Headers: x-vpos-webhook-secret = (mismo valor que SUPABASE_WEBHOOK_SECRET en .env)

Seguridad:
Validamos un header custom porque la firma HMAC nativa de Supabase requiere
acceder al raw body antes del parsing JSON, lo cual complica el flujo con
Pydantic. Para producción podemos endurecer a HMAC con un middleware custom.

Para dev local (containers no son accesibles desde Supabase Cloud):
- Opción A: ngrok / cloudflared para exponer http://localhost:8000
- Opción B: dejar el webhook deshabilitado y usar /admin/reindex periódico
"""

import logging
from fastapi import APIRouter, Depends, HTTPException, Header, Request
from app.dependencies import get_db, get_meili
from app.core import SupabaseClient, MeiliClient
from app.services import MeiliSyncService
from app.models.search_schemas import SupabaseWebhookPayload
from app.config import Settings

router = APIRouter(prefix="/webhooks", tags=["webhooks"])
logger = logging.getLogger("vpos.webhooks")


def _get_sync_service(
    db: SupabaseClient = Depends(get_db),
    meili: MeiliClient = Depends(get_meili),
) -> MeiliSyncService:
    return MeiliSyncService(db=db, meili=meili)


def _verify_webhook_secret(
    x_vpos_webhook_secret: str | None = Header(default=None),
) -> None:
    """
    Valida que el request venga de nuestra integración de Supabase.
    Compara header con SUPABASE_WEBHOOK_SECRET del .env.

    Si no hay secret configurado en el .env, asumimos modo dev y NO validamos.
    En producción, SIEMPRE setear SUPABASE_WEBHOOK_SECRET.
    """
    settings = Settings()
    expected = getattr(settings, "supabase_webhook_secret", None) or ""

    if not expected:
        logger.warning(
            "SUPABASE_WEBHOOK_SECRET no configurado, aceptando webhook sin validación. "
            "Esto es seguro SOLO en dev."
        )
        return

    if not x_vpos_webhook_secret or x_vpos_webhook_secret != expected:
        logger.warning(f"Webhook rechazado: secret inválido")
        raise HTTPException(status_code=401, detail="Webhook secret inválido")


@router.post("/products", status_code=200)
async def products_webhook(
    payload: SupabaseWebhookPayload,
    request: Request,
    service: MeiliSyncService = Depends(_get_sync_service),
    _: None = Depends(_verify_webhook_secret),
) -> dict:
    """
    Recibe notificaciones de cambios en la tabla products.
    Aplica el cambio correspondiente a Meilisearch.
    """
    # Defensa: el webhook DEBE venir solo de la tabla products
    if payload.table != "products":
        logger.warning(f"Webhook ignorado: tabla {payload.table} no es products")
        return {"ignored": True, "reason": f"table is {payload.table}"}

    try:
        if payload.type == "DELETE":
            if not payload.old_record:
                logger.warning("DELETE sin old_record")
                return {"processed": False, "reason": "no old_record"}
            await service.delete_product(payload.old_record)
            return {"processed": True, "action": "deleted"}

        # INSERT y UPDATE comparten el mismo handler (upsert).
        if not payload.record:
            logger.warning(f"{payload.type} sin record")
            return {"processed": False, "reason": "no record"}

        await service.upsert_product(payload.record)
        return {"processed": True, "action": "upserted", "type": payload.type}

    except Exception as e:
        logger.error(f"Error procesando webhook {payload.type}: {e}")
        # IMPORTANTE: retornamos 200 incluso en error para que Supabase no reintente
        # infinitamente. El error queda en logs y se puede reconciliar con /admin/reindex.
        return {"processed": False, "error": str(e)}
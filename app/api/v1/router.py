"""
VPOS API v1 — Router Agregador
================================
Reúne todos los sub-routers en un solo router versionado.
"""

from fastapi import APIRouter
from app.api.v1.health import router as health_router
from app.api.v1.ws_voice import router as ws_router
from app.api.v1.products import router as products_router
from app.api.v1.admin import router as admin_router
from app.api.v1.webhooks import router as webhooks_router
from app.api.v1.sales import router as sales_router
from app.api.v1.inventory import router as inventory_router
from app.api.v1.sessions import router as sessions_router
from app.api.v1.analytics import router as analytics_router

api_router = APIRouter(prefix="/api/v1")

# Endpoints REST
api_router.include_router(health_router)
api_router.include_router(products_router)
api_router.include_router(admin_router)
api_router.include_router(webhooks_router)
api_router.include_router(sales_router)
api_router.include_router(inventory_router)
api_router.include_router(sessions_router)
api_router.include_router(analytics_router)

# WebSocket (sin prefix adicional, la ruta es /api/v1/ws/voice)
api_router.include_router(ws_router)
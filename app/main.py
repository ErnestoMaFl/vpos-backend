"""
VPOS Backend — Aplicación Principal
=====================================
FastAPI app con lifespan events para gestionar el ciclo de vida
de todas las conexiones a servicios externos (Supabase, Meilisearch, Redis, Groq).

Arquitectura:
- Lifespan: conecta/desconecta todo en startup/shutdown.
- CORS: permite requests del frontend Vite.
- Routers: versionados bajo /api/v1.
- WebSocket: bajo /api/v1/ws/voice.
"""

from contextlib import asynccontextmanager
from collections.abc import AsyncGenerator
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import Settings
from app.core import SupabaseClient, MeiliClient, RedisClient, GroqClient
from app.dependencies import set_clients
from app.api.v1.router import api_router

# ============================================
# Logging
# ============================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(name)-20s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("vpos.main")


# ============================================
# Lifespan: Startup y Shutdown
# ============================================
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Gestiona el ciclo de vida de la aplicación.
    Startup: Carga configuración, conecta todos los clientes.
    Shutdown: Desconecta limpiamente todos los clientes.
    """
    logger.info("=" * 60)
    logger.info("  VPOS Backend — Iniciando...")
    logger.info("=" * 60)

    # 1. Cargar configuración
    settings = Settings()
    logger.info(f"Entorno: {settings.app_env}")
    logger.info(f"CORS Origins: {settings.cors_origins}")

    # 2. Inicializar clientes
    db = SupabaseClient(settings)
    meili = MeiliClient(settings)
    redis = RedisClient(settings)
    groq = GroqClient(settings)

    # 3. Conectar todo (el orden importa: Redis primero porque es el más rápido)
    errors: list[str] = []

    try:
        await redis.connect()
    except Exception as e:
        logger.error(f"✗ Redis falló: {e}")
        errors.append("redis")

    try:
        await meili.connect()
    except Exception as e:
        logger.error(f"✗ Meilisearch falló: {e}")
        errors.append("meilisearch")

    try:
        await db.connect()
    except Exception as e:
        logger.error(f"✗ Supabase falló: {e}")
        errors.append("supabase")

    try:
        await groq.connect()
    except Exception as e:
        logger.error(f"✗ Groq falló: {e}")
        errors.append("groq")

    # 4. Crear RateLimiter y conectarlo a Groq
    from app.core.rate_limiter import RateLimiter
    rate_limiter = RateLimiter(redis=redis)
    groq.set_rate_limiter(rate_limiter)
    logger.info("✓ RateLimiter conectado a GroqClient")

    # 5. Inyectar clientes en el sistema de dependencias
    set_clients(db=db, meili=meili, redis=redis, groq=groq)

    # ----------------------------------------------------------------------
    # 📌 NUEVO: Etapa 4.5.5 — Auto-enrichment al arranque
    # Solo se ejecuta si Supabase se conectó con éxito ("supabase" no está en errors)
    # ----------------------------------------------------------------------
    if "supabase" not in errors:
        try:
            from app.services.catalog_enrichment_service import CatalogEnrichmentService
            enrichment = CatalogEnrichmentService(db=db)
            enriched = await enrichment.enrich_pending()
            if enriched > 0:
                logger.info(f"✓ Catálogo: {enriched} entradas enriquecidas al arranque")
        except Exception as e:
            logger.warning(f"⚠ Catalog enrichment startup falló (no crítico): {e}")
    # ----------------------------------------------------------------------

    if errors:
        logger.warning(f"⚠ Servicios con error: {', '.join(errors)}")
        logger.warning("  El sistema opera en modo degradado.")
    else:
        logger.info("✓ Todos los servicios conectados correctamente")

    logger.info("=" * 60)
    logger.info("  VPOS Backend — Listo para recibir requests")
    logger.info("=" * 60)

    # --- Yield: la app corre aquí ---
    yield

    # --- Shutdown ---
    logger.info("VPOS Backend — Cerrando conexiones...")
    await groq.disconnect()
    await db.disconnect()
    await meili.disconnect()
    await redis.disconnect()
    logger.info("VPOS Backend — Apagado limpio completado")


# ============================================
# App Factory
# ============================================
def create_app() -> FastAPI:
    """Crea y configura la instancia de FastAPI."""
    try:
        settings = Settings()
        cors_origins = settings.cors_origins
        version = settings.app_version
        is_dev = settings.is_development
    except Exception:
        cors_origins = ["http://localhost:5173"]
        version = "0.1.0"
        is_dev = True

    application = FastAPI(
        title="VPOS API",
        description="Voice Point of Sale — Backend API",
        version=version,
        docs_url="/docs" if is_dev else None,
        redoc_url="/redoc" if is_dev else None,
        lifespan=lifespan,
    )

    # CORS Middleware
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # Routers
    application.include_router(api_router)

    return application


# Instancia global de la app (uvicorn la busca aquí)
app = create_app()
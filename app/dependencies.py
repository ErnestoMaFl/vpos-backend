"""
VPOS — Dependency Injection
=============================
FastAPI dependencies que inyectan los clientes de infraestructura
en los endpoints. Se instancian en el lifespan y se acceden aquí.

Uso en endpoints:
    @router.get("/products")
    async def list_products(db: SupabaseClient = Depends(get_db)):
        ...
"""

from app.core import SupabaseClient, MeiliClient, RedisClient, GroqClient

# Referencias globales que se asignan en el lifespan de main.py
_db: SupabaseClient | None = None
_meili: MeiliClient | None = None
_redis: RedisClient | None = None
_groq: GroqClient | None = None


def set_clients(
    db: SupabaseClient,
    meili: MeiliClient,
    redis: RedisClient,
    groq: GroqClient,
) -> None:
    """Asigna los clientes inicializados. Se llama desde main.py lifespan."""
    global _db, _meili, _redis, _groq
    _db = db
    _meili = meili
    _redis = redis
    _groq = groq


def get_db() -> SupabaseClient:
    """Inyección de dependencia para Supabase."""
    if not _db:
        raise RuntimeError("SupabaseClient no disponible")
    return _db


def get_meili() -> MeiliClient:
    """Inyección de dependencia para Meilisearch."""
    if not _meili:
        raise RuntimeError("MeiliClient no disponible")
    return _meili


def get_redis() -> RedisClient:
    """Inyección de dependencia para Redis."""
    if not _redis:
        raise RuntimeError("RedisClient no disponible")
    return _redis


def get_groq() -> GroqClient:
    """Inyección de dependencia para Groq."""
    if not _groq:
        raise RuntimeError("GroqClient no disponible")
    return _groq

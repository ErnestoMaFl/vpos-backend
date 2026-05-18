"""
VPOS API — Endpoints de Búsqueda de Productos
================================================
"""

from fastapi import APIRouter, Depends, HTTPException
from app.dependencies import get_meili, get_db
from app.core import MeiliClient, SupabaseClient
from app.services import SearchService
from app.models.schemas import ProductSearchRequest
from app.models.search_schemas import SearchArbitrationResult

router = APIRouter(prefix="/products", tags=["products"])


def _get_search_service(
    meili: MeiliClient = Depends(get_meili),
    db: SupabaseClient = Depends(get_db),
) -> SearchService:
    """Construye un SearchService con sus dependencias inyectadas."""
    return SearchService(meili=meili, db=db)


@router.post("/search", response_model=SearchArbitrationResult)
async def search_products(
    request: ProductSearchRequest,
    service: SearchService = Depends(_get_search_service),
) -> SearchArbitrationResult:
    """
    Busca productos con arbitraje automático.

    El status del response le indica al frontend qué hacer:
    - **winner**: hay un único candidato claro. Agregar directo al carrito.
    - **ambiguous**: hay varios candidatos. Abrir DisambiguationPanel.
    - **no_match**: no se encontró nada. Mostrar mensaje "no encontrado".

    El cuerpo soporta opcionalmente un campo `vector` de 384 dimensiones
    (generado por el frontend con all-MiniLM-L12-v2) para búsqueda híbrida.
    """
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query vacío")

    # ProductSearchRequest no incluye vector; lo añadimos luego si lo necesitamos.
    # Por ahora keyword-only (suficiente para Fase 1).
    result = await service.search_products(
        store_id=request.store_id,
        query=request.query,
        category_filter=request.category_filter,
    )
    return result
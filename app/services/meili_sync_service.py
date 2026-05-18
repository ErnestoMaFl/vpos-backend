"""
VPOS — MeiliSync Service (Fase 1.1)
======================================
Responsable de mantener Meilisearch sincronizado con Supabase.

Tres modos de operación:
1. **Bulk reindex**: lee toda la tabla products y la indexa en lote.
   Usado en setup inicial o reset manual.
2. **Upsert reactivo**: actualiza un producto individual cuando cambia.
   Usado por el webhook de Supabase.
3. **Delete reactivo**: elimina un producto del índice.
   Usado por el webhook de Supabase.

Notas de diseño:
- El servicio NO toma decisiones de negocio. Solo traduce filas → documentos.
- El método `_row_to_document` es el único punto que conoce la forma de la fila
  vs. la forma del documento Meili. Si añades columnas a products,
  actualízalo aquí.
"""

import logging
import time
from app.core.supabase_client import SupabaseClient
from app.core.meili_client import MeiliClient
from app.models.search_schemas import MeiliProductDocument

logger = logging.getLogger("vpos.meili_sync")


class MeiliSyncService:
    """
    Sincroniza productos entre Supabase (fuente de verdad) y Meilisearch (índice de búsqueda).
    """

    # Tamaño del batch para indexación bulk (Meilisearch acepta hasta ~100MB por request,
    # pero usamos 500 docs para no saturar memoria del backend).
    BATCH_SIZE = 500

    def __init__(self, db: SupabaseClient, meili: MeiliClient) -> None:
        self.db = db
        self.meili = meili

    # =============================================
    # Reindexación bulk
    # =============================================

    async def reindex_store(self, store_id: str, *, full: bool = True) -> dict:
        """
        Reindexa todos los productos de una tienda.

        Args:
            store_id: UUID de la tienda.
            full: Si True, borra el índice antes (modo destructivo).
                  Si False, solo hace upsert (mantiene productos huérfanos).

        Returns:
            {"total_products": N, "indexed": M, "task_uid": int, "duration_ms": int}
        """
        start = time.perf_counter()
        logger.info(f"Iniciando reindex de tienda {store_id} (full={full})")

        # 1. Asegurar que el índice existe con la configuración correcta
        await self.meili.ensure_index(store_id)

        # 2. Si es full reindex, borrar todos los documentos primero
        if full:
            await self._clear_index(store_id)

        # 3. Leer productos de Supabase en lotes (paginación por offset)
        total_products = 0
        indexed = 0
        last_task_uid: int | None = None
        offset = 0

        while True:
            batch = await self._fetch_products_batch(store_id, offset=offset, limit=self.BATCH_SIZE)
            if not batch:
                break

            documents = [self._row_to_document(row) for row in batch]
            documents_dicts = [doc.model_dump() for doc in documents]

            for d in documents_dicts:
                d["_vectors"] = {"default": None}

            task = await self.meili.index_products(store_id, documents_dicts)
            last_task_uid = task.task_uid

            indexed += len(documents)
            total_products += len(batch)
            offset += self.BATCH_SIZE

            logger.info(f"  Batch indexado: offset={offset - self.BATCH_SIZE}, count={len(batch)}")

            # Si el batch fue más pequeño que BATCH_SIZE, ya llegamos al final
            if len(batch) < self.BATCH_SIZE:
                break

        duration_ms = int((time.perf_counter() - start) * 1000)
        logger.info(
            f"Reindex completado: {indexed} productos en {duration_ms}ms (store={store_id})"
        )

        return {
            "total_products": total_products,
            "indexed": indexed,
            "task_uid": last_task_uid,
            "duration_ms": duration_ms,
        }

    # =============================================
    # Sincronización reactiva (webhook)
    # =============================================

    async def upsert_product(self, product_row: dict) -> None:
        """
        Indexa o actualiza un producto individual en Meilisearch.
        Llamado desde el webhook de Supabase en INSERT/UPDATE.

        Si el producto está soft-deleted (deleted_at != NULL), lo eliminamos del índice
        en lugar de indexarlo, para que no aparezca en búsquedas.
        """
        store_id = product_row.get("store_id")
        product_id = product_row.get("id")

        if not store_id or not product_id:
            logger.warning(f"upsert_product sin store_id o id: {product_row}")
            return

        # Si el producto está soft-deleted, borrar del índice
        if product_row.get("deleted_at") is not None:
            logger.info(f"Producto {product_id} marcado como deleted, eliminando del índice")
            await self.meili.delete_product(store_id, product_id)
            return

        # Indexar la fila
        document = self._row_to_document(product_row)
        doc_dict = document.model_dump()
        
        # --- NUEVO: Inyectar _vectors nulo ---
        doc_dict["_vectors"] = {"default": None}
        await self.meili.index_products(store_id, [document.model_dump()])
        logger.debug(f"Producto {product_id} upserted en Meili (store={store_id})")

    async def delete_product(self, product_row: dict) -> None:
        """
        Elimina un producto del índice de Meilisearch.
        Llamado desde el webhook de Supabase en DELETE.
        Recibe `old_record` ya que el row ya no existe en la tabla.
        """
        store_id = product_row.get("store_id")
        product_id = product_row.get("id")

        if not store_id or not product_id:
            logger.warning(f"delete_product sin store_id o id: {product_row}")
            return

        await self.meili.delete_product(store_id, product_id)
        logger.debug(f"Producto {product_id} eliminado de Meili (store={store_id})")

    # =============================================
    # Helpers internos
    # =============================================

    async def _fetch_products_batch(
        self, store_id: str, *, offset: int, limit: int
    ) -> list[dict]:
        """
        Lee un batch de productos de Supabase con join a categories.
        Usamos PostgREST select embebido para traer category_name en una sola query.
        """
        # PostgREST: products?select=*,categories(name)&store_id=eq.X&offset=N&limit=M
        # Filtramos por store_id y omitimos soft-deleted.
        # NOTA: el cliente actual no expone offset directamente, lo hacemos por raw query.
        try:
            response = (
                await self.db.client
                .table("products")
                .select("*, categories(id, name)")
                .eq("store_id", store_id)
                .is_("deleted_at", "null")
                .order("created_at", desc=False)
                .range(offset, offset + limit - 1)
                .execute()
            )
            return response.data or []
        except Exception as e:
            logger.error(f"Error leyendo batch de productos: {e}")
            return []

    async def _clear_index(self, store_id: str) -> None:
        """Borra todos los documentos del índice (preserva la configuración)."""
        try:
            uid = self.meili._index_uid(store_id)
            index = self.meili.client.index(uid)
            await index.delete_all_documents()
            logger.info(f"Índice {uid} limpiado")
        except Exception as e:
            logger.warning(f"No se pudo limpiar el índice (probablemente no existe): {e}")

    @staticmethod
    def _row_to_document(row: dict) -> MeiliProductDocument:
        """
        Convierte una fila de Supabase products → documento Meilisearch.
        Aplana relaciones anidadas (categories) y normaliza tipos.

        Esta es la ÚNICA función que conoce el mapeo entre el schema de Supabase
        y el de Meili. Cambios en uno requieren cambios aquí.
        """
        # categories puede venir como {"id":..., "name":...} o None (join embebido)
        category = row.get("categories") or {}
        if isinstance(category, list):
            # Si vino como array (relación 1:N inversa), tomar el primero
            category = category[0] if category else {}

        # Synonyms y voice_aliases vienen como JSONB; pueden ser null o lista
        synonyms = row.get("synonyms") or []
        voice_aliases = row.get("voice_aliases") or []
        if not isinstance(synonyms, list):
            synonyms = []
        if not isinstance(voice_aliases, list):
            voice_aliases = []

        return MeiliProductDocument(
            id=str(row["id"]),
            store_id=str(row["store_id"]),
            name=row.get("name", ""),
            sku=row.get("sku"),
            barcode=row.get("barcode"),
            brand=row.get("brand"),
            natural_description=row.get("natural_description"),
            category_id=str(category["id"]) if category.get("id") else None,
            category_name=category.get("name"),
            synonyms=synonyms,
            voice_aliases=voice_aliases,
            price_sale=float(row.get("price_sale") or 0),
            price_cost=float(row.get("price_cost") or 0),
            stock_quantity=float(row.get("stock_quantity") or 0),
            unit_of_measure=row.get("unit_of_measure", "pieza"),
            is_bulk=bool(row.get("is_bulk", False)),
            is_active=bool(row.get("is_active", True)),
            image_url=row.get("image_url"),
        )

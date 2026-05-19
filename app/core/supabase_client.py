"""
VPOS — Cliente Async de Supabase (v2.30.0)
===========================================
Implementación estricta utilizando acreate_client y AsyncClient.
Las operaciones de base de datos se construyen síncronamente mediante
el query builder de PostgREST y se ejecutan asíncronamente con await .execute().
"""

from supabase import acreate_client, AsyncClient
from postgrest import APIError
from app.config import Settings
import logging

logger = logging.getLogger("vpos.supabase")

class SupabaseClient:
    def __init__(self, settings: Settings) -> None:
        # La documentación oficial inyecta la URL base y la KEY directamente
        self._url = settings.supabase_url
        self._key = settings.supabase_service_role_key
        self._client: AsyncClient | None = None

    async def connect(self) -> None:
        """Inicializa el cliente asíncrono de Supabase."""
        try:
            # Inicialización asíncrona oficial
            self._client = await acreate_client(self._url, self._key)
            
            # Validación rápida de conexión ejecutando un query ligero
            await self._client.table("stores").select("id").limit(1).execute()
            logger.info("✓ Supabase conectado correctamente (AsyncClient v2.30.0)")
        except APIError as e:
            logger.error(f"✗ Error de API en Supabase al conectar: {e.message}")
            raise ConnectionError(f"Fallo de base de datos Supabase: {e.message}")
        except Exception as e:
            logger.error(f"✗ Error conectando a Supabase: {e}")
            raise ConnectionError(f"Fallo de conexión a Supabase: {e}")

    async def disconnect(self) -> None:
        """Limpia la referencia del cliente."""
        # Si se usaran sesiones de usuario, aquí iría await self._client.auth.sign_out()
        # Como es service_role para backend, basta con soltar la referencia.
        self._client = None
        logger.info("Supabase desconectado")

    @property
    def client(self) -> AsyncClient:
        if not self._client:
            raise RuntimeError("SupabaseClient no inicializado. Llama connect() primero.")
        return self._client

    # -------------------------------------------------
    # Wrappers de Operaciones de Base de Datos
    # -------------------------------------------------

    async def select(
        self, 
        table: str, 
        columns: str = "*", 
        filters: dict[str, str] | None = None, 
        limit: int | None = None,
        single: bool = False
    ) -> list[dict] | dict | None:
        """
        Ejecuta un SELECT usando el Query Builder encadenable.
        """
        try:
            # Construcción síncrona en memoria
            query = self.client.table(table).select(columns)
            
            if filters:
                for k, v in filters.items():
                    query = query.eq(k, v)
                    
            if limit and not single:
                query = query.limit(limit)

            # Ejecución asíncrona dependiendo de si se requiere un solo registro
            if single:
                response = await query.maybe_single().execute()
            else:
                response = await query.execute()
                
            return response.data
            
        except APIError as e:
            logger.error(f"Error SELECT en tabla {table}: {e.message}")
            raise

    async def insert(self, table: str, data: dict | list[dict]) -> list[dict]:
        """
        Ejecuta un INSERT.
        """
        try:
            response = await self.client.table(table).insert(data).execute()
            return response.data
        except APIError as e:
            logger.error(f"Error INSERT en tabla {table}: {e.message}")
            raise

    async def update(self, table: str, data: dict, filters: dict[str, str]) -> list[dict]:
        """
        Ejecuta un UPDATE.
        """
        try:
            query = self.client.table(table).update(data)
            for k, v in filters.items():
                query = query.eq(k, v)
                
            response = await query.execute()
            return response.data
        except APIError as e:
            logger.error(f"Error UPDATE en tabla {table}: {e.message}")
            raise

    async def delete(self, table: str, filters: dict[str, str]) -> list[dict]:
        """
        Ejecuta un DELETE.
        """
        try:
            query = self.client.table(table).delete()
            for k, v in filters.items():
                query = query.eq(k, v)
                
            response = await query.execute()
            return response.data
        except APIError as e:
            logger.error(f"Error DELETE en tabla {table}: {e.message}")
            raise

    # Reemplaza el bloque except APIError en el método rpc:
    async def rpc(self, function_name: str, params: dict | None = None) -> dict | list:
        """Llama un Stored Procedure (RPC)."""
        try:
            query = self.client.rpc(function_name, params or {})
            response = await query.execute()
            return response.data
        except APIError as e:
            # Errores de negocio esperados (P0001-P0008) se loggean como warning
            sqlstate = getattr(e, "code", None) or ""
            message = e.message or str(e)
            is_business_error = (
                sqlstate.startswith("P00") or
                any(code in message for code in ("P0001", "P0002", "P0003", "P0004", "P0005", "P0006", "P0007", "P0008"))
            )
            if is_business_error:
                logger.info(f"RPC '{function_name}' rechazado por regla de negocio: {message}")
            else:
                logger.error(f"Error RPC '{function_name}': {message}")
            raise

    async def health_check(self) -> bool:
        """Verifica que Supabase responda correctamente."""
        try:
            await self.client.table("stores").select("id").limit(1).execute()
            return True
        except Exception:
            return False
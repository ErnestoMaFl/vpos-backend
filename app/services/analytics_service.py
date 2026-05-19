"""
VPOS — Analytics Service (Fase 4)
====================================
Motor Text-to-SQL conversacional con validación multinivel.

Pipeline:
1. Cache lookup en Redis (key = hash de pregunta + store_id).
2. LLM 1 (gpt-oss-120b strict): pregunta → SQL + intent + variant esperada.
3. Validación local del SQL antes de mandarlo al backend.
4. Ejecución vía RPC vpos_analytics_execute (con validación adicional en DB).
5. LLM 2 (gpt-oss-20b strict): rows → narrativa + payload visual.
6. Cache write y respuesta.

Por qué dos LLMs en lugar de uno:
- El generador de SQL necesita reasoning fuerte y contexto del schema.
- El narrador necesita ser corto, rápido y enfocado en presentación.
- Separarlos permite cachear el SQL aunque cambien los datos (TTL más largo
  para SQL, TTL más corto para narrativa). En esta fase ambos comparten
  cache; en Fase 7 podemos separarlos si vale la pena.
"""

import hashlib
import json
import logging
import re
import time
from typing import Any

from postgrest import APIError
from pydantic import ValidationError

from app.core.groq_client import GroqClient
from app.core.redis_client import RedisClient
from app.core.supabase_client import SupabaseClient
from app.models.analytics_schemas import (
    AnalyticsQueryResponse,
    NarrativeResult,
    SqlGenerationResult,
)

logger = logging.getLogger("vpos.analytics")

CACHE_TTL_SECONDS = 300
MAX_ROWS_FOR_NARRATION = 50  # Si hay más, truncamos antes de pasar al LLM 2


# ============================================
# Schema curado que se le pasa al LLM
# ============================================
SCHEMA_DOCUMENTATION = """
Tablas disponibles (todas filtradas automáticamente por tienda):

analytics_sales (ventas)
- id: UUID
- sale_number: TEXT
- status: TEXT ('en_progreso','completada','cancelada','reembolsada','a_crédito')
- subtotal, discount_amount, tax_amount, total, amount_tendered, change_due: NUMERIC
- customer_id: UUID (puede ser NULL)
- cashier_user_id: UUID
- created_at: TIMESTAMPTZ (cuándo se inició la venta)
- completed_at: TIMESTAMPTZ (cuándo se cobró; NULL si no completada)
- sale_date: DATE (día en TZ Mexico_City; usar esto para agrupar por día)
- sale_hour: INT (0-23, hora en TZ Mexico_City)

analytics_sale_items (líneas de venta)
- id, sale_id, product_id: UUID
- product_name: TEXT
- unit_price, unit_cost: NUMERIC (precios congelados al momento de la venta)
- quantity: NUMERIC
- subtotal, discount_amount, tax_amount: NUMERIC
- gross_margin: NUMERIC (precalculado: (unit_price - unit_cost) * quantity)
- line_number: INT
- created_at: TIMESTAMPTZ

analytics_products (catálogo)
- id, category_id: UUID
- name, brand, sku, unit_of_measure: TEXT
- price_sale, price_cost: NUMERIC (precios ACTUALES, no históricos)
- stock_quantity, stock_min_alert: NUMERIC
- is_active: BOOLEAN

analytics_inventory_operations (movimientos de inventario)
- id, product_id: UUID
- operation_type: TEXT ('deducción_venta','auditoría_voz','ajuste_manual',
                       'merma','devolución','recepción_oc','transferencia_entrada',
                       'transferencia_salida')
- quantity_before, quantity_delta, quantity_after: NUMERIC
- unit_cost_at_time: NUMERIC
- created_at: TIMESTAMPTZ

REGLAS OBLIGATORIAS para tu SQL:
1. SIEMPRE incluir "store_id = '<UUID>'" en la cláusula WHERE.
2. SIEMPRE incluir un LIMIT explícito (ej: LIMIT 10 para tops, LIMIT 100 para detalles).
3. Para "hoy" usa: sale_date = CURRENT_DATE
4. Para "esta semana" usa: sale_date >= date_trunc('week', CURRENT_DATE)::date
5. Para "este mes" usa: sale_date >= date_trunc('month', CURRENT_DATE)::date
6. Para ventas válidas filtra por: status = 'completada'
7. Únete entre tablas usando los IDs correspondientes.
8. Usa ORDER BY para resultados ordenados (DESC para tops).
9. Usa GROUP BY cuando agregues (SUM, COUNT, AVG).
10. NUNCA uses subqueries con SELECT *.
11. NUNCA termines el SQL con punto y coma (;). El query debe ser una sola sentencia sin terminador.
12. NUNCA escribas múltiples statements separados por ;. Solo un SELECT por respuesta.

Si la pregunta no puede responderse con estas tablas, escribe:
SELECT 'NO_APLICA' AS reason LIMIT 1
""".strip()


# ============================================
# Validador defensivo de SQL (frontend del backend)
# ============================================

# Keywords que NO deben aparecer ni siquiera en strings literales.
# Se verifica en lowercase con word boundaries.
FORBIDDEN_KEYWORDS = {
    "insert", "update", "delete", "drop", "alter", "truncate", "create",
    "grant", "revoke", "reindex", "cluster", "vacuum", "copy", "analyze",
    "reset", "lock", "merge",
}

# Patrones de inyección clásica
INJECTION_PATTERNS = [
    re.compile(r";\s*\w", re.IGNORECASE),  # múltiples statements
    re.compile(r"--", re.IGNORECASE),       # comentarios
    re.compile(r"/\*", re.IGNORECASE),      # comentarios bloque
    re.compile(r"\bxp_\w+", re.IGNORECASE), # extended procs
    re.compile(r"\bpg_\w+", re.IGNORECASE), # funciones pg_*
]

def validate_sql_locally(sql: str) -> tuple[bool, str | None]:
    """
    Primera línea de defensa: validación local antes de mandar al backend.
    La RPC vuelve a validar pero queremos rechazar lo obvio aquí.
    """
    if not sql or not sql.strip():
        return False, "Query vacío"

    # Limpiar punto y comas finales (no son inyección, solo terminator común del LLM).
    # El backend también lo limpia, pero lo hacemos aquí para que el chequeo
    # de "; en medio" detecte solo multistatements reales.
    cleaned = re.sub(r"[\s;]+$", "", sql.strip())

    normalized = re.sub(r"\s+", " ", cleaned.lower())

    # Debe empezar con SELECT o WITH
    if not (normalized.startswith("select ") or normalized.startswith("with ")):
        return False, "Query debe iniciar con SELECT o WITH"

    # Buscar keywords prohibidos con word boundaries
    for kw in FORBIDDEN_KEYWORDS:
        if re.search(r"\b" + kw + r"\b", normalized):
            return False, f"Keyword prohibido: {kw}"

    # Patrones de inyección: ahora actuamos sobre el cleaned, no el sql original
    for pattern in INJECTION_PATTERNS:
        if pattern.search(cleaned):
            return False, "Patrón sospechoso detectado"

    # Tamaño razonable
    if len(cleaned) > 4000:
        return False, "Query demasiado largo"

    return True, None


# ============================================
# Servicio principal
# ============================================

class AnalyticsService:
    def __init__(
        self,
        groq: GroqClient,
        redis: RedisClient,
        db: SupabaseClient,
    ) -> None:
        self.groq = groq
        self.redis = redis
        self.db = db

    # ---------------------------------------
    # Cache
    # ---------------------------------------
    def _cache_key(self, store_id: str, question: str, quick: bool) -> str:
        # Normalizamos la pregunta: lowercase, espacios colapsados
        normalized = re.sub(r"\s+", " ", question.strip().lower())
        h = hashlib.sha1(
            f"{store_id}:{normalized}:{quick}".encode()
        ).hexdigest()[:16]
        return f"analytics:{h}"

    async def _get_cached(self, key: str) -> AnalyticsQueryResponse | None:
        cached = await self.redis.get(key)
        if not cached:
            return None
        try:
            data = json.loads(cached)
            data["cached"] = True
            return AnalyticsQueryResponse.model_validate(data)
        except Exception:
            return None

    async def _set_cached(
        self, key: str, response: AnalyticsQueryResponse
    ) -> None:
        # Serializamos sin el flag cached (siempre lo ponemos en True al leer)
        payload = response.model_dump()
        payload.pop("cached", None)
        await self.redis.set(key, json.dumps(payload), ttl_seconds=CACHE_TTL_SECONDS)

    # ---------------------------------------
    # Pipeline público
    # ---------------------------------------
    async def answer(
        self, *, question: str, store_id: str, quick: bool = False
    ) -> AnalyticsQueryResponse:
        """
        Punto de entrada único. Resuelve pregunta → respuesta narrada.
        """
        t0 = time.perf_counter()

        # 1. Cache lookup
        cache_key = self._cache_key(store_id, question, quick)
        cached = await self._get_cached(cache_key)
        if cached:
            cached.latency_ms = int((time.perf_counter() - t0) * 1000)
            logger.info(f"Analytics cache HIT: '{question}'")
            return cached

        # 2. Generar SQL
        try:
            sql_gen = await self._generate_sql(question, store_id, quick)
        except Exception as e:
            logger.error(f"SQL generation falló: {e}")
            return AnalyticsQueryResponse(
                narrative=(
                    "No pude entender esa pregunta. Intenta reformularla con "
                    "ejemplos como '¿Cuánto vendí hoy?' o '¿Cuáles son mis "
                    "productos más vendidos esta semana?'."
                ),
                variant="text",
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        # Caso especial: el modelo dijo que no aplica
        if "NO_APLICA" in sql_gen.sql.upper():
            response = AnalyticsQueryResponse(
                narrative=(
                    "Esa pregunta no la puedo responder con los datos que tengo "
                    "disponibles. Puedo ayudarte con consultas sobre ventas, "
                    "inventario, productos y márgenes."
                ),
                variant="text",
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )
            await self._set_cached(cache_key, response)
            return response

        # 3. Validar SQL localmente
        is_valid, reason = validate_sql_locally(sql_gen.sql)
        if not is_valid:
            logger.warning(f"SQL rechazado localmente: {reason} | sql={sql_gen.sql}")
            return AnalyticsQueryResponse(
                narrative=(
                    "No pude generar una consulta válida para tu pregunta. "
                    "Intenta ser más específico."
                ),
                variant="text",
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        # 4. Ejecutar contra el sandbox
        try:
            execution_result = await self._execute_sql(sql_gen.sql, store_id)
        except APIError as e:
            logger.warning(f"SQL falló en DB: {e.message}")
            return AnalyticsQueryResponse(
                narrative=(
                    "No pude obtener los datos para responder. "
                    "Es posible que la pregunta requiera información que aún no existe."
                ),
                variant="text",
                latency_ms=int((time.perf_counter() - t0) * 1000),
            )

        rows = execution_result.get("rows", []) or []
        row_count = execution_result.get("row_count", 0) or 0

        # 5. Narrar los resultados
        narrative_result = await self._narrate(
            question=question,
            rows=rows,
            row_count=row_count,
            expected_variant=sql_gen.expected_variant,
            quick=quick,
        )

        # 6. Empaquetar respuesta
        response = AnalyticsQueryResponse(
            narrative=narrative_result.narrative,
            variant=narrative_result.variant,
            payload=narrative_result.payload,
            sql_generated=sql_gen.sql,  # útil en dev; en prod podemos ocultarlo
            row_count=row_count,
            cached=False,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )

        await self._set_cached(cache_key, response)
        logger.info(
            f"Analytics OK: '{question}' → {response.variant} "
            f"({row_count} rows, {response.latency_ms}ms)"
        )
        return response

    # ---------------------------------------
    # Paso 1: generar SQL
    # ---------------------------------------
    async def _generate_sql(
        self, question: str, store_id: str, quick: bool
    ) -> SqlGenerationResult:
        system_prompt = f"""Eres un experto en SQL para PostgreSQL. Generas queries SELECT que responden preguntas de negocio para un punto de venta en México.

{SCHEMA_DOCUMENTATION}

El store_id del usuario actual es: '{store_id}'

{"MODO RÁPIDO: la respuesta se mostrará en un modal pequeño. Prefiere queries que devuelvan POCOS resultados (1-5 filas) y métricas únicas." if quick else ""}

NUNCA generes INSERT, UPDATE, DELETE, DROP ni ningún otro tipo de query que modifique datos. Solo SELECT.

Si la pregunta es ambigua, ruidosa o no relacionada con negocio, responde con:
SELECT 'NO_APLICA' AS reason LIMIT 1
"""

        json_schema = {
            "type": "object",
            "properties": {
                "sql": {"type": "string"},
                "intent_summary": {"type": "string"},
                "expected_variant": {
                    "type": "string",
                    "enum": ["text", "table", "bar-chart"],
                },
            },
            "required": ["sql", "intent_summary", "expected_variant"],
            "additionalProperties": False,
        }

        response = await self.groq.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": question},
            ],
            tier="power",
            temperature=0.0,
            max_tokens=600,
            reasoning_effort="medium",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "sql_generation",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        )

        if response["error"] or not response["content"]:
            raise RuntimeError(
                f"LLM generation failed: {response.get('error', 'no content')}"
            )

        data = json.loads(response["content"])
        return SqlGenerationResult.model_validate(data)

    # ---------------------------------------
    # Paso 2: ejecutar SQL contra el sandbox
    # ---------------------------------------
    async def _execute_sql(
        self, sql: str, store_id: str
    ) -> dict[str, Any]:
        result = await self.db.rpc(
            "vpos_analytics_execute",
            {"p_query": sql, "p_store_id": store_id},
        )
        return result if isinstance(result, dict) else {"rows": [], "row_count": 0}

    # ---------------------------------------
    # Paso 3: narrar resultados
    # ---------------------------------------
    async def _narrate(
        self,
        *,
        question: str,
        rows: list[dict],
        row_count: int,
        expected_variant: str,
        quick: bool,
    ) -> NarrativeResult:
    # Si no hay resultados, narrativa directa sin LLM
        if not rows or row_count == 0:
            return NarrativeResult(
                narrative=(
                    "No encontré datos que respondan a tu pregunta."
                    if not quick
                    else "Sin datos."
                ),
                variant="text",
                payload=None,
            )

        # Truncar filas si son demasiadas
        truncated = rows[:MAX_ROWS_FOR_NARRATION]
        truncation_note = ""
        if row_count > MAX_ROWS_FOR_NARRATION:
            truncation_note = (
                f"\n(Mostrando primeras {MAX_ROWS_FOR_NARRATION} de {row_count} filas)"
            )

        system_prompt = f"""Eres un analista de negocios que explica datos de forma clara y breve a un dueño de tienda mexicano.

Recibes:
- La pregunta original
- Los datos crudos del query (array de objetos)
- La variante visual esperada

Tu trabajo:
1. Escribir una narrativa ejecutiva EN ESPAÑOL MEXICANO con cifras concretas extraídas de los datos.
2. {"Máximo 25 palabras." if quick else "Máximo 60 palabras."} Sin emojis.
3. Elegir la variante final (text/table/bar-chart) basada en los datos:
   - "text" si es una sola métrica (1 fila con 1-2 valores)
   - "table" si son varias filas con varias columnas
   - "bar-chart" si hay 2-12 categorías comparables con un valor numérico
4. Construir el payload según la variante:
   - text: payload = null
   - table: payload = {{"headers": ["Col1","Col2"], "rows": [["v1","v2"]]}}
     Las headers deben ser legibles en español (ej: "Producto", "Vendidos", "Ingreso").
   - bar-chart: payload = {{"labels": ["..."], "values": [1.0, 2.0], "accent": "sage"}}
5. Si el dato es monetario, redondea a pesos enteros en la narrativa.

NUNCA inventes números. Usa solo los datos proporcionados. Si los datos no tienen sentido
con la pregunta, di "No tengo información clara sobre eso" y deja payload=null, variant=text.
"""

        json_schema = {
            "type": "object",
            "properties": {
                "narrative": {"type": "string"},
                "variant": {
                    "type": "string",
                    "enum": ["text", "table", "bar-chart"],
                },
                "payload": {
                    "anyOf": [
                        {"type": "null"},
                        {
                            "type": "object",
                            "properties": {
                                "headers": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "rows": {
                                    "type": "array",
                                    "items": {"type": "array"},
                                },
                                "labels": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "values": {
                                    "type": "array",
                                    "items": {"type": "number"},
                                },
                                "accent": {
                                    "type": "string",
                                    "enum": ["sage", "navy", "plum"],
                                },
                            },
                            "additionalProperties": False,
                        },
                    ]
                },
            },
            "required": ["narrative", "variant", "payload"],
            "additionalProperties": False,
        }

        user_content = (
            f"Pregunta original: {question}\n"
            f"Variante sugerida por el generador SQL: {expected_variant}\n"
            f"Total de filas: {row_count}{truncation_note}\n"
            f"Datos crudos:\n{json.dumps(truncated, ensure_ascii=False, default=str, indent=2)}"
        )

        response = await self.groq.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            tier="fast",
            temperature=0.2,
            max_tokens=1200,  # subido por si la tabla es larga
            reasoning_effort="low",
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "narrative",
                    "strict": True,
                    "schema": json_schema,
                },
            },
        )

        if response["error"] or not response["content"]:
            logger.warning(
                f"Narrative LLM falló (error={response.get('error')}). "
                "Construyendo tabla fallback con datos crudos."
            )
            return self._fallback_narrative(rows, row_count)

        try:
            data = json.loads(response["content"])
            return NarrativeResult.model_validate(data)
        except (json.JSONDecodeError, ValidationError) as e:
            logger.warning(
                f"Narrative parsing falló: {e}. Construyendo fallback. "
                f"Content recibido: {response['content'][:300]}"
            )
            return self._fallback_narrative(rows, row_count)

        
    def _fallback_narrative(
        self, rows: list[dict], row_count: int
    ) -> NarrativeResult:
        """
        Si el LLM 2 falla, al menos mostramos los datos como tabla cruda.
        Es más útil que decir 'encontré N resultados'.
        """
        if not rows:
            return NarrativeResult(
                narrative=f"Encontré {row_count} resultados pero no pude formatearlos.",
                variant="text",
                payload=None,
            )

        # Construir tabla con headers = keys del primer row
        first = rows[0]
        headers = list(first.keys())

        # Solo mostrar primeras 10 filas en el fallback
        table_rows: list[list] = []
        for r in rows[:10]:
            table_rows.append([
                str(r.get(h, "")) if not isinstance(r.get(h), (int, float)) else r.get(h)
                for h in headers
            ])

        return NarrativeResult(
            narrative=(
                f"Se encontraron {row_count} resultados. "
                f"Muestro los primeros {min(10, row_count)}."
            ),
            variant="table",
            payload={"headers": headers, "rows": table_rows},
        )

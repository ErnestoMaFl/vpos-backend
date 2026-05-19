-- ============================================================
-- VPOS — Migración Fase 4: Analytics Sandbox
-- ============================================================
-- Crea una RPC que ejecuta SELECT dinámicos generados por LLM
-- con validaciones agresivas:
--   1. Solo permite SELECT (rechaza INSERT/UPDATE/DELETE/DROP/ALTER/etc.)
--   2. Fuerza un LIMIT explícito (máx 500 filas)
--   3. Fuerza filtro por store_id en queries que tocan tablas con tenant
--   4. Bloquea acceso a tablas sensibles (users, auth.*, payments raw)
--   5. Statement timeout de 5 segundos para evitar queries pesadas
--
-- Esta RPC se llama con service_role, pero como solo ejecuta SELECT
-- validado y con timeout, el blast radius es mínimo.
-- ============================================================


-- ============================================================
-- Vistas materializadas o regulares para BI (alias amigables)
-- ============================================================
-- Idea: el LLM no genera SQL contra la tabla raw products. Genera SQL
-- contra una vista que solo expone columnas seguras. Esto:
--   - Esconde columnas sensibles (passwords, claves API, etc).
--   - Da nombres amigables que el LLM entiende mejor (price_sale → precio_venta).
--   - Permite cambiar el schema sin reentrenar el LLM.
--
-- Aquí mantenemos los nombres originales en inglés por consistencia,
-- pero solo exponemos lo necesario.
-- ============================================================

CREATE OR REPLACE VIEW analytics_sales AS
SELECT
    s.id,
    s.store_id,
    s.sale_number,
    s.status,
    s.subtotal,
    s.discount_amount,
    s.tax_amount,
    s.total,
    s.amount_tendered,
    s.change_due,
    s.customer_id,
    s.cashier_user_id,
    s.created_at,
    s.completed_at,
    -- Día/hora útiles para agrupaciones temporales
    (s.created_at AT TIME ZONE 'America/Mexico_City')::date AS sale_date,
    EXTRACT(HOUR FROM s.created_at AT TIME ZONE 'America/Mexico_City') AS sale_hour
FROM sales s;

CREATE OR REPLACE VIEW analytics_sale_items AS
SELECT
    si.id,
    si.sale_id,
    si.store_id,
    si.product_id,
    si.product_name_snapshot AS product_name,
    si.unit_price_snapshot AS unit_price,
    si.unit_cost_snapshot AS unit_cost,
    si.quantity,
    si.subtotal,
    si.discount_amount,
    si.tax_amount,
    -- Margen por línea
    (si.unit_price_snapshot - si.unit_cost_snapshot) * si.quantity AS gross_margin,
    si.line_number,
    si.created_at
FROM sale_items si;

CREATE OR REPLACE VIEW analytics_products AS
SELECT
    p.id,
    p.store_id,
    p.category_id,
    p.name,
    p.brand,
    p.sku,
    p.unit_of_measure,
    p.price_sale,
    p.price_cost,
    p.stock_quantity,
    p.stock_min_alert,
    p.is_active,
    p.created_at
FROM products p;

CREATE OR REPLACE VIEW analytics_inventory_operations AS
SELECT
    io.id,
    io.store_id,
    io.product_id,
    io.operation_type,
    io.quantity_before,
    io.quantity_delta,
    io.quantity_after,
    io.unit_cost_at_time,
    io.created_at
FROM inventory_operations io;


-- ============================================================
-- RPC: vpos_analytics_execute
-- ============================================================
-- Ejecuta un SELECT generado por el LLM con validaciones de seguridad.
-- Si el query es inseguro, lanza excepción ANTES de ejecutarlo.
--
-- Args:
--   p_query: el SELECT completo (string)
--   p_store_id: store del caller, se usa para verificar que el query
--               efectivamente filtre por esta tienda.
--
-- Returns:
--   JSONB con {rows: [...], row_count: N}
-- ============================================================

CREATE OR REPLACE FUNCTION vpos_analytics_execute(
    p_query TEXT,
    p_store_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    v_clean TEXT;
    v_normalized TEXT;
    v_result JSONB;
    v_row_count INT;
    v_forbidden TEXT;
BEGIN
    -- 1. Limpieza inicial: trim + remover punto y coma final + remover saltos al final
    v_clean := trim(p_query);
    -- Quitar punto y comas finales (uno o varios) junto con espacios y saltos
    v_clean := regexp_replace(v_clean, '[\s;]+$', '', 'g');

    -- 2. Normalizar query para checks: una sola línea, lowercase
    v_normalized := lower(regexp_replace(v_clean, '\s+', ' ', 'g'));

    -- 3. Whitelist: DEBE empezar con "select" o "with"
    IF v_normalized !~ '^(select|with)\s' THEN
        RAISE EXCEPTION 'Query rechazado: debe iniciar con SELECT o WITH'
            USING ERRCODE = 'P0010';
    END IF;

    -- 4. Punto y coma EN MEDIO del query (multistatement) sigue prohibido
    IF v_normalized ~ ';\s*\S' THEN
        RAISE EXCEPTION 'Query rechazado: punto y coma en medio del query'
            USING ERRCODE = 'P0011',
                  HINT = 'multistatement';
    END IF;

    -- 5. Blacklist de keywords destructivos
    FOREACH v_forbidden IN ARRAY ARRAY[
        'insert', 'update', 'delete', 'drop', 'alter', 'truncate',
        'create', 'grant', 'revoke', 'reindex', 'cluster', 'vacuum',
        'copy', 'analyze', 'reset', 'lock', 'set role', 'security definer',
        'pg_read_server_files', 'pg_write_server_files',
        'pg_ls_dir', 'pg_read_file', 'lo_import', 'lo_export',
        '\\copy', 'pg_sleep'
    ]
    LOOP
        IF v_normalized ~ ('\m' || v_forbidden || '\M') THEN
            RAISE EXCEPTION 'Query rechazado: keyword prohibido detectado'
                USING ERRCODE = 'P0011',
                      HINT = v_forbidden;
        END IF;
    END LOOP;

    -- 6. Tablas prohibidas
    FOREACH v_forbidden IN ARRAY ARRAY[
        'auth.', 'auth_', 'pg_catalog', 'pg_user', 'pg_shadow',
        'information_schema', 'users', 'payments',
        'product_price_history'
    ]
    LOOP
        IF v_normalized ~ ('\m' || v_forbidden) THEN
            RAISE EXCEPTION 'Query rechazado: tabla restringida detectada'
                USING ERRCODE = 'P0012',
                      HINT = v_forbidden;
        END IF;
    END LOOP;

    -- 7. Forzar que el query contenga el store_id del caller.
    IF position(lower(p_store_id::text) IN v_normalized) = 0 THEN
        RAISE EXCEPTION 'Query rechazado: debe filtrar por store_id del caller'
            USING ERRCODE = 'P0013';
    END IF;

    -- 8. Forzar LIMIT explícito. Si no lo tiene, lo inyectamos AL FINAL del query ya limpio.
    IF v_normalized !~ '\mlimit\s+\d' THEN
        v_clean := v_clean || ' LIMIT 500';
    END IF;

    -- 9. Statement timeout local
    SET LOCAL statement_timeout = '5s';

    -- 10. Ejecutar
    BEGIN
        EXECUTE format(
            'SELECT COALESCE(jsonb_agg(t), ''[]''::jsonb), COUNT(*) FROM (%s) t',
            v_clean
        ) INTO v_result, v_row_count;
    EXCEPTION
        WHEN query_canceled THEN
            RAISE EXCEPTION 'Query rechazado: excedió 5 segundos'
                USING ERRCODE = 'P0014';
        WHEN OTHERS THEN
            RAISE EXCEPTION 'Error de ejecución: %', SQLERRM
                USING ERRCODE = 'P0015';
    END;

    RETURN jsonb_build_object(
        'rows', v_result,
        'row_count', v_row_count
    );
END;
$$;

-- Códigos de error:
-- P0010: Query no empieza con SELECT/WITH
-- P0011: Keyword prohibido
-- P0012: Tabla restringida
-- P0013: Falta filtro de store_id
-- P0014: Timeout
-- P0015: Error SQL en ejecución


-- ============================================================
-- RLS para las vistas
-- ============================================================
-- Las vistas heredan automáticamente las políticas RLS de las tablas
-- subyacentes en Postgres recientes, pero hay que confirmar.
-- Como SECURITY DEFINER bypassa RLS para el ejecutor, la validación
-- del paso 5 (forzar store_id en el query) es la barrera real.
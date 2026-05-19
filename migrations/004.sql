-- ============================================================
-- VPOS — Migración Fase 4.5: Semantic Layer + RAG
-- ============================================================
-- Catálogo de metadatos searcheables por similitud vectorial.
--
-- Tres tipos de entradas (entry_type):
--   1. 'table'         — descripción de una tabla/vista de analytics
--   2. 'metric'        — definición de una métrica de negocio (ej. "margen bruto")
--   3. 'golden_example'— pregunta + SQL validado para usar como few-shot
--
-- store_id NULL = catálogo global (compartido por todas las tiendas)
-- store_id UUID = extensión específica de esa tienda
-- ============================================================

CREATE TABLE IF NOT EXISTS analytics_semantic_catalog (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),

    -- NULL = entrada global; UUID = entrada específica de tienda
    store_id UUID REFERENCES stores(id) ON DELETE CASCADE,

    entry_type VARCHAR(20) NOT NULL CHECK (entry_type IN (
        'table', 'metric', 'golden_example'
    )),

    -- Identificador legible (ej. "analytics_sales", "gross_margin", "ventas_hoy")
    -- Único por (store_id, entry_type) para idempotencia en upserts.
    name VARCHAR(120) NOT NULL,

    -- Texto humano que el LLM verá al recuperar esta entrada
    description TEXT NOT NULL,

    -- Texto que se usa para generar el embedding (puede ser más rico que description)
    embedding_text TEXT NOT NULL,

    -- Vector 384-dim del embedding_text
    embedding_vector VECTOR(384),

    -- Metadata libre: para 'golden_example' guarda el SQL aquí
    metadata JSONB DEFAULT '{}'::jsonb,

    -- Telemetría de uso (alimentada por el feedback loop)
    usage_count INT DEFAULT 0,
    last_used_at TIMESTAMPTZ,

    -- Calidad: 1.0 = curado a mano, 0.5 = auto-aprendido, etc.
    quality_score NUMERIC(3,2) DEFAULT 1.0
        CHECK (quality_score >= 0 AND quality_score <= 1),

    embedding_model_version VARCHAR(60) DEFAULT 'paraphrase-multilingual-MiniLM-L12-v2',
    embedding_status VARCHAR(20) DEFAULT 'pending'
        CHECK (embedding_status IN ('pending', 'completed', 'failed')),

    created_at TIMESTAMPTZ DEFAULT NOW(),
    updated_at TIMESTAMPTZ DEFAULT NOW(),

    CONSTRAINT unique_catalog_entry_per_scope UNIQUE NULLS NOT DISTINCT
        (store_id, entry_type, name)
);

-- Trigger updated_at
CREATE TRIGGER update_semantic_catalog_modtime
BEFORE UPDATE ON analytics_semantic_catalog
FOR EACH ROW EXECUTE PROCEDURE update_modified_column();

-- RLS: catálogo global lo lee todo mundo; entradas por tienda solo el dueño
ALTER TABLE analytics_semantic_catalog ENABLE ROW LEVEL SECURITY;

CREATE POLICY "RLS_semantic_catalog_read"
ON analytics_semantic_catalog
FOR SELECT
USING (
    store_id IS NULL
    OR store_id IN (SELECT id FROM stores WHERE owner_user_id = auth.uid())
);

CREATE POLICY "RLS_semantic_catalog_write"
ON analytics_semantic_catalog
FOR INSERT
WITH CHECK (
    store_id IS NULL
    OR store_id IN (SELECT id FROM stores WHERE owner_user_id = auth.uid())
);

CREATE POLICY "RLS_semantic_catalog_update"
ON analytics_semantic_catalog
FOR UPDATE
USING (
    store_id IS NULL
    OR store_id IN (SELECT id FROM stores WHERE owner_user_id = auth.uid())
);

-- Índices
CREATE INDEX idx_catalog_pending
ON analytics_semantic_catalog(embedding_status)
WHERE embedding_status = 'pending';

CREATE INDEX idx_catalog_entry_type
ON analytics_semantic_catalog(entry_type, store_id);

-- Índice HNSW vectorial (el corazón del retriever)
CREATE INDEX idx_catalog_vector_hnsw
ON analytics_semantic_catalog
USING hnsw (embedding_vector vector_cosine_ops)
WITH (m = 16, ef_construction = 64);

-- ============================================================
-- RPC: vpos_catalog_search
-- ============================================================
-- Búsqueda híbrida: combina entradas globales + extensiones de la tienda
-- del caller, devuelve top-k por similitud coseno.
--
-- Args:
--   p_query_embedding: vector 384 del query del usuario
--   p_store_id:        tienda para combinar con globales
--   p_top_k:           cuántas entradas devolver (default 5)
--   p_entry_types:     filtro opcional ['table','metric','golden_example']
--
-- Returns: JSONB array con [{id, entry_type, name, description, metadata, score}]
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_catalog_search(
    p_query_embedding VECTOR(384),
    p_store_id UUID,
    p_top_k INT DEFAULT 5,
    p_entry_types TEXT[] DEFAULT ARRAY['table', 'metric', 'golden_example']
)
RETURNS JSONB
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v_result JSONB;
BEGIN
    SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.score DESC), '[]'::jsonb)
    INTO v_result
    FROM (
        SELECT
            id,
            entry_type,
            name,
            description,
            metadata,
            (1 - (embedding_vector <=> p_query_embedding))::float AS score
        FROM analytics_semantic_catalog
        WHERE
            embedding_status = 'completed'
            AND entry_type = ANY(p_entry_types)
            AND (store_id IS NULL OR store_id = p_store_id)
        ORDER BY embedding_vector <=> p_query_embedding
        LIMIT p_top_k
    ) t;

    RETURN v_result;
END;
$$;

-- ============================================================
-- RPC: vpos_catalog_register_usage
-- ============================================================
-- Marca una entrada como usada (telemetría para priorizar las útiles).
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_catalog_register_usage(
    p_entry_ids UUID[]
)
RETURNS VOID
LANGUAGE plpgsql
AS $$
BEGIN
    UPDATE analytics_semantic_catalog
    SET usage_count = usage_count + 1,
        last_used_at = now()
    WHERE id = ANY(p_entry_ids);
END;
$$;


-- ============================================================
-- RPC: vpos_catalog_upsert_golden
-- ============================================================
-- Inserta o actualiza un golden_example (pregunta + sql validado).
-- Se llama desde el feedback loop tras una query exitosa.
-- Devuelve el id de la entrada para que el caller pueda generar el embedding.
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_catalog_upsert_golden(
    p_store_id UUID,
    p_question TEXT,
    p_sql TEXT,
    p_quality NUMERIC DEFAULT 0.5
)
RETURNS UUID
LANGUAGE plpgsql
AS $$
DECLARE
    v_id UUID;
    v_name TEXT;
    v_normalized TEXT;
BEGIN
    -- Normalizar pregunta para usarla como name (idempotencia)
    v_normalized := lower(trim(regexp_replace(p_question, '\s+', ' ', 'g')));
    -- Limitar el name a 120 chars
    v_name := left(v_normalized, 120);

    INSERT INTO analytics_semantic_catalog (
        store_id, entry_type, name,
        description, embedding_text,
        metadata, quality_score, embedding_status
    )
    VALUES (
        p_store_id, 'golden_example', v_name,
        p_question,                     -- description = la pregunta original
        p_question,                     -- embedding_text = la pregunta (para que matchee similar)
        jsonb_build_object('sql', p_sql, 'question', p_question),
        p_quality,
        'pending'                       -- backend genera embedding después
    )
    ON CONFLICT (store_id, entry_type, name) DO UPDATE
    SET
        metadata = EXCLUDED.metadata,
        quality_score = GREATEST(
            analytics_semantic_catalog.quality_score,
            EXCLUDED.quality_score
        ),
        usage_count = analytics_semantic_catalog.usage_count + 1,
        last_used_at = now()
    RETURNING id INTO v_id;

    RETURN v_id;
END;
$$;


-- ============================================================
-- Seed inicial: entradas globales del catálogo
-- ============================================================
-- Insertamos descripciones humanas de las 4 vistas existentes y las métricas
-- comunes. El embedding se generará después desde Python.
--
-- Estilo: cada entrada tiene description corta (lo que el LLM verá) y
-- embedding_text más rico (para que el retriever matchee mejor frases del
-- usuario). description tiene la "verdad SQL"; embedding_text el "lenguaje humano".
-- ============================================================

INSERT INTO analytics_semantic_catalog
    (store_id, entry_type, name, description, embedding_text, quality_score)
VALUES

-- ====== TABLAS ======
(NULL, 'table', 'analytics_sales',
 'Tabla analytics_sales (ventas completas).
Columnas:
- id UUID, sale_number TEXT, status TEXT (''en_progreso'',''completada'',''cancelada'',''reembolsada'',''a_crédito'')
- subtotal, discount_amount, tax_amount, total, amount_tendered, change_due NUMERIC
- customer_id UUID NULL, cashier_user_id UUID
- created_at TIMESTAMPTZ (inicio), completed_at TIMESTAMPTZ (cobro, NULL si no completada)
- sale_date DATE (en TZ Mexico_City, usar para GROUP BY día)
- sale_hour INT 0-23 (en TZ Mexico_City)
Filtrar siempre por status = ''completada'' para ventas reales. Filtrar por store_id obligatorio.',
 'ventas tickets cobros transacciones facturas ventas del dia ventas hoy ventas semana ventas mes ingresos totales ingresos diarios cuanto vendi cuanto se cobro total cobrado ventas por hora ventas por dia',
 1.0),

(NULL, 'table', 'analytics_sale_items',
 'Tabla analytics_sale_items (líneas individuales de cada venta).
Columnas:
- id, sale_id, product_id, store_id UUID
- product_name TEXT (snapshot al momento de venta)
- unit_price, unit_cost NUMERIC (snapshots históricos)
- quantity NUMERIC, subtotal, discount_amount, tax_amount NUMERIC
- gross_margin NUMERIC (precalculado: (unit_price - unit_cost) * quantity)
- line_number INT, created_at TIMESTAMPTZ
Hacer JOIN con analytics_sales por sale_id para ver solo líneas de ventas completadas.',
 'lineas de venta productos vendidos articulos items detalle de ticket que se vendio productos mas vendidos top productos productos populares cuantos articulos cuantas unidades ingreso por producto margen por producto rentabilidad',
 1.0),

(NULL, 'table', 'analytics_products',
 'Tabla analytics_products (catálogo actual).
Columnas:
- id, category_id, store_id UUID
- name, brand, sku, unit_of_measure TEXT
- price_sale, price_cost NUMERIC (precios ACTUALES, no históricos)
- stock_quantity NUMERIC (existencias actuales)
- stock_min_alert NUMERIC (umbral para alertas)
- is_active BOOLEAN, created_at TIMESTAMPTZ
Para detectar bajo stock: WHERE stock_quantity <= stock_min_alert.
Filtrar por is_active = true para excluir descatalogados.',
 'productos catalogo inventario actual existencias stock disponible precio actual precio venta precio costo cuanto cuesta cuanto tengo productos sin stock productos agotados bajo stock productos por agotar inventario bajo alerta de stock productos descatalogados marca categoria sku',
 1.0),

(NULL, 'table', 'analytics_inventory_operations',
 'Tabla analytics_inventory_operations (auditoría de movimientos de inventario).
Columnas:
- id, product_id, store_id UUID
- operation_type TEXT (''deducción_venta'',''auditoría_voz'',''ajuste_manual'',''merma'',''devolución'',''recepción_oc'',''transferencia_entrada'',''transferencia_salida'')
- quantity_before, quantity_delta, quantity_after NUMERIC (delta puede ser negativo)
- unit_cost_at_time NUMERIC, created_at TIMESTAMPTZ
Útil para: mermas, ajustes, historial de movimientos, costo histórico.',
 'movimientos de inventario merma mermas perdida producto perdido producto roto auditoria ajustes manuales recepciones ordenes de compra recibidas devoluciones historial de stock como cambio el inventario por que bajo el stock entradas salidas de almacen',
 1.0),

-- ====== MÉTRICAS DE NEGOCIO ======
(NULL, 'metric', 'ventas_hoy',
 'Métrica: total vendido hoy.
Patrón SQL: SUM(total) sobre analytics_sales con status = ''completada'' y sale_date = CURRENT_DATE filtrado por store_id.
Variante esperada: text (un solo número monetario).',
 'ventas de hoy cuanto vendi hoy cuanto llevo hoy total del dia ingresos hoy facturacion hoy cobros de hoy ventas dia actual',
 1.0),

(NULL, 'metric', 'ventas_semana',
 'Métrica: ventas acumuladas de esta semana.
Patrón SQL: SUM(total) sobre analytics_sales WHERE status = ''completada'' AND sale_date >= date_trunc(''week'', CURRENT_DATE)::date.
Variante: text (un número) o bar-chart si se piden por día.',
 'ventas semana ventas esta semana cuanto llevo esta semana semana actual de domingo a sabado',
 1.0),

(NULL, 'metric', 'ventas_mes',
 'Métrica: ventas acumuladas del mes en curso.
Patrón SQL: SUM(total) WHERE sale_date >= date_trunc(''month'', CURRENT_DATE)::date.',
 'ventas del mes cuanto lleva el mes mes en curso mes actual ingresos del mes',
 1.0),

(NULL, 'metric', 'top_productos_vendidos',
 'Métrica: ranking de productos más vendidos por cantidad o ingreso.
Patrón SQL: JOIN sale_items con sales completadas, GROUP BY product_id/product_name, ORDER BY SUM(quantity) DESC o SUM(subtotal) DESC, LIMIT N.
Variante: table o bar-chart.',
 'productos mas vendidos top productos best sellers ranking productos que se vende mas articulos populares productos estrella lo que mas sale',
 1.0),

(NULL, 'metric', 'productos_bajo_stock',
 'Métrica: productos con stock por debajo del umbral de alerta.
Patrón SQL: SELECT name, stock_quantity, stock_min_alert FROM analytics_products WHERE stock_quantity <= stock_min_alert AND is_active = true ORDER BY (stock_quantity - stock_min_alert) ASC.
Variante: table.',
 'productos bajo stock productos por agotarse stock bajo alerta de inventario productos casi agotados productos a punto de acabarse que productos me faltan que tengo que pedir productos en alerta',
 1.0),

(NULL, 'metric', 'margen_por_producto',
 'Métrica: margen bruto agregado por producto (suma de gross_margin).
Patrón SQL: SELECT product_name, SUM(gross_margin) FROM analytics_sale_items si JOIN analytics_sales s ON s.id = si.sale_id WHERE s.status = ''completada'' GROUP BY product_name ORDER BY 2 DESC.
Variante: table o bar-chart.',
 'margen ganancia rentabilidad utilidad utilidad bruta cuanto gano por producto productos mas rentables que producto deja mas dinero ganancia por articulo profit',
 1.0),

(NULL, 'metric', 'mejor_hora_ventas',
 'Métrica: horas del día con mayor volumen de ventas.
Patrón SQL: SELECT sale_hour, COUNT(*) FROM analytics_sales WHERE status = ''completada'' GROUP BY sale_hour ORDER BY 2 DESC.
Variante: bar-chart.',
 'mejor hora hora pico horas mas vendedoras cuando se vende mas a que hora vendo mas horario fuerte hora del dia con mas ventas',
 1.0),

(NULL, 'metric', 'mejor_dia_semana',
 'Métrica: día de la semana con mayor venta.
Patrón SQL: SELECT EXTRACT(DOW FROM sale_date) as dow, SUM(total) FROM analytics_sales WHERE status = ''completada'' GROUP BY dow ORDER BY 2 DESC.
Variante: bar-chart. DOW: 0=domingo, 1=lunes, ..., 6=sábado.',
 'mejor dia dia de la semana cuando vendo mas que dia es mejor lunes martes miercoles jueves viernes sabado domingo dia mas fuerte',
 1.0),

(NULL, 'metric', 'merma_periodo',
 'Métrica: mermas registradas en un período.
Patrón SQL: SELECT product_id, SUM(quantity_delta) FROM analytics_inventory_operations WHERE operation_type = ''merma'' AND created_at >= ... GROUP BY product_id.
quantity_delta es negativo en mermas.',
 'mermas perdidas perdida de producto que se perdio cuanto perdi productos rotos caducados pasados merma del mes merma semana',
 1.0);

-- Códigos de error nuevos: ninguno, las RPCs son lecturas.
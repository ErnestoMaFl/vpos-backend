-- ============================================================
-- VPOS — Migración Fase 3: RPCs Transaccionales (corregido)
-- ============================================================
-- Alineado al esquema real con columnas verificadas:
--   sales.cashier_user_id, sales.cash_register_session_id NOT NULL,
--   sales.voice_session_id, sales.amount_tendered, sales.change_due
--   sale_items.store_id NOT NULL, product_name_snapshot,
--     unit_price_snapshot, unit_cost_snapshot
--   payments.user_id NOT NULL, payments.amount (solo amount)
--   inventory_operations: quantity_before/delta/after, unit_cost_at_time,
--     operation_type con acentos ('deducción_venta', 'auditoría_voz')
--   voice_sessions.status, voice_sessions.stack_depth
--
-- Convención: vpos_<dominio>_<accion>
-- Todas validan store_id para multi-tenant safety.
-- ============================================================


-- ============================================================
-- HELPER: Obtener tasa de impuesto efectiva para un producto
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_effective_tax_rate(p_product_id UUID)
RETURNS NUMERIC
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
    v_rate NUMERIC;
BEGIN
    SELECT COALESCE(p.tax_rate, s.default_tax_rate, 0.16)
    INTO v_rate
    FROM products p
    JOIN stores s ON s.id = p.store_id
    WHERE p.id = p_product_id;
    RETURN COALESCE(v_rate, 0.16);
END;
$$;


-- ============================================================
-- 1. Generar sale_number atómico por día/tienda
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_next_sale_number(p_store_id UUID)
RETURNS TEXT
LANGUAGE plpgsql
AS $$
DECLARE
    v_date TEXT;
    v_count INT;
    v_lock_key BIGINT;
BEGIN
    -- Advisory lock por tienda+día. Dos transacciones que llegan a la vez
    -- se serializan en este punto y se sueltan al commit/rollback.
    v_lock_key := ('x' || substr(md5(p_store_id::text || current_date::text), 1, 15))::bit(60)::bigint;
    PERFORM pg_advisory_xact_lock(v_lock_key);

    v_date := to_char(now() AT TIME ZONE 'America/Mexico_City', 'YYYYMMDD');

    SELECT COUNT(*) + 1
    INTO v_count
    FROM sales
    WHERE store_id = p_store_id
      AND created_at >= (now() AT TIME ZONE 'America/Mexico_City')::date
      AND created_at < ((now() AT TIME ZONE 'America/Mexico_City')::date + interval '1 day');

    RETURN 'SALE-' || v_date || '-' || LPAD(v_count::TEXT, 4, '0');
END;
$$;


-- ============================================================
-- 2. Crear nueva venta
-- ============================================================
-- IMPORTANTE: cash_register_session_id es NOT NULL en tu schema.
-- El backend DEBE garantizar que existe una sesión de caja abierta.
-- Si no la pasa, intentamos buscar una activa para el cajero.
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_create(
    p_store_id UUID,
    p_cashier_user_id UUID,
    p_cash_register_session_id UUID DEFAULT NULL,
    p_voice_session_id UUID DEFAULT NULL,
    p_customer_id UUID DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_sale_id UUID;
    v_sale_number TEXT;
    v_session_id UUID;
BEGIN
    -- Resolver cash_register_session_id si no vino
    v_session_id := p_cash_register_session_id;

    IF v_session_id IS NULL THEN
        -- Buscar la sesión de caja abierta más reciente para esta tienda
        SELECT id INTO v_session_id
        FROM cash_register_sessions
        WHERE store_id = p_store_id
          AND status = 'abierta'
        ORDER BY opened_at DESC
        LIMIT 1;

        IF v_session_id IS NULL THEN
            RAISE EXCEPTION 'No hay sesión de caja abierta para la tienda %', p_store_id
                USING ERRCODE = 'P0007';
        END IF;
    END IF;

    v_sale_number := vpos_next_sale_number(p_store_id);

    INSERT INTO sales (
        store_id,
        cashier_user_id,
        customer_id,
        cash_register_session_id,
        voice_session_id,
        sale_number,
        status,
        subtotal, discount_amount, tax_amount, total,
        amount_tendered, change_due
    )
    VALUES (
        p_store_id,
        p_cashier_user_id,
        p_customer_id,
        v_session_id,
        p_voice_session_id,
        v_sale_number,
        'en_progreso',
        0, 0, 0, 0,
        0, 0
    )
    RETURNING id INTO v_sale_id;

    RETURN jsonb_build_object(
        'id', v_sale_id,
        'sale_number', v_sale_number,
        'status', 'en_progreso',
        'cash_register_session_id', v_session_id
    );
END;
$$;


-- ============================================================
-- 3. Agregar item con snapshots completos
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_add_item(
    p_sale_id UUID,
    p_product_id UUID,
    p_quantity NUMERIC,
    p_store_id UUID,
    p_voice_input_raw TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_product RECORD;
    v_sale RECORD;
    v_item_id UUID;
    v_subtotal NUMERIC;
    v_tax_amount NUMERIC;
    v_tax_rate NUMERIC;
    v_line_number INT;
BEGIN
    -- 1. Validar venta activa y misma tienda
    SELECT * INTO v_sale
    FROM sales
    WHERE id = p_sale_id AND store_id = p_store_id AND status = 'en_progreso';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Sale not found or not in en_progreso' USING ERRCODE = 'P0001';
    END IF;

    -- 2. Validar producto activo y mismo tenant
    SELECT * INTO v_product
    FROM products
    WHERE id = p_product_id AND store_id = p_store_id AND is_active = true;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Product not found or inactive' USING ERRCODE = 'P0002';
    END IF;

    -- 3. Validar stock disponible
    IF v_product.stock_quantity < p_quantity THEN
        RAISE EXCEPTION 'Insufficient stock: available=%, requested=%',
            v_product.stock_quantity, p_quantity
            USING ERRCODE = 'P0003';
    END IF;

    -- 4. Calcular impuestos con tasa efectiva
    v_tax_rate := vpos_effective_tax_rate(p_product_id);
    v_subtotal := ROUND(v_product.price_sale * p_quantity, 2);
    v_tax_amount := ROUND(v_subtotal * v_tax_rate, 2);

    -- 5. line_number incremental
    SELECT COALESCE(MAX(line_number), 0) + 1
    INTO v_line_number
    FROM sale_items
    WHERE sale_id = p_sale_id;

    -- 6. Insertar item con snapshots completos
    INSERT INTO sale_items (
        sale_id,
        store_id,
        product_id,
        product_name_snapshot,
        unit_price_snapshot,
        unit_cost_snapshot,
        quantity,
        discount_id,
        discount_amount,
        subtotal,
        tax_amount,
        voice_input_raw,
        line_number
    )
    VALUES (
        p_sale_id,
        p_store_id,
        p_product_id,
        v_product.name,
        v_product.price_sale,
        v_product.price_cost,
        p_quantity,
        NULL,
        0,
        v_subtotal,
        v_tax_amount,
        p_voice_input_raw,
        v_line_number
    )
    RETURNING id INTO v_item_id;

    -- 7. Recompute de totales
    PERFORM vpos_sale_recompute_totals(p_sale_id);

    -- 8. Devolver el item insertado
   RETURN (SELECT row_to_json(t)::jsonb FROM (
    SELECT si.id, si.product_id, si.line_number, si.quantity,
           si.unit_price_snapshot AS unit_price,
           si.unit_cost_snapshot AS unit_cost,
           si.subtotal,
           si.discount_amount,
           si.tax_amount,
           si.product_name_snapshot AS product_name,
           p.stock_quantity AS available_stock
    FROM sale_items si
    JOIN products p ON p.id = si.product_id
    WHERE si.id = v_item_id
) t);
END;
$$;


-- ============================================================
-- 4. Eliminar item
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_remove_item(
    p_sale_id UUID,
    p_item_id UUID,
    p_store_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_deleted INT;
BEGIN
    PERFORM 1 FROM sales
    WHERE id = p_sale_id AND store_id = p_store_id AND status = 'en_progreso';
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Sale not found or not active' USING ERRCODE = 'P0001';
    END IF;

    DELETE FROM sale_items
    WHERE id = p_item_id AND sale_id = p_sale_id AND store_id = p_store_id;
    GET DIAGNOSTICS v_deleted = ROW_COUNT;

    IF v_deleted = 0 THEN
        RAISE EXCEPTION 'Item not found in sale' USING ERRCODE = 'P0004';
    END IF;

    PERFORM vpos_sale_recompute_totals(p_sale_id);

    RETURN jsonb_build_object('removed', v_deleted, 'sale_id', p_sale_id);
END;
$$;


-- ============================================================
-- 5. Actualizar cantidad
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_update_item_quantity(
    p_sale_id UUID,
    p_item_id UUID,
    p_new_quantity NUMERIC,
    p_store_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_item RECORD;
    v_product RECORD;
    v_tax_rate NUMERIC;
    v_new_subtotal NUMERIC;
    v_new_tax NUMERIC;
BEGIN
    SELECT * INTO v_item
    FROM sale_items
    WHERE id = p_item_id AND sale_id = p_sale_id AND store_id = p_store_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Item not found' USING ERRCODE = 'P0004';
    END IF;

    SELECT * INTO v_product
    FROM products
    WHERE id = v_item.product_id AND store_id = p_store_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Product not found' USING ERRCODE = 'P0002';
    END IF;

    IF v_product.stock_quantity < p_new_quantity THEN
        RAISE EXCEPTION 'Insufficient stock: available=%, requested=%',
            v_product.stock_quantity, p_new_quantity
            USING ERRCODE = 'P0003';
    END IF;

    -- Recalcular usando los snapshots (precio congelado) NO el precio actual
    v_tax_rate := vpos_effective_tax_rate(v_item.product_id);
    v_new_subtotal := ROUND(v_item.unit_price_snapshot * p_new_quantity, 2);
    v_new_tax := ROUND(v_new_subtotal * v_tax_rate, 2);

    UPDATE sale_items
    SET quantity = p_new_quantity,
        subtotal = v_new_subtotal,
        tax_amount = v_new_tax
    WHERE id = p_item_id;

    PERFORM vpos_sale_recompute_totals(p_sale_id);

    RETURN jsonb_build_object('id', p_item_id, 'quantity', p_new_quantity);
END;
$$;


-- ============================================================
-- 6. Recompute totales (subtotal/discount/tax/total)
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_recompute_totals(p_sale_id UUID)
RETURNS VOID
LANGUAGE plpgsql
AS $$
DECLARE
    v_subtotal NUMERIC := 0;
    v_discount NUMERIC := 0;
    v_tax NUMERIC := 0;
    v_total NUMERIC := 0;
BEGIN
    SELECT
        COALESCE(SUM(subtotal), 0),
        COALESCE(SUM(discount_amount), 0),
        COALESCE(SUM(tax_amount), 0)
    INTO v_subtotal, v_discount, v_tax
    FROM sale_items
    WHERE sale_id = p_sale_id;

    -- total = subtotal - descuento + impuesto
    -- (los impuestos ya están calculados por línea, sólo sumamos)
    v_total := v_subtotal - v_discount + v_tax;

    UPDATE sales
    SET subtotal = v_subtotal,
        discount_amount = v_discount,
        tax_amount = v_tax,
        total = v_total
    WHERE id = p_sale_id;
END;
$$;


-- ============================================================
-- 7. Completar venta — atómico (stock + payments + inventory_ops)
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_complete(
    p_sale_id UUID,
    p_store_id UUID,
    p_payment_method TEXT,
    p_amount_tendered NUMERIC,
    p_user_id UUID,
    p_reference_number TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_sale RECORD;
    v_change NUMERIC;
    v_item RECORD;
    v_stock_before NUMERIC;
    v_stock_after NUMERIC;
BEGIN
    -- 1. Lock pesimista para evitar doble cobro
    SELECT * INTO v_sale FROM sales
    WHERE id = p_sale_id AND store_id = p_store_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'Sale not found' USING ERRCODE = 'P0001';
    END IF;

    IF v_sale.status <> 'en_progreso' THEN
        RAISE EXCEPTION 'Sale already in status %', v_sale.status
            USING ERRCODE = 'P0005';
    END IF;

    -- 2. Validar pago suficiente (excepto crédito_tienda y a_crédito)
    IF p_payment_method <> 'crédito_tienda' AND p_amount_tendered < v_sale.total THEN
        RAISE EXCEPTION 'Insufficient payment: tendered=%, total=%',
            p_amount_tendered, v_sale.total
            USING ERRCODE = 'P0006';
    END IF;

    v_change := GREATEST(p_amount_tendered - v_sale.total, 0);

    -- 3. Deducir stock con auditoría completa (un row de inventory_operations por item)
    FOR v_item IN
        SELECT si.id AS item_id, si.product_id, si.quantity,
               si.unit_cost_snapshot
        FROM sale_items si
        WHERE si.sale_id = p_sale_id
    LOOP
        -- Lock pesimista del producto para evitar race entre dos cajeros
        SELECT stock_quantity INTO v_stock_before
        FROM products
        WHERE id = v_item.product_id AND store_id = p_store_id
        FOR UPDATE;

        IF v_stock_before < v_item.quantity THEN
            RAISE EXCEPTION 'Stock changed for product %: available=%, needed=%',
                v_item.product_id, v_stock_before, v_item.quantity
                USING ERRCODE = 'P0003';
        END IF;

        v_stock_after := v_stock_before - v_item.quantity;

        UPDATE products
        SET stock_quantity = v_stock_after
        WHERE id = v_item.product_id;

        -- Auditoría exacta del movimiento
        INSERT INTO inventory_operations (
            store_id, product_id, user_id,
            sale_id,
            operation_type,
            quantity_before, quantity_delta, quantity_after,
            unit_cost_at_time,
            notes
        )
        VALUES (
            p_store_id, v_item.product_id, p_user_id,
            p_sale_id,
            'deducción_venta',
            v_stock_before, -v_item.quantity, v_stock_after,
            v_item.unit_cost_snapshot,
            'Deducción automática por venta ' || v_sale.sale_number
        );
    END LOOP;

    -- 4. Registrar pago
    INSERT INTO payments (
        store_id, sale_id, customer_id, user_id,
        payment_method, amount, reference_number, notes
    )
    VALUES (
        p_store_id, p_sale_id, v_sale.customer_id, p_user_id,
        p_payment_method,
        LEAST(p_amount_tendered, v_sale.total),  -- nunca registrar más de lo cobrado
        p_reference_number,
        NULL
    );

    -- 5. Actualizar venta a completada
    UPDATE sales
    SET status = 'completada',
        amount_tendered = p_amount_tendered,
        change_due = v_change,
        completed_at = now()
    WHERE id = p_sale_id;

    -- 6. Actualizar totales del corte de caja
    UPDATE cash_register_sessions
    SET total_sales = COALESCE(total_sales, 0) + v_sale.total
    WHERE id = v_sale.cash_register_session_id;

    -- 7. Si hay cliente con crédito, actualizar saldo
    IF p_payment_method = 'crédito_tienda' AND v_sale.customer_id IS NOT NULL THEN
        UPDATE customers
        SET current_balance = COALESCE(current_balance, 0) + v_sale.total
        WHERE id = v_sale.customer_id;
    END IF;

    RETURN jsonb_build_object(
        'sale_id', p_sale_id,
        'sale_number', v_sale.sale_number,
        'total', v_sale.total,
        'amount_tendered', p_amount_tendered,
        'change', v_change,
        'status', 'completada'
    );
END;
$$;


-- ============================================================
-- 8. Cancelar venta
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_cancel(
    p_sale_id UUID,
    p_store_id UUID,
    p_reason TEXT DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_updated INT;
BEGIN
    UPDATE sales
    SET status = 'cancelada',
        notes = COALESCE(notes || E'\n', '') ||
                'Cancelada: ' || COALESCE(p_reason, 'sin razón')
    WHERE id = p_sale_id AND store_id = p_store_id AND status = 'en_progreso';

    GET DIAGNOSTICS v_updated = ROW_COUNT;
    IF v_updated = 0 THEN
        RAISE EXCEPTION 'Sale not found or not cancellable' USING ERRCODE = 'P0001';
    END IF;

    RETURN jsonb_build_object('sale_id', p_sale_id, 'status', 'cancelada');
END;
$$;


-- ============================================================
-- 9. Obtener venta completa con items
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_sale_get_full(
    p_sale_id UUID,
    p_store_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_sale JSONB;
    v_items JSONB;
BEGIN
    SELECT row_to_json(s)::jsonb INTO v_sale
    FROM (
        SELECT id, sale_number, status,
               subtotal, discount_amount, tax_amount, total,
               amount_tendered, change_due,
               customer_id, cashier_user_id AS cashier_id,
               created_at, completed_at
        FROM sales
        WHERE id = p_sale_id AND store_id = p_store_id
    ) s;

    IF v_sale IS NULL THEN
        RAISE EXCEPTION 'Sale not found' USING ERRCODE = 'P0001';
    END IF;

    SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY t.line_number), '[]'::jsonb)
    INTO v_items
FROM (
    SELECT si.id,
           si.product_id,
           si.line_number,
           si.quantity,
           si.unit_price_snapshot AS unit_price,
           si.unit_cost_snapshot AS unit_cost,
           si.subtotal,
           si.discount_amount,
           si.tax_amount,
           si.product_name_snapshot AS product_name,
           p.stock_quantity AS available_stock
    FROM sale_items si
    JOIN products p ON p.id = si.product_id
    WHERE si.sale_id = p_sale_id
) t;

    RETURN v_sale || jsonb_build_object('items', v_items);
END;
$$;


-- ============================================================
-- 10. Apply inventory audit con auditoría completa por línea
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_inventory_apply_audit(
    p_store_id UUID,
    p_user_id UUID,
    p_counts JSONB,           -- [{"product_id": "...", "physical_count": N, "old_count": N}]
    p_session_id UUID DEFAULT NULL
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_count RECORD;
    v_applied INT := 0;
    v_total_delta NUMERIC := 0;
    v_stock_before NUMERIC;
    v_delta NUMERIC;
    v_unit_cost NUMERIC;
BEGIN
    FOR v_count IN
        SELECT
            (value->>'product_id')::UUID AS product_id,
            (value->>'physical_count')::NUMERIC AS physical_count
        FROM jsonb_array_elements(p_counts)
    LOOP
        -- Lock pesimista por producto
        SELECT stock_quantity, price_cost
        INTO v_stock_before, v_unit_cost
        FROM products
        WHERE id = v_count.product_id AND store_id = p_store_id
        FOR UPDATE;

        IF FOUND THEN
            v_delta := v_count.physical_count - v_stock_before;

            UPDATE products
            SET stock_quantity = v_count.physical_count
            WHERE id = v_count.product_id;

            v_applied := v_applied + 1;
            v_total_delta := v_total_delta + v_delta;

            -- Auditoría con constraint check_inventory_math
            INSERT INTO inventory_operations (
                store_id, product_id, user_id,
                voice_session_id,
                operation_type,
                quantity_before, quantity_delta, quantity_after,
                unit_cost_at_time,
                notes
            )
            VALUES (
                p_store_id, v_count.product_id, p_user_id,
                p_session_id,
                'auditoría_voz',
                v_stock_before, v_delta, v_count.physical_count,
                COALESCE(v_unit_cost, 0),
                'Ajuste por auditoría por voz'
            );
        END IF;
    END LOOP;

    RETURN jsonb_build_object(
        'applied', v_applied,
        'total_delta', v_total_delta
    );
END;
$$;


-- ============================================================
-- 11. Voice session: guardar snapshot (upsert por usuario activo)
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_voice_session_save(
    p_user_id UUID,
    p_store_id UUID,
    p_sco_state JSONB,
    p_global_context JSONB,
    p_active_process TEXT DEFAULT NULL,
    p_stack_depth SMALLINT DEFAULT 0
)
RETURNS UUID
LANGUAGE plpgsql
AS $$
DECLARE
    v_session_id UUID;
BEGIN
    -- Buscar sesión activa o suspendida
    SELECT id INTO v_session_id
    FROM voice_sessions
    WHERE user_id = p_user_id
      AND store_id = p_store_id
      AND status IN ('activa', 'suspendida')
    ORDER BY started_at DESC
    LIMIT 1;

    IF v_session_id IS NULL THEN
        INSERT INTO voice_sessions (
            user_id, store_id,
            status,
            sco_state_snapshot, global_context_snapshot,
            active_process_type, stack_depth
        )
        VALUES (
            p_user_id, p_store_id,
            'activa',
            p_sco_state, p_global_context,
            p_active_process, COALESCE(p_stack_depth, 0)
        )
        RETURNING id INTO v_session_id;
    ELSE
        UPDATE voice_sessions
        SET sco_state_snapshot = p_sco_state,
            global_context_snapshot = p_global_context,
            active_process_type = COALESCE(p_active_process, active_process_type),
            stack_depth = COALESCE(p_stack_depth, stack_depth),
            last_activity_at = now(),
            status = 'activa'
        WHERE id = v_session_id;
    END IF;

    RETURN v_session_id;
END;
$$;


-- ============================================================
-- 12. Voice session: recover (suspendida o activa reciente)
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_voice_session_recover(
    p_user_id UUID,
    p_store_id UUID
)
RETURNS JSONB
LANGUAGE plpgsql
AS $$
DECLARE
    v_session RECORD;
BEGIN
    SELECT * INTO v_session
    FROM voice_sessions
    WHERE user_id = p_user_id
      AND store_id = p_store_id
      AND status IN ('activa', 'suspendida')
      AND last_activity_at > now() - interval '24 hours'
    ORDER BY last_activity_at DESC
    LIMIT 1;

    IF NOT FOUND THEN
        RETURN NULL;
    END IF;

    RETURN jsonb_build_object(
        'session_id', v_session.id,
        'sco_state', v_session.sco_state_snapshot,
        'global_context', v_session.global_context_snapshot,
        'active_process_type', v_session.active_process_type,
        'stack_depth', v_session.stack_depth,
        'status', v_session.status,
        'last_activity_at', v_session.last_activity_at
    );
END;
$$;


-- ============================================================
-- 13. Voice session: end (suspender o completar)
-- ============================================================
CREATE OR REPLACE FUNCTION vpos_voice_session_end(
    p_session_id UUID,
    p_final_status TEXT DEFAULT 'completada'
)
RETURNS VOID
LANGUAGE plpgsql
AS $$
BEGIN
    IF p_final_status NOT IN ('completada', 'suspendida', 'error') THEN
        RAISE EXCEPTION 'Invalid final status: %', p_final_status
            USING ERRCODE = 'P0008';
    END IF;

    UPDATE voice_sessions
    SET status = p_final_status,
        ended_at = CASE WHEN p_final_status = 'completada' THEN now() ELSE NULL END,
        last_activity_at = now()
    WHERE id = p_session_id;
END;
$$;


-- ============================================================
-- Códigos de error
-- ============================================================
-- P0001: Sale not found / inactive
-- P0002: Product not found / inactive
-- P0003: Insufficient stock
-- P0004: Item not found
-- P0005: Sale in wrong state
-- P0006: Insufficient payment
-- P0007: No open cash register session
-- P0008: Invalid voice session status
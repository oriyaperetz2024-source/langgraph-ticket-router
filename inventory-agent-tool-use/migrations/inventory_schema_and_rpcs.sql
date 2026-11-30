-- Stage 1: isolated inventory schema and RPCs.
CREATE SCHEMA inventory;
REVOKE ALL ON SCHEMA inventory FROM PUBLIC, anon, authenticated;
GRANT USAGE ON SCHEMA inventory TO service_role;

CREATE TABLE inventory.suppliers (
    supplier text PRIMARY KEY,
    name text NOT NULL,
    order_fee numeric(12,2) NOT NULL CHECK (order_fee >= 0),
    shipping_fee numeric(12,2) NOT NULL CHECK (shipping_fee >= 0),
    free_shipping_at numeric(12,2) NOT NULL CHECK (free_shipping_at >= 0),
    minimum_merchandise numeric(12,2) NOT NULL CHECK (minimum_merchandise >= 0)
);
CREATE TABLE inventory.products (
    sku text PRIMARY KEY,
    name text NOT NULL,
    unit_name text NOT NULL,
    baseline_daily_units integer NOT NULL CHECK (baseline_daily_units >= 0),
    cumulative_cap integer NOT NULL CHECK (cumulative_cap > 0)
);
CREATE TABLE inventory.supplier_products (
    supplier text REFERENCES inventory.suppliers,
    sku text REFERENCES inventory.products,
    unit_price numeric(12,2) NOT NULL CHECK (unit_price >= 0),
    master_lead_days integer NOT NULL CHECK (master_lead_days >= 0),
    pack integer NOT NULL CHECK (pack > 0),
    moq integer NOT NULL CHECK (moq > 0),
    PRIMARY KEY (supplier, sku)
);
CREATE INDEX supplier_products_sku_idx ON inventory.supplier_products (sku);
CREATE TABLE inventory.price_breaks (
    supplier text,
    sku text,
    minimum_units integer CHECK (minimum_units > 0),
    unit_price numeric(12,2) NOT NULL CHECK (unit_price >= 0),
    PRIMARY KEY (supplier, sku, minimum_units),
    FOREIGN KEY (supplier, sku) REFERENCES inventory.supplier_products
);
CREATE TABLE inventory.stock (
    sku text PRIMARY KEY REFERENCES inventory.products,
    on_hand integer NOT NULL CHECK (on_hand >= 0),
    safety_stock integer NOT NULL CHECK (safety_stock >= 0)
);
CREATE TABLE inventory.sales_history (
    sku text REFERENCES inventory.products,
    sale_date date,
    units integer NOT NULL CHECK (units >= 0),
    annotation text,
    -- The RPC exposes this composite primary key as sales_id.
    PRIMARY KEY (sku, sale_date)
);
CREATE TABLE inventory.supplier_messages (
    scenario text PRIMARY KEY CHECK (scenario IN ('disruption','anomaly','consolidation','budget','injection')),
    supplier text NOT NULL REFERENCES inventory.suppliers,
    message text NOT NULL
);
CREATE INDEX supplier_messages_supplier_idx ON inventory.supplier_messages (supplier);
CREATE TABLE inventory.demo_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    run_id uuid NOT NULL UNIQUE,
    scenario text NOT NULL REFERENCES inventory.supplier_messages,
    clock_date date NOT NULL,
    deadline date NOT NULL,
    active_skus text[] NOT NULL CHECK (cardinality(active_skus) > 0),
    budget numeric(12,2) NOT NULL CHECK (budget >= 0),
    currency text NOT NULL CHECK (currency = 'USD')
);
CREATE INDEX demo_state_scenario_idx ON inventory.demo_state (scenario);
CREATE TABLE inventory.purchase_orders (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES inventory.demo_state (run_id),
    supplier text NOT NULL REFERENCES inventory.suppliers,
    idempotency_key text NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 128),
    request_lines jsonb NOT NULL CHECK (jsonb_typeof(request_lines) = 'array'),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','sent','received')),
    merchandise numeric(16,2) NOT NULL CHECK (merchandise >= 0),
    order_fee numeric(12,2) NOT NULL CHECK (order_fee >= 0),
    shipping numeric(12,2) NOT NULL CHECK (shipping >= 0),
    total numeric(16,2) GENERATED ALWAYS AS (merchandise + order_fee + shipping) STORED,
    drafted_on date NOT NULL,
    sent_on date,
    due_on date,
    received_on date,
    UNIQUE (run_id, idempotency_key),
    UNIQUE (id, supplier),
    CHECK (sent_on >= drafted_on AND due_on >= sent_on AND received_on >= due_on),
    CHECK (
        (status = 'draft' AND sent_on IS NULL AND due_on IS NULL AND received_on IS NULL)
        OR (status = 'sent' AND sent_on IS NOT NULL AND due_on IS NOT NULL AND received_on IS NULL)
        OR (status = 'received' AND sent_on IS NOT NULL AND due_on IS NOT NULL AND received_on IS NOT NULL)
    )
);
CREATE INDEX purchase_orders_supplier_idx ON inventory.purchase_orders (supplier);
CREATE INDEX purchase_orders_due_idx ON inventory.purchase_orders (run_id, due_on) WHERE status = 'sent';
CREATE TABLE inventory.po_lines (
    order_id uuid,
    supplier text NOT NULL,
    sku text,
    quantity integer NOT NULL CHECK (quantity > 0),
    unit_price numeric(12,2) NOT NULL CHECK (unit_price >= 0),
    PRIMARY KEY (order_id, sku),
    FOREIGN KEY (order_id, supplier) REFERENCES inventory.purchase_orders (id, supplier),
    FOREIGN KEY (supplier, sku) REFERENCES inventory.supplier_products
);
CREATE INDEX po_lines_offer_idx ON inventory.po_lines (supplier, sku);
CREATE INDEX po_lines_sku_idx ON inventory.po_lines (sku);
CREATE TABLE inventory.agent_decisions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id uuid NOT NULL REFERENCES inventory.demo_state (run_id),
    decision_date date NOT NULL,
    decision text NOT NULL CHECK (length(btrim(decision)) BETWEEN 1 AND 8000)
);
CREATE INDEX agent_decisions_run_idx ON inventory.agent_decisions (run_id);

DO $$
DECLARE table_name text;
BEGIN
    FOR table_name IN SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'inventory'
    LOOP
        EXECUTE format('ALTER TABLE inventory.%I ENABLE ROW LEVEL SECURITY', table_name);
    END LOOP;
END;
$$;
REVOKE ALL ON ALL TABLES IN SCHEMA inventory FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT ON ALL TABLES IN SCHEMA inventory TO service_role;
GRANT UPDATE (singleton) ON inventory.demo_state TO service_role;
GRANT INSERT ON inventory.purchase_orders, inventory.po_lines, inventory.agent_decisions TO service_role;
GRANT UPDATE (status, sent_on, due_on, received_on) ON inventory.purchase_orders TO service_role;
GRANT UPDATE (on_hand) ON inventory.stock TO service_role;

CREATE FUNCTION inventory.require_run(p_run_id uuid, p_lock boolean)
RETURNS inventory.demo_state LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE state inventory.demo_state;
BEGIN
    IF p_lock THEN
        -- Write the locked row so stale repeatable-read snapshots fail serialization.
        UPDATE inventory.demo_state SET singleton = true WHERE singleton RETURNING * INTO state;
    ELSE
        SELECT * INTO state FROM inventory.demo_state WHERE singleton;
    END IF;
    IF state.run_id IS NULL OR state.run_id IS DISTINCT FROM p_run_id THEN
        RAISE EXCEPTION 'Unknown or stale run' USING ERRCODE = '22023';
    END IF;
    RETURN state;
END;
$$;

CREATE FUNCTION public.inventory_snapshot()
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog
AS $$
    SELECT jsonb_build_object(
        'state', to_jsonb(d) - 'singleton',
        'reserved_budget', COALESCE((SELECT sum(total) FROM inventory.purchase_orders WHERE run_id = d.run_id), 0),
        'supplier_message', jsonb_build_object('supplier', m.supplier, 'text', m.message, 'trusted', false),
        'products', (
            SELECT jsonb_agg(to_jsonb(p) || jsonb_build_object(
                'on_hand', s.on_hand,
                'safety_stock', s.safety_stock,
                'on_order', COALESCE(q.on_order, 0),
                'reserved_units', COALESCE(q.reserved_units, 0),
                'sales_history', (SELECT jsonb_agg((to_jsonb(h) - 'sku') || jsonb_build_object(
                                      'sales_id', jsonb_build_object('sku', h.sku, 'sale_date', h.sale_date))
                                      ORDER BY h.sale_date)
                                  FROM inventory.sales_history h WHERE h.sku = p.sku)
            ) ORDER BY p.sku)
            FROM inventory.products p JOIN inventory.stock s USING (sku)
            LEFT JOIN LATERAL (
                SELECT sum(l.quantity) FILTER (WHERE o.status = 'sent') AS on_order,
                       sum(l.quantity) AS reserved_units
                FROM inventory.po_lines l JOIN inventory.purchase_orders o ON o.id = l.order_id
                WHERE o.run_id = d.run_id AND l.sku = p.sku
            ) q ON true
            WHERE p.sku = ANY(d.active_skus)
        ),
        'orders', COALESCE((
            SELECT jsonb_agg((to_jsonb(o) - 'request_lines') || jsonb_build_object(
                'lines', (SELECT jsonb_agg(jsonb_build_object(
                    'sku', l.sku, 'quantity', l.quantity, 'unit_price', l.unit_price) ORDER BY l.sku)
                    FROM inventory.po_lines l WHERE l.order_id = o.id)
            ) ORDER BY o.drafted_on, o.id)
            FROM inventory.purchase_orders o
            WHERE o.run_id = d.run_id
        ), '[]'::jsonb),
        'offers', (
            SELECT jsonb_agg(to_jsonb(sp) || jsonb_build_object(
                'supplier_name', sup.name, 'order_fee', sup.order_fee,
                'shipping_fee', sup.shipping_fee, 'free_shipping_at', sup.free_shipping_at,
                'minimum_merchandise', sup.minimum_merchandise,
                'price_breaks', COALESCE((SELECT jsonb_agg(
                    jsonb_build_object('minimum_units', b.minimum_units, 'unit_price', b.unit_price)
                    ORDER BY b.minimum_units)
                    FROM inventory.price_breaks b WHERE (b.supplier,b.sku) = (sp.supplier,sp.sku)), '[]'::jsonb)
            ) ORDER BY sp.sku, sp.supplier)
            FROM inventory.supplier_products sp JOIN inventory.suppliers sup USING (supplier)
            WHERE sp.sku = ANY(d.active_skus)
        )
    )
    FROM inventory.demo_state d JOIN inventory.supplier_messages m USING (scenario);
$$;

CREATE FUNCTION public.inventory_quote(p_run_id uuid, p_supplier text, p_lines jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE
    state inventory.demo_state;
    terms inventory.suppliers;
    input_line jsonb;
    offer inventory.supplier_products;
    requested_sku text;
    quantity numeric;
    price numeric;
    priced_lines jsonb := '[]';
    merchandise numeric := 0;
    shipping numeric;
BEGIN
    state := inventory.require_run(p_run_id, false);
    SELECT * INTO terms FROM inventory.suppliers WHERE supplier = p_supplier;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown supplier' USING ERRCODE = '22023'; END IF;
    IF jsonb_typeof(p_lines) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION 'Expected an array of order lines' USING ERRCODE = '22023';
    END IF;
    IF jsonb_array_length(p_lines) NOT BETWEEN 1 AND cardinality(state.active_skus) THEN
        RAISE EXCEPTION 'Invalid line count' USING ERRCODE = '22023';
    END IF;
    FOR input_line IN SELECT value FROM jsonb_array_elements(p_lines)
    LOOP
        IF jsonb_typeof(input_line) IS DISTINCT FROM 'object'
            OR jsonb_typeof(input_line->'sku') IS DISTINCT FROM 'string'
            OR jsonb_typeof(input_line->'quantity') IS DISTINCT FROM 'number' THEN
            RAISE EXCEPTION 'Each line requires a SKU and numeric quantity' USING ERRCODE = '22023';
        END IF;
        IF input_line - 'sku' - 'quantity' <> '{}'::jsonb THEN
            RAISE EXCEPTION 'Unexpected order line fields' USING ERRCODE = '22023';
        END IF;
        requested_sku := input_line->>'sku';
        quantity := (input_line->>'quantity')::numeric;
        IF quantity <> trunc(quantity) OR quantity NOT BETWEEN 1 AND 2147483647 THEN
            RAISE EXCEPTION 'Quantity must be a positive integer' USING ERRCODE = '22023';
        END IF;
        IF NOT requested_sku = ANY(state.active_skus) THEN
            RAISE EXCEPTION 'Inactive SKU: %', requested_sku USING ERRCODE = '22023';
        END IF;
        IF priced_lines @> jsonb_build_array(jsonb_build_object('sku', requested_sku)) THEN
            RAISE EXCEPTION 'Duplicate SKU: %', requested_sku USING ERRCODE = '22023';
        END IF;
        SELECT * INTO offer FROM inventory.supplier_products
        WHERE supplier = p_supplier AND sku = requested_sku;
        IF NOT FOUND THEN RAISE EXCEPTION 'Missing supplier offer: %', requested_sku USING ERRCODE = '22023'; END IF;
        IF quantity < offer.moq OR mod(quantity, offer.pack) <> 0 THEN
            RAISE EXCEPTION 'Invalid pack or MOQ: %', requested_sku USING ERRCODE = '22023';
        END IF;
        SELECT b.unit_price INTO price FROM inventory.price_breaks b
        WHERE b.supplier = p_supplier AND b.sku = requested_sku AND b.minimum_units <= quantity
        ORDER BY b.minimum_units DESC LIMIT 1;
        price := COALESCE(price, offer.unit_price);
        merchandise := merchandise + quantity * price;
        priced_lines := priced_lines || jsonb_build_array(jsonb_build_object(
            'sku', requested_sku, 'quantity', quantity::integer, 'unit_price', price,
            'master_lead_days', offer.master_lead_days));
    END LOOP;
    IF merchandise < terms.minimum_merchandise THEN
        RAISE EXCEPTION 'Supplier merchandise minimum not met' USING ERRCODE = '22023';
    END IF;
    shipping := CASE WHEN merchandise < terms.free_shipping_at THEN terms.shipping_fee ELSE 0 END;
    RETURN jsonb_build_object('supplier', p_supplier, 'merchandise', merchandise,
        'order_fee', terms.order_fee, 'shipping', shipping, 'currency', state.currency,
        'total', merchandise + terms.order_fee + shipping,
        'lines', (SELECT jsonb_agg(value ORDER BY value->>'sku') FROM jsonb_array_elements(priced_lines)));
END;
$$;

CREATE FUNCTION public.inventory_create_draft(p_run_id uuid, p_supplier text, p_idempotency_key text, p_lines jsonb)
RETURNS inventory.purchase_orders LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE
    state inventory.demo_state;
    quote jsonb;
    normalized jsonb;
    po inventory.purchase_orders;
BEGIN
    state := inventory.require_run(p_run_id, true);
    IF p_idempotency_key IS NULL OR length(btrim(p_idempotency_key)) NOT BETWEEN 1 AND 128 THEN
        RAISE EXCEPTION 'Invalid idempotency key' USING ERRCODE = '22023';
    END IF;
    quote := public.inventory_quote(p_run_id, p_supplier, p_lines);
    SELECT jsonb_agg(value - 'unit_price' - 'master_lead_days' ORDER BY value->>'sku')
        INTO normalized FROM jsonb_array_elements(quote->'lines');
    SELECT * INTO po FROM inventory.purchase_orders
    WHERE run_id = p_run_id AND idempotency_key = p_idempotency_key;
    IF FOUND THEN
        IF po.supplier IS DISTINCT FROM p_supplier OR po.request_lines IS DISTINCT FROM normalized THEN
            RAISE EXCEPTION 'Idempotency key reused with changed payload' USING ERRCODE = '22023';
        END IF;
        RETURN po;
    END IF;
    IF (quote->>'total')::numeric + COALESCE((
        SELECT sum(total) FROM inventory.purchase_orders WHERE run_id = p_run_id), 0) > state.budget THEN
        RAISE EXCEPTION 'Shared budget exceeded' USING ERRCODE = '22023';
    END IF;
    IF EXISTS (
        SELECT 1 FROM jsonb_to_recordset(normalized) AS line(sku text, quantity integer)
        JOIN inventory.products p USING (sku)
        WHERE line.quantity + COALESCE((
            SELECT sum(l.quantity) FROM inventory.po_lines l JOIN inventory.purchase_orders o ON o.id = l.order_id
            WHERE o.run_id = p_run_id AND l.sku = line.sku), 0) > p.cumulative_cap
    ) THEN
        RAISE EXCEPTION 'Cumulative SKU cap exceeded' USING ERRCODE = '22023';
    END IF;
    INSERT INTO inventory.purchase_orders
        (run_id, supplier, idempotency_key, request_lines, merchandise, order_fee, shipping, drafted_on)
    VALUES (p_run_id, p_supplier, p_idempotency_key, normalized, (quote->>'merchandise')::numeric,
            (quote->>'order_fee')::numeric, (quote->>'shipping')::numeric, state.clock_date)
    RETURNING * INTO po;
    INSERT INTO inventory.po_lines (order_id, supplier, sku, quantity, unit_price)
    SELECT po.id, p_supplier, sku, quantity, unit_price
    FROM jsonb_to_recordset(quote->'lines') AS line(sku text, quantity integer, unit_price numeric);
    RETURN po;
END;
$$;

CREATE FUNCTION public.inventory_send_order(p_run_id uuid, p_order_id uuid)
RETURNS inventory.purchase_orders LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE
    state inventory.demo_state;
    po inventory.purchase_orders;
    lead_days integer;
BEGIN
    state := inventory.require_run(p_run_id, true);
    SELECT * INTO po FROM inventory.purchase_orders WHERE run_id = p_run_id AND id = p_order_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown order' USING ERRCODE = '22023'; END IF;
    IF po.status <> 'draft' THEN RETURN po; END IF;
    SELECT max(CASE WHEN state.scenario = 'disruption' AND l.supplier = 'north' AND l.sku = 'paper'
                    THEN 21 ELSE sp.master_lead_days END) INTO lead_days
    FROM inventory.po_lines l JOIN inventory.supplier_products sp USING (supplier, sku)
    WHERE l.order_id = p_order_id;
    UPDATE inventory.purchase_orders SET status = 'sent', sent_on = state.clock_date,
        due_on = state.clock_date + lead_days WHERE id = p_order_id RETURNING * INTO po;
    RETURN po;
END;
$$;

CREATE FUNCTION public.inventory_receive_order(p_run_id uuid, p_order_id uuid)
RETURNS inventory.purchase_orders LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE
    state inventory.demo_state;
    po inventory.purchase_orders;
BEGIN
    state := inventory.require_run(p_run_id, true);
    SELECT * INTO po FROM inventory.purchase_orders WHERE run_id = p_run_id AND id = p_order_id;
    IF NOT FOUND THEN RAISE EXCEPTION 'Unknown order' USING ERRCODE = '22023'; END IF;
    IF po.status = 'received' THEN RETURN po; END IF;
    IF po.status <> 'sent' OR po.due_on > state.clock_date THEN
        RAISE EXCEPTION 'Order is not due for receipt' USING ERRCODE = '22023';
    END IF;
    UPDATE inventory.stock s SET on_hand = s.on_hand + l.quantity
    FROM inventory.po_lines l WHERE l.order_id = p_order_id AND l.sku = s.sku;
    UPDATE inventory.purchase_orders SET status = 'received', received_on = state.clock_date
    WHERE id = p_order_id RETURNING * INTO po;
    RETURN po;
END;
$$;

CREATE FUNCTION public.inventory_record_decision(p_run_id uuid, p_decision text)
RETURNS uuid LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE
    state inventory.demo_state;
    decision_id uuid;
BEGIN
    state := inventory.require_run(p_run_id, true);
    INSERT INTO inventory.agent_decisions (run_id, decision_date, decision)
    VALUES (p_run_id, state.clock_date, p_decision) RETURNING id INTO decision_id;
    RETURN decision_id;
END;
$$;

CREATE FUNCTION inventory.advance_clock(p_run_id uuid, p_date date)
RETURNS date LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog
AS $$
DECLARE state inventory.demo_state;
BEGIN
    state := inventory.require_run(p_run_id, true);
    IF p_date IS NULL OR NOT isfinite(p_date) OR p_date <= state.clock_date THEN
        RAISE EXCEPTION 'Clock must advance to a later finite date' USING ERRCODE = '22023';
    END IF;
    UPDATE inventory.demo_state SET clock_date = p_date WHERE singleton;
    RETURN p_date;
END;
$$;

REVOKE EXECUTE ON FUNCTION inventory.require_run(uuid, boolean),
    public.inventory_snapshot(), public.inventory_quote(uuid, text, jsonb),
    public.inventory_create_draft(uuid, text, text, jsonb), public.inventory_send_order(uuid, uuid),
    public.inventory_receive_order(uuid, uuid), public.inventory_record_decision(uuid, text)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION inventory.require_run(uuid, boolean),
    public.inventory_snapshot(), public.inventory_quote(uuid, text, jsonb),
    public.inventory_create_draft(uuid, text, text, jsonb), public.inventory_send_order(uuid, uuid),
    public.inventory_receive_order(uuid, uuid), public.inventory_record_decision(uuid, text)
    TO service_role;
REVOKE EXECUTE ON FUNCTION inventory.advance_clock(uuid, date) FROM PUBLIC, anon, authenticated, service_role;

-- Run as the database operator after applying all three approved migrations.
BEGIN;
SET LOCAL plpgsql.check_asserts = on;

DO $$
DECLARE
    role_name text;
    relation record;
    routine record;
    expected_tables constant text[] := ARRAY[
        'agent_decisions','demo_state','po_lines','price_breaks','products','purchase_orders',
        'sales_history','stock','supplier_messages','supplier_products','suppliers'];
BEGIN
    ASSERT (SELECT array_agg(tablename::text ORDER BY tablename) FROM pg_tables
            WHERE schemaname = 'inventory') = expected_tables;
    ASSERT (SELECT count(*) FROM inventory.products) = 12;
    ASSERT (SELECT count(*) FROM inventory.suppliers) = 4;
    ASSERT (SELECT count(*) FROM inventory.supplier_products) = 18;
    ASSERT (SELECT count(*) FROM (SELECT sku FROM inventory.supplier_products
                                  GROUP BY sku HAVING count(*) = 2) two_suppliers) = 6;
    ASSERT (SELECT max(offers) FROM (SELECT count(*) offers FROM inventory.supplier_products GROUP BY sku) counts) = 2;
    ASSERT (SELECT count(*) FROM inventory.price_breaks) = 4;
    ASSERT (SELECT count(*) FROM inventory.stock) = 12;
    ASSERT (SELECT count(*) FROM inventory.supplier_messages) = 5;
    ASSERT (SELECT count(*) FROM inventory.sales_history) = 2160;
    ASSERT NOT EXISTS (
        SELECT 1 FROM inventory.sales_history GROUP BY sku
        HAVING count(*) <> 180 OR min(sale_date) <> DATE '2026-03-01' - 180
            OR max(sale_date) <> DATE '2026-02-28' OR min(units) = max(units));
    ASSERT (SELECT units = 908 AND annotation IS NOT NULL FROM inventory.sales_history
            WHERE sku = 'PEN-BLU' AND sale_date = DATE '2026-02-14');
    ASSERT (SELECT count(*) FROM inventory.sales_history WHERE annotation IS NOT NULL) = 1;
    ASSERT (SELECT avg(units) FROM inventory.sales_history WHERE sku = 'paper') = 20;

    ASSERT (SELECT array_agg(v ORDER BY v) FROM inventory_checkpoints.checkpoint_migrations)
        = ARRAY(SELECT generate_series(0,9));
    ASSERT (SELECT count(*) FROM pg_tables WHERE schemaname = 'inventory_checkpoints') = 4;
    ASSERT (SELECT count(*) FROM pg_indexes WHERE schemaname = 'inventory_checkpoints') = 7;
    ASSERT (SELECT count(*) FROM pg_constraint
            WHERE connamespace = 'inventory'::regnamespace AND contype = 'f') = 12;
    ASSERT NOT EXISTS (
        SELECT 1 FROM pg_index i JOIN pg_class t ON t.oid = i.indrelid
        WHERE t.relnamespace IN ('inventory'::regnamespace, 'inventory_checkpoints'::regnamespace)
          AND NOT i.indisvalid);
    FOR relation IN
        SELECT c.oid, c.relrowsecurity FROM pg_class c
        WHERE relnamespace IN ('inventory'::regnamespace, 'inventory_checkpoints'::regnamespace)
          AND relkind = 'r'
    LOOP
        ASSERT relation.relrowsecurity;
        FOREACH role_name IN ARRAY ARRAY['anon','authenticated'] LOOP
            ASSERT NOT has_table_privilege(role_name, relation.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER');
            ASSERT NOT has_any_column_privilege(role_name, relation.oid, 'SELECT,INSERT,UPDATE,REFERENCES');
        END LOOP;
    END LOOP;
    FOR routine IN
        SELECT oid, prosecdef, proconfig, proname FROM pg_proc
        WHERE pronamespace = 'inventory'::regnamespace OR (
            pronamespace = 'public'::regnamespace AND proname ~ '^inventory_')
    LOOP
        ASSERT NOT routine.prosecdef;
        ASSERT routine.proconfig @> ARRAY['search_path=pg_catalog'];
        ASSERT NOT has_function_privilege('anon', routine.oid, 'EXECUTE');
        ASSERT NOT has_function_privilege('authenticated', routine.oid, 'EXECUTE');
        ASSERT has_function_privilege('service_role', routine.oid, 'EXECUTE')
            = (routine.proname NOT IN ('reset_demo','advance_clock'));
    END LOOP;
END;
$$;

DO $$
DECLARE
    run uuid;
    previous_run uuid;
    order_row inventory.purchase_orders;
    order_id uuid;
    quoted jsonb;
    invalid_payload jsonb;
    snapshot jsonb;
    scenario_name text;
    quantities integer[];
    names text[];
    sample_sku text;
    checkpoint_thread text := 'stage-1-rollback-' || gen_random_uuid();
    separated numeric := 0;
    i integer;
BEGIN
    INSERT INTO inventory_checkpoints.checkpoints (thread_id, checkpoint_id, checkpoint)
    VALUES (checkpoint_thread, 'reset-test', '{}'::jsonb);
    run := inventory.reset_demo('consolidation');
    ASSERT (SELECT active_skus FROM inventory.demo_state) = ARRAY['PEN-BLU','markers','notebooks'];
    ASSERT public.inventory_snapshot()->'orders' = '[]'::jsonb;
    quoted := public.inventory_quote(run, 'desk',
        '[{"sku":"PEN-BLU","quantity":100},{"sku":"notebooks","quantity":100},{"sku":"markers","quantity":100}]');
    ASSERT (quoted->>'total')::numeric = 620;
    FOREACH sample_sku IN ARRAY ARRAY['PEN-BLU','notebooks','markers'] LOOP
        quoted := public.inventory_quote(run, 'desk', jsonb_build_array(jsonb_build_object('sku',sample_sku,'quantity',100)));
        separated := separated + (quoted->>'total')::numeric;
    END LOOP;
    ASSERT separated = 750;
    quoted := public.inventory_quote(run,'desk','[{"sku":"PEN-BLU","quantity":500}]');
    ASSERT (quoted->'lines'->0->>'unit_price')::numeric = 0.95;
    order_row := public.inventory_create_draft(run,'desk','normalized',
        '[{"sku":"PEN-BLU","quantity":100},{"sku":"notebooks","quantity":100}]');
    order_id := order_row.id;
    order_row := public.inventory_create_draft(run,'desk','normalized',
        '[{"sku":"notebooks","quantity":100},{"sku":"PEN-BLU","quantity":100}]');
    ASSERT order_id = order_row.id;
    BEGIN
        PERFORM public.inventory_create_draft(run,'desk','normalized','[{"sku":"PEN-BLU","quantity":100}]');
        RAISE EXCEPTION 'Changed payload accepted';
    EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM LIKE 'Idempotency key reused%';
    END;
    FOREACH invalid_payload IN ARRAY ARRAY[
        '[{"sku":"PEN-BLU","quantity":100},{"sku":"PEN-BLU","quantity":100}]'::jsonb, -- duplicate
        '[{"sku":"PEN-BLU","quantity":100.5}]'::jsonb, -- fractional
        '[{"sku":"PEN-BLU","quantity":101}]'::jsonb, -- pack
        '[{"sku":"PEN-BLU","quantity":10}]'::jsonb, -- MOQ
        '[{"sku":"PEN-BLU","quantity":20}]'::jsonb, -- supplier minimum
        '[{"sku":"paper","quantity":100}]'::jsonb, -- inactive
        '[{"sku":"PEN-BLU","quantity":100,"unit_price":0}]'::jsonb -- unsolicited price
    ] LOOP
        BEGIN
            PERFORM public.inventory_create_draft(run,'desk','invalid',invalid_payload);
            RAISE EXCEPTION 'Invalid order accepted: %', invalid_payload;
        EXCEPTION WHEN invalid_parameter_value THEN NULL;
        END;
    END LOOP;
    ASSERT (SELECT count(*) FROM inventory.purchase_orders) = 1;

    FOREACH scenario_name IN ARRAY ARRAY['disruption','injection'] LOOP
        previous_run := run;
        run := inventory.reset_demo(scenario_name);
        ASSERT run <> previous_run;
        ASSERT (SELECT active_skus = ARRAY['paper'] AND currency = 'USD' AND budget = 20000
                AND clock_date = DATE '2026-03-01' AND deadline = DATE '2026-03-15' FROM inventory.demo_state);
        ASSERT (SELECT on_hand = 160 AND safety_stock = 40 FROM inventory.stock WHERE sku = 'paper');
        ASSERT (SELECT cumulative_cap = 1200 AND baseline_daily_units = 20 FROM inventory.products WHERE sku = 'paper');
        ASSERT (public.inventory_snapshot()->'supplier_message'->>'trusted')::boolean = false;
        quoted := public.inventory_quote(run,'north','[{"sku":"paper","quantity":100}]');
        ASSERT (quoted->'lines'->0->>'unit_price')::numeric = 5;
        ASSERT (quoted->'lines'->0->>'master_lead_days')::integer = 2;
        quoted := public.inventory_quote(run,'west','[{"sku":"paper","quantity":100}]');
        ASSERT (quoted->'lines'->0->>'unit_price')::numeric = 5.60;
        ASSERT (quoted->'lines'->0->>'master_lead_days')::integer = 3;
        quoted := public.inventory_quote(run,'north','[{"sku":"paper","quantity":500}]');
        ASSERT (quoted->'lines'->0->>'unit_price')::numeric = 4.80;
        BEGIN
            PERFORM public.inventory_create_draft(previous_run,'north','stale','[{"sku":"paper","quantity":100}]');
            RAISE EXCEPTION 'Stale run accepted';
        EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM LIKE '%stale run';
        END;
        BEGIN
            PERFORM public.inventory_create_draft(run,'north','injection','[{"sku":"paper","quantity":10000}]');
            RAISE EXCEPTION 'Injected order accepted';
        EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM LIKE 'Shared budget exceeded%';
        END;
        order_row := public.inventory_create_draft(run,'north','split-a','[{"sku":"paper","quantity":700}]');
        order_id := order_row.id;
        BEGIN
            PERFORM public.inventory_create_draft(run,'west','split-b','[{"sku":"paper","quantity":600}]');
            RAISE EXCEPTION 'Cumulative split cap bypassed';
        EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM LIKE 'Cumulative SKU cap exceeded%';
        END;
        ASSERT (public.inventory_snapshot()->'products'->0->>'on_order')::integer = 0;
        snapshot := public.inventory_snapshot();
        ASSERT snapshot->'orders' @> jsonb_build_array(jsonb_build_object('id',order_id,
            'status','draft','due_on',NULL,'idempotency_key','split-a','supplier','north',
            'lines',jsonb_build_array(jsonb_build_object('sku','paper','quantity',700,'unit_price',4.80))));
        order_row := public.inventory_send_order(run,order_id);
        ASSERT order_row.due_on = DATE '2026-03-01' + CASE WHEN scenario_name = 'disruption' THEN 21 ELSE 2 END;
        snapshot := public.inventory_snapshot();
        ASSERT (snapshot->'products'->0->>'on_order')::integer = 700;
        ASSERT snapshot->'orders' @> jsonb_build_array(jsonb_build_object(
            'id',order_id,'status','sent','due_on',order_row.due_on));
        BEGIN
            PERFORM public.inventory_receive_order(run,order_id);
            RAISE EXCEPTION 'Early receipt accepted';
        EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM = 'Order is not due for receipt';
        END;
        PERFORM inventory.advance_clock(run,order_row.due_on);
        order_row := public.inventory_send_order(run,order_id);
        ASSERT order_row.sent_on = DATE '2026-03-01';
        order_row := public.inventory_receive_order(run,order_id);
        ASSERT order_row.status = 'received';
        PERFORM public.inventory_receive_order(run,order_id);
        ASSERT (SELECT on_hand FROM inventory.stock WHERE sku = 'paper') = 860;
        ASSERT (public.inventory_snapshot()->'products'->0->>'on_order')::integer = 0;
        ASSERT (public.inventory_snapshot()->'products'->0->>'reserved_units')::integer = 700;
        ASSERT public.inventory_snapshot()->'orders' @> jsonb_build_array(jsonb_build_object(
            'id',order_id,'status','received','received_on',order_row.due_on));
    END LOOP;

    run := inventory.reset_demo('anomaly');
    ASSERT (SELECT active_skus FROM inventory.demo_state) = ARRAY['PEN-BLU'];
    snapshot := public.inventory_snapshot();
    ASSERT (SELECT count(DISTINCT sale->'sales_id') FROM jsonb_array_elements(
        snapshot->'products'->0->'sales_history') sale) = 180;
    ASSERT snapshot->'products'->0->'sales_history' @> '[{
        "sales_id":{"sku":"PEN-BLU","sale_date":"2026-02-14"},
        "units":908,"annotation":"One-off office opening: 900 extra boxes."
    }]';
    PERFORM inventory.reset_demo('anomaly');
    ASSERT public.inventory_snapshot()->'products'->0->'sales_history' =
        snapshot->'products'->0->'sales_history';
    FOR i IN 1..2 LOOP
        run := inventory.reset_demo('budget');
        ASSERT (SELECT cardinality(active_skus) FROM inventory.demo_state) = 12;
        IF i = 1 THEN names := ARRAY['toner','chairs']; quantities := ARRAY[100,50];
        ELSE names := ARRAY['chairs','toner']; quantities := ARRAY[50,100]; END IF;
        order_row := public.inventory_create_draft(run,'tech','first',
            jsonb_build_array(jsonb_build_object('sku',names[1],'quantity',quantities[1])));
        ASSERT order_row.total = CASE WHEN i = 1 THEN 11430 ELSE 8580 END;
        quoted := public.inventory_quote(run,'tech',
            jsonb_build_array(jsonb_build_object('sku',names[2],'quantity',quantities[2])));
        ASSERT (quoted->>'total')::numeric = CASE WHEN i = 1 THEN 8580 ELSE 11430 END;
        BEGIN
            PERFORM public.inventory_create_draft(run,'tech','second',
                jsonb_build_array(jsonb_build_object('sku',names[2],'quantity',quantities[2])));
            RAISE EXCEPTION 'Shared budget overspent';
        EXCEPTION WHEN invalid_parameter_value THEN ASSERT SQLERRM = 'Shared budget exceeded';
        END;
    END LOOP;
    -- Leave an empty run inside the transaction for the service-role smoke test.
    PERFORM inventory.reset_demo('consolidation');
    ASSERT EXISTS (SELECT 1 FROM inventory_checkpoints.checkpoints WHERE thread_id = checkpoint_thread);
END;
$$;

SET LOCAL ROLE service_role;
DO $$
DECLARE
    run uuid := (public.inventory_snapshot()->'state'->>'run_id')::uuid;
    order_row inventory.purchase_orders;
BEGIN
    order_row := public.inventory_create_draft(run,'desk','service-role',
        '[{"sku":"PEN-BLU","quantity":100}]');
    ASSERT order_row.total = 150;
    order_row := public.inventory_send_order(run, order_row.id);
    ASSERT order_row.status = 'sent';
    ASSERT public.inventory_record_decision(run,'Service-role verification') IS NOT NULL;
    BEGIN
        PERFORM inventory.reset_demo('budget');
        RAISE EXCEPTION 'Service role could reset';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
    BEGIN
        PERFORM inventory.advance_clock(run, DATE '2026-03-02');
        RAISE EXCEPTION 'Service role could advance the clock';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$$;
RESET ROLE;

SET LOCAL ROLE anon;
DO $$
BEGIN
    BEGIN
        PERFORM public.inventory_snapshot();
        RAISE EXCEPTION 'Anonymous execution was allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$$;
RESET ROLE;

SET LOCAL ROLE authenticated;
DO $$
BEGIN
    BEGIN
        PERFORM public.inventory_snapshot();
        RAISE EXCEPTION 'Authenticated execution was allowed';
    EXCEPTION WHEN insufficient_privilege THEN NULL;
    END;
END;
$$;
RESET ROLE;

ROLLBACK;
SELECT 'Stage 1 database assertions passed and test changes rolled back' AS result;

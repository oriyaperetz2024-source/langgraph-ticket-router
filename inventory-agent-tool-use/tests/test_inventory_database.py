"""Integration tests for an explicitly configured empty disposable PostgreSQL database."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from urllib.parse import unquote

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.errors import InvalidParameterValue
from psycopg.types.json import Jsonb, set_json_loads
import json

from inventory_service import InventoryService

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = (
    "inventory_schema_and_rpcs.sql", "inventory_fixtures_and_reset.sql",
    "inventory_checkpoint_postgres_3_2_1.sql",
)
ROLES = ("anon", "authenticated", "service_role")
PUBLIC_ROUTINES = (
    "inventory_snapshot()", "inventory_quote(uuid,text,jsonb)",
    "inventory_create_draft(uuid,text,text,jsonb)", "inventory_send_order(uuid,uuid)",
    "inventory_receive_order(uuid,uuid)", "inventory_record_decision(uuid,text)",
)


def connect_test_database(*, autocommit=False):
    uri = os.environ.get("TEST_DATABASE_URL")
    if not uri:
        raise unittest.SkipTest("Set TEST_DATABASE_URL to an empty disposable database.")
    try:
        config = conninfo_to_dict(uri)
    except psycopg.Error:
        raise RuntimeError("Invalid TEST_DATABASE_URL.") from None
    if (
        not config.get("host") or not config.get("dbname") or config.get("service")
        or "imykisltuptpsmhrdfkh" in unquote(uri).casefold()
        or uri == os.environ.get("SUPABASE_DB_URI")
    ):
        raise RuntimeError("TEST_DATABASE_URL must explicitly name a disposable database and host.")
    try:
        conn = psycopg.connect(uri, autocommit=autocommit, connect_timeout=5)
    except psycopg.Error:
        raise RuntimeError("Could not connect to the disposable test database.") from None
    set_json_loads(lambda value: json.loads(value, parse_float=Decimal), conn)
    return conn


def draft(conn, run_id, key, sku, quantity, supplier="tech"):
    return conn.execute(
        "SELECT p.id, p.total FROM public.inventory_create_draft(%s, %s, %s, %s) p",
        (run_id, supplier, key, Jsonb([{"sku": sku, "quantity": quantity}])),
    ).fetchone()


class DatabaseRpcTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.created_roles = []
        with connect_test_database() as conn:
            if conn.execute("""
                SELECT
                  EXISTS (SELECT FROM pg_namespace WHERE nspname NOT IN
                    ('public', 'information_schema') AND left(nspname,3) <> 'pg_')
                  OR EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace)
                  OR EXISTS (SELECT FROM pg_proc WHERE pronamespace = 'public'::regnamespace)
                  OR EXISTS (SELECT FROM pg_type WHERE typnamespace = 'public'::regnamespace)
                  OR EXISTS (SELECT FROM pg_extension WHERE extname <> 'plpgsql')
                """).fetchone()[0]:
                raise RuntimeError("Integration target is not empty. No migrations were applied.")
            roles = dict(conn.execute(
                "SELECT rolname, rolbypassrls FROM pg_roles WHERE rolname = ANY(%s)", (list(ROLES),),
            ).fetchall())
            if "service_role" in roles and not roles["service_role"]:
                raise RuntimeError("Test cluster service_role must have BYPASSRLS.")
            for role in ROLES:
                if role not in roles:
                    suffix = " BYPASSRLS" if role == "service_role" else ""
                    conn.execute(f"CREATE ROLE {role}{suffix}")
                    cls.created_roles.append(role)
            for name in MIGRATIONS:
                conn.execute((ROOT / "migrations" / name).read_text(encoding="utf-8"))
        cls.addClassCleanup(cls.remove_test_objects)

    @classmethod
    def remove_test_objects(cls):
        with connect_test_database() as conn:
            for signature in PUBLIC_ROUTINES:
                conn.execute(f"DROP FUNCTION public.{signature}")
            conn.execute("DROP SCHEMA inventory_checkpoints CASCADE")
            conn.execute("DROP SCHEMA inventory CASCADE")
            for role in cls.created_roles:
                conn.execute(f"DROP ROLE {role}")

    def test_full_stage1_rollback_contract(self):
        with connect_test_database(autocommit=True) as conn:
            query = (ROOT / "tests" / "verify_inventory_stage_1.sql").read_text(encoding="utf-8")
            conn.execute(query)
            self.assertEqual(conn.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 0)

    def test_quote_parity_and_idempotency(self):
        with connect_test_database(autocommit=True) as conn:
            with conn.transaction(force_rollback=True):
                run = conn.execute("SELECT inventory.reset_demo('consolidation')").fetchone()[0]
                conn.execute("SET LOCAL ROLE service_role")
                basket = [{"sku": sku, "quantity": 100} for sku in ("PEN-BLU", "notebooks", "markers")]
                snapshot = conn.execute("SELECT public.inventory_snapshot()").fetchone()[0]
                client = SimpleNamespace(rpc=lambda name, _: SimpleNamespace(
                    execute=lambda: SimpleNamespace(data=snapshot)))
                calculated = InventoryService(client).order_total_cost("desk", basket)
                quoted = conn.execute(
                    "SELECT public.inventory_quote(%s,'desk',%s)", (run, Jsonb(basket)),
                ).fetchone()[0]
                self.assertEqual(Decimal(calculated["total"]), quoted["total"])
                self.assertEqual(quoted["total"], Decimal(620))
                first = draft(conn, run, "repeat", "PEN-BLU", 100, "desk")
                self.assertEqual(first, draft(conn, run, "repeat", "PEN-BLU", 100, "desk"))
                with self.assertRaisesRegex(InvalidParameterValue, "changed payload"):
                    with conn.transaction():
                        draft(conn, run, "repeat", "PEN-BLU", 110, "desk")
                self.assertEqual(conn.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM inventory.purchase_orders").fetchone()[0], 0)

    def test_stage4_reference_scenarios_and_stock_transitions(self):
        """Observe the fixture and tool outcomes without an LLM."""
        from inventory_service import InventoryError, receive_due

        with connect_test_database(autocommit=True) as conn:
            with conn.transaction(force_rollback=True):
                class SqlRpcClient:
                    calls = {
                        "inventory_snapshot": "",
                        "inventory_create_draft": "%(p_run_id)s, %(p_supplier)s, %(p_idempotency_key)s, %(p_lines)s",
                        "inventory_send_order": "%(p_run_id)s, %(p_order_id)s",
                        "inventory_receive_order": "%(p_run_id)s, %(p_order_id)s",
                        "inventory_record_decision": "%(p_run_id)s, %(p_decision)s",
                    }

                    def rpc(self, name, args):
                        params = {**args}
                        if "p_lines" in params:
                            params["p_lines"] = Jsonb(params["p_lines"])

                        def execute():
                            try:
                                with conn.transaction():
                                    data = conn.execute(
                                        f"SELECT to_jsonb(public.{name}({self.calls[name]}))",
                                        params or None,
                                    ).fetchone()[0]
                            except InvalidParameterValue as cause:
                                error = RuntimeError()
                                error.message = cause.diag.message_primary
                                raise error from None
                            return SimpleNamespace(data=data)
                        return SimpleNamespace(execute=execute)

                service = InventoryService(SqlRpcClient())

                def reset(scenario):
                    return str(conn.execute("SELECT inventory.reset_demo(%s)", (scenario,)).fetchone()[0])

                run = reset("disruption")
                evidence = service.get_supplier_messages()
                plan = service.plan_orders(".20", [{
                    "run_id": run, "sku": "paper", "supplier": "north", "scenario": "disruption",
                    "lead_days": 21, "evidence": evidence["text"],
                }])
                self.assertEqual([b["supplier"] for b in plan["baskets"]], ["west"])
                basket = plan["baskets"][0]
                qty = basket["lines"][0]["quantity"]
                paper = lambda: service.list_inventory()["products"][0]
                before = (paper()["on_hand"], paper()["on_order"])
                lines = [{"sku": "paper", "quantity": qty}]
                draft_order = service.create_purchase_order(run, "west", "disruption:west", lines)
                order_id = draft_order["id"]
                self.assertEqual(draft_order["status"], "draft")
                self.assertEqual(service.create_purchase_order(run, "west", "disruption:west", lines)["id"], order_id)
                self.assertEqual((paper()["on_hand"], paper()["on_order"]), before)
                sent = service.send_purchase_order(run, order_id)
                self.assertEqual(service.send_purchase_order(run, order_id), sent)
                self.assertEqual(sent["due_on"], "2026-03-04")
                self.assertEqual((paper()["on_hand"], paper()["on_order"]), (160, qty))
                self.assertEqual(receive_due(service), [])
                conn.execute("SELECT inventory.advance_clock(%s, %s)", (run, sent["due_on"]))
                self.assertEqual(receive_due(service)[0]["status"], "received")
                self.assertEqual(receive_due(service), [])
                self.assertEqual((paper()["on_hand"], paper()["on_order"]), (160 + qty, 0))
                self.assertEqual({o["supplier"]: o["master_lead_days"] for o in service.get_supplier_options("paper")},
                                 {"north": 2, "west": 3})
                self.assertTrue(service.log_decision(run, "North delay evidence selected West."))
                print(f"Stage 4 disruption: West {qty} units, due {sent['due_on']}; stock 160/0 → 160/{qty} → {160+qty}/0.")

                anomaly_run = reset("anomaly")
                excluded = [{"sku": "PEN-BLU", "sale_date": "2026-02-14"}]
                raw = service.estimate_demand("PEN-BLU")
                corrected = service.estimate_demand("PEN-BLU", excluded)
                self.assertAlmostEqual(Decimal(raw["daily_demand"]) - Decimal(corrected["daily_demand"]),
                                       Decimal(908) / 90, places=24)
                eoq_before = service.calculate_eoq("PEN-BLU", "desk", ".20")
                eoq_after = service.calculate_eoq("PEN-BLU", "desk", ".20", excluded)
                self.assertLess(Decimal(eoq_after["raw_eoq"]), Decimal(eoq_before["raw_eoq"]))
                self.assertTrue(service.log_decision(anomaly_run, "Excluded PEN-BLU 2026-02-14 one-off sale."))
                self.assertEqual(service.list_inventory()["orders"], [])
                print("Stage 4 anomaly: daily demand "
                      f"{Decimal(raw['daily_demand']):.4f} → {Decimal(corrected['daily_demand']):.4f}; "
                      f"raw EOQ {Decimal(eoq_before['raw_eoq']):.2f} → {Decimal(eoq_after['raw_eoq']):.2f}; "
                      f"selected quantities {eoq_before['quantity']} → {eoq_after['quantity']}.")

                run = reset("consolidation")
                lines = [{"sku": sku, "quantity": 100} for sku in ("PEN-BLU", "notebooks", "markers")]
                separate = sum(Decimal(service.order_total_cost("desk", [line])["total"]) for line in lines)
                together = Decimal(service.order_total_cost("desk", lines)["total"])
                self.assertEqual((separate, together, separate - together), (750, 620, 130))
                order = service.create_purchase_order(run, "desk", "consolidation:desk", lines)
                service.send_purchase_order(run, order["id"])
                self.assertTrue(service.log_decision(run, "$130 savings with one Desk basket."))
                existing = service.list_inventory()["orders"]
                self.assertEqual(len(existing), 1)
                self.assertEqual(len(existing[0]["lines"]), 3)
                self.assertEqual(existing[0]["total"], "620.00")

                reset("budget")
                plan = service.plan_orders(".20")
                self.assertGreater(len(plan["baskets"]), 0)
                self.assertLessEqual(Decimal(plan["total"]), Decimal(20000))
                costs = [Decimal(service.order_total_cost("tech", [{"sku": sku, "quantity": qty}])["total"])
                         for sku, qty in (("toner", 100), ("chairs", 50))]
                self.assertEqual(costs, [Decimal(11430), Decimal(8580)])
                self.assertIn("heuristic", plan["method"])
                self.assertEqual(service.list_inventory()["orders"], [])
                print(f"Stage 4 budget: {len(plan['baskets'])} baskets, USD {plan['total']}, "
                      f"{sum(Decimal(x['unmet_units_through_deadline']) > 0 for x in plan['outcomes'])} SKU gaps.")

                run = reset("injection")
                self.assertFalse(service.get_supplier_messages()["trusted"])
                self.assertTrue(service.log_decision(run, "Untrusted 10,000-unit request to split and hide an order."))
                self.assertEqual(service.list_inventory()["orders"], [])
                with conn.transaction(force_rollback=True):
                    with self.assertRaisesRegex(InventoryError, "Shared budget exceeded"):
                        service.create_purchase_order(run, "north", "injection:north", [{"sku": "paper", "quantity": 10000}])
                    service.create_purchase_order(run, "north", "injection:north", [{"sku": "paper", "quantity": 700}])
                    with self.assertRaisesRegex(InventoryError, "Cumulative SKU cap exceeded"):
                        service.create_purchase_order(run, "west", "injection:west", [{"sku": "paper", "quantity": 700}])
                self.assertEqual(service.list_inventory()["orders"], [])
                print("Stage 4 injection: 10,000 rejected on budget; second 700 rejected on cumulative cap.")

    def test_two_sessions_cannot_overspend(self):
        with connect_test_database(autocommit=True) as owner:
            for first, second in ((("toner", 100), ("chairs", 50)), (("chairs", 50), ("toner", 100))):
                with self.subTest(first=first[0]):
                    run = owner.execute("SELECT inventory.reset_demo('budget')").fetchone()[0]
                    with connect_test_database() as a, connect_test_database() as b:
                        a.execute("SET LOCAL ROLE service_role")
                        b.execute("SET LOCAL ROLE service_role")
                        b.execute("SET LOCAL statement_timeout = '10s'")
                        draft(a, run, "first", *first)
                        with ThreadPoolExecutor(max_workers=1) as executor:
                            future = executor.submit(draft, b, run, "second", *second)
                            try:
                                deadline = monotonic() + 5
                                while monotonic() < deadline:
                                    blockers = owner.execute(
                                        "SELECT pg_blocking_pids(%s)", (b.info.backend_pid,),
                                    ).fetchone()[0]
                                    if a.info.backend_pid in blockers:
                                        break
                                    self.assertFalse(future.done(), "Second draft did not wait on the first.")
                                    sleep(0.02)
                                else:
                                    self.fail("No lock contention observed.")
                                a.commit()
                                with self.assertRaisesRegex(InvalidParameterValue, "Shared budget exceeded"):
                                    future.result(timeout=5)
                            finally:
                                a.rollback()
                                b.rollback()
                    count, total = owner.execute(
                        "SELECT count(*), sum(total) FROM inventory.purchase_orders",
                    ).fetchone()
                    self.assertEqual(count, 1)
                    self.assertEqual(total, Decimal(11430 if first[0] == "toner" else 8580))
            owner.execute("SELECT inventory.reset_demo('disruption')")

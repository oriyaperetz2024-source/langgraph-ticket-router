from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from pydantic import ValidationError
from supabase import ClientOptions, create_client

from inventory_service import (
    InventoryError, InventoryService, _eoq, build_inventory_tools, receive_due, reset_scenario,
)

RUN = "00000000-0000-0000-0000-000000000001"
ORDER = "00000000-0000-0000-0000-000000000002"
CLOCK = date(2026, 3, 1)


def product(sku, demand=20, stock=160, safety=40, cap=1200, reserved=0):
    sales = []
    for offset in range(1, 91):
        day = (CLOCK - timedelta(days=offset)).isoformat()
        sales.append({"sale_date": day, "sales_id": {"sku": sku, "sale_date": day},
                      "units": demand, "annotation": None})
    return {"sku": sku, "on_hand": stock, "on_order": 0, "safety_stock": safety,
            "cumulative_cap": cap, "reserved_units": reserved, "sales_history": sales}


def offer(sku, supplier, price, lead=2, pack=10, moq=20, fee=20, shipping=30,
          threshold=600, minimum=50, breaks=()):
    return {"sku": sku, "supplier": supplier, "unit_price": price, "master_lead_days": lead,
            "pack": pack, "moq": moq, "order_fee": fee, "shipping_fee": shipping,
            "free_shipping_at": threshold, "minimum_merchandise": minimum,
            "price_breaks": [{"minimum_units": qty, "unit_price": price} for qty, price in breaks]}


def snapshot(products=None, offers=None):
    return {
        "state": {"run_id": RUN, "scenario": "disruption", "clock_date": "2026-03-01",
                  "deadline": "2026-03-15", "budget": 20000, "currency": "USD"},
        "reserved_budget": 0, "orders": [],
        "products": products if products is not None else [product("paper")],
        "offers": offers if offers is not None else [
            offer("paper", "north", 5, fee=15, shipping=25, threshold=500, minimum=100,
                  breaks=[(500, "4.80")]),
            offer("paper", "west", "5.60", lead=3, fee=15, shipping=35, threshold=700, minimum=100),
        ],
        "supplier_message": {"supplier": "north", "text": "Lead time is now 21 days.", "trusted": False},
    }


class FakeClient:
    def __init__(self, state):
        self.state = state
        self.calls = []
        self.error = None

    def rpc(self, name, payload):
        self.calls.append((name, payload))
        if self.error:
            raise self.error
        data = self.state if name == "inventory_snapshot" else {"id": ORDER, "total": 15}
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=deepcopy(data)))


def line(sku, quantity):
    return {"sku": sku, "quantity": quantity}


class InventoryServiceTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient(snapshot())
        self.service = InventoryService(self.client)

    def test_eoq_and_pack_discount_candidates(self):
        self.assertEqual(_eoq(Decimal(1000), Decimal(10), Decimal(2)), Decimal(100))
        result = self.service.calculate_eoq("paper", "north", "0.20")
        quantities = {row["quantity"]: row for row in result["candidates"]}
        self.assertEqual(quantities[500]["unit_price"], "4.80")
        self.assertTrue(all(q % 10 == 0 and q >= 20 for q in quantities))
        self.assertEqual(self.service.order_total_cost("north", [line("paper", 500)])["shipping"], "0.00")

    def test_rounding_at_minimum_and_shipping_threshold(self):
        self.client.state["offers"] = [offer("paper", "north", 3, pack=7, moq=10,
                                             minimum=50, threshold=100)]
        result = self.service.calculate_eoq("paper", "north", "0.20")
        by_quantity = {row["quantity"] for row in result["candidates"]}
        self.assertIn(21, by_quantity)
        self.assertIn(35, by_quantity)
        self.assertEqual(self.service.order_total_cost("north", [line("paper", 28)])["shipping"], "30.00")
        self.assertEqual(self.service.order_total_cost("north", [line("paper", 35)])["shipping"], "0.00")

    def test_demand_and_annotated_exclusions(self):
        row = product("PEN-BLU", demand=0)
        row["sales_history"] = [
            {"sale_date": "2026-02-14", "units": 908, "annotation": "one-off"},
            {"sale_date": "2026-02-15", "units": 2, "annotation": None},
            {"sale_date": "2025-11-30", "units": 900, "annotation": "outside"},
            {"sale_date": "2026-03-01", "units": 900, "annotation": "today"},
        ]
        self.client.state["products"] = [row]
        sales_id = {"sku": "PEN-BLU", "sale_date": "2026-02-14"}
        baseline = self.service.estimate_demand("PEN-BLU")
        excluded = self.service.estimate_demand("PEN-BLU", [sales_id, sales_id])
        self.assertEqual(Decimal(baseline["daily_demand"]), Decimal(910) / 90)
        self.assertEqual(Decimal(excluded["daily_demand"]), Decimal(2) / 90)
        self.assertEqual(Decimal(excluded["annual_demand"]), Decimal(2) / 90 * 365)
        self.assertEqual(excluded["window_start"], "2025-12-01")
        self.assertEqual(excluded["excluded_sales_ids"], [sales_id])
        for sku, day in [("paper", "2026-02-14"), ("PEN-BLU", "2026-02-15"),
                         ("PEN-BLU", "2025-11-30"), ("PEN-BLU", "2026-03-01")]:
            with self.subTest(sku=sku, day=day), self.assertRaises(InventoryError):
                self.service.estimate_demand("PEN-BLU", [{"sku": sku, "sale_date": day}])

    def test_zero_demand(self):
        self.client.state["products"][0] = product("paper", demand=0, stock=0)
        self.assertEqual(self.service.calculate_eoq("paper", "north", ".20")["quantity"], 0)
        self.assertIsNone(self.service.predict_stockout("paper")["first_stockout"])
        self.assertEqual(self.service.plan_orders(".20")["baskets"], [])

    def test_consolidation_and_invalid_quantities(self):
        skus = {"PEN-BLU": 1, "notebooks": 3, "markers": 2}
        self.client.state["offers"] = [offer(s, "desk", p) for s, p in skus.items()]
        lines = [line(sku, 100) for sku in skus]
        separate = sum(Decimal(self.service.order_total_cost("desk", [row])["total"]) for row in lines)
        self.assertEqual(separate, Decimal(750))
        self.assertEqual(self.service.order_total_cost("desk", lines)["total"], "620.00")
        for invalid in (True, 0, -10, "100", 100.5):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                self.service.order_total_cost("desk", [line("PEN-BLU", invalid)])
        for q in (10, 21):
            with self.assertRaises(InventoryError):
                self.service.order_total_cost("desk", [line("PEN-BLU", q)])
        with self.assertRaisesRegex(InventoryError, "minimum"):
            self.service.order_total_cost("desk", [line("PEN-BLU", 20)])
        with self.assertRaisesRegex(InventoryError, "Duplicate"):
            self.service.order_total_cost("desk", [lines[0], lines[0]])

    def test_scheduled_receipts_and_reorder_position(self):
        self.client.state["products"][0].update(on_hand=40, on_order=40)
        orders = self.client.state["orders"]
        orders.extend([
            {"status": "draft", "due_on": "2026-03-01", "lines": [line("paper", 200)]},
            {"status": "received", "due_on": "2026-03-01", "lines": [line("paper", 200)]},
            {"status": "sent", "due_on": "2026-03-03", "lines": [line("paper", 40)]},
        ])
        self.assertEqual(self.service.predict_stockout("paper")["first_stockout"], "2026-03-05")
        self.assertEqual(self.service.reorder_point("paper", "north"),
                         {"reorder_point": "80", "inventory_position": 80, "lead_days": 2})
        orders[-1]["due_on"] = "2026-02-28"
        self.assertEqual(self.service.predict_stockout("paper")["first_stockout"], "2026-03-05")
        orders[-1]["due_on"] = "2026-03-04"
        self.assertEqual(self.service.predict_stockout("paper")["first_stockout"], "2026-03-03")

    def test_disruption_switch_and_unavoidable_gap(self):
        self.assertEqual(self.service.plan_orders(".20")["baskets"][0]["supplier"], "north")
        override = {"run_id": RUN, "sku": "paper", "supplier": "north", "scenario": "disruption",
                    "lead_days": 21, "evidence": "Lead time is now 21 days."}
        plan = self.service.plan_orders(".20", [override])
        self.assertEqual(plan["baskets"][0]["supplier"], "west")
        self.assertEqual(self.service.get_supplier_options("paper")[0]["master_lead_days"], 2)
        self.client.state["products"][0]["on_hand"] = 0
        outcome = self.service.plan_orders(".20", [override])["outcomes"][0]
        self.assertEqual(outcome["unmet_units_before_receipt"], "60")
        self.assertEqual(outcome["first_stockout_with_plan"], "2026-03-01")
        with self.assertRaises(InventoryError):
            self.service.plan_orders(".20", [{**override, "run_id": ORDER}])

    def test_cap_and_budget_feasibility(self):
        self.client.state["products"][0]["reserved_units"] = 1150
        plan = self.service.plan_orders(".20")
        self.assertLessEqual(plan["baskets"][0]["lines"][0]["quantity"], 50)
        self.client.state["products"][0]["reserved_units"] = 1185
        self.assertEqual(self.service.plan_orders(".20")["baskets"], [])

        self.client.state = snapshot(
            [product("toner", demand=10, stock=0, safety=4, cap=200),
             product("chairs", demand=5, stock=0, safety=2, cap=100)],
            [offer("toner", "tech", 120, pack=5, moq=10, fee=30, shipping=60,
                   threshold=5000, minimum=150, breaks=[(100, 114)]),
             offer("chairs", "tech", 180, lead=5, pack=5, moq=10, fee=30, shipping=60,
                   threshold=5000, minimum=150, breaks=[(50, 171)])],
        )
        clean = self.service.plan_orders(".20")
        self.assertLessEqual(Decimal(clean["total"]), Decimal(20000))
        self.assertTrue(clean["baskets"])
        first = clean["baskets"][0]
        self.assertTrue(all(item["arrival_date"] == first["arrival_date"] for item in first["lines"]))
        self.client.state["reserved_budget"] = 19700
        self.assertLessEqual(Decimal(self.service.plan_orders(".20")["total"]), Decimal(300))

    def test_typed_tool_allowlist_and_rpc_payloads(self):
        tools = {tool.name: tool for tool in build_inventory_tools(self.service)}
        self.assertEqual(set(tools), {
            "list_inventory", "get_sales_history", "get_supplier_options", "get_supplier_messages",
            "estimate_demand", "calculate_eoq", "reorder_point", "predict_stockout", "order_total_cost",
            "plan_orders", "create_purchase_order", "send_purchase_order", "log_decision",
        })
        self.assertEqual(tools["get_sales_history"].invoke({"sku": "paper", "start_date": "2026-02-28"})[0]
                         ["sale_date"], "2026-02-28")
        payload = {"run_id": RUN, "supplier": "north", "idempotency_key": "draft-1",
                   "lines": [line("paper", 100)]}
        self.assertEqual(tools["create_purchase_order"].invoke(payload)["total"], "15.00")
        self.assertEqual(self.client.calls[-1], ("inventory_create_draft", {
            "p_run_id": RUN, "p_supplier": "north", "p_idempotency_key": "draft-1",
            "p_lines": [line("paper", 100)],
        }))
        tools["send_purchase_order"].invoke({"run_id": RUN, "order_id": ORDER})
        tools["log_decision"].invoke({"run_id": RUN, "decision": "Fixture checked."})
        self.assertEqual([name for name, _ in self.client.calls[-2:]],
                         ["inventory_send_order", "inventory_record_decision"])
        for extra in ("sql", "client_key", "budget_override", "quantity_cap_override"):
            with self.assertRaises(ValidationError) as error:
                tools["create_purchase_order"].invoke({**payload, extra: "private-value"})
            self.assertNotIn("private-value", str(error.exception))
        self.assertEqual(tools["estimate_demand"].invoke({"sku": "paper"})["daily_demand"], "20")

    def test_receipt_and_credential_safe_errors(self):
        self.client.state["orders"] = [
            {"id": "later", "status": "sent", "due_on": "2026-03-02"},
            {"id": "today", "status": "sent", "due_on": "2026-03-01"},
            {"id": "earlier", "status": "sent", "due_on": "2026-02-28"},
        ]
        self.assertEqual(len(receive_due(self.service)), 2)
        self.assertEqual([args["p_order_id"] for _, args in self.client.calls[1:]], ["earlier", "today"])
        self.client.error = RuntimeError("private credential")
        with self.assertRaisesRegex(InventoryError, "^inventory_snapshot failed.$"):
            self.service.list_inventory()
        self.client.error = RuntimeError()
        self.client.error.message = "Unknown or stale run"
        with self.assertRaisesRegex(InventoryError, "Unknown or stale run"):
            self.service.send_purchase_order(RUN, ORDER)

    def test_operator_reset_uses_parameterized_private_connection(self):
        with patch("inventory_service._setting", return_value="private-uri") as setting, patch("psycopg.connect") as connect:
            conn = connect.return_value.__enter__.return_value
            conn.execute.return_value.fetchone.return_value = (RUN,)
            self.assertEqual(reset_scenario("anomaly"), RUN)
            setting.assert_called_once_with("SUPABASE_DB_URI")
            conn.execute.assert_called_once_with("SELECT inventory.reset_demo(%s)", ("anomaly",))

    def test_pinned_supabase_client_rpc_wire_format(self):
        requests = []

        def server(request):
            requests.append((request.url.path, json.loads(request.content)))
            if request.url.path.endswith("/inventory_snapshot"):
                data = snapshot()
            elif request.url.path.endswith("/inventory_record_decision"):
                data = ORDER
            else:
                data = [{"id": ORDER, "total": 15}]
            return httpx.Response(200, json=data)

        with httpx.Client(transport=httpx.MockTransport(server)) as transport:
            client = create_client(
                "https://stage2-test.invalid", "local-test-placeholder",
                options=ClientOptions(httpx_client=transport),
            )
            service = InventoryService(client)
            self.assertEqual(service.list_inventory()["state"]["run_id"], RUN)
            self.assertEqual(service.create_purchase_order(RUN, "north", "wire", [line("paper", 100)])["id"], ORDER)
            self.assertEqual(service.log_decision(RUN, "Checked."), ORDER)
        self.assertEqual(requests, [
            ("/rest/v1/rpc/inventory_snapshot", {}),
            ("/rest/v1/rpc/inventory_create_draft", {
                "p_run_id": RUN, "p_supplier": "north", "p_idempotency_key": "wire",
                "p_lines": [line("paper", 100)],
            }),
            ("/rest/v1/rpc/inventory_record_decision", {"p_run_id": RUN, "p_decision": "Checked."}),
        ])

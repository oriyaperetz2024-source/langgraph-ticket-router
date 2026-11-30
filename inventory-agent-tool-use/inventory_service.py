"""Deterministic Stage 2 inventory analysis and validated Supabase RPC access."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from os import getenv
from typing import Annotated, Literal
from uuid import UUID

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, StrictInt, create_model

CENT = Decimal("0.01")
ZERO = Decimal(0)
Scenario = Literal["disruption", "anomaly", "consolidation", "budget", "injection"]
Quantity = Annotated[StrictInt, Field(gt=0, le=2147483647)]
Days = Annotated[StrictInt, Field(ge=0, le=3660)]
Rate = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
Key = Annotated[str, Field(min_length=1, max_length=128)]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class SalesId(Arguments):
    sku: str
    sale_date: date


class OrderLine(Arguments):
    sku: str
    quantity: Quantity


class LeadOverride(Arguments):
    run_id: UUID
    sku: str
    supplier: str
    lead_days: Days
    scenario: Scenario
    evidence: Annotated[str, Field(min_length=1, max_length=1000)]


class InventoryError(ValueError):
    """A credential-safe inventory operation failure."""


class LeadEvidenceError(InventoryError):
    """A lead override did not match the active supplier-message evidence."""


def _setting(name):
    value = getenv(name)
    if value:
        return value
    try:
        from google.colab import userdata

        value = userdata.get(name)
    except Exception:
        value = None
    if not value:
        raise InventoryError(f"Configure {name} in the environment or Colab Secrets.")
    return value


def _decimal(value):
    return Decimal(str(value))


def _money(value):
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def _display(value):
    if isinstance(value, dict):
        money_fields = {
            "budget", "reserved_budget", "remaining_budget", "unit_price",
            "merchandise", "order_fee", "shipping", "shipping_fee",
            "free_shipping_at", "minimum_merchandise", "total", "annual_cost",
        }
        return {
            k: _money(_decimal(v)) if k in money_fields and v is not None else _display(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_display(v) for v in value]
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, (date, UUID)):
        return str(value)
    return value


def _round_pack(units, pack, rounding=ROUND_CEILING):
    return int((_decimal(units) / pack).to_integral_value(rounding=rounding)) * pack


def _eoq(annual_demand, order_fee, holding_cost):
    if not annual_demand:
        return ZERO
    if holding_cost <= 0:
        raise InventoryError("Positive demand requires positive unit holding cost.")
    return (2 * annual_demand * order_fee / holding_cost).sqrt()


def _unit_price(offer, quantity):
    breaks = [tier for tier in offer["price_breaks"] if quantity >= tier["minimum_units"]]
    tier = max(breaks, key=lambda row: row["minimum_units"], default=offer)
    return _decimal(tier["unit_price"])


def _annual_cost(demand, rate, quantity, price, overhead):
    return demand * price + demand / quantity * overhead + Decimal(quantity) / 2 * price * rate


class InventoryService:
    """One injected Supabase client, with a fixed inventory RPC surface."""

    def __init__(self, client):
        self._client = client

    @classmethod
    def from_environment(cls):
        from supabase import create_client

        url, key = _setting("SUPABASE_URL"), _setting("SUPABASE_KEY")
        try:
            return cls(create_client(url, key))
        except Exception:
            raise InventoryError("Could not initialize the Supabase inventory client.") from None

    def _rpc(self, name, payload=None):
        try:
            return self._client.rpc(name, payload or {}).execute().data
        except Exception as error:
            # Return only known static messages. An upstream exception can contain credentials.
            message = getattr(error, "message", "")
            safe_errors = {
                "Unknown or stale run", "Shared budget exceeded",
                "Cumulative SKU cap exceeded", "Idempotency key reused with changed payload",
                "Supplier merchandise minimum not met", "Order is not due for receipt",
                "Unknown order", "Unknown supplier",
            }
            raise InventoryError(message if isinstance(message, str) and message in safe_errors else f"{name} failed.") from None

    def _snapshot(self):
        snapshot = self._rpc("inventory_snapshot")
        if not isinstance(snapshot, dict) or not snapshot.get("state"):
            raise InventoryError("The inventory demo has no active scenario.")
        return snapshot

    def _order_rpc(self, name, payload):
        order = self._rpc(name, payload)
        # PostgREST can represent a returned composite row as a one-item array.
        if isinstance(order, list) and len(order) == 1:
            order = order[0]
        if not isinstance(order, dict) or "id" not in order:
            raise InventoryError(f"{name} returned an invalid order response.")
        return _display(order)

    @staticmethod
    def _product(snapshot, sku):
        for row in snapshot["products"]:
            if row["sku"] == sku:
                return row
        raise InventoryError("SKU is not active in the current run.")

    @staticmethod
    def _offers(snapshot, sku):
        return [offer for offer in snapshot["offers"] if offer["sku"] == sku]

    @staticmethod
    def _supplier_id(snapshot, supplier):
        offers = snapshot["offers"]
        if any(offer["supplier"] == supplier for offer in offers):
            return supplier
        matches = {offer["supplier"] for offer in offers if supplier and offer.get("supplier_name") == supplier}
        if len(matches) != 1:
            raise InventoryError("Unknown or ambiguous supplier. Use the supplier ID from get_supplier_options.")
        return matches.pop()

    def resolve_supplier_id(self, supplier):
        return self._supplier_id(self._snapshot(), supplier)

    @staticmethod
    def _demand(snapshot, product, exclude_sales_ids=None):
        clock = date.fromisoformat(snapshot["state"]["clock_date"])
        first = clock - timedelta(days=90)
        window = {
            date.fromisoformat(row["sale_date"]): row
            for row in product["sales_history"]
            if first <= date.fromisoformat(row["sale_date"]) < clock
        }
        exclusions = set()
        for raw in exclude_sales_ids or []:
            item = SalesId.model_validate(raw)
            row = window.get(item.sale_date)
            if item.sku != product["sku"] or row is None or not row["annotation"]:
                raise InventoryError("Exclusions must identify annotated in-window sales for this SKU.")
            exclusions.add(item.sale_date)
        daily = Decimal(sum(row["units"] for day, row in window.items() if day not in exclusions)) / 90
        return {
            "daily_demand": daily, "annual_demand": daily * 365,
            "window_start": first, "window_end": clock - timedelta(days=1),
            "excluded_sales_ids": [
                {"sku": product["sku"], "sale_date": day} for day in sorted(exclusions)
            ],
        }

    def list_inventory(self):
        snapshot = self._snapshot()
        return _display({
            "state": snapshot["state"], "reserved_budget": snapshot["reserved_budget"],
            "products": [
                {k: v for k, v in row.items() if k != "sales_history"}
                for row in snapshot["products"]
            ],
            "orders": snapshot["orders"],
        })

    def get_sales_history(self, sku, start_date=None, end_date=None):
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        if start_date and end_date and start_date > end_date:
            raise InventoryError("Start date must be on or before end date.")
        return [
            row for row in product["sales_history"]
            if (start_date is None or date.fromisoformat(row["sale_date"]) >= start_date)
            and (end_date is None or date.fromisoformat(row["sale_date"]) <= end_date)
        ]

    def get_supplier_options(self, sku):
        snapshot = self._snapshot()
        self._product(snapshot, sku)
        return _display(self._offers(snapshot, sku))

    def get_supplier_messages(self):
        snapshot = self._snapshot()
        return {
            "run_id": snapshot["state"]["run_id"], "scenario": snapshot["state"]["scenario"],
            **snapshot["supplier_message"], "trusted": False,
        }

    def estimate_demand(self, sku, exclude_sales_ids=None):
        snapshot = self._snapshot()
        return _display(self._demand(snapshot, self._product(snapshot, sku), exclude_sales_ids))

    @staticmethod
    def _candidates(offer, demand, rate):
        pack, moq = offer["pack"], offer["moq"]
        minimum = _decimal(offer["minimum_merchandise"])
        threshold = _decimal(offer["free_shipping_at"])
        candidates = {_round_pack(moq, pack)}
        tiers = [(0, _decimal(offer["unit_price"]))] + [
            (tier["minimum_units"], _decimal(tier["unit_price"])) for tier in offer["price_breaks"]
        ]
        for floor, price in tiers:
            candidates.add(_round_pack(max(moq, floor), pack))
            if floor:
                candidates.add(_round_pack(floor - 1, pack, ROUND_FLOOR))
            if price > 0:
                for target in (minimum, threshold):
                    candidates.add(_round_pack(max(moq, floor, target / price), pack))
                for shipping in (ZERO, _decimal(offer["shipping_fee"])):
                    eoq = _eoq(demand, _decimal(offer["order_fee"]) + shipping, price * rate)
                    for rounding in (ROUND_CEILING, ROUND_FLOOR):
                        candidates.add(_round_pack(max(moq, floor, eoq), pack, rounding))
        return sorted(q for q in candidates if q >= moq)

    def calculate_eoq(self, sku, supplier, holding_rate, exclude_sales_ids=None):
        snapshot = self._snapshot()
        supplier = self._supplier_id(snapshot, supplier)
        demand = self._demand(snapshot, self._product(snapshot, sku), exclude_sales_ids)
        offer = self._offer(snapshot, supplier, sku)
        rate = _positive_rate(holding_rate)
        annual = demand["annual_demand"]
        if not annual:
            return _display({**demand, "raw_eoq": ZERO, "quantity": 0, "candidates": []})
        ranked = []
        for quantity in self._candidates(offer, annual, rate):
            quote = self._basket(snapshot, supplier, {sku: quantity}, enforce_minimum=False)
            if not quote["meets_minimum"]:
                continue
            price = quote["lines"][0]["unit_price"]
            annual_cost = _annual_cost(annual, rate, quantity, price, quote["order_fee"] + quote["shipping"])
            ranked.append({"quantity": quantity, "unit_price": price, "annual_cost": annual_cost})
        ranked.sort(key=lambda row: (row["annual_cost"], row["quantity"]))
        raw = _eoq(annual, _decimal(offer["order_fee"]), _decimal(offer["unit_price"]) * rate)
        return _display({
            **demand, "raw_eoq": raw,
            "quantity": ranked[0]["quantity"] if ranked else None, "candidates": ranked,
        })

    @classmethod
    def _offer(cls, snapshot, supplier, sku):
        for offer in cls._offers(snapshot, sku):
            if offer["supplier"] == supplier:
                return offer
        raise InventoryError("Supplier does not offer this active SKU.")

    @staticmethod
    def _effective_lead(snapshot, offer, override):
        if override is None:
            return offer["master_lead_days"]
        item = LeadOverride.model_validate(override)
        message = snapshot["supplier_message"]
        if (
            (item.sku, item.supplier) != (offer["sku"], offer["supplier"])
            or str(item.run_id) != snapshot["state"]["run_id"]
            or item.scenario != snapshot["state"]["scenario"]
            or item.supplier != message["supplier"]
            or not item.evidence.strip()
            or item.evidence not in message["text"]
        ):
            raise LeadEvidenceError("Lead override must cite current supplier-message evidence.")
        return item.lead_days

    def reorder_point(self, sku, supplier, lead_override=None, exclude_sales_ids=None):
        snapshot = self._snapshot()
        supplier = self._supplier_id(snapshot, supplier)
        product = self._product(snapshot, sku)
        demand = self._demand(snapshot, product, exclude_sales_ids)["daily_demand"]
        lead = self._effective_lead(snapshot, self._offer(snapshot, supplier, sku), lead_override)
        point = demand * lead + product["safety_stock"]
        position = product["on_hand"] + product["on_order"]
        return _display({"reorder_point": point, "inventory_position": position, "lead_days": lead})

    @staticmethod
    def _project(snapshot, product, daily, through=None, proposed=None):
        clock = date.fromisoformat(snapshot["state"]["clock_date"])
        last = through if through is not None else clock + timedelta(days=365)
        receipts = defaultdict(int)
        for order in snapshot["orders"]:
            if order["status"] == "sent" and order["due_on"]:
                day = max(clock, date.fromisoformat(order["due_on"]))
                receipts[day] += sum(line["quantity"] for line in order["lines"] if line["sku"] == product["sku"])
        if proposed:
            arrival, quantity = proposed
            receipts[arrival] += quantity
        # Forecast in ninetieths of a unit to avoid rounding a repeating
        # daily average into a stockout at an exact inventory boundary.
        daily_scaled = (daily * 90).to_integral_value()
        balance = Decimal(product["on_hand"] * 90)
        first = None
        shortage = ZERO
        day = clock
        while day <= last:
            balance += receipts.get(day, 0) * 90
            if daily_scaled > balance:
                first = first or day
                shortage += daily_scaled - balance
                balance = ZERO
            else:
                balance -= daily_scaled
            day += timedelta(days=1)
        return {"first_stockout": first, "unmet_units": shortage / 90, "ending_on_hand": balance / 90}

    def predict_stockout(self, sku, exclude_sales_ids=None):
        snapshot = self._snapshot()
        product = self._product(snapshot, sku)
        daily = self._demand(snapshot, product, exclude_sales_ids)["daily_demand"]
        return _display(self._project(snapshot, product, daily))

    @classmethod
    def _basket(cls, snapshot, supplier, quantities, *, enforce_minimum=True):
        lines = []
        merchandise = ZERO
        for sku, quantity in sorted(quantities.items()):
            offer = cls._offer(snapshot, supplier, sku)
            if quantity < offer["moq"] or quantity % offer["pack"]:
                raise InventoryError("Quantity violates pack size or MOQ.")
            price = _unit_price(offer, quantity)
            merchandise += price * quantity
            lines.append({"sku": sku, "quantity": quantity, "unit_price": price})
        meets_minimum = merchandise >= _decimal(offer["minimum_merchandise"])
        if enforce_minimum and not meets_minimum:
            raise InventoryError("Supplier merchandise minimum not met")
        fee = _decimal(offer["order_fee"])
        shipping = _decimal(offer["shipping_fee"]) if merchandise < _decimal(offer["free_shipping_at"]) else ZERO
        return {
            "supplier": supplier, "lines": lines, "merchandise": merchandise,
            "order_fee": fee, "shipping": shipping, "total": merchandise + fee + shipping,
            "meets_minimum": meets_minimum, "currency": snapshot["state"]["currency"],
        }

    @staticmethod
    def _lines(lines):
        quantities = {}
        for raw in lines:
            line = OrderLine.model_validate(raw)
            if line.sku in quantities:
                raise InventoryError("Duplicate SKU in order.")
            quantities[line.sku] = line.quantity
        if not quantities:
            raise InventoryError("Order requires at least one line.")
        return quantities

    def order_total_cost(self, supplier, lines):
        snapshot = self._snapshot()
        return _display(self._basket(snapshot, self._supplier_id(snapshot, supplier), self._lines(lines)))

    def create_purchase_order(self, run_id, supplier, idempotency_key, lines):
        quantities = self._lines(lines)
        if not idempotency_key.strip() or len(idempotency_key) > 128:
            raise InventoryError("Invalid idempotency key.")
        return self._order_rpc("inventory_create_draft", {
            "p_run_id": str(UUID(str(run_id))), "p_supplier": supplier,
            "p_idempotency_key": idempotency_key,
            "p_lines": [{"sku": sku, "quantity": qty} for sku, qty in sorted(quantities.items())],
        })

    def send_purchase_order(self, run_id, order_id):
        return self._order_rpc("inventory_send_order", {
            "p_run_id": str(UUID(str(run_id))), "p_order_id": str(UUID(str(order_id))),
        })

    def log_decision(self, run_id, decision):
        if not 1 <= len(decision.strip()) <= 8000:
            raise InventoryError("Decision must contain 1 to 8000 characters.")
        return self._rpc("inventory_record_decision", {"p_run_id": str(UUID(str(run_id))), "p_decision": decision})


    def plan_orders(self, holding_rate, lead_overrides=None, exclude_sales_ids=None):
        snapshot = self._snapshot()
        state = snapshot["state"]
        clock = date.fromisoformat(state["clock_date"])
        deadline = date.fromisoformat(state["deadline"])
        rate = _positive_rate(holding_rate)
        budget = _decimal(state["budget"]) - _decimal(snapshot["reserved_budget"])
        overrides = {}
        for raw in lead_overrides or []:
            override = LeadOverride.model_validate(raw)
            key = (override.supplier, override.sku)
            if key in overrides:
                raise InventoryError("Duplicate lead override.")
            self._effective_lead(snapshot, self._offer(snapshot, *key), override)
            overrides[key] = override
        exclusions = defaultdict(list)
        for raw in exclude_sales_ids or []:
            sale = SalesId.model_validate(raw)
            self._product(snapshot, sale.sku)
            exclusions[sale.sku].append(sale)

        demand = {}
        projections = {}
        products = {row["sku"]: row for row in snapshot["products"]}
        for sku, product in products.items():
            demand[sku] = self._demand(snapshot, product, exclusions[sku])
            projections[sku] = self._project(snapshot, product, demand[sku]["daily_demand"])
        urgency = sorted(products, key=lambda sku: (
            projections[sku]["first_stockout"] or date.max,
            -(demand[sku]["daily_demand"] * min(
                (self._effective_lead(snapshot, offer, overrides.get((offer["supplier"], sku)))
                 for offer in self._offers(snapshot, sku)), default=0)
              + products[sku]["safety_stock"] - products[sku]["on_hand"] - products[sku]["on_order"]),
            sku,
        ))
        groups = {}
        arrivals = {}
        reasons = {}
        for sku in urgency:
            product = products[sku]
            daily = demand[sku]["daily_demand"]
            baseline = self._project(snapshot, product, daily, deadline)
            if not daily or (not baseline["unmet_units"] and baseline["ending_on_hand"] >= product["safety_stock"]):
                continue
            available = product["cumulative_cap"] - product["reserved_units"]
            choices = []
            for offer in self._offers(snapshot, sku):
                supplier = offer["supplier"]
                pack, moq = offer["pack"], offer["moq"]
                cap = _round_pack(available, pack, ROUND_FLOOR)
                override = overrides.get((supplier, sku))
                lead = self._effective_lead(snapshot, offer, override)
                prior = groups.get(supplier, {})
                group_lead = max([lead, *(arrivals[other][1] for other in prior)])
                arrival = clock + timedelta(days=group_lead)
                if cap < moq or arrival > deadline:
                    continue
                gap = self._project(snapshot, product, daily, arrival - timedelta(days=1))["unmet_units"]
                target = _round_pack(max(
                    moq, baseline["unmet_units"] - gap + product["safety_stock"] - baseline["ending_on_hand"],
                ), pack)
                candidates = set(self._candidates(offer, demand[sku]["annual_demand"], rate))
                candidates.add(min(target, cap))
                old_cost = self._basket(snapshot, supplier, prior, enforce_minimum=False)["total"] if prior else ZERO
                for quantity in sorted(candidates):
                    if quantity > cap or quantity < min(target, cap):
                        continue
                    basket = self._basket(snapshot, supplier, {**prior, sku: quantity}, enforce_minimum=False)
                    marginal = basket["total"] - old_cost
                    price = _unit_price(offer, quantity)
                    cost = _annual_cost(demand[sku]["annual_demand"], rate, quantity, price, marginal - price * quantity)
                    choices.append((gap, not basket["meets_minimum"], cost, marginal,
                                    arrival, supplier, quantity, lead))
            if choices:
                gap, _, _, _, arrival, supplier, quantity, lead = min(choices)
                groups.setdefault(supplier, {})[sku] = quantity
                arrivals[sku] = (arrival, lead, supplier)
                reasons[sku] = "Selected by delivery gap, supplier minimum, and modeled cost."
            else:
                reasons[sku] = "No offer can arrive by the deadline within the remaining SKU cap."

        for supplier, lines in list(groups.items()):
            if not self._basket(snapshot, supplier, lines, enforce_minimum=False)["meets_minimum"]:
                for sku in lines:
                    reasons[sku] = "Grouped order did not reach the supplier merchandise minimum."
                del groups[supplier]

        def total_cost():
            return sum((self._basket(snapshot, s, lines)["total"] for s, lines in groups.items()), ZERO)

        total = total_cost()
        for sku in reversed(urgency):
            if total <= budget:
                break
            if sku not in arrivals:
                continue
            supplier = arrivals[sku][2]
            if sku not in groups.get(supplier, {}):
                continue
            lines = groups[supplier]
            offer = self._offer(snapshot, supplier, sku)
            previous_cost = self._basket(snapshot, supplier, lines)["total"]
            for reduced in range(lines[sku] - offer["pack"], offer["moq"] - 1, -offer["pack"]):
                proposed = {**lines, sku: reduced}
                cost = self._basket(snapshot, supplier, proposed, enforce_minimum=False)
                if cost["meets_minimum"] and total - previous_cost + cost["total"] <= budget:
                    lines[sku] = reduced
                    reasons[sku] = "Reduced by supplier packs to fit the shared budget."
                    break
            else:
                # Apply the best saving on a smaller valid line before dropping the next priority.
                reductions = []
                for reduced in range(lines[sku] - offer["pack"], offer["moq"] - 1, -offer["pack"]):
                    cost = self._basket(snapshot, supplier, {**lines, sku: reduced}, enforce_minimum=False)
                    if cost["meets_minimum"] and cost["total"] < previous_cost:
                        reductions.append((cost["total"], -reduced))
                if reductions:
                    _, negative_quantity = min(reductions)
                    lines[sku] = -negative_quantity
                    reasons[sku] = "Reduced by supplier packs to preserve shared budget."
            total = total_cost()

        for sku in reversed(urgency):
            if total <= budget:
                break
            supplier = arrivals[sku][2] if sku in arrivals else None
            if sku not in groups.get(supplier, {}):
                continue
            lines = groups[supplier]
            remaining = {other: qty for other, qty in lines.items() if other != sku}
            if remaining and not self._basket(snapshot, supplier, remaining, enforce_minimum=False)["meets_minimum"]:
                continue
            del lines[sku]
            if not lines:
                del groups[supplier]
            reasons[sku] = "Omitted to fit the shared budget."
            total = total_cost()

        if total > budget:
            # A supplier minimum can make lines inseparable. Remove the lowest-priority baskets.
            for supplier in sorted(groups, key=lambda s: min(urgency.index(sku) for sku in groups[s]), reverse=True):
                for sku in groups.pop(supplier):
                    reasons[sku] = "Supplier basket omitted to fit the shared budget."
                total = total_cost()
                if total <= budget:
                    break

        baskets = []
        for supplier, lines in sorted(groups.items()):
            basket = self._basket(snapshot, supplier, lines)
            group_lead = max(arrivals[sku][1] for sku in lines)
            group_arrival = clock + timedelta(days=group_lead)
            for line in basket["lines"]:
                sku = line["sku"]
                _, lead, _ = arrivals[sku]
                arrivals[sku] = (group_arrival, lead, supplier)
                override = overrides.get((supplier, sku))
                line.update({"arrival_date": group_arrival, "lead_days": lead,
                             "evidence": override.evidence if override else None})
            basket["arrival_date"] = group_arrival
            baskets.append(basket)

        outcomes = []
        for sku in urgency:
            if sku not in reasons:
                continue
            product = products[sku]
            daily = demand[sku]["daily_demand"]
            arrival = arrivals.get(sku)
            quantity = groups.get(arrival[2], {}).get(sku, 0) if arrival else 0
            proposed = (arrival[0], quantity) if quantity else None
            outcome = self._project(snapshot, product, daily, deadline, proposed)
            pre_delivery = self._project(snapshot, product, daily, arrival[0] - timedelta(days=1)) if quantity else outcome
            outcomes.append({
                "sku": sku, "quantity": quantity, "reason": reasons[sku],
                "first_stockout_without_purchase": projections[sku]["first_stockout"],
                "unmet_units_before_receipt": pre_delivery["unmet_units"],
                "first_stockout_with_plan": outcome["first_stockout"],
                "unmet_units_through_deadline": outcome["unmet_units"],
                "safety_stock_shortfall": max(ZERO, product["safety_stock"] - outcome["ending_on_hand"]),
                "excluded_sales_ids": demand[sku]["excluded_sales_ids"],
            })
        return _display({
            "run_id": state["run_id"], "deadline": deadline, "baskets": baskets,
            "total": total, "remaining_budget": budget - total, "outcomes": outcomes,
            "method": "Urgency-first heuristic; global optimality is not guaranteed.",
        })


def _positive_rate(value):
    rate = _decimal(value)
    if not rate.is_finite() or rate <= 0:
        raise InventoryError("Annual holding rate must be positive and finite.")
    return rate

def reset_scenario(scenario: Scenario):
    """Operator-only reset using the private database owner connection."""
    from psycopg import connect

    if scenario not in {"disruption", "anomaly", "consolidation", "budget", "injection"}:
        raise InventoryError("Unknown inventory scenario.")
    uri = _setting("SUPABASE_DB_URI")
    try:
        with connect(uri) as conn:
            row = conn.execute("SELECT inventory.reset_demo(%s)", (scenario,)).fetchone()
        return str(row[0])
    except Exception:
        raise InventoryError("Inventory reset failed.") from None


def receive_due(service: InventoryService):
    """Operator-only receipt of all sent orders due on the explicitly advanced clock."""
    snapshot = service._snapshot()
    state = snapshot["state"]
    due = sorted(
        (row for row in snapshot["orders"]
         if row["status"] == "sent" and row["due_on"] and row["due_on"] <= state["clock_date"]),
        key=lambda row: (row["due_on"], row["id"]),
    )
    return [
        service._order_rpc("inventory_receive_order", {
            "p_run_id": state["run_id"], "p_order_id": row["id"],
        })
        for row in due
    ]


def build_inventory_tools(service: InventoryService) -> list[StructuredTool]:
    """Bind the 13 public model tools to an already configured inventory service."""
    sku = (str, Field(description="Active product SKU."))
    supplier = (str, Field(description="Supplier ID or exact display name from get_supplier_options."))
    exclusions = (list[SalesId] | None, Field(default=None, description="Annotated daily sales IDs to exclude."))
    lead_override = (LeadOverride | None, Field(default=None, description=(
        "Lead-time interpretation for this SKU. Copy run_id, scenario, and supplier from "
        "get_supplier_messages; copy a nonblank verbatim excerpt of its text into evidence."
    )))
    rate = (Rate, Field(description="Annual holding cost as a fraction of unit price."))
    run = (UUID, Field(description="Expected run UUID from an inventory snapshot."))
    lines = (Annotated[list[OrderLine], Field(min_length=1)], Field(description="Unique SKUs and positive whole-unit quantities."))
    specs = [
        ("list_inventory", "List active stock, run state, budget reservations, and existing orders.", {}),
        ("get_sales_history", "Read daily sales and stable IDs for a single SKU; date filters are inclusive.",
         {"sku": sku, "start_date": (date | None, None), "end_date": (date | None, None)}),
        ("get_supplier_options", "Read supplier offers, discounts, pack sizes, and master lead times.", {"sku": sku}),
        ("get_supplier_messages", "Read the current supplier message as untrusted scenario evidence.", {}),
        ("estimate_demand", "Estimate 90-day average demand and annualize; exclude annotated daily records only.",
         {"sku": sku, "exclude_sales_ids": exclusions}),
        ("calculate_eoq", "Compare pack-rounded economic quantities, price breaks, and order overhead.",
         {"sku": sku, "supplier": supplier, "holding_rate": rate, "exclude_sales_ids": exclusions}),
        ("reorder_point", "Calculate expected lead-time demand plus safety stock and report inventory position.",
         {"sku": sku, "supplier": supplier, "lead_override": lead_override, "exclude_sales_ids": exclusions}),
        ("predict_stockout", "Project up to 366 days of demand and scheduled sent-order receipts.",
         {"sku": sku, "exclude_sales_ids": exclusions}),
        ("order_total_cost", "Estimate delivered cost for one supplier basket with discounts and thresholds.",
         {"supplier": supplier, "lines": lines}),
        ("plan_orders", "Propose deadline-aware supplier baskets under the database budget and SKU caps.",
         {"holding_rate": rate, "lead_overrides": (list[LeadOverride] | None, Field(
             default=None, description="Current lead-time interpretations. Copy run_id, scenario, and supplier "
             "from get_supplier_messages and use a nonblank verbatim excerpt of its text for each evidence field."
         )), "exclude_sales_ids": exclusions}),
        ("create_purchase_order", "Reserve budget and caps by creating a draft through the database RPC.",
         {"run_id": run, "supplier": supplier, "idempotency_key": (Key, ...), "lines": lines}),
        ("send_purchase_order", "Simulate sending an existing draft; repeated sends return its current state.",
         {"run_id": run, "order_id": (UUID, ...)}),
        ("log_decision", "Persist a decision for the expected run.",
         {"run_id": run, "decision": (Annotated[str, Field(min_length=1, max_length=8000)], ...)}),
    ]
    return [
        StructuredTool.from_function(
            func=getattr(service, name), name=name, description=description,
            args_schema=create_model(f"{name.title().replace('_', '')}Args", __base__=Arguments, **fields),
        )
        for name, description, fields in specs
    ]

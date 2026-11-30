# Stage 2 Python inventory tools

Use Python 3.12 and install the pins from `requirements-stage-2.txt`. The repository module exposes `InventoryService.from_environment()` and `build_inventory_tools(service)`. The latter returns exactly 13 typed tools. Configure `SUPABASE_URL` and the authorized `SUPABASE_KEY` through the environment or Colab Secrets. The service uses the existing Stage 1 RPCs. Obtain the current run UUID with `list_inventory` before drafting, sending, or recording decisions. Reuse the same idempotency key and payload when retrying a draft.

The separate operator utilities are `reset_scenario(scenario)` and `receive_due(service)`. Set `SUPABASE_DB_URI` only for the reset operator. Clock advancement is a separate Stage 1 owner operation. `receive_due` reads the current clock and receives eligible sent orders in due-date order. If a batch is interrupted, call it again to process the remaining orders.

## Analysis assumptions

Demand uses the 90 calendar days before the simulated date. Missing days contribute zero. Excluding an annotated daily aggregate also removes its ordinary sales, and the denominator remains 90. Money is displayed to two decimal places.

A stockout is the first day on which available units cannot meet projected demand after applying that day's scheduled receipts. Past-due sent lines are available for receipt on the current simulated date. Unmet demand is counted on the day it occurs and does not become backlog. Purchase proposals report any gap through the deadline. A grouped basket uses the longest effective lead time among its lines.

Lead overrides require the current run UUID, scenario, supplier, SKU, lead days, and a verbatim excerpt from that run's supplier message. The caller interprets the excerpt. Supplier master data stays authoritative for the master lead time, and the Stage 1 send RPC owns the actual simulated due date. Planned dates are analysis estimates. The urgency-first planner is a heuristic, with no global-optimality guarantee. It is read-only, and its proposed quantities and budget can become stale before a draft is submitted.

## Verification

Run `python -m unittest discover -s tests -v`. Database tests run only when `TEST_DATABASE_URL` explicitly names an empty disposable PostgreSQL database, using an account that can apply the migrations and create the test roles when needed. The suite rejects the selected project and nonempty databases. It installs the saved Stage 1 migrations only in the test target and removes the test objects afterward.

The complete run passed all 15 tests on Python 3.12.14, including 12 unit tests and three PostgreSQL integration tests on a newly initialized local PostgreSQL 17.12 instance. The tests verified mock Supabase SDK HTTP payloads, SQL/Python basket cost parity, rollback, idempotency, and lock contention in both budget submission orders. All direct dependency pins are in `requirements-stage-2.txt`.

The tests exercised Supabase HTTP traffic through a mock transport and PostgreSQL RPCs through the disposable database. Live Supabase HTTP and operator connection authentication were outside this test run. No existing Supabase project was used.

# Stage 1 migration review

Target project: **club-chatbot** (`imykisltuptpsmhrdfkh`). Before Migration 1, preflight found PostgreSQL 17.12, empty Supabase migration history, no matching public RPC names, and neither target schema. The existing public checkpoint tables are outside deployment and reset scope.

| Order | Local migration | Supabase migration version |
| --- | --- | --- |
| 1 | [inventory_schema_and_rpcs.sql](migrations/inventory_schema_and_rpcs.sql) | `20261129140816` |
| 2 | [inventory_fixtures_and_reset.sql](migrations/inventory_fixtures_and_reset.sql) | `20261129141118` |
| 3 | [inventory_checkpoint_postgres_3_2_1.sql](migrations/inventory_checkpoint_postgres_3_2_1.sql) | `20261129142018` |

Review each full SQL file before applying it. Apply approved files in order using Supabase `apply_migration` and replace the corresponding pending status with the confirmed Supabase migration version. If the apply response omits the version, use migration history to confirm it.

## Migration 1 deployment verification

Supabase `apply_migration` reported success. Migration history confirmed version `20261129140816`. The live project has 11 inventory tables with RLS, 12 foreign keys, six public security-invoker RPCs, and two private inventory routines. Anonymous and authenticated users have no inventory schema, table, or routine access. The service role can execute all six RPCs, has the approved table and column privileges, and cannot execute `inventory.advance_clock`. The routine owner is `postgres`.

The Supabase security advisor reported the informational `rls_enabled_no_policy` finding. The inventory schema intentionally grants no access through RLS policies.

The four existing public checkpoint tables had matching definitions, indexes, constraints, privileges, row counts, and data fingerprints before and after deployment.

## Migration 2 deployment verification

Supabase `apply_migration` reported success. Migration history confirmed version `20261129141118`. The live fixtures contain 12 products, four suppliers, 18 offers with six dual-sourced SKUs, five supplier messages, and 2,160 sales covering 180 days per SKU from September 2, 2025 through February 28, 2026. The annotated February 14 `PEN-BLU` record has 908 boxes, including 900 extra boxes. Initial stock and safety stock match the seed for all 12 SKUs.

The inventory-only assertions passed in a rollback transaction on the selected project. They exercised all five scenario scopes, fresh run UUIDs, stale-run rejection, repeat-safe order handling, reset and receipt behavior, the paper cap, pricing and discounts, and the shared $20,000 budget. The four existing public checkpoint tables matched the pre-deployment metadata, counts, and data fingerprints.

## Migration 3 and final live verification

Supabase `apply_migration` reported success for only the approved checkpoint migration. Migration history confirmed version `20261129142018`. The live `inventory_checkpoints` schema contains `checkpoints`, `checkpoint_blobs`, `checkpoint_writes`, and `checkpoint_migrations`, with ledger versions 0–9. All seven indexes were valid and ready, including four primary-key indexes and three thread ID indexes. The inventory schema has 22 indexes. RLS is active on all 15 demo tables. Anonymous, authenticated, and service roles have no checkpoint schema or table access.

The full SQL suite passed on the selected project in a rollback transaction. It checked fixture counts and history, the annotated sale and stable sales IDs, stock and caps, all scenario scopes and resets, exact prices and fees, budget and split-order enforcement, duplicate and fractional lines, packs and MOQs, supplier minimums, changed idempotency payloads, simulated send and receipt, order reads, foreign keys, indexes, RLS, and API role permissions. The original disruption state and fixtures matched the pre-test baseline. Orders, lines, decisions, checkpoints, blobs, and writes remained empty after rollback. The four existing public checkpoint tables had matching definitions, grants, row counts, and data fingerprints before and after deployment and testing.

The live security advisor returned 15 informational instances of [RLS enabled without policies](https://supabase.com/docs/guides/database/database-linter?lint=0008_rls_enabled_no_policy), one per demo table. This matches the intended access model. The scan returned no warnings or errors.

The live database confirmed that the checkpoint owner (`postgres`) has login, database connect, schema usage, and checkpoint DML privileges, with server SSL enabled. A live SQL test run as that owner resolved unqualified checkpoint names using `inventory_checkpoints` as the search path, wrote and read a checkpoint, blob, and pending write, and rolled back. The pinned saver itself passed the round-trip test on isolated native PostgreSQL 17.12. The live client-side connection through `SUPABASE_DB_URI` remains unverified because that secret was unavailable in the execution environment. The live SQL test used Supabase MCP and verified database-side readiness.

## Checkpoint version

The checkpoint migration freezes versions 0–9 from the published `langgraph-checkpoint-postgres==3.2.1` wheel. Wheel SHA-256: `77163c33d76c4f4da0362e544ea19350e1acbfd7f612c4152d207af82501aa91`. The runtime smoke test used Python 3.12, `langgraph-checkpoint==4.3.2`, `orjson==3.13.0`, `psycopg[binary]==3.3.2`, and `psycopg-pool==3.3.3`.

The 10 statements were compared directly with the wheel. Deployment qualifies names with `inventory_checkpoints` and builds the three indexes without `CONCURRENTLY` inside the migration transaction. The final table and index definitions match the upstream migration list. A database connection for the later saver must use `inventory_checkpoints` as its application search path. Later-stage configuration names are `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_DB_URI`, `OPENAI_API_KEY`, and `OPENAI_MODEL`.

## Read and operator interfaces

`inventory_snapshot()` exposes `sales_id` as the JSON object `{sku, sale_date}`, matching the sales table's composite primary key. For example, the annotated record is `{"sku":"PEN-BLU","sale_date":"2026-02-14"}`. The same fixture keeps its ID across resets. The snapshot also includes the current run's draft, sent, and received orders with IDs, idempotency keys, supplier, dates, totals, and priced lines. Use the `sent` rows and their `due_on` dates to schedule inbound stock.

The future notebook operator can use a private direct PostgreSQL connection from the `SUPABASE_DB_URI` secret, authenticated as the migration owner. Run `SELECT inventory.reset_demo(%s)` with a bound scenario argument, or `SELECT inventory.advance_clock(%s, %s)` with the expected run UUID and date as bound arguments. Commit the operation and close the connection. Keep this owner connection, its URI, and both operator functions out of the model-facing tools, prompts, and outputs. The service-role key remains confined to the public RPC client and cannot execute either operator function.

## Verification

All three revised migrations and [the rollback assertions](tests/verify_inventory_stage_1.sql) passed on an isolated native PostgreSQL 17.12 server. The checks covered fixtures, stable sales IDs, order lines and receipt dates, order validation and lifecycle, privileges under the three API roles, the frozen checkpoint ledger, and reset behavior. The SQL assertions restored the initial demo state and an empty purchase order table on rollback. An existing `public.checkpoints` sentinel row survived all tests.

The pinned `PostgresSaver` wrote and retrieved a checkpoint, channel blob, and pending write with strict deserialization enabled and a search path restricted to `inventory_checkpoints`. The smoke test used the frozen ledger and rolled back the writes.

Two independent service-role sessions tested competing Tech drafts for 100 toner units ($11,430) and 50 chairs ($8,580). In both submission orders at `READ COMMITTED`, PostgreSQL reported that the second session was blocked by the first. After the first committed, the second received `Shared budget exceeded`. At `REPEATABLE READ`, the waiting transaction with an earlier snapshot failed serialization. Only the first draft persisted in each case.

The two-session contention test ran on isolated PostgreSQL. The deployed project passed the rollback-scoped order and budget assertions.

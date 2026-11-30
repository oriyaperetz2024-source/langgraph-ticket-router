# Stage 3 notebook review

The standalone notebook is [stage_3_inventory_agent.ipynb](stage_3_inventory_agent.ipynb). Its first code cell installs the package pins. The remaining cells include the Stage 2 tools and calculations, the explicit LangGraph, and all five scenarios. Setup and connection use the selected `club-chatbot` project. The notebook does not need repository source files at runtime.

## Run one scenario

1. In Colab Secrets, set `OPENAI_API_KEY`, `OPENAI_MODEL`, `SUPABASE_URL`, `SUPABASE_KEY`, and `SUPABASE_DB_URI` and grant this notebook access. Use the selected project's SSL session-pooler URI on port 5432 with the database owner account needed by the operator cells.
2. Run the setup and connection cells. The connection cell probes whether the configured model can call a tool, validates the inventory RPC, and checks the pre-applied checkpoint ledger.
3. Select one scenario and enable its reset, initial turn, and outcome cells in order. Only the disruption prompt requests simulated replenishment. The other four prompts are analysis turns. Save the displayed thread ID.
4. To continue after a restart, run setup and connection, select the same active scenario, and enter the saved thread ID. Leave reset disabled and use the follow-up cell. If a turn stops with unfinished work, inspect existing orders before starting a fresh thread for that run.
5. Use the separate clock and receipt cells only when you want to advance the simulation. Close both connections when finished.

## Developer verification

Run `python build_stage_3_notebook.py` to regenerate the notebook or add `--check` to compare it with its Python sources. Run `python -m unittest discover -s tests -v` after installing the notebook's pinned runtime dependencies and `nbformat==5.10.4` for structural verification. PostgreSQL tests require an explicit, empty disposable `TEST_DATABASE_URL`.

All 18 tests passed on Python 3.12.14 using a disposable native PostgreSQL 17.12 instance. Verification covered notebook structure, syntax, reproducibility, cleared outputs, and execution of the inline application in an isolated process that rejects repository imports. The scripted graph demonstrated tool traces, analysis-only order blocking, authorized simulated replenishment, stable idempotency keys, cap enforcement, and reconciliation after a lost write response. The PostgreSQL test closed the graph connection, reopened a new connection, restored the same thread with its tool results, continued the conversation, checked thread isolation, and rejected a changed ledger. Stage 2 regressions passed with the same disposable database.

No live model calls or Supabase connections were made during verification. Live Colab **Run all**, tool calling with the configured model, pooler authentication, and the five live scenario outcomes remain to be checked in the notebook.

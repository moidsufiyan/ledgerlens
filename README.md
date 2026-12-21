# LedgerLens

**Live API Docs (Swagger UI):** https://ledgerlens-41wv.onrender.com/docs *(free tier may take ~60s to wake on first request)*

**Read-only FinOps & billing anomaly investigation agent built with LangGraph, FastMCP, FastAPI SSE, and Neon PostgreSQL.**

![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-SSE-009688?logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-Cyclic%20%2B%20HITL-1C3C3C)
![FastMCP](https://img.shields.io/badge/FastMCP-Read--Only%20SQL-4B32C3)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-Neon-4169E1?logo=postgresql&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?logo=docker&logoColor=white)
![Pytest](https://img.shields.io/badge/Pytest-19%20Tests%20%2B%2025%20Evals-0A9EDC?logo=pytest&logoColor=white)
[![CI](https://github.com/moidsufiyan/ledgerlens/actions/workflows/ci.yaml/badge.svg)](https://github.com/moidsufiyan/ledgerlens/actions/workflows/ci.yaml)

## Architecture

```mermaid
flowchart LR
    Client["Client / Reviewer"] -->|"POST /investigate, /stream, /approve"| API["FastAPI + SSE (app/main.py)"]
    API -->|"ainvoke / astream / Command(resume)"| Graph["LangGraph Cyclic State Machine (app/graph/)"]
    Graph <-->|"Checkpoints (public schema)"| Saver["AsyncPostgresSaver"]
    Graph -->|"In-process FastMCP Client"| MCP["FastMCP Read-Only Server (app/mcp_server/)"]
    MCP -->|"sql_guard.py -> psycopg (DATABASE_URL_READONLY)"| DB[("Neon PostgreSQL\nledger_readonly\nanalytics.*")]
```

1. **FastAPI + SSE (`app/main.py`)** exposes `/health`, `/investigate`, `/investigate/stream` (Server-Sent Events for live `node_update`, `interrupt`, and `complete` events), `/investigate/{thread_id}`, and `/investigate/{thread_id}/approve`.
2. **LangGraph Cyclic State Machine (`app/graph/`)** orchestrates `discover_schema -> plan_and_query -> reflect_or_retry`, loops back on SQL errors, pauses at `hitl_gate` when impact meets `alert_threshold_usd`, and persists per-`thread_id` state in `AsyncPostgresSaver`.
3. **FastMCP Read-Only Server (`app/mcp_server/`)** exposes `list_tables`, `describe_table`, and `run_readonly_sql` with MCP `readOnlyHint: True` annotations and executes queries in worker threads (`asyncio.to_thread`) using `DATABASE_URL_READONLY`.

## Defense-in-Depth Security & Governance

- **Python SQL Guard (`app/mcp_server/sql_guard.py`):** Strips whitespace and a single trailing semicolon; rejects empty queries, stacked statements (`;`), SQL comments (`--`, `/*`), dollar-quoting, non-`SELECT`/`WITH` starts, and write/DDL/admin keywords (`INSERT`, `UPDATE`, `DELETE`, `DROP`, `ALTER`, `TRUNCATE`, `CREATE`, `GRANT`, `REVOKE`, `COPY`, `EXECUTE`, `CALL`, `SET`); and enforces a `max_rows + 1` cap to detect truncation at 200 rows.
- **PostgreSQL Least-Privilege Role (`db/init.sql`):** All agent SQL runs exclusively under `ledger_readonly` (`SELECT` only on `analytics.*`, `CREATE` revoked on `public`, `statement_timeout = '5s'`). `DATABASE_URL_ADMIN` is reserved strictly for schema initialization, seeding, and LangGraph's `public` checkpoint tables.
- **Bounded Retry Cap (`max_retries = 2`):** `reflect_or_retry` increments `retry_count` on unresolved errors and stops at `max_retries = 2`, terminating cleanly with `status = "refused"` instead of looping indefinitely.
- **HITL `interrupt()` Gate & `409` Idempotency:** `hitl_gate` executes zero external side effects before calling LangGraph's `interrupt(...)` (never wrapped in `try/except Exception`). `POST /investigate/{thread_id}/approve` checks for an active pending interrupt and returns `409 Conflict` if already resumed or completed, preventing duplicate alert actions.

## Verification & Eval Proof

- **19 Unit & Integration Tests (`tests/`):**
  - `tests/test_db_safety.py`: verifies 45k–55k seeded rows, `SELECT` access, `InsufficientPrivilege` on `DELETE`/`DROP`, and `QueryCanceled` on `pg_sleep(6)`.
  - `tests/test_mcp_server.py`: verifies MCP tool discovery/annotations, schema inspection, SQL guard rejections, 200-row truncation detection, and 5s timeout against Neon.
  - `tests/test_graph_hitl.py`: verifies unsafe-intent refusal, bounded SQL retries, HITL pause/resume, and concurrent `thread_id` isolation.
  - `tests/test_api_sse.py`: verifies `/health`, `/investigate/stream` SSE flow, `/approve` resume, and `409` idempotency.
- **25-Case Automated Eval Gate (`evals/test_eval_gate.py`):** Evaluates end-to-end accuracy, SQL safety, and HITL thresholds across **5 seeded anomalies in 50,699 rows** (`docs/ground_truth.md`, Seed = 42):

| Seeded Anomaly | Window / Date | Expected Impact |
| :--- | :--- | :--- |
| GPU spike (`ml-inference` v2.14) | 2026-11-29 to 2026-12-05 | `$4,200.00` excess |
| Duplicate paid invoices (`Pro`) | 2026-11-15 | `$7,960.00` overbilled |
| Enterprise churn (`eu-west`) | 2026-11-05 to 2026-11-11 | `$29,980.00` lost MRR |
| Weekend staging (`staging-analytics`) | 2026-06-20 to 2026-12-20 | `$32,400.00` spend |
| Starter payment failures | 2026-11-05 | `$7,840.00` unpaid |

## Quickstart

### Local Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env  # Fill in DATABASE_URL_ADMIN, DATABASE_URL_READONLY, GOOGLE_API_KEY
```

Initialize schema, seed the 50,699 rows, and create LangGraph checkpoint tables:

```bash
python scripts/init_db.py
python scripts/seed_db.py
python scripts/setup_checkpointer.py
```

### Run Tests, Evals, and API Server

```bash
pytest                  # Runs the 19 unit & integration tests in tests/
pytest evals            # Runs the 25-case automated eval gate
python run.py           # Starts FastAPI on http://localhost:8000
```

### Docker

```bash
docker build -t ledgerlens .
docker run --rm -p 8000:8000 --env-file .env ledgerlens
```

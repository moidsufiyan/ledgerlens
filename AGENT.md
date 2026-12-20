# LedgerLens Engineering Rules
- Database: PostgreSQL (Neon cloud). Analytics tables live in schema `analytics`; LangGraph checkpoints live in `public`.
- SQL Safety: FastMCP tools MUST connect ONLY via `DATABASE_URL_READONLY` (`SELECT`-only role with `statement_timeout = '5s'`). Never run agent SQL with `DATABASE_URL_ADMIN`.
- Checkpointer: Use `psycopg` with `autocommit=True`, `prepare_threshold=0`, `row_factory=dict_row`. Keep `LANGGRAPH_STRICT_MSGPACK=true`.
- Windows Async: On Windows, set `asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())` before async `psycopg` calls.
- HITL Safety: Never run external side effects before `interrupt()`; keep post-resume actions idempotent.
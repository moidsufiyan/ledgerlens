import asyncio
from datetime import date, datetime
from decimal import Decimal
import time
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
import psycopg
from psycopg import sql as psql
from psycopg.rows import dict_row

from app.config import get_settings
from app.mcp_server.sql_guard import SQLValidationError, validate_readonly_sql

mcp = FastMCP("LedgerLens SQL Server")

READONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _serialize_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    return value


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    return {key: _serialize_value(val) for key, val in row.items()}


def _connect_readonly() -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(
        get_settings().database_url_readonly,
        row_factory=dict_row,
    )


def _list_tables_sync() -> dict[str, Any]:
    with _connect_readonly() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    c.relname AS table_name,
                    GREATEST(c.reltuples::bigint, 0) AS estimated_row_count
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'analytics'
                  AND c.relkind IN ('r', 'p')
                ORDER BY c.relname
                """
            )
            tables = [_serialize_row(row) for row in cur.fetchall()]

    return {
        "schema": "analytics",
        "tables": tables,
        "table_count": len(tables),
    }


def _describe_table_sync(table_name: str) -> dict[str, Any]:
    with _connect_readonly() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = 'analytics'
                  AND table_type = 'BASE TABLE'
                """
            )
            allowed_tables = {row["table_name"] for row in cur.fetchall()}
            if table_name not in allowed_tables:
                raise ValueError(
                    f"Table '{table_name}' does not exist in schema 'analytics'."
                )

            cur.execute(
                """
                SELECT
                    column_name,
                    data_type,
                    is_nullable
                FROM information_schema.columns
                WHERE table_schema = 'analytics'
                  AND table_name = %s
                ORDER BY ordinal_position
                """,
                (table_name,),
            )
            columns = [
                {
                    "column_name": row["column_name"],
                    "data_type": row["data_type"],
                    "is_nullable": row["is_nullable"] == "YES",
                }
                for row in cur.fetchall()
            ]

            sample_query = psql.SQL("SELECT * FROM {}.{} LIMIT 3").format(
                psql.Identifier("analytics"),
                psql.Identifier(table_name),
            )
            cur.execute(sample_query)
            sample_rows = [_serialize_row(row) for row in cur.fetchall()]

    return {
        "schema": "analytics",
        "table_name": table_name,
        "columns": columns,
        "sample_rows": sample_rows,
    }


def _run_readonly_sql_sync(executed_sql: str, max_rows: int) -> dict[str, Any]:
    start = time.perf_counter()
    with _connect_readonly() as conn:
        with conn.cursor() as cur:
            cur.execute(executed_sql)
            columns = [desc.name for desc in cur.description] if cur.description else []
            raw_rows = cur.fetchmany(max_rows + 1)

    execution_ms = round((time.perf_counter() - start) * 1000, 2)
    truncated = len(raw_rows) > max_rows
    rows = [_serialize_row(row) for row in raw_rows[:max_rows]]

    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "execution_ms": execution_ms,
        "executed_sql": executed_sql,
    }


@mcp.tool(annotations=READONLY_ANNOTATIONS)
async def list_tables() -> dict[str, Any]:
    """List all tables in schema analytics with estimated row counts."""
    try:
        return await asyncio.to_thread(_list_tables_sync)
    except psycopg.Error as exc:
        raise ToolError(f"Failed to list analytics tables: {exc}") from exc


@mcp.tool(annotations=READONLY_ANNOTATIONS)
async def describe_table(table_name: str) -> dict[str, Any]:
    """Describe columns and up to 3 sample rows for a table in schema analytics."""
    if not isinstance(table_name, str) or not table_name.strip():
        raise ToolError("table_name must be a non-empty string.")

    cleaned_name = table_name.strip()
    try:
        return await asyncio.to_thread(_describe_table_sync, cleaned_name)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc
    except psycopg.Error as exc:
        raise ToolError(f"Failed to describe table '{cleaned_name}': {exc}") from exc


@mcp.tool(annotations=READONLY_ANNOTATIONS)
async def run_readonly_sql(sql: str) -> dict[str, Any]:
    """Validate and execute a single read-only SELECT or WITH query against PostgreSQL."""
    max_rows = get_settings().max_sql_rows
    try:
        executed_sql = validate_readonly_sql(sql, max_rows=max_rows)
    except SQLValidationError as exc:
        raise ToolError(f"Invalid SQL query: {exc}") from exc

    try:
        return await asyncio.to_thread(_run_readonly_sql_sync, executed_sql, max_rows)
    except psycopg.Error as exc:
        raise ToolError(f"SQL execution failed: {exc}") from exc


@mcp.prompt
def anomaly_investigation_guide() -> str:
    """Workflow guide for investigating billing, cloud usage, and deployment anomalies."""
    return (
        "Follow this three-step workflow when investigating anomalies in LedgerLens:\n"
        "1. Schema inspection: Call list_tables() to see all tables in schema analytics, "
        "then call describe_table(table_name) on each relevant table to confirm column names, "
        "data types, and sample values before writing SQL.\n"
        "2. SQL hypothesis: Form a specific, testable hypothesis linking the anomaly across "
        "tables (for example, correlating cloud_usage_daily spikes, deployments, subscriptions, "
        "and invoices). Run targeted, aggregated SELECT or WITH queries via run_readonly_sql() "
        "with explicit date ranges and filters.\n"
        "3. Verification: Cross-check findings with a second query (baseline vs. anomaly window, "
        "affected customer/service breakdown, and row counts). Watch for truncated=true in tool "
        "results and tighten filters or aggregations before drawing conclusions."
    )


if __name__ == "__main__":
    mcp.run()

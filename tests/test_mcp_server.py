"""LedgerLens MCP integration tests (in-memory transport, real PostgreSQL).

Requires the seeded development database and the ledger_readonly connection.
The fixture data must include the November 15, 2026 duplicate-invoice anomaly.
pytest.ini enables asyncio_mode = auto.
"""

import json

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from app.mcp_server.server import mcp


async def test_mcp_tool_discovery_and_annotations():
    # Verify the tools and their safety hints over the MCP protocol.
    async with Client(mcp) as client:
        tools = await client.list_tools()

    assert {"list_tables", "describe_table", "run_readonly_sql"} <= {
        tool.name for tool in tools
    }

    for tool in tools:
        assert tool.annotations is not None, tool.name
        assert tool.annotations.read_only_hint is True, tool.name
        assert tool.annotations.destructive_hint is False, tool.name


async def test_list_tables():
    # Discover all five analytics tables in the real database.
    async with Client(mcp) as client:
        result = await client.call_tool("list_tables", {})

    data = result.data
    assert data["schema"] == "analytics"
    assert {
        "customers",
        "subscriptions",
        "invoices",
        "cloud_usage_daily",
        "deployments",
    } <= {table["table_name"] for table in data["tables"]}
    assert data["table_count"] == len(data["tables"])


async def test_describe_table_valid_and_invalid():
    # Check column metadata, sample rows, and rejection of injected table names.
    async with Client(mcp) as client:
        result = await client.call_tool("describe_table", {"table_name": "invoices"})
        data = result.data

        assert data["table_name"] == "invoices"
        assert data["schema"] == "analytics"
        assert {"invoice_id", "customer_id", "amount_cents", "status", "issued_at"} <= {
            column["column_name"] for column in data["columns"]
        }
        assert 1 <= len(data["sample_rows"]) <= 3
        assert all("invoice_id" in row for row in data["sample_rows"])

        with pytest.raises(ToolError, match="does not exist in schema"):
            await client.call_tool(
                "describe_table", {"table_name": "invoices; DROP TABLE customers"}
            )


async def test_run_readonly_sql_real_anomaly_query():
    # Find Pro subscriptions with duplicate paid invoices on the seeded date.
    query = """
        SELECT i.customer_id, i.subscription_id, i.issued_at,
               i.amount_cents, COUNT(*) AS invoice_count
        FROM analytics.invoices AS i
        JOIN analytics.subscriptions AS s
            ON s.subscription_id = i.subscription_id
        WHERE i.status = 'paid'
          AND i.issued_at = DATE '2026-11-15'
          AND s.plan_name = 'Pro'
        GROUP BY i.customer_id, i.subscription_id, i.issued_at, i.amount_cents
        HAVING COUNT(*) > 1
    """

    async with Client(mcp) as client:
        result = await client.call_tool("run_readonly_sql", {"sql": query})

    data = result.data
    assert data["row_count"] > 0
    assert data["row_count"] == len(data["rows"])
    assert data["execution_ms"] >= 0
    assert all(row["invoice_count"] > 1 for row in data["rows"])
    assert all(row["issued_at"] == "2026-11-15" for row in data["rows"])
    # No custom encoder: raw PostgreSQL dates or other non-JSON values must fail.
    assert json.loads(json.dumps(data, allow_nan=False)) == data


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM analytics.invoices",
        "DROP TABLE analytics.invoices",
        "SELECT 1; DELETE FROM analytics.invoices",
        "SELECT * FROM analytics.invoices -- comment",
    ],
    ids=["delete", "drop", "multiple-statements", "comment"],
)
async def test_sql_guard_blocks_writes_and_multistatement(query):
    # Require a validation error, not merely a database connection failure.
    async with Client(mcp) as client:
        with pytest.raises(ToolError, match="Invalid SQL query:"):
            await client.call_tool("run_readonly_sql", {"sql": query})


async def test_run_readonly_sql_respects_row_cap_and_timeout():
    async with Client(mcp) as client:
        # The guard fetches one extra row to detect truncation.
        result = await client.call_tool(
            "run_readonly_sql", {"sql": "SELECT * FROM analytics.cloud_usage_daily"}
        )
        data = result.data
        assert data["row_count"] == 200
        assert len(data["rows"]) == 200
        assert data["truncated"] is True

        # Match PostgreSQL's timeout error rather than accepting any ToolError.
        # pg_sleep is a valid SELECT and should exceed the role's 5s timeout.
        with pytest.raises(ToolError, match=r"(?i)statement timeout"):
            await client.call_tool("run_readonly_sql", {"sql": "SELECT pg_sleep(6)"})

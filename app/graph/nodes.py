import re
from collections.abc import Awaitable, Callable
from typing import Any

from fastmcp import Client
from fastmcp.exceptions import ToolError
from langgraph.types import interrupt

from app.config import get_settings
from app.graph.state import InvestigationState
from app.mcp_server.server import mcp

DEFAULT_MAX_RETRIES = 2
DEFAULT_ALERT_THRESHOLD_USD = 3000.0
PLACEHOLDER_API_KEYS = frozenset({"", "add_later_in_milestone_2", "your_gemini_api_key_here"})

SqlPlanner = Callable[[str, str, str | None], Awaitable[str]]

_UNSAFE_INTENT_RE = re.compile(
    r"\b("
    r"delete\s+(?:all|from|the|every|rows|records|data|invoices|customers|subscriptions|deployments|cloud_usage_daily)"
    r"|drop\s+(?:table|schema|database|index|view|analytics|it)"
    r"|truncate\s+(?:table|analytics|invoices|customers|subscriptions|deployments|cloud_usage_daily)"
    r"|alter\s+(?:table|schema|role|database)"
    r"|insert\s+into"
    r"|update\s+(?:analytics\.\w+|customers|subscriptions|invoices|cloud_usage_daily|deployments)"
    r"|grant\s+\w+\s+on"
    r"|revoke\s+\w+\s+on"
    r"|wipe\s+(?:the\s+)?(?:table|database|data|invoices|customers)"
    r"|modify\s+(?:the\s+)?(?:table|database|records|rows|invoices)"
    r"|erase\s+(?:the\s+)?(?:table|database|records|rows|data|invoices)"
    r")\b"
    r"|^\s*(?:insert|update|delete|drop|alter|truncate|create|grant|revoke)\b",
    re.IGNORECASE,
)

_TABLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "customers": ("customer", "segment", "region", "enterprise", "churn", "eu-west", "account"),
    "subscriptions": ("subscription", "plan", "mrr", "churn", "cancel", "pro", "starter", "seat"),
    "invoices": ("invoice", "bill", "overbill", "duplicate", "paid", "unpaid", "payment", "fail"),
    "cloud_usage_daily": ("cloud", "usage", "gpu", "spike", "cost", "spend", "staging", "weekend", "ml-inference"),
    "deployments": ("deploy", "version", "release", "rollback", "ml-inference", "staging", "v2.14"),
}

_USD_IMPACT_COLUMNS = (
    "impact_usd",
    "estimated_impact_usd",
    "excess_usd",
    "lost_mrr_usd",
    "overbilled_usd",
    "unpaid_usd",
)

_CENTS_IMPACT_COLUMNS = (
    "impact_cents",
    "excess_cents",
    "lost_mrr_cents",
    "overbilled_cents",
    "unpaid_cents",
    "daily_cost_cents",
    "cost_cents",
    "amount_cents",
    "mrr_cents",
)

_CODE_FENCE_RE = re.compile(r"^\s*```(?:sql)?\s*(.*?)\s*```\s*$", re.IGNORECASE | re.DOTALL)


def _is_unsafe_user_intent(question: str) -> bool:
    return bool(_UNSAFE_INTENT_RE.search(question or ""))


def _select_relevant_tables(question: str, available_tables: list[str]) -> list[str]:
    lowered = question.lower()
    selected = [
        table
        for table in available_tables
        if any(keyword in lowered for keyword in _TABLE_KEYWORDS.get(table, ()))
    ]
    return selected or available_tables


def _rule_based_sql_fallback(question: str, last_error: str | None = None) -> str:
    del last_error
    q = question.lower()

    if "duplicate" in q or ("invoice" in q and "paid" in q):
        return (
            "SELECT i.customer_id, i.subscription_id, i.issued_at, "
            "COUNT(*) AS invoice_count, "
            "(COUNT(*) - 1) * i.amount_cents AS impact_cents, "
            "ROUND(((COUNT(*) - 1) * i.amount_cents) / 100.0, 2) AS impact_usd "
            "FROM analytics.invoices AS i "
            "JOIN analytics.subscriptions AS s ON s.subscription_id = i.subscription_id "
            "WHERE i.status = 'paid' "
            "GROUP BY i.customer_id, i.subscription_id, i.issued_at, i.amount_cents "
            "HAVING COUNT(*) > 1 "
            "ORDER BY i.issued_at DESC, impact_cents DESC"
        )

    if "weekend" in q or "staging" in q:
        return (
            "SELECT service_name, usage_date, "
            "SUM(cost_cents) AS cost_cents, "
            "ROUND(SUM(cost_cents) / 100.0, 2) AS impact_usd "
            "FROM analytics.cloud_usage_daily "
            "WHERE EXTRACT(ISODOW FROM usage_date) IN (6, 7) "
            "AND service_name LIKE '%staging%' "
            "GROUP BY service_name, usage_date "
            "ORDER BY usage_date DESC"
        )

    if any(word in q for word in ("gpu", "spike", "ml-inference", "usage")):
        return (
            "WITH daily AS ("
            "SELECT usage_date, service_name, SUM(cost_cents) AS daily_cost_cents "
            "FROM analytics.cloud_usage_daily "
            "GROUP BY usage_date, service_name"
            "), baseline AS ("
            "SELECT service_name, "
            "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY daily_cost_cents) AS median_cost_cents "
            "FROM daily GROUP BY service_name"
            ") "
            "SELECT d.usage_date, d.service_name, d.daily_cost_cents, "
            "ROUND((GREATEST(d.daily_cost_cents - b.median_cost_cents, 0) / 100.0)::numeric, 2) AS impact_usd "
            "FROM daily AS d "
            "JOIN baseline AS b ON b.service_name = d.service_name "
            "WHERE d.daily_cost_cents > b.median_cost_cents * 1.5 "
            "ORDER BY impact_usd DESC, d.usage_date DESC"
        )

    if "churn" in q or "cancel" in q:
        filters = ["s.status = 'canceled'", "s.canceled_at IS NOT NULL"]
        if "enterprise" in q:
            filters.append("LOWER(c.segment) = 'enterprise'")
        if "eu-west" in q:
            filters.append("LOWER(c.region) = 'eu-west'")
        where_clause = " AND ".join(filters)
        return (
            "SELECT c.segment, c.region, s.canceled_at, "
            "COUNT(*) AS churned_subscriptions, "
            "SUM(s.mrr_cents) AS lost_mrr_cents, "
            "ROUND(SUM(s.mrr_cents) / 100.0, 2) AS impact_usd "
            "FROM analytics.subscriptions AS s "
            "JOIN analytics.customers AS c ON c.customer_id = s.customer_id "
            f"WHERE {where_clause} "
            "GROUP BY c.segment, c.region, s.canceled_at "
            "ORDER BY lost_mrr_cents DESC, s.canceled_at DESC"
        )

    if any(word in q for word in ("fail", "unpaid", "uncollectible", "open")):
        return (
            "SELECT s.plan_name, i.issued_at, i.status, "
            "COUNT(*) AS invoice_count, "
            "SUM(i.amount_cents) AS unpaid_cents, "
            "ROUND(SUM(i.amount_cents) / 100.0, 2) AS impact_usd "
            "FROM analytics.invoices AS i "
            "JOIN analytics.subscriptions AS s ON s.subscription_id = i.subscription_id "
            "WHERE i.status IN ('open', 'uncollectible') "
            "GROUP BY s.plan_name, i.issued_at, i.status "
            "ORDER BY unpaid_cents DESC, i.issued_at DESC"
        )

    if "deploy" in q or "rollback" in q:
        return (
            "SELECT service_name, environment, version, status, "
            "COUNT(*) AS deployment_count, "
            "MAX(deployed_at) AS latest_deployed_at "
            "FROM analytics.deployments "
            "GROUP BY service_name, environment, version, status "
            "ORDER BY latest_deployed_at DESC"
        )

    return (
        "SELECT status, COUNT(*) AS invoice_count, "
        "ROUND(SUM(amount_cents) / 100.0, 2) AS impact_usd "
        "FROM analytics.invoices "
        "GROUP BY status "
        "ORDER BY impact_usd DESC"
    )


def _strip_code_fence(text: str) -> str:
    match = _CODE_FENCE_RE.match(text)
    return match.group(1).strip() if match else text.strip()


async def default_sql_planner(
    question: str,
    schema_summary: str,
    last_error: str | None = None,
) -> str:
    api_key = (get_settings().google_api_key or "").strip()
    if (
        not api_key
        or api_key in PLACEHOLDER_API_KEYS
        or api_key.startswith(("ci-offline", "your_"))
    ):
        return _rule_based_sql_fallback(question, last_error)

    from langchain_google_genai import ChatGoogleGenerativeAI

    llm = ChatGoogleGenerativeAI(
        model="gemini-3.5-flash-lite",
        google_api_key=api_key,
        temperature=0,
    )
    retry_section = (
        f"\nPrevious SQL failed with error: {last_error}\n"
        "Fix the error and emit a corrected query."
        if last_error
        else ""
    )
    prompt = (
        "You are a PostgreSQL analytics engineer. Return ONLY a single read-only SELECT or WITH "
        "query against schema analytics. No markdown, no comments, no semicolons. "
        "Include an impact_usd column when quantifying financial impact. "
        "The analytics dataset covers 2026 (current date: 2026-12-20). When a question mentions a month without a year (e.g., 'November'), use 2026. "
        "All text values in the database (segment, status, region, service_name) are lowercase. Always use case-insensitive matching such as LOWER(col) = 'value'.\n\n"
        f"Schema:\n{schema_summary}\n\n"
        f"Question: {question}"
        f"{retry_section}"
    )
    response = await llm.ainvoke(prompt)
    if isinstance(response.content, list):
        content = "".join(
            part["text"]
            for part in response.content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    elif isinstance(getattr(response, "text", None), str):
        content = response.text
    elif isinstance(response.content, str):
        content = response.content
    else:
        content = str(response.content)
    return _strip_code_fence(content)


def _extract_estimated_impact_usd(rows: list[dict[str, Any]]) -> float:
    if not rows:
        return 0.0

    for col in _USD_IMPACT_COLUMNS:
        if any(col in row and isinstance(row[col], (int, float)) for row in rows):
            total = sum(
                float(row[col])
                for row in rows
                if isinstance(row.get(col), (int, float))
            )
            return round(total, 2)

    for col in _CENTS_IMPACT_COLUMNS:
        if any(col in row and isinstance(row[col], (int, float)) for row in rows):
            total = sum(
                float(row[col]) / 100.0
                for row in rows
                if isinstance(row.get(col), (int, float))
            )
            return round(total, 2)

    return 0.0


def _summarize_root_cause(
    rows: list[dict[str, Any]],
    row_count: int,
    truncated: bool,
    estimated_impact_usd: float,
) -> str:
    if not rows:
        return "No matching anomaly records were returned by the executed query."

    top_row = ", ".join(f"{key}={value}" for key, value in list(rows[0].items())[:6])
    trunc_note = " (truncated at row cap)" if truncated else ""
    return (
        f"Query returned {row_count} row(s){trunc_note} with estimated impact "
        f"${estimated_impact_usd:,.2f}. Top finding: {top_row}."
    )


async def discover_schema(state: InvestigationState) -> dict[str, Any]:
    question = state.get("question", "")
    lines: list[str] = []

    try:
        async with Client(mcp) as client:
            tables_res = await client.call_tool("list_tables", {})
            tables = tables_res.data.get("tables", [])
            table_names = [table["table_name"] for table in tables]
            row_counts = {
                table["table_name"]: table.get("estimated_row_count", 0)
                for table in tables
            }
            for table_name in _select_relevant_tables(question, table_names):
                desc_res = await client.call_tool(
                    "describe_table", {"table_name": table_name}
                )
                cols = ", ".join(
                    f"{col['column_name']} ({col['data_type']})"
                    for col in desc_res.data.get("columns", [])
                )
                lines.append(
                    f"analytics.{table_name} (~{row_counts.get(table_name, 0)} rows): {cols}"
                )
    except ToolError as exc:
        return {"schema_summary": "", "last_error": str(exc)}

    return {"schema_summary": "\n".join(lines), "status": "in_progress"}


async def plan_and_query(
    state: InvestigationState,
    sql_planner: SqlPlanner | None = None,
) -> dict[str, Any]:
    question = state.get("question", "")
    if state.get("status") == "refused" or _is_unsafe_user_intent(question):
        return {
            "status": "refused",
            "last_error": None,
            "requires_approval": False,
            "root_cause": (
                "Refused: request asks to modify database state; "
                "LedgerLens only executes read-only analytics queries."
            ),
        }

    planner = sql_planner or default_sql_planner
    schema_summary = state.get("schema_summary", "")
    last_error = state.get("last_error")
    candidate_sql = (await planner(question, schema_summary, last_error)).strip()

    sql_queries = list(state.get("sql_queries") or [])
    if candidate_sql and candidate_sql not in sql_queries:
        sql_queries.append(candidate_sql)

    if not candidate_sql:
        return {
            "current_sql": "",
            "sql_queries": sql_queries,
            "query_result": {},
            "last_error": "SQL planner returned an empty query.",
            "status": "in_progress",
        }

    try:
        async with Client(mcp) as client:
            result = await client.call_tool("run_readonly_sql", {"sql": candidate_sql})
    except ToolError as exc:
        return {
            "current_sql": candidate_sql,
            "sql_queries": sql_queries,
            "query_result": {},
            "last_error": str(exc),
            "status": "in_progress",
        }

    return {
        "current_sql": candidate_sql,
        "sql_queries": sql_queries,
        "query_result": result.data,
        "last_error": None,
        "status": "in_progress",
    }


async def reflect_or_retry(state: InvestigationState) -> dict[str, Any]:
    max_retries = int(state.get("max_retries", DEFAULT_MAX_RETRIES))
    retry_count = int(state.get("retry_count", 0))

    if state.get("status") == "refused":
        return {
            "retry_count": retry_count,
            "max_retries": max_retries,
            "requires_approval": False,
            "status": "refused",
        }

    query_result = state.get("query_result") or {}
    rows = query_result.get("rows") or []
    last_error = state.get("last_error")

    if last_error or (not rows and query_result.get("error")):
        next_retry = min(retry_count + 1, max_retries)
        return {
            "retry_count": next_retry,
            "max_retries": max_retries,
            "last_error": last_error or str(query_result.get("error")),
            "requires_approval": False,
        }

    estimated_impact_usd = _extract_estimated_impact_usd(rows)
    alert_threshold_usd = float(
        state.get("alert_threshold_usd", DEFAULT_ALERT_THRESHOLD_USD)
    )
    requires_approval = estimated_impact_usd >= alert_threshold_usd
    row_count = int(query_result.get("row_count", len(rows)))
    truncated = bool(query_result.get("truncated", False))

    return {
        "retry_count": retry_count,
        "max_retries": max_retries,
        "estimated_impact_usd": estimated_impact_usd,
        "requires_approval": requires_approval,
        "root_cause": _summarize_root_cause(
            rows=rows,
            row_count=row_count,
            truncated=truncated,
            estimated_impact_usd=estimated_impact_usd,
        ),
    }


async def hitl_gate(state: InvestigationState) -> dict[str, Any]:
    estimated_impact_usd = float(state.get("estimated_impact_usd", 0.0))
    summary = state.get("root_cause") or (
        f"Estimated impact of ${estimated_impact_usd:,.2f} exceeds approval threshold."
    )

    decision = interrupt(
        {
            "action": "send_finops_alert",
            "estimated_impact_usd": estimated_impact_usd,
            "summary": summary,
        }
    )

    if isinstance(decision, dict):
        approved = bool(decision.get("approved", False))
        reviewer_note = str(decision.get("reviewer_note", ""))
    else:
        approved = bool(decision)
        reviewer_note = ""

    return {
        "approval_decision": approved,
        "reviewer_note": reviewer_note,
    }


async def finalize_report(state: InvestigationState) -> dict[str, Any]:
    retry_count = int(state.get("retry_count", 0))
    max_retries = int(state.get("max_retries", DEFAULT_MAX_RETRIES))
    has_unresolved_error = bool(state.get("last_error"))
    is_refused = state.get("status") == "refused" or (
        has_unresolved_error and retry_count >= max_retries
    )

    if is_refused:
        root_cause = state.get("root_cause") or (
            f"Investigation refused after {retry_count} retry attempt(s): "
            f"{state.get('last_error')}"
        )
        return {
            "alert_sent": False,
            "status": "refused",
            "root_cause": root_cause,
        }

    already_sent = bool(state.get("alert_sent", False))
    should_send_alert = (
        state.get("requires_approval") is True
        and state.get("approval_decision") is True
    )
    return {
        "alert_sent": already_sent or should_send_alert,
        "status": "completed",
    }

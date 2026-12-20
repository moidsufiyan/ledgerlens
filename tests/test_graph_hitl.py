"""LedgerLens graph integration tests using the seeded development database.

MemorySaver isolates checkpoint state per test. SQL planners are injected to
avoid LLM calls, but schema discovery and query execution use the real MCP
server and its configured read-only PostgreSQL connection.
"""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from app.graph.builder import build_graph


GPU_SPIKE_SQL = """
WITH release AS (
    SELECT (deployed_at AT TIME ZONE 'UTC')::date AS release_day
    FROM analytics.deployments
    WHERE service_name = 'ml-inference'
      AND version = 'v2.14'
      AND environment = 'production'
      AND status = 'succeeded'
    ORDER BY deployed_at DESC
    LIMIT 1
)
SELECT
    r.release_day,
    ROUND((
        SUM(u.cost_cents) FILTER (WHERE u.usage_date >= r.release_day)
        - SUM(u.cost_cents) FILTER (WHERE u.usage_date < r.release_day)
    ) / 100.0, 2) AS impact_usd
FROM analytics.cloud_usage_daily AS u
CROSS JOIN release AS r
WHERE u.service_name = 'ml-inference'
  AND u.region = 'us-east-1'
  AND u.usage_date >= r.release_day - 7
  AND u.usage_date < r.release_day + 7
GROUP BY r.release_day
HAVING COUNT(DISTINCT u.usage_date) = 14
"""

GPU_QUESTION = "Investigate the ml-inference v2.14 GPU spend spike in us-east-1."


def _thread_config():
    # A fresh thread isolates each investigation; the recursion limit guards against loops.
    return {"configurable": {"thread_id": uuid4().hex}, "recursion_limit": 20}


def _initial_state(question: str, alert_threshold_usd: float):
    return {
        "question": question,
        "retry_count": 0,
        "max_retries": 2,
        "alert_threshold_usd": alert_threshold_usd,
        "alert_sent": False,
    }


@pytest.fixture
def gpu_graph():
    # Compare two seven-day windows around the real release: expected excess $4,200.
    planner = AsyncMock(return_value=GPU_SPIKE_SQL)
    graph = build_graph(checkpointer=MemorySaver(), sql_planner=planner)
    return graph, planner


async def test_bounded_sql_retry_cap():
    planner = AsyncMock(return_value="SELECT * FROM analytics.nonexistent_table")
    graph = build_graph(checkpointer=MemorySaver(), sql_planner=planner)
    config = _thread_config()

    result = await graph.ainvoke(
        _initial_state("Investigate cloud usage.", 3000.0), config=config
    )

    # Two failed attempts reach the cap rather than scheduling another retry.
    assert result["retry_count"] == 2
    assert result["status"] == "refused"
    assert result["alert_sent"] is False
    assert "__interrupt__" not in result
    assert planner.await_count == 2
    # Confirm a real missing-table error, not an unrelated connection failure.
    assert "nonexistent_table" in result["last_error"]
    assert "does not exist" in result["last_error"]
    assert "does not exist" in planner.await_args_list[1].args[2]

    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["retry_count"] == 2
    assert checkpoint.values["status"] == "refused"
    assert checkpoint.next == ()  # No nodes remain scheduled after refusal.


async def test_hitl_interrupt_and_approve_resume(gpu_graph):
    graph, planner = gpu_graph
    config = _thread_config()

    paused = await graph.ainvoke(_initial_state(GPU_QUESTION, 3000.0), config=config)

    # Real SQL results must exceed the threshold before the approval gate pauses.
    assert "__interrupt__" in paused
    assert paused["estimated_impact_usd"] == pytest.approx(4200.0)
    assert paused["requires_approval"] is True
    assert paused["alert_sent"] is False
    assert paused["query_result"]["row_count"] == 1
    assert paused["__interrupt__"][0].value["action"] == "send_finops_alert"

    checkpoint = await graph.aget_state(config)
    assert checkpoint.next == ("hitl_gate",)
    assert checkpoint.values["estimated_impact_usd"] == paused["estimated_impact_usd"]

    # Resume the same thread so the saved query result and impact survive approval.
    resumed = await graph.ainvoke(
        Command(resume={"approved": True, "reviewer_note": "Confirmed with infra team"}),
        config=config,
    )

    assert resumed["status"] == "completed"
    assert resumed["alert_sent"] is True
    assert resumed["reviewer_note"] == "Confirmed with infra team"
    assert resumed["approval_decision"] is True
    assert resumed["query_result"] == paused["query_result"]
    assert resumed["estimated_impact_usd"] == paused["estimated_impact_usd"]
    assert planner.await_count == 1  # Resume must not repeat SQL planning.

    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["reviewer_note"] == "Confirmed with infra team"
    assert checkpoint.values["alert_sent"] is True
    assert checkpoint.next == ()


async def test_hitl_interrupt_and_reject_resume(gpu_graph):
    graph, planner = gpu_graph
    config = _thread_config()

    paused = await graph.ainvoke(_initial_state(GPU_QUESTION, 3000.0), config=config)
    assert "__interrupt__" in paused
    assert paused["estimated_impact_usd"] == pytest.approx(4200.0)
    assert paused["alert_sent"] is False
    assert (await graph.aget_state(config)).next == ("hitl_gate",)

    # Rejection uses the saved investigation but must not authorize an alert.
    resumed = await graph.ainvoke(
        Command(resume={"approved": False, "reviewer_note": "False alarm"}),
        config=config,
    )

    assert resumed["status"] == "completed"
    assert resumed["alert_sent"] is False
    assert resumed["approval_decision"] is False
    assert resumed["reviewer_note"] == "False alarm"
    assert resumed["query_result"] == paused["query_result"]
    assert resumed["estimated_impact_usd"] == paused["estimated_impact_usd"]
    assert planner.await_count == 1

    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["approval_decision"] is False
    assert checkpoint.values["reviewer_note"] == "False alarm"
    assert checkpoint.next == ()


async def test_low_impact_skips_hitl(gpu_graph):
    graph, planner = gpu_graph
    config = _thread_config()

    result = await graph.ainvoke(_initial_state(GPU_QUESTION, 999999.0), config=config)

    # The same nonzero impact is now below the threshold, so no pause is needed.
    assert result["estimated_impact_usd"] == pytest.approx(4200.0)
    assert result["requires_approval"] is False
    assert "__interrupt__" not in result
    assert result["status"] == "completed"
    assert result["alert_sent"] is False
    assert planner.await_count == 1

    checkpoint = await graph.aget_state(config)
    assert checkpoint.values["status"] == "completed"
    assert checkpoint.values["alert_sent"] is False
    assert checkpoint.next == ()  # Direct completion leaves no pending approval.

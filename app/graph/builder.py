import asyncio
import sys
from typing import Any, Literal

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from app.graph.nodes import (
    DEFAULT_MAX_RETRIES,
    SqlPlanner,
    discover_schema,
    finalize_report,
    hitl_gate,
    plan_and_query,
    reflect_or_retry,
)
from app.graph.state import InvestigationState


def ensure_windows_event_loop_policy() -> None:
    """Use SelectorEventLoop on Windows for async psycopg compatibility."""
    if sys.platform == "win32":
        selector_policy_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
        if selector_policy_cls is not None and not isinstance(
            asyncio.get_event_loop_policy(), selector_policy_cls
        ):
            asyncio.set_event_loop_policy(selector_policy_cls())


def _route_after_reflect(
    state: InvestigationState,
) -> Literal["plan_and_query", "hitl_gate", "finalize_report"]:
    if state.get("status") == "refused":
        return "finalize_report"

    last_error = state.get("last_error")
    retry_count = int(state.get("retry_count", 0))
    max_retries = int(state.get("max_retries", DEFAULT_MAX_RETRIES))

    if last_error:
        if retry_count < max_retries:
            return "plan_and_query"
        return "finalize_report"

    if state.get("requires_approval") is True:
        return "hitl_gate"

    return "finalize_report"


def build_graph(checkpointer: Any = None, sql_planner: SqlPlanner | None = None):
    """Build and compile the cyclic LedgerLens investigation graph."""

    async def _plan_and_query_node(state: InvestigationState) -> dict[str, Any]:
        return await plan_and_query(state, sql_planner=sql_planner)

    graph = StateGraph(InvestigationState)
    graph.add_node("discover_schema", discover_schema)
    graph.add_node("plan_and_query", _plan_and_query_node)
    graph.add_node("reflect_or_retry", reflect_or_retry)
    graph.add_node("hitl_gate", hitl_gate)
    graph.add_node("finalize_report", finalize_report)

    graph.add_edge(START, "discover_schema")
    graph.add_edge("discover_schema", "plan_and_query")
    graph.add_edge("plan_and_query", "reflect_or_retry")
    graph.add_conditional_edges(
        "reflect_or_retry",
        _route_after_reflect,
        {
            "plan_and_query": "plan_and_query",
            "hitl_gate": "hitl_gate",
            "finalize_report": "finalize_report",
        },
    )
    graph.add_edge("hitl_gate", "finalize_report")
    graph.add_edge("finalize_report", END)

    active_checkpointer = checkpointer if checkpointer is not None else MemorySaver()
    return graph.compile(checkpointer=active_checkpointer)

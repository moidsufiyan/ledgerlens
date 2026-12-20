from typing import Any, Literal, TypedDict


class InvestigationState(TypedDict, total=False):
    # Inputs
    thread_id: str
    question: str
    alert_threshold_usd: float

    # Schema discovery & SQL retry loop
    schema_summary: str
    current_sql: str
    sql_queries: list[str]
    query_result: dict[str, Any]
    last_error: str | None
    retry_count: int
    max_retries: int

    # Synthesis & Human-in-the-Loop (HITL) approval
    root_cause: str
    estimated_impact_usd: float
    requires_approval: bool
    approval_decision: bool | None
    reviewer_note: str
    alert_sent: bool

    # Lifecycle status
    status: Literal["in_progress", "completed", "awaiting_approval", "refused"]
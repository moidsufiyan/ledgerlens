from typing import Any, Literal
from pydantic import BaseModel, Field


class InvestigateRequest(BaseModel):
    question: str = Field(..., min_length=5, description="Plain-English spend or revenue question")
    thread_id: str | None = Field(default=None, description="Session ID used to persist or resume state")
    alert_threshold_usd: float = Field(default=3000.0, ge=0.0, description="Dollar impact requiring human approval")


class ApprovalRequest(BaseModel):
    approved: bool
    reviewer_note: str = Field(default="", max_length=500)


class PendingApproval(BaseModel):
    action: str
    estimated_impact_usd: float
    summary: str


class InvestigationReport(BaseModel):
    thread_id: str
    status: Literal["completed", "awaiting_approval", "refused"]
    question: str
    root_cause: str
    estimated_impact_usd: float = 0.0
    sql_queries: list[str] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    retries_used: int = 0
    alert_sent: bool = False
    reviewer_note: str = ""
    pending_approval: PendingApproval | None = None
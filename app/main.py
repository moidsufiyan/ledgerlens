import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import psycopg
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.config import get_settings
from app.graph.builder import build_graph, ensure_windows_event_loop_policy
from app.schemas import (
    ApprovalRequest,
    InvestigateRequest,
    InvestigationReport,
    PendingApproval,
)

ensure_windows_event_loop_policy()


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = AsyncConnectionPool(
        get_settings().database_url_admin,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    )
    try:
        await pool.open()
        checkpointer = AsyncPostgresSaver(pool)
        app.state.graph = build_graph(checkpointer=checkpointer)
        app.state.pool = pool
        yield
    finally:
        await pool.close()


app = FastAPI(title="LedgerLens", lifespan=lifespan)


def _extract_interrupt_payload(raw_interrupts) -> dict | None:
    if not isinstance(raw_interrupts, (list, tuple)):
        raw_interrupts = (raw_interrupts,)
    for item in raw_interrupts:
        payload = getattr(item, "value", item)
        if isinstance(payload, dict):
            return payload.get("value", payload)
    return None


def _pending_interrupt(snapshot) -> dict | None:
    for task in snapshot.tasks:
        payload = _extract_interrupt_payload(task.interrupts)
        if payload is not None:
            return payload
    return None


def _state_to_report(
    thread_id: str, values: dict, interrupt_payload: dict | None = None
) -> InvestigationReport:
    status = values.get("status", "completed")
    pending = None
    if interrupt_payload is not None:
        status = "awaiting_approval"
        pending = PendingApproval(**interrupt_payload)
    elif status == "in_progress":
        raise HTTPException(409, "Investigation still in progress")

    return InvestigationReport(
        thread_id=thread_id,
        status=status,
        question=values.get("question", ""),
        root_cause=values.get("root_cause", ""),
        estimated_impact_usd=values.get("estimated_impact_usd", 0.0),
        sql_queries=values.get("sql_queries", []),
        findings=(values.get("query_result") or {}).get("rows") or [],
        retries_used=values.get("retry_count", 0),
        alert_sent=values.get("alert_sent", False),
        reviewer_note=values.get("reviewer_note", ""),
        pending_approval=pending,
    )


def _config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


async def _load_snapshot(config: dict):
    snapshot = await app.state.graph.aget_state(config)
    if not snapshot or not snapshot.values:
        raise HTTPException(404, "Investigation not found")
    return snapshot


def _check_database() -> None:
    with psycopg.connect(get_settings().database_url_readonly) as conn:
        conn.execute("SELECT 1").fetchone()


@app.get("/health")
async def health():
    try:
        await asyncio.to_thread(_check_database)
    except psycopg.Error as exc:
        raise HTTPException(503, "Database unavailable") from exc
    return {"status": "ok", "service": "ledgerlens", "database": "connected"}


@app.post("/investigate")
async def investigate(body: InvestigateRequest) -> InvestigationReport:
    thread_id = body.thread_id or uuid4().hex
    values = await app.state.graph.ainvoke(
        {**body.model_dump(), "thread_id": thread_id}, config=_config(thread_id)
    )
    return _state_to_report(
        thread_id, values, _extract_interrupt_payload(values.get("__interrupt__"))
    )


@app.get("/investigate/{thread_id}")
async def get_investigation(thread_id: str) -> InvestigationReport:
    snapshot = await _load_snapshot(_config(thread_id))
    return _state_to_report(thread_id, snapshot.values, _pending_interrupt(snapshot))


@app.post("/investigate/{thread_id}/approve")
async def approve(thread_id: str, body: ApprovalRequest) -> InvestigationReport:
    config = _config(thread_id)
    snapshot = await _load_snapshot(config)
    if _pending_interrupt(snapshot) is None:
        raise HTTPException(409, "No approval pending")
    values = await app.state.graph.ainvoke(
        Command(resume={"approved": body.approved, "reviewer_note": body.reviewer_note}),
        config=config,
    )
    return _state_to_report(
        thread_id, values, _extract_interrupt_payload(values.get("__interrupt__"))
    )


@app.post("/investigate/stream")
async def stream_investigation(body: InvestigateRequest):
    thread_id = body.thread_id or uuid4().hex
    config = _config(thread_id)

    async def events():
        async for update in app.state.graph.astream(
            {**body.model_dump(), "thread_id": thread_id},
            config=config,
            stream_mode="updates",
        ):
            if "__interrupt__" not in update:
                yield f"event: node_update\ndata: {json.dumps(update, default=str)}\n\n"

        snapshot = await _load_snapshot(config)
        payload = _pending_interrupt(snapshot)
        report = _state_to_report(thread_id, snapshot.values, payload)
        event = "interrupt" if payload is not None else "complete"
        data = json.dumps(report.model_dump(mode="json"), default=str)
        yield f"event: {event}\ndata: {data}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")

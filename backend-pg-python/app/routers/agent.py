# backend-pg-python/app/routers/agent.py
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone
import json
import math
import os
import re
from typing import Any, Literal
import uuid

import asyncpg
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

router = APIRouter(tags=["agent"])

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
HOUSE_CODE_RE = re.compile(
    r"\b(?:house\s*(?:with\s*)?code|code)\s*[:#-]?\s*([A-Za-z0-9_-]+)",
    re.IGNORECASE,
)
SQLALCHEMY_PG_SCHEME_RE = re.compile(r"^(postgres(?:ql)?)\+[^:]+://", re.IGNORECASE)

AgentRunStatus = Literal[
    "running",
    "awaiting_approval",
    "completed",
    "failed",
    "rejected",
]
AgentApprovalStatus = Literal["pending", "approved", "rejected"]

_pool: asyncpg.Pool | None = None


def _normalize_asyncpg_dsn(raw_dsn: str) -> str:
    cleaned = raw_dsn.strip()
    return SQLALCHEMY_PG_SCHEME_RE.sub(r"\1://", cleaned, count=1)


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        raw_dsn = os.getenv("DATABASE_URL")
        if not raw_dsn:
            raise RuntimeError("DATABASE_URL environment variable is not set.")
        dsn = _normalize_asyncpg_dsn(raw_dsn)
        _pool = await asyncpg.create_pool(dsn=dsn, min_size=1, max_size=10)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------


class AgentStepTrace(BaseModel):
    stepIndex: int
    nodeOrAgent: str
    toolName: str | None = None
    summary: str
    timestamp: str | datetime | None = None


class ProposedAction(BaseModel):
    toolName: str
    actionSummary: str
    payload: dict[str, Any] = Field(default_factory=dict)


class TsAgentExecutionResponse(BaseModel):
    status: Literal["completed", "awaiting_approval", "failed"]
    steps: list[AgentStepTrace] = Field(default_factory=list)
    proposedAction: ProposedAction | None = None
    output: dict[str, Any] | str | None = None
    error: str | None = None


class ApprovalSummary(BaseModel):
    id: str
    runId: str
    threadId: str
    toolName: str
    actionSummary: str
    proposedPayload: dict[str, Any]
    status: AgentApprovalStatus
    decisionNote: str | None = None
    decidedAt: Any | None = None
    createdAt: Any


class AgentRunResponse(BaseModel):
    id: str
    threadId: str
    userId: str
    status: AgentRunStatus
    prompt: str
    steps: list[AgentStepTrace]
    pendingApproval: ApprovalSummary | None = None
    output: dict[str, Any] | str | None = None
    error: str | None = None
    createdAt: Any
    updatedAt: Any


class StartAgentRunRequest(BaseModel):
    prompt: str
    threadId: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)
    userId: str | None = None


class ResolveApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = None


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------


def is_uuid(value: str) -> bool:
    return bool(UUID_RE.match(value.strip()))


def parse_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        cleaned = value.strip()
        if re.fullmatch(r"\d+", cleaned):
            parsed = int(cleaned)
            return parsed if parsed > 0 else None
    return None


def first_non_empty(*values: Any) -> str | None:
    for v in values:
        if v is not None:
            s = str(v).strip()
            if s != "":
                return s
    return None


def parse_iso_date_or_default(value: str | None, fallback: datetime) -> datetime:
    if not value:
        return fallback
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed
    except ValueError:
        return fallback


def extract_role(context: dict[str, Any]) -> Literal["tenant", "owner"]:
    raw = str(context.get("role") or "tenant").strip().lower()
    return "owner" if raw == "owner" else "tenant"


def extract_house_code(context: dict[str, Any], prompt: str) -> str:
    from_ctx = first_non_empty(context.get("houseCode"), context.get("house_code"))
    if from_ctx:
        return from_ctx

    match = HOUSE_CODE_RE.search(prompt)
    return match.group(1).strip() if match else ""


def parse_json_field(value: Any, fallback: Any) -> Any:
    if value is None:
        return fallback
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return fallback
    return value


def _record_to_dict(record: asyncpg.Record | None) -> dict[str, Any]:
    if record is None:
        return {}
    return {str(k): v for k, v in record.items()}


async def extract_user_id(
    request: Request,
    body: StartAgentRunRequest | ResolveApprovalRequest | None = None,
) -> str:
    state_user = getattr(request.state, "user", None)
    candidate: Any = None

    if isinstance(state_user, dict):
        candidate = (
            state_user.get("id")
            or state_user.get("sub")
            or state_user.get("userId")
        )
    elif state_user is not None:
        candidate = (
            getattr(state_user, "id", None)
            or getattr(state_user, "sub", None)
            or getattr(state_user, "userId", None)
        )

    if candidate is None:
        candidate = request.headers.get("x-user-id")

    if candidate is None and isinstance(body, StartAgentRunRequest):
        candidate = body.userId

    if isinstance(candidate, str) and candidate.strip():
        return candidate.strip()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"message": "Authenticated user ID is missing"},
    )


# ---------------------------------------------------------------------------
# House Lookup & Agent Execution Logic
# ---------------------------------------------------------------------------


async def find_available_house_by_code(
    db: asyncpg.Pool | asyncpg.Connection, house_code: str
) -> dict[str, Any]:
    cleaned = house_code.strip()
    row = await db.fetchrow(
        """
        SELECT *
        FROM houses
        WHERE LOWER(house_code) = LOWER($1)
          AND booked IS DISTINCT FROM TRUE
        LIMIT 1
        """,
        cleaned,
    )
    if not row:
        raise ValueError(f"No available house was found with house code '{cleaned}'.")
    return _record_to_dict(row)


async def find_house_by_code_for_owner(
    db: asyncpg.Pool | asyncpg.Connection, house_code: str, owner_id: str
) -> dict[str, Any]:
    cleaned_code = house_code.strip()
    owner_num = parse_positive_int(owner_id)
    if owner_num is None:
        raise ValueError(f"Invalid numeric ownerId '{owner_id}'.")

    row = await db.fetchrow(
        """
        SELECT *
        FROM houses
        WHERE LOWER(house_code) = LOWER($1)
          AND owner_id = $2
        LIMIT 1
        """,
        cleaned_code,
        owner_num,
    )
    if not row:
        raise ValueError(
            f"No house was found with house code '{cleaned_code}' for owner '{owner_id}'."
        )
    return _record_to_dict(row)


async def execute_ts_agent_invoke(
    db: asyncpg.Pool | asyncpg.Connection,
    *,
    user_id: str,
    prompt: str,
    context: dict[str, Any],
) -> TsAgentExecutionResponse:
    role = extract_role(context)
    house_code = extract_house_code(context, prompt)

    if not house_code:
        return TsAgentExecutionResponse(
            status="failed",
            steps=[],
            error="Provide a houseCode to look up a house.",
        )

    if role == "owner":
        try:
            house = await find_house_by_code_for_owner(db, house_code, user_id)
            resolved_code = str(house.get("house_code") or house_code)
            rent_price = (
                house.get("rent_price")
                if "rent_price" in house
                else house.get("RentPrice")
            )

            return TsAgentExecutionResponse(
                status="completed",
                steps=[
                    AgentStepTrace(
                        stepIndex=0,
                        nodeOrAgent="owner_house_lookup",
                        toolName="findHouseByCodeForOwner",
                        summary=f"Resolved house {resolved_code} for owner {user_id}.",
                    ),
                    AgentStepTrace(
                        stepIndex=1,
                        nodeOrAgent="owner_status_summary",
                        toolName=None,
                        summary=f"Prepared house summary for {resolved_code}.",
                    ),
                ],
                proposedAction=None,
                output={
                    "role": "owner",
                    "houseCode": resolved_code,
                    "houseId": house.get("id"),
                    "city": house.get("city"),
                    "state": house.get("state"),
                    "street": house.get("street"),
                    "RentPrice": rent_price,
                    "checkIn": context.get("checkIn"),
                    "checkOut": context.get("checkOut"),
                },
                error=None,
            )
        except Exception as err:
            return TsAgentExecutionResponse(
                status="failed",
                steps=[
                    AgentStepTrace(
                        stepIndex=0,
                        nodeOrAgent="owner_house_lookup",
                        toolName="findHouseByCodeForOwner",
                        summary=f"Owner house lookup failed for code {house_code}.",
                    )
                ],
                error=str(err) or "Owner house lookup failed.",
            )

    try:
        house = await find_available_house_by_code(db, house_code)
    except Exception as err:
        return TsAgentExecutionResponse(
            status="failed",
            steps=[
                AgentStepTrace(
                    stepIndex=0,
                    nodeOrAgent="house_lookup",
                    toolName="findAvailableHouseByCode",
                    summary=f"House lookup failed for code {house_code}.",
                )
            ],
            error=str(err) or "House lookup failed.",
        )

    owner_id = (
        house.get("owner_id") if "owner_id" in house else house.get("ownerId")
    )
    if not house.get("id") or not owner_id:
        return TsAgentExecutionResponse(
            status="failed",
            steps=[
                AgentStepTrace(
                    stepIndex=0,
                    nodeOrAgent="house_lookup",
                    toolName="findAvailableHouseByCode",
                    summary=f"Found house {house_code}, but its owner or ID is missing.",
                )
            ],
            error="The available house record is missing its ownerId or database ID.",
        )

    location = ", ".join(
        part
        for part in [
            str(house.get("city") or "").strip(),
            str(house.get("state") or "").strip(),
        ]
        if part
    )
    resolved_code = str(house.get("house_code") or house_code)
    rent_price = (
        house.get("rent_price") if "rent_price" in house else house.get("RentPrice")
    )

    return TsAgentExecutionResponse(
        status="awaiting_approval",
        steps=[
            AgentStepTrace(
                stepIndex=0,
                nodeOrAgent="house_lookup",
                toolName="findAvailableHouseByCode",
                summary=f"Found available house {resolved_code}.",
            ),
            AgentStepTrace(
                stepIndex=1,
                nodeOrAgent="booking_planner",
                toolName="confirmBookingInBackend",
                summary=f"Prepared the booking proposal for house {resolved_code}.",
            ),
        ],
        proposedAction=ProposedAction(
            toolName="confirmBookingInBackend",
            actionSummary=(
                f"Create a booking for {resolved_code} in {location}"
                if location
                else f"Create a booking for {resolved_code}"
            ),
            payload={
                "ownerId": owner_id,
                "ownerfullname": (
                    house.get("ownerfullname")
                    if "ownerfullname" in house
                    else house.get("owner_fullname")
                ),
                "owneremail": (
                    house.get("owneremail")
                    if "owneremail" in house
                    else house.get("owner_email")
                ),
                "tenantId": user_id,
                "tenantfullname": context.get("tenantfullname"),
                "tenantemail": context.get("tenantemail"),
                "houseId": house.get("id"),
                "houseCode": resolved_code,
                "state": house.get("state"),
                "city": house.get("city"),
                "street": house.get("street"),
                "image": house.get("image"),
                "RentPrice": rent_price,
                "checkIn": context.get("checkIn"),
                "checkOut": context.get("checkOut"),
            },
        ),
        output=None,
        error=None,
    )


# ---------------------------------------------------------------------------
# Serialization & Run State Helpers
# ---------------------------------------------------------------------------


def to_approval_summary(row: dict[str, Any] | asyncpg.Record) -> dict[str, Any]:
    r = _record_to_dict(row) if isinstance(row, asyncpg.Record) else row
    return {
        "id": str(r["id"]),
        "runId": str(r["run_id"]),
        "threadId": str(r["thread_id"]),
        "toolName": str(r["tool_name"]),
        "actionSummary": str(r["action_summary"]),
        "proposedPayload": parse_json_field(r.get("proposed_payload"), {}),
        "status": r["status"],
        "decisionNote": r.get("decision_note"),
        "decidedAt": r.get("decided_at"),
        "createdAt": r.get("created_at"),
    }


def to_run_response(
    run_row: dict[str, Any] | asyncpg.Record,
    approval_row: dict[str, Any] | asyncpg.Record | None = None,
) -> dict[str, Any]:
    r = _record_to_dict(run_row) if isinstance(run_row, asyncpg.Record) else run_row
    a = (
        _record_to_dict(approval_row)
        if isinstance(approval_row, asyncpg.Record)
        else approval_row
    )
    return {
        "id": str(r["id"]),
        "threadId": str(r["thread_id"]),
        "userId": str(r["user_id"]),
        "status": r["status"],
        "prompt": str(r["prompt"]),
        "steps": parse_json_field(r.get("steps"), []),
        "pendingApproval": (
            to_approval_summary(a) if a and a.get("status") == "pending" else None
        ),
        "output": parse_json_field(r.get("output"), None),
        "error": r.get("error"),
        "createdAt": r.get("created_at"),
        "updatedAt": r.get("updated_at"),
    }


async def update_run_row(
    db: asyncpg.Pool | asyncpg.Connection,
    run_id: str,
    *,
    status_val: AgentRunStatus,
    steps: Sequence[dict[str, Any] | AgentStepTrace],
    pending_approval_id: str | None,
    output: dict[str, Any] | str | None,
    error: str | None,
) -> dict[str, Any]:
    serialized_steps = [
        s.model_dump(mode="json") if isinstance(s, AgentStepTrace) else s
        for s in (steps or [])
    ]
    row = await db.fetchrow(
        """
        UPDATE agent_runs
        SET status = $2,
            steps = $3::jsonb,
            pending_approval_id = $4,
            output = $5::jsonb,
            error = $6,
            updated_at = NOW()
        WHERE id = $1
        RETURNING *
        """,
        run_id,
        status_val,
        json.dumps(serialized_steps),
        pending_approval_id,
        None if output is None else json.dumps(output),
        error,
    )
    return _record_to_dict(row)


async def apply_agent_outcome(
    db: asyncpg.Pool | asyncpg.Connection,
    run_row: dict[str, Any],
    outcome: TsAgentExecutionResponse,
    append_steps: bool = False,
) -> dict[str, Any]:
    current_steps: list[dict[str, Any]] = parse_json_field(run_row.get("steps"), [])
    next_steps: list[dict[str, Any] | AgentStepTrace] = list(current_steps)

    if outcome.steps:
        mapped: list[dict[str, Any] | AgentStepTrace] = []
        for idx, step in enumerate(outcome.steps):
            ts = (
                step.timestamp.isoformat()
                if isinstance(step.timestamp, datetime)
                else (step.timestamp or datetime.now(timezone.utc).isoformat())
            )
            mapped.append(
                {
                    "stepIndex": len(current_steps) + idx if append_steps else idx,
                    "nodeOrAgent": step.nodeOrAgent,
                    "toolName": step.toolName,
                    "summary": step.summary,
                    "timestamp": ts,
                }
            )
        next_steps = [*current_steps, *mapped] if append_steps else mapped

    if outcome.status == "awaiting_approval":
        if not outcome.proposedAction:
            updated_no_action = await update_run_row(
                db,
                str(run_row["id"]),
                status_val="failed",
                steps=next_steps,
                pending_approval_id=None,
                output=parse_json_field(run_row.get("output"), None),
                error="Agent paused for approval without proposedAction",
            )
            return to_run_response(updated_no_action)

        approval_id = str(uuid.uuid4())
        approval_rec = await db.fetchrow(
            """
            INSERT INTO agent_approvals (
                id, run_id, thread_id, user_id, tool_name, action_summary,
                proposed_payload, status, decision_note, decided_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, 'pending', NULL, NULL)
            RETURNING *
            """,
            approval_id,
            str(run_row["id"]),
            str(run_row["thread_id"]),
            str(run_row["user_id"]),
            outcome.proposedAction.toolName,
            outcome.proposedAction.actionSummary,
            json.dumps(outcome.proposedAction.payload or {}),
        )
        approval_row: dict[str, Any] = _record_to_dict(approval_rec)

        updated_awaiting = await update_run_row(
            db,
            str(run_row["id"]),
            status_val="awaiting_approval",
            steps=next_steps,
            pending_approval_id=str(approval_row["id"]),
            output=parse_json_field(run_row.get("output"), None),
            error=None,
        )
        return to_run_response(updated_awaiting, approval_row)

    if outcome.status == "failed":
        updated_failed = await update_run_row(
            db,
            str(run_row["id"]),
            status_val="failed",
            steps=next_steps,
            pending_approval_id=None,
            output=parse_json_field(run_row.get("output"), None),
            error=outcome.error or "Agent execution failed",
        )
        return to_run_response(updated_failed)

    updated_completed = await update_run_row(
        db,
        str(run_row["id"]),
        status_val="completed",
        steps=next_steps,
        pending_approval_id=None,
        output=outcome.output,
        error=None,
    )
    return to_run_response(updated_completed)


# ---------------------------------------------------------------------------
# Route Handlers
# ---------------------------------------------------------------------------


@router.post("/runs", response_model=AgentRunResponse)
async def start_agent_run(request: Request, body: StartAgentRunRequest):
    user_id = await extract_user_id(request, body)
    prompt = body.prompt.strip() if isinstance(body.prompt, str) else ""
    if not prompt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "prompt is required"},
        )

    thread_id = (
        body.threadId.strip()
        if isinstance(body.threadId, str) and body.threadId.strip()
        else f"thread_{uuid.uuid4()}"
    )
    run_id = str(uuid.uuid4())

    pool = await get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO agent_runs (
            id, thread_id, user_id, status, prompt, steps,
            pending_approval_id, output, error
        )
        VALUES ($1, $2, $3, 'running', $4, '[]'::jsonb, NULL, NULL, NULL)
        RETURNING *
        """,
        run_id,
        thread_id,
        user_id,
        prompt,
    )
    run_row = _record_to_dict(row)

    try:
        outcome = await execute_ts_agent_invoke(
            pool,
            user_id=user_id,
            prompt=prompt,
            context=body.context or {},
        )
        dto = await apply_agent_outcome(pool, run_row, outcome, append_steps=False)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=json.loads(json.dumps(dto, default=str)),
        )
    except Exception as err:
        failed_row = await update_run_row(
            pool,
            str(run_row["id"]),
            status_val="failed",
            steps=parse_json_field(run_row.get("steps"), []),
            pending_approval_id=None,
            output=None,
            error=str(err) or "Agent invocation failed",
        )
        dto = to_run_response(failed_row)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=json.loads(json.dumps(dto, default=str)),
        )


@router.get("/runs", response_model=list[AgentRunResponse])
async def get_agent_runs(
    request: Request,
    limit: int = Query(default=20),
):
    user_id = await extract_user_id(request)
    safe_limit = min(max(int(limit), 1), 100) if math.isfinite(limit) else 20

    pool = await get_pool()
    run_records = await pool.fetch(
        """
        SELECT *
        FROM agent_runs
        WHERE user_id = $1
        ORDER BY created_at DESC
        LIMIT $2
        """,
        user_id,
        safe_limit,
    )

    pending_ids = [
        str(r["pending_approval_id"])
        for r in run_records
        if r["pending_approval_id"] is not None
    ]

    by_id: dict[str, dict[str, Any]] = {}
    if pending_ids:
        app_records = await pool.fetch(
            """
            SELECT *
            FROM agent_approvals
            WHERE id = ANY($1::uuid[]) AND user_id = $2
            """,
            pending_ids,
            user_id,
        )
        for a in app_records:
            a_dict = _record_to_dict(a)
            by_id[str(a_dict["id"])] = a_dict

    payload = [
        to_run_response(
            _record_to_dict(r),
            by_id.get(str(r["pending_approval_id"]))
            if r["pending_approval_id"] is not None
            else None,
        )
        for r in run_records
    ]
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=json.loads(json.dumps(payload, default=str)),
    )


@router.get("/approvals/pending", response_model=list[ApprovalSummary])
async def get_pending_approvals(request: Request):
    user_id = await extract_user_id(request)
    pool = await get_pool()
    records = await pool.fetch(
        """
        SELECT *
        FROM agent_approvals
        WHERE user_id = $1 AND status = 'pending'
        ORDER BY created_at DESC
        """,
        user_id,
    )
    payload = [to_approval_summary(_record_to_dict(r)) for r in records]
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=json.loads(json.dumps(payload, default=str)),
    )


@router.get("/runs/{run_id}", response_model=AgentRunResponse)
async def get_agent_run_by_id(request: Request, run_id: str):
    user_id = await extract_user_id(request)
    if not is_uuid(run_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid run ID"},
        )

    pool = await get_pool()
    run_rec = await pool.fetchrow(
        "SELECT * FROM agent_runs WHERE id = $1 LIMIT 1",
        run_id,
    )
    if not run_rec:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Agent run not found"},
        )

    run_row = _record_to_dict(run_rec)
    if str(run_row["user_id"]) != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": "Forbidden"},
        )

    approval_row: dict[str, Any] | None = None
    if run_row.get("pending_approval_id") is not None:
        app_rec = await pool.fetchrow(
            "SELECT * FROM agent_approvals WHERE id = $1 AND user_id = $2 LIMIT 1",
            str(run_row["pending_approval_id"]),
            user_id,
        )
        if app_rec:
            approval_row = _record_to_dict(app_rec)

    payload = to_run_response(run_row, approval_row)
    return JSONResponse(
        status_code=status.HTTP_200_OK,
        content=json.loads(json.dumps(payload, default=str)),
    )


@router.post("/approvals/{approval_id}/decision", response_model=AgentRunResponse)
async def resolve_agent_approval(
    request: Request,
    approval_id: str,
    body: ResolveApprovalRequest,
):
    user_id = await extract_user_id(request, body)
    if not is_uuid(approval_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"message": "Invalid approval ID"},
        )

    decision = body.decision
    note = (
        body.note.strip()
        if isinstance(body.note, str) and body.note.strip()
        else None
    )

    pool = await get_pool()
    existing_rec = await pool.fetchrow(
        "SELECT * FROM agent_approvals WHERE id = $1 LIMIT 1",
        approval_id,
    )
    if not existing_rec:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Approval request not found"},
        )

    existing = _record_to_dict(existing_rec)
    if str(existing["user_id"]) != user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"message": "Forbidden"},
        )

    next_status: AgentApprovalStatus = (
        "approved" if decision == "approve" else "rejected"
    )

    claimed_rec = await pool.fetchrow(
        """
        UPDATE agent_approvals
        SET status = $3,
            decision_note = $4,
            decided_at = NOW(),
            updated_at = NOW()
        WHERE id = $1 AND user_id = $2 AND status = 'pending'
        RETURNING *
        """,
        str(existing["id"]),
        user_id,
        next_status,
        note,
    )
    if not claimed_rec:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"message": f"Approval request is already {existing['status']}"},
        )
    claimed = _record_to_dict(claimed_rec)

    run_rec = await pool.fetchrow(
        "SELECT * FROM agent_runs WHERE id = $1 LIMIT 1",
        str(claimed["run_id"]),
    )
    if not run_rec:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"message": "Associated agent run not found"},
        )
    run_row = _record_to_dict(run_rec)

    if decision == "reject":
        steps: list[dict[str, Any]] = parse_json_field(run_row.get("steps"), [])
        updated_run = await update_run_row(
            pool,
            str(run_row["id"]),
            status_val="rejected",
            pending_approval_id=None,
            steps=[
                *steps,
                {
                    "stepIndex": len(steps),
                    "nodeOrAgent": "hitl_gate",
                    "toolName": "confirmBookingInBackend",
                    "summary": note or "Action rejected by user",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
            ],
            output={"approved": False, "reason": note or "Action rejected by user"},
            error=None,
        )
        dto = to_run_response(updated_run, claimed)
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=json.loads(json.dumps(dto, default=str)),
        )

    run_row = await update_run_row(
        pool,
        str(run_row["id"]),
        status_val="running",
        pending_approval_id=None,
        steps=parse_json_field(run_row.get("steps"), []),
        output=parse_json_field(run_row.get("output"), None),
        error=None,
    )

    proposed_payload: dict[str, Any] = parse_json_field(
        claimed.get("proposed_payload"), {}
    )
    owner_num = parse_positive_int(proposed_payload.get("ownerId"))
    house_num = parse_positive_int(
        proposed_payload.get("houseId")
        if "houseId" in proposed_payload
        else proposed_payload.get("propertyId")
    )
    house_code = first_non_empty(
        proposed_payload.get("houseCode"), proposed_payload.get("house_code")
    )

    missing = [
        item
        for item in [
            "ownerId" if owner_num is None else None,
            "houseId" if house_num is None else None,
            "houseCode" if not house_code else None,
        ]
        if item is not None
    ]

    if missing:
        dto = await apply_agent_outcome(
            pool,
            run_row,
            TsAgentExecutionResponse(
                status="failed",
                steps=[
                    AgentStepTrace(
                        stepIndex=1,
                        nodeOrAgent="hitl_gate",
                        toolName="confirmBookingInBackend",
                        summary="The approved booking is missing required house fields.",
                    )
                ],
                error=f"Approved booking is missing required house data: {', '.join(missing)}.",
            ),
            append_steps=True,
        )
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=json.loads(json.dumps(dto, default=str)),
        )

    async with pool.acquire() as conn:
        try:
            async with conn.transaction():
                existing_booking = await conn.fetchrow(
                    "SELECT * FROM booking_details WHERE agent_run_id = $1 LIMIT 1",
                    str(run_row["id"]),
                )

                if existing_booking:
                    eb_dict = _record_to_dict(existing_booking)
                    booking_result: dict[str, Any] = {
                        "booking": eb_dict,
                        "bookingId": str(eb_dict.get("id") or ""),
                        "houseBookedUpdated": True,
                        "message": "Agent booking already exists for this run.",
                    }
                else:
                    tenant_num = (
                        parse_positive_int(proposed_payload.get("tenantId"))
                        or parse_positive_int(user_id)
                        or 0
                    )
                    tenant_fullname = (
                        first_non_empty(proposed_payload.get("tenantfullname")) or ""
                    )
                    tenant_email = (
                        first_non_empty(proposed_payload.get("tenantemail")) or ""
                    )

                    if tenant_num > 0:
                        user_rec = await conn.fetchrow(
                            "SELECT full_name AS fullname, email FROM users WHERE id = $1 LIMIT 1",
                            tenant_num,
                        )
                        if user_rec:
                            user_dict = _record_to_dict(user_rec)
                            tenant_fullname = tenant_fullname or (
                                user_dict.get("fullname") or ""
                            )
                            tenant_email = tenant_email or (
                                user_dict.get("email") or ""
                            )

                    now = datetime.now(timezone.utc)
                    check_in_str = first_non_empty(
                        proposed_payload.get("checkIn"),
                        proposed_payload.get("check_in"),
                    )
                    check_out_str = first_non_empty(
                        proposed_payload.get("checkOut"),
                        proposed_payload.get("check_out"),
                    )
                    check_in = parse_iso_date_or_default(check_in_str, now)
                    check_out = parse_iso_date_or_default(check_out_str, check_in)
                    left_days = max(
                        0,
                        round((check_out.timestamp() - check_in.timestamp()) / 86_400),
                    )
                    try:
                        nightly_rate = float(proposed_payload.get("RentPrice") or 0)
                    except (TypeError, ValueError):
                        nightly_rate = 0.0

                    cleaned_note = (
                        first_non_empty(note, proposed_payload.get("approvalNote"))
                        or ""
                    )[:500]
                    initial_amount = round(nightly_rate * max(1, left_days), 2)

                    created_rec = await conn.fetchrow(
                        """
                        INSERT INTO booking_details (
                            owner_id, ownerfullname, owneremail,
                            tenant_id, tenantfullname, tenantemail,
                            house_id, house_code, state, city, street, image,
                            booked_at, owner_checked, approval_status, approval_note,
                            agent_run_id, leftdays, contract_init_day,
                            initial_amount_to_pay, payment_status, notification,
                            contract, maintenace_request, maintenace_request_status,
                            last_payment_date
                        )
                        VALUES (
                            $1, $2, $3,
                            $4, $5, $6,
                            $7, $8, $9, $10, $11, $12,
                            $13, FALSE, 'approved', $14,
                            $15, $16, $17,
                            $18, 'unpaid', $19,
                            FALSE, '', 'None',
                            $20
                        )
                        RETURNING *
                        """,
                        owner_num,
                        first_non_empty(proposed_payload.get("ownerfullname")) or "",
                        first_non_empty(proposed_payload.get("owneremail")) or "",
                        tenant_num,
                        tenant_fullname,
                        tenant_email,
                        house_num,
                        house_code,
                        first_non_empty(proposed_payload.get("state")) or "",
                        first_non_empty(proposed_payload.get("city")) or "",
                        first_non_empty(proposed_payload.get("street")) or "",
                        first_non_empty(proposed_payload.get("image")) or "",
                        now,
                        cleaned_note,
                        str(run_row["id"]),
                        left_days,
                        check_in,
                        initial_amount,
                        f"Agent stay {check_in_str or ''} to {check_out_str or ''}"[
                            :100
                        ],
                        now,
                    )
                    created = _record_to_dict(created_rec)

                    house_update_status = await conn.execute(
                        "UPDATE houses SET booked = TRUE, updated_at = NOW() WHERE id = $1",
                        house_num,
                    )
                    updated_count = 0
                    if house_update_status.startswith("UPDATE "):
                        try:
                            updated_count = int(house_update_status.split(" ", 1)[1])
                        except ValueError:
                            updated_count = 0

                    booking_result = {
                        "booking": created,
                        "bookingId": str(created.get("id") or ""),
                        "houseBookedUpdated": updated_count > 0,
                        "message": "Agent booking created successfully.",
                    }

            dto = await apply_agent_outcome(
                pool,
                run_row,
                TsAgentExecutionResponse(
                    status="completed",
                    steps=[
                        AgentStepTrace(
                            stepIndex=1,
                            nodeOrAgent="hitl_gate",
                            toolName="confirmBookingInBackend",
                            summary="Approved and created the booking in the backend.",
                        )
                    ],
                    proposedAction=None,
                    output={"approved": True, "booking": booking_result},
                    error=None,
                ),
                append_steps=True,
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content=json.loads(json.dumps(dto, default=str)),
            )
        except Exception as err:
            dto = await apply_agent_outcome(
                pool,
                run_row,
                TsAgentExecutionResponse(
                    status="failed",
                    steps=[
                        AgentStepTrace(
                            stepIndex=1,
                            nodeOrAgent="hitl_gate",
                            toolName="confirmBookingInBackend",
                            summary="The approved booking could not be created.",
                        )
                    ],
                    error=str(err) or "The approved booking could not be created.",
                ),
                append_steps=True,
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content=json.loads(json.dumps(dto, default=str)),
            )
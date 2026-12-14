import json
import os
import secrets
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field, NonNegativeInt, PositiveFloat

from .db import Repository, encode, engine, now
from .incidents import detail
from .security import DB

router = APIRouter(prefix="/api")
Label = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.:/-]{1,160}$")]


class Step(BaseModel):
    name: Label
    type: Label
    status: Literal["OK", "ERROR"]
    startMs: NonNegativeInt
    durationMs: NonNegativeInt
    error: Label | None = None
    model: str | None = Field(None, max_length=160)
    inputTokens: NonNegativeInt | None = None
    outputTokens: NonNegativeInt | None = None


class Timeline(BaseModel):
    executionId: UUID
    traceId: str = Field(pattern=r"^[a-f0-9]{32}$")
    startedAt: PositiveFloat
    durationMs: NonNegativeInt
    incidentId: int | None = None
    taskId: int | None = None
    threadId: str | None = Field(None, max_length=120)
    spans: list[Step] = Field(max_length=512)


async def persist(db, body):
    await db.run(
        """INSERT INTO ops_request_trace(user_id,trace_id,execution_id,spans_json,created_at)
        VALUES(:u,:t,:e,:j,:a) ON DUPLICATE KEY UPDATE id=id""",
        u=db.uid,
        t=body.traceId,
        e=str(body.executionId),
        j=body.model_dump_json(),
        a=now(),
    )


@router.post("/ai/traces")
async def save(body: Timeline, key: str = Header(alias="X-AI-Service-Key"), db=DB):
    expected = os.getenv("AIOPS_AI_SERVICE_KEY", "")
    if len(expected) < 32 or not secrets.compare_digest(expected, key):
        raise HTTPException(403)
    await persist(db, body)


@router.get("/ai/traces/{traceId}")
async def traces(traceId: str, db=DB):
    rows = await db.all(
        "SELECT spans_json FROM ops_request_trace WHERE user_id=:u AND trace_id=:t ORDER BY id LIMIT 50",
        u=db.uid,
        t=traceId,
    )
    if not rows:
        raise HTTPException(404)
    return [json.loads(row["spans_json"]) for row in rows]


@router.get("/investigation-traces/{traceId}")
async def incident_trace(traceId: str, db=DB):
    if len(traceId) != 32 or not all(ch in "0123456789abcdef" for ch in traceId):
        raise HTTPException(400)
    row = await db.require(
        "SELECT incident_id FROM ops_investigation_run WHERE requested_by=:u AND (result_trace_id=:t OR trace_parent LIKE :p)",
        u=db.uid,
        t=traceId,
        p="00-" + traceId + "-%",
    )
    return {
        "incidentId": row["incident_id"],
        "incident": await detail(row["incident_id"], db),
    }


async def record_evaluation(
    run_id, mode, dataset, model, prompt, retrieval, duration_ms, metrics, status
):
    async with engine().begin() as c:
        await Repository(c).insert(
            "ops_evaluation_run",
            evaluation_run_id=str(UUID(str(run_id))),
            agent_mode=mode,
            dataset_version=dataset,
            model_name=model,
            prompt_version=prompt,
            retrieval_config=retrieval,
            execution_time=duration_ms,
            metrics_json=encode(metrics),
            result_status=status,
        )

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from .db import now
from .security import DB

router = APIRouter(prefix="/api")
KEY = Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9_-]{8,80}$")


class Create(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    serverId: int
    description: str | None = Field(None, max_length=2000)
    alertIds: list[int] = Field(max_length=20)


class Status(BaseModel):
    status: Literal["OPEN", "INVESTIGATING", "RESOLVED"]


class Review(BaseModel):
    helpful: bool
    note: str | None = Field(None, max_length=2000)


async def get(db, id, level="read", lock=False):
    row = await db.require(
        "SELECT * FROM ops_incident WHERE id=:i" + (" FOR UPDATE" if lock else ""), i=id
    )
    await db.workspace(row["cluster_id"], level)
    return row


async def log(db, id, action, detail=None):
    await db.insert(
        "ops_incident_history",
        incident_id=id,
        actor_user_id=db.uid,
        action=action,
        detail=detail,
        created_at=now(),
    )


async def create(db, body, *, source_alert_id=None, source_run_id=None):
    node = await db.node(body.serverId)
    id = await db.insert(
        "ops_incident",
        server_id=node["id"],
        cluster_id=node["cluster_id"],
        title=body.title,
        description=body.description,
        status="OPEN",
        created_by=db.uid,
        created_at=now(),
        updated_at=now(),
        source_alert_id=source_alert_id,
        source_run_id=source_run_id,
    )
    for aid in set(body.alertIds):
        await db.require(
            "SELECT id FROM ops_alert_event WHERE id=:a AND server_id=:s AND cluster_id=:c",
            a=aid,
            s=node["id"],
            c=node["cluster_id"],
        )
        await db.insert("ops_incident_alert", incident_id=id, alert_id=aid)
    await log(db, id, "CREATED")
    return await get(db, id)


async def enqueue(db, id, key):
    await get(db, id, lock=True)
    row = await db.one(
        "SELECT id,status FROM ops_investigation_run WHERE incident_id=:i AND requested_by=:u AND request_key=:k",
        i=id,
        u=db.uid,
        k=key,
    )
    if row:
        return row
    if await db.one(
        "SELECT id FROM ops_investigation_run WHERE incident_id=:i AND status IN ('PENDING','RUNNING')",
        i=id,
    ):
        raise HTTPException(409, "调查已在执行")
    from ..telemetry import current

    trace = current()
    parent = None
    if trace:
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        carrier = {}
        TraceContextTextMapPropagator().inject(carrier)
        parent = carrier.get("traceparent")
    pk = await db.insert(
        "ops_investigation_run",
        incident_id=id,
        requested_by=db.uid,
        request_key=key,
        status="PENDING",
        created_at=now(),
        trace_parent=parent,
    )
    await log(db, id, "INVESTIGATION_REQUESTED", str(pk))
    return {"id": pk, "status": "PENDING"}


@router.get("/incidents")
async def listing(db=DB):
    return await db.all(
        """SELECT i.* FROM ops_incident i JOIN ops_cluster c ON c.id=i.cluster_id JOIN ops_cluster_member m
    ON m.cluster_id=c.id WHERE c.status='ACTIVE' AND m.user_id=:u AND m.status='ACTIVE' ORDER BY i.id DESC LIMIT 200""",
        u=db.uid,
    )


@router.post("/incidents")
async def opened(body: Create, db=DB):
    return await create(db, body)


@router.get("/incidents/{id}")
async def detail(id: int, db=DB):
    row = await get(db, id)
    row["alerts"] = await db.all(
        "SELECT a.* FROM ops_alert_event a JOIN ops_incident_alert l ON l.alert_id=a.id WHERE l.incident_id=:i",
        i=id,
    )
    row["history"] = await db.all(
        "SELECT * FROM ops_incident_history WHERE incident_id=:i ORDER BY id", i=id
    )
    row["runs"] = await db.all(
        "SELECT id,incident_id,requested_by,status,created_at,started_at,finished_at,error_code,progress_json,recovery_attempts FROM ops_investigation_run WHERE incident_id=:i AND requested_by=:u ORDER BY id DESC",
        i=id,
        u=db.uid,
    )
    row["reports"] = await db.all(
        "SELECT d.* FROM ops_diagnosis_report d JOIN ops_investigation_run r ON r.id=d.run_id WHERE d.incident_id=:i AND r.requested_by=:u ORDER BY d.id DESC",
        i=id,
        u=db.uid,
    )
    return row


@router.patch("/incidents/{id}/status")
async def status(id: int, body: Status, db=DB):
    await get(db, id, "operate", True)
    await db.update("ops_incident", id, status=body.status, updated_at=now())
    await log(db, id, "STATUS_CHANGED", body.status)


@router.post("/incidents/{id}/investigations")
async def investigate(id: int, key: str = KEY, db=DB):
    return await enqueue(db, id, key)


@router.post("/diagnosis-reports/{id}/review")
async def review(id: int, body: Review, db=DB):
    report = await db.require(
        "SELECT d.incident_id FROM ops_diagnosis_report d JOIN ops_investigation_run r ON r.id=d.run_id WHERE d.id=:i AND r.requested_by=:u",
        i=id,
        u=db.uid,
    )
    await get(db, report["incident_id"])
    await db.update(
        "ops_diagnosis_report",
        id,
        helpful=body.helpful,
        review_note=body.note,
        reviewed_by=db.uid,
    )


async def linked(db, node, key, title, alert=None, run=None, retry=False):
    row = await db.one(
        "SELECT id FROM ops_incident WHERE source_alert_id=:a OR source_run_id=:r",
        a=alert,
        r=run,
    )
    if not row:
        row = await create(
            db,
            Create(title=title, serverId=node, alertIds=[alert] if alert else []),
            source_alert_id=alert,
            source_run_id=run,
        )
    id = row["id"]
    await get(db, id, lock=True)
    active = await db.one(
        "SELECT id FROM ops_investigation_run WHERE incident_id=:i AND status IN ('PENDING','RUNNING')",
        i=id,
    )
    if not active and (
        retry
        or run
        or not await db.one(
            "SELECT id FROM ops_investigation_run WHERE incident_id=:i AND requested_by=:u",
            i=id,
            u=db.uid,
        )
    ):
        await enqueue(db, id, key)
    return {"incidentId": id, "incident": await detail(id, db)}


@router.post("/alerts/{alertId}/investigation")
async def investigate_alert(alertId: int, key: str = KEY, retry: bool = False, db=DB):
    row = await db.require(
        "SELECT e.*,r.name FROM ops_alert_event e JOIN ops_alert_rule r ON r.id=e.rule_id WHERE e.id=:i FOR UPDATE",
        i=alertId,
    )
    await db.workspace(row["cluster_id"])
    return await linked(
        db,
        row["server_id"],
        key,
        ("告警调查 " + row["name"])[:200],
        alert=alertId,
        retry=retry,
    )


@router.post("/servers/{serverId}/training/workloads/{runId}/investigation")
async def investigate_workload(serverId: int, runId: UUID, key: str = KEY, db=DB):
    node = await db.node(serverId)
    run = await db.require(
        "SELECT * FROM ops_workload_run WHERE server_id=:s AND id=:r FOR UPDATE",
        s=serverId,
        r=str(runId),
    )
    if run["user_id"] not in (None, db.uid) and node["role"] != "ADMIN":
        raise HTTPException(403)
    return await linked(db, serverId, key, "运行任务诊断 " + str(runId), run=str(runId))

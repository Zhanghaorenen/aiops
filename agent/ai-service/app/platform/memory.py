import json
import os
import re
import secrets
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from ..memory.schemas import CATEGORIES, VOLATILE, safe
from .db import now
from .security import DB
from .sessions import own

router = APIRouter(prefix="/api")
CASES = "/servers/{server}/training/incident-cases"
ROUNDS = min(20, max(1, int(os.getenv("AIOPS_CHAT_MEMORY_ROUNDS", "5"))))


class Setting(BaseModel):
    automatic: bool


class Edit(BaseModel):
    category: CATEGORIES = "USER_PREFERENCE"
    content: str = Field(min_length=1, max_length=4000)


class Ref(BaseModel):
    id: UUID
    version: int = Field(gt=0)


class Verify(BaseModel):
    references: list[Ref] = Field(max_length=5)


async def lock(db):
    await db.run(
        "INSERT INTO ai_user_memory_setting(user_id) VALUES(:u) ON DUPLICATE KEY UPDATE user_id=user_id",
        u=db.uid,
    )
    return await db.require(
        "SELECT * FROM ai_user_memory_setting WHERE user_id=:u FOR UPDATE", u=db.uid
    )


async def high(db):
    return (
        await db.require(
            "SELECT COALESCE(MAX(m.id),0) n FROM ai_chat_message m JOIN ai_chat_session s ON m.session_id=s.id WHERE s.user_id=:u",
            u=db.uid,
        )
    )["n"]


async def cancel(db):
    await db.run(
        """UPDATE ai_chat_memory_task SET state='CANCELLED',payload_json=NULL,result_json=NULL,lease_token=NULL,
        lease_until=NULL WHERE user_id=:u AND state NOT IN ('COMPLETED','CANCELLED')""",
        u=db.uid,
    )


@router.get("/ai/chat-memory/settings")
async def settings(db=DB):
    row = await db.one(
        "SELECT chat_automatic FROM ai_user_memory_setting WHERE user_id=:u", u=db.uid
    )
    return {"automatic": bool(row and row["chat_automatic"]), "rounds": ROUNDS}


@router.put("/ai/chat-memory/settings")
async def consent(body: Setting, db=DB):
    record = await lock(db)
    if bool(record["chat_automatic"]) != body.automatic:
        await db.run(
            "UPDATE ai_user_memory_setting SET chat_automatic=:a,chat_epoch=chat_epoch+1,enabled_after_id=:h WHERE user_id=:u",
            a=body.automatic,
            h=await high(db),
            u=db.uid,
        )
        await cancel(db)


@router.get("/ai/memory/settings")
async def experiences(db=DB):
    row = await db.one(
        "SELECT automatic FROM ai_user_memory_setting WHERE user_id=:u", u=db.uid
    )
    return {"automatic": bool(row and row["automatic"])}


@router.put("/ai/memory/settings")
async def toggle(body: Setting, db=DB):
    await lock(db)
    await db.run(
        "UPDATE ai_user_memory_setting SET automatic=:a WHERE user_id=:u",
        a=body.automatic,
        u=db.uid,
    )


@router.get("/ai/memories")
async def listing(db=DB):
    return await db.all(
        "SELECT * FROM ai_user_memory WHERE user_id=:u AND status='ACTIVE' ORDER BY updated_at DESC LIMIT 200",
        u=db.uid,
    )


@router.get("/ai/memories/{id}")
async def memory(id: UUID, db=DB):
    return await db.require(
        "SELECT * FROM ai_user_memory WHERE user_id=:u AND id=:i", u=db.uid, i=str(id)
    )


@router.post("/ai/memories/verify")
async def verify(body: Verify, db=DB):
    result = []
    for ref in body.references:
        row = await db.one(
            "SELECT * FROM ai_user_memory WHERE user_id=:u AND id=:i AND status='ACTIVE' AND version=:v",
            u=db.uid,
            i=str(ref.id),
            v=ref.version,
        )
        if row:
            result.append(row)
    return result


async def revised(db, id):
    row = await memory(id, db)
    await db.insert(
        "ai_user_memory_revision",
        memory_id=id,
        created_at=now(),
        **{
            key: row[key]
            for key in (
                "version",
                "user_id",
                "content",
                "category",
                "source_session_id",
                "source_message_id",
                "status",
            )
        },
    )
    await db.run(
        """INSERT INTO ai_memory_index_task(memory_id,user_id,desired_version,next_attempt_at)
        VALUES(:i,:u,:v,UTC_TIMESTAMP(6)) ON DUPLICATE KEY UPDATE desired_version=:v,state='PENDING',lease_token=NULL,
        lease_until=NULL,attempts=0,next_attempt_at=UTC_TIMESTAMP(6),error_code=NULL""",
        i=id,
        u=db.uid,
        v=row["version"],
    )


async def manual(db, body, id=None):
    if (
        not body.content.strip()
        or not safe(body.content)
        or VOLATILE.search(body.content)
    ):
        raise HTTPException(400, "请移除凭证、敏感信息和短期状态")
    await lock(db)
    fields = {
        "content": body.content.strip(),
        "category": body.category,
        "updated_at": now(),
        "source": "USER_CONFIRMED",
        "write_after_id": await high(db),
    }
    if id:
        row = await memory(id, db)
        if row["status"] != "ACTIVE":
            raise HTTPException(404)
        await db.update(
            "ai_user_memory",
            id,
            version=row["version"] + 1,
            source_session_id=None,
            source_message_id=None,
            evidence_quote=None,
            confidence=1,
            **fields,
        )
    else:
        id = str(uuid4())
        await db.insert(
            "ai_user_memory",
            id=id,
            user_id=db.uid,
            semantic_key="manual-" + id,
            created_at=now(),
            **fields,
        )
    await revised(db, id)


@router.post("/ai/memories")
async def create(body: Edit, db=DB):
    await manual(db, body)


@router.patch("/ai/memories/{id}")
async def update(id: UUID, body: Edit, db=DB):
    await manual(db, body, str(id))


async def forget(db, id=None):
    await lock(db)
    cutoff = await high(db)
    rows = await db.all(
        "SELECT id,version FROM ai_user_memory WHERE user_id=:u AND (:i IS NULL OR id=:i) AND status='ACTIVE' FOR UPDATE",
        u=db.uid,
        i=id,
    )
    if id and not rows:
        raise HTTPException(404)
    for row in rows:
        await db.update(
            "ai_user_memory",
            row["id"],
            content="",
            status="DELETED",
            evidence_quote=None,
            version=row["version"] + 1,
            updated_at=now(),
            write_after_id=cutoff,
        )
        await revised(db, row["id"])
    await db.run(
        "UPDATE ai_user_memory_setting SET memory_generation=memory_generation+1,enabled_after_id=:h WHERE user_id=:u",
        u=db.uid,
        h=cutoff,
    )
    await cancel(db)
    if not id:
        await db.run(
            "UPDATE ai_chat_summary SET summary='',last_message_id=:h,version=version+1 WHERE user_id=:u",
            h=cutoff,
            u=db.uid,
        )


@router.delete("/ai/memories/{id}")
async def remove(id: UUID, db=DB):
    await forget(db, str(id))


@router.delete("/ai/memories")
async def clear(db=DB):
    await forget(db)


@router.get("/ai/sessions/{id}/summary")
async def summary(id: UUID, db=DB):
    await own(db, id)
    return await db.one(
        "SELECT summary,last_message_id,version,updated_at FROM ai_chat_summary WHERE session_id=:i AND user_id=:u",
        i=str(id),
        u=db.uid,
    ) or {"summary": "", "version": 0, "last_message_id": 0}


@router.post("/ai/chat-memory/retry")
async def retry(db=DB):
    await lock(db)
    for table in ("ai_memory_index_task", "ai_chat_memory_task"):
        await db.run(
            f"UPDATE {table} SET attempts=0,next_attempt_at=UTC_TIMESTAMP(6),state='PENDING',error_code=NULL WHERE user_id=:u AND state='FAILED'",
            u=db.uid,
        )


@router.get("/ai/chat-memory/tasks/{id}")
async def task(
    id: UUID,
    lease: str = Header(alias="X-Memory-Lease"),
    key: str = Header(alias="X-AI-Service-Key"),
    db=DB,
):
    expected = os.getenv("AIOPS_AI_SERVICE_KEY", "")
    if len(expected) < 32 or not secrets.compare_digest(expected, key):
        raise HTTPException(403)
    row = await db.require(
        """SELECT t.payload_json FROM ai_chat_memory_task t JOIN ai_user_memory_setting s ON s.user_id=t.user_id
        JOIN ai_chat_session c ON c.id=t.session_id AND c.user_id=t.user_id WHERE t.id=:i AND t.user_id=:u AND t.state='RUNNING'
        AND t.lease_token=:l AND t.lease_until>UTC_TIMESTAMP(6) AND s.chat_automatic=1 AND s.chat_epoch=t.chat_epoch
        AND s.memory_generation=t.memory_generation AND c.status<>'DELETED'""",
        i=str(id),
        l=lease,
        u=db.uid,
    )
    return {"payload": json.loads(row["payload_json"])}


class Candidate(BaseModel):
    incidentId: int | None = None
    title: str = Field(min_length=1, max_length=160)
    symptoms: str = Field(min_length=1, max_length=2000)
    evidenceJson: str = Field(min_length=1, max_length=4000)
    candidateCause: str | None = Field(None, max_length=2000)


class Review(BaseModel):
    status: Literal["VERIFIED", "REJECTED", "SUPERSEDED"]
    resolution: str | None = Field(None, max_length=4000)
    share: bool = False


async def read_cases(db, server, verified=False, id=None):
    await db.node(server)
    rows = await db.all(
        """SELECT * FROM ops_incident_case WHERE server_id=:s AND (user_id=:u OR (scope='CLUSTER' AND status='VERIFIED'))
        AND (:v=0 OR status='VERIFIED') AND (:i IS NULL OR id=:i) ORDER BY updated_at DESC LIMIT 200""",
        s=server,
        u=db.uid,
        v=int(verified),
        i=id,
    )
    for row in rows:
        if row["user_id"] != db.uid:
            row.pop("candidate_cause", None)
    return rows


@router.get(CASES)
async def cases(server: int, verified: bool = False, db=DB):
    return await read_cases(db, server, verified)


@router.get(CASES + "/{id}")
async def case(server: int, id: UUID, db=DB):
    rows = await read_cases(db, server, id=str(id))
    if not rows:
        raise HTTPException(404)
    return rows[0]


async def remember_report(db, iid, report):
    """A report can seed a private candidate, never verified knowledge."""
    setting = await db.one(
        "SELECT automatic FROM ai_user_memory_setting WHERE user_id=:u FOR UPDATE",
        u=db.uid,
    )
    if not setting or not setting["automatic"]:
        return
    if await db.one(
        "SELECT id FROM ops_incident_case WHERE incident_id=:i AND user_id=:u LIMIT 1",
        i=iid,
        u=db.uid,
    ):
        return
    row = await db.require(
        "SELECT server_id,title FROM ops_incident WHERE id=:i", i=iid
    )
    refs = []
    for item in report.get("evidence") or []:
        if isinstance(item, dict):
            value = item.get("id") or item.get("evidenceId")
            if isinstance(value, str) and re.fullmatch(
                r"[A-Za-z0-9_.:-]{1,100}", value
            ):
                refs.append(value)
    causes = [
        x["hypothesis"][:400]
        for x in report.get("possible_causes") or []
        if isinstance(x, dict) and isinstance(x.get("hypothesis"), str)
    ]
    await create_case(
        row["server_id"],
        Candidate(
            incidentId=iid,
            title=row["title"][:160],
            symptoms="诊断报告已生成，证据见关联故障记录，结论尚待核实。",
            evidenceJson=json.dumps(refs[:32]),
            candidateCause="待核实：" + "；".join(causes[:3]) if causes else None,
        ),
        db,
    )


@router.post(CASES)
async def create_case(server: int, body: Candidate, db=DB):
    await db.node(server)
    if body.incidentId:
        await db.require(
            "SELECT id FROM ops_incident WHERE server_id=:s AND id=:i",
            s=server,
            i=body.incidentId,
        )
    id = str(uuid4())
    await db.insert(
        "ops_incident_case",
        id=id,
        user_id=db.uid,
        server_id=server,
        incident_id=body.incidentId,
        title=body.title,
        symptoms=body.symptoms,
        evidence_json=body.evidenceJson,
        candidate_cause=body.candidateCause,
        created_at=now(),
        updated_at=now(),
    )
    return {"id": id}


@router.post(CASES + "/{id}/review")
async def review(server: int, id: UUID, body: Review, db=DB):
    node = await db.node(server)
    if body.status == "VERIFIED" and not (body.resolution or "").strip():
        raise HTTPException(400, "必须说明验证结果")
    row = await db.require(
        "SELECT version FROM ops_incident_case WHERE id=:i AND server_id=:s AND user_id=:u FOR UPDATE",
        i=str(id),
        s=server,
        u=db.uid,
    )
    await db.update(
        "ops_incident_case",
        str(id),
        status=body.status,
        scope="CLUSTER" if body.share and body.status == "VERIFIED" else "PRIVATE",
        version=row["version"] + 1,
        resolution=body.resolution,
        updated_at=now(),
    )
    await db.audit(node["cluster_id"], "CASE_REVIEW", server, body.status)


@router.delete(CASES + "/{id}")
async def delete_case(server: int, id: UUID, db=DB):
    await db.node(server)
    if not (
        await db.run(
            "DELETE FROM ops_incident_case WHERE id=:i AND server_id=:s AND user_id=:u",
            i=str(id),
            s=server,
            u=db.uid,
        )
    ).rowcount:
        raise HTTPException(404)

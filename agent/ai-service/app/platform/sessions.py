from datetime import timedelta
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .db import now
from .security import DB

router = APIRouter(prefix="/api/ai/sessions")


class Create(BaseModel):
    title: str = Field(min_length=1, max_length=160)


class Change(BaseModel):
    title: str | None = Field(None, min_length=1, max_length=160)
    status: Literal["ACTIVE", "DELETED", "ARCHIVED"]


class Begin(BaseModel):
    requestId: UUID
    question: str = Field(min_length=1, max_length=4000)


class Finish(BaseModel):
    lease: UUID
    status: Literal["COMPLETED", "CANCELLED", "FAILED", "INTERRUPTED"]
    answer: str | None = Field(None, max_length=8000)
    metadata: str | None = Field(None, max_length=60000)


async def own(db, sid, lock=False):
    return await db.require(
        "SELECT * FROM ai_chat_session WHERE id=:s AND user_id=:u AND status<>'DELETED'"
        + (" FOR UPDATE" if lock else ""),
        s=str(sid),
        u=db.uid,
    )


def busy(row):
    return row["active_request"] and row["lease_until"] and row["lease_until"] > now()


async def start(db, sid, rid, question):
    row = await own(db, sid, True)
    if row["status"] != "ACTIVE":
        raise HTTPException(409, "会话已归档")
    prior = await db.one(
        "SELECT * FROM ai_chat_message WHERE session_id=:s AND request_id=:r AND role='user'",
        s=sid,
        r=rid,
    )
    if prior and prior["content"] != question:
        raise HTTPException(409, "请求标识与原问题不符")
    if prior and prior["status"] == "COMPLETED":
        answer = await db.require(
            "SELECT content FROM ai_chat_message WHERE session_id=:s AND request_id=:r AND role='assistant' AND status='COMPLETED'",
            s=sid,
            r=rid,
        )
        return {"history": [], "replay": answer["content"]}
    if busy(row):
        raise HTTPException(409, "已有回答生成中")
    await db.run(
        "UPDATE ai_chat_message SET status='INTERRUPTED' WHERE session_id=:s AND status='PENDING'",
        s=sid,
    )
    history = await db.all(
        "SELECT role,content FROM ai_chat_message WHERE session_id=:s AND status='COMPLETED' ORDER BY id DESC LIMIT 20",
        s=sid,
    )
    history.reverse()
    while history and (
        sum(len(r["content"]) for r in history) > 50000
        or history[0]["role"] == "assistant"
    ):
        history.pop(0)
    if prior:
        await db.update("ai_chat_message", prior["id"], status="PENDING")
    else:
        await db.insert(
            "ai_chat_message",
            session_id=sid,
            request_id=rid,
            role="user",
            content=question,
            status="PENDING",
            created_at=now(),
        )
    lease = str(uuid4())
    await db.update(
        "ai_chat_session",
        sid,
        active_request=rid,
        lease_token=lease,
        lease_until=now() + timedelta(minutes=10),
        updated_at=now(),
    )
    return {"history": history, "lease": lease}


async def finish(db, sid, rid, body):
    row = await own(db, sid, True)
    if (
        not busy(row)
        or row["active_request"] != rid
        or row["lease_token"] != str(body.lease)
    ):
        raise HTTPException(409, "会话租约已失效")
    if body.status == "COMPLETED":
        if not body.answer or not body.answer.strip():
            raise HTTPException(400, "缺少有效回答")
        await db.insert(
            "ai_chat_message",
            session_id=sid,
            request_id=rid,
            role="assistant",
            content=body.answer,
            status=body.status,
            metadata_json=body.metadata,
            created_at=now(),
        )
    await db.run(
        "UPDATE ai_chat_message SET status=:v WHERE session_id=:s AND request_id=:r AND role='user'",
        v=body.status,
        s=sid,
        r=rid,
    )
    await db.update(
        "ai_chat_session",
        sid,
        active_request=None,
        lease_token=None,
        lease_until=None,
        updated_at=now(),
    )
    await db.run(
        "UPDATE ai_graph_thread SET status=:v WHERE thread_id=:t AND user_id=:u",
        v=body.status,
        t=f"chat:{sid}:{rid}",
        u=db.uid,
    )


@router.get("")
async def listing(db=DB):
    return await db.all(
        "SELECT id,title,status,created_at,updated_at FROM ai_chat_session WHERE user_id=:u AND status<>'DELETED' ORDER BY updated_at DESC LIMIT 200",
        u=db.uid,
    )


@router.post("")
async def create(body: Create, db=DB):
    sid = str(uuid4())
    await db.insert(
        "ai_chat_session",
        id=sid,
        user_id=db.uid,
        title=body.title,
        created_at=now(),
        updated_at=now(),
    )
    return await own(db, sid)


@router.patch("/{id}")
async def change(id: UUID, body: Change, db=DB):
    row = await own(db, id, True)
    if busy(row):
        raise HTTPException(409, "请先停止生成")
    await db.update(
        "ai_chat_session",
        str(id),
        title=body.title or row["title"],
        status=body.status,
        updated_at=now(),
    )


@router.delete("/{id}")
async def delete(id: UUID, db=DB):
    await change(id, Change(status="DELETED"), db)


@router.get("/{id}/messages")
async def messages(id: UUID, before: int = 2**63 - 1, limit: int = 50, db=DB):
    await own(db, id)
    rows = await db.all(
        "SELECT id,role,content,status,metadata_json,created_at FROM ai_chat_message WHERE session_id=:s AND id<:b ORDER BY id DESC LIMIT :n",
        s=str(id),
        b=before,
        n=max(1, min(limit, 100)),
    )
    return rows[::-1]


@router.post("/{id}/turns")
async def begin(id: UUID, body: Begin, db=DB):
    return await start(db, str(id), str(body.requestId), body.question)


@router.post("/{id}/turns/{request}/finish")
async def complete(id: UUID, request: UUID, body: Finish, db=DB):
    await finish(db, str(id), str(request), body)

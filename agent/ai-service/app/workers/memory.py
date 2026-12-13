"""Short transactions for claiming and applying; no model or vector call under a lock."""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

from ..config import Settings
from ..llm.client import LLMClient
from ..memory.extraction import extract
from ..memory.schemas import VOLATILE, MemoryExtraction, safe
from ..platform.db import encode, engine, now
from ..platform.memory import ROUNDS, lock, revised
from ..platform.saver import LeaseLost
from ..platform.security import Access
from ..rag.resources import RagResources


async def enqueue():
    async with engine().begin() as c:
        db = Access(c)
        candidates = await db.all(
            """SELECT s.id,s.user_id,s.status FROM ai_chat_session s
          JOIN sys_user u ON u.id=s.user_id JOIN ai_user_memory_setting st ON st.user_id=s.user_id
          LEFT JOIN ai_chat_summary sm ON sm.session_id=s.id
          WHERE st.chat_automatic=1 AND u.status='ACTIVE' AND s.status<>'DELETED'
          AND NOT EXISTS(SELECT 1 FROM ai_chat_memory_task t WHERE t.session_id=s.id AND t.state NOT IN ('COMPLETED','CANCELLED'))
          AND (SELECT COUNT(*) FROM ai_chat_message m WHERE m.session_id=s.id AND m.role='user' AND m.status='COMPLETED'
            AND m.id>GREATEST(st.enabled_after_id,COALESCE(sm.last_message_id,0)))>=
            IF(s.status='ARCHIVED' OR EXISTS (SELECT 1 FROM ai_chat_memory_task p WHERE p.session_id=s.id
             AND p.state='COMPLETED' AND p.to_message_id=sm.last_message_id AND p.target_message_id>p.to_message_id),1,:n)
          ORDER BY s.updated_at LIMIT 20""",
            n=ROUNDS,
        )
    for session in candidates:
        async with engine().begin() as c:
            db = await Access(c).as_user(session["user_id"])
            prefs = await lock(db)
            sid = session["id"]
            if not prefs["chat_automatic"] or await db.one(
                "SELECT id FROM ai_chat_memory_task WHERE session_id=:s AND state NOT IN ('COMPLETED','CANCELLED')",
                s=sid,
            ):
                continue
            summary = (
                await db.one(
                    "SELECT * FROM ai_chat_summary WHERE user_id=:u AND session_id=:s",
                    u=db.uid,
                    s=sid,
                )
                or {}
            )
            cursor = max(summary.get("last_message_id", 0), prefs["enabled_after_id"])
            turns = await db.all(
                """SELECT m.id,m.content,a.id aid,a.content answer FROM ai_chat_message m JOIN ai_chat_message a
                ON m.session_id=a.session_id AND m.request_id=a.request_id AND a.role='assistant' AND a.status='COMPLETED'
                WHERE m.session_id=:s AND m.status='COMPLETED' AND m.role='user' AND m.id>:i ORDER BY m.id LIMIT 20""",
                s=sid,
                i=cursor,
            )
            if not turns:
                continue
            payload = {
                "previous_summary": summary.get("summary", ""),
                "messages": [],
                "existing_memories": [],
            }
            for t in turns:
                pair = [
                    {"id": t["id"], "role": "user", "content": t["content"][:4000]},
                    {
                        "id": t["aid"],
                        "role": "assistant",
                        "content": t["answer"][:2000],
                    },
                ]
                if len(encode(payload)) + len(encode(pair)) > 25000:
                    break
                payload["messages"].extend(pair)
            for m in await db.all(
                "SELECT id,version,category,semantic_key,LEFT(content,500) content FROM ai_user_memory WHERE user_id=:u AND status='ACTIVE' ORDER BY updated_at DESC LIMIT 30",
                u=db.uid,
            ):
                if len(encode(payload)) + len(encode(m)) > 31000:
                    break
                payload["existing_memories"].append(m)
            await db.insert(
                "ai_chat_memory_task",
                id=str(uuid4()),
                user_id=db.uid,
                session_id=sid,
                from_message_id=cursor,
                to_message_id=payload["messages"][-1]["id"],
                summary_version=summary.get("version", 0),
                target_message_id=turns[-1]["aid"],
                chat_epoch=prefs["chat_epoch"],
                memory_generation=prefs["memory_generation"],
                next_attempt_at=now(),
                payload_json=encode(payload),
                created_at=now(),
                updated_at=now(),
            )


async def claim(index=False):
    table, key = (
        ("ai_memory_index_task", "memory_id")
        if index
        else ("ai_chat_memory_task", "id")
    )
    async with engine().begin() as c:
        db = Access(c)
        row = await db.one(f"""SELECT * FROM {table} WHERE (state IN ('PENDING','RETRY','EXTRACTED') AND next_attempt_at<=UTC_TIMESTAMP(6))
        OR (state='RUNNING' AND lease_until<UTC_TIMESTAMP(6)) ORDER BY next_attempt_at LIMIT 1 FOR UPDATE SKIP LOCKED""")
        if not row:
            return None
        token = str(uuid4())
        await db.run(
            f"UPDATE {table} SET state='RUNNING',lease_token=:l,lease_until=:d,attempts=attempts+1 WHERE {key}=:i",
            l=token,
            d=now() + timedelta(seconds=150),
            i=row[key],
        )
        return row | {"lease_token": token, "attempts": row["attempts"] + 1}


async def check(db, t):
    pref = await lock(db)
    row = await db.one(
        """SELECT t.id FROM ai_chat_memory_task t JOIN ai_chat_session s ON s.id=t.session_id AND t.user_id=s.user_id
        WHERE t.user_id=:u AND t.id=:i AND t.lease_token=:l AND t.state='RUNNING' AND t.lease_until>UTC_TIMESTAMP(6)
        AND s.status<>'DELETED' FOR UPDATE""",
        u=db.uid,
        i=t["id"],
        l=t["lease_token"],
    )
    if (
        not row
        or not pref["chat_automatic"]
        or pref["chat_epoch"] != t["chat_epoch"]
        or pref["memory_generation"] != t["memory_generation"]
    ):
        raise LeaseLost(t["id"])


async def apply(t, result):
    async with engine().begin() as c:
        db = await Access(c).as_user(t["user_id"])
        await check(db, t)
        sid = t["session_id"]
        version = t["summary_version"]
        if not version:
            await db.insert(
                "ai_chat_summary",
                session_id=sid,
                user_id=db.uid,
                summary="",
                updated_at=now(),
            )
        updated = await db.run(
            """UPDATE ai_chat_summary SET summary=:summary,version=version+1,last_message_id=:i,updated_at=UTC_TIMESTAMP(6)
            WHERE session_id=:s AND user_id=:u AND version=:v""",
            summary=result.summary,
            i=t["to_message_id"],
            s=sid,
            u=db.uid,
            v=version,
        )
        if not updated.rowcount:
            raise LeaseLost(sid)
        for item in result.memories:
            source = item.source_message_id
            old = await db.one(
                """SELECT * FROM ai_user_memory WHERE user_id=:u AND category=:c AND
                (semantic_key=:k OR id=:i OR content=:v) ORDER BY (semantic_key=:k) DESC LIMIT 1 FOR UPDATE""",
                u=db.uid,
                c=item.category,
                k=item.key,
                i=str(item.replaces_memory_id),
                v=item.content,
            )
            if old and (
                old["status"] != "ACTIVE"
                or source <= max(old["write_after_id"], old["source_message_id"] or 0)
            ):
                continue
            if item.replaces_memory_id and (
                not old
                or old["id"] != str(item.replaces_memory_id)
                or item.expected_version != old["version"]
            ):
                continue
            if old and old["content"] == item.content:
                await db.update("ai_user_memory", old["id"], write_after_id=source)
                continue
            if (
                old
                and old["source"] == "USER_CONFIRMED"
                and not item.replaces_memory_id
            ):
                continue
            fields = {
                "category": item.category,
                "semantic_key": item.key,
                "content": item.content,
                "source": item.source_kind,
                "source_session_id": sid,
                "source_message_id": source,
                "write_after_id": source,
                "confidence": item.confidence,
                "evidence_quote": item.evidence_quote,
                "updated_at": now(),
            }
            if old:
                id = old["id"]
                await db.update(
                    "ai_user_memory", id, version=old["version"] + 1, **fields
                )
            else:
                id = str(uuid4())
                await db.insert(
                    "ai_user_memory", id=id, user_id=db.uid, created_at=now(), **fields
                )
            await revised(db, id)
        await db.update(
            "ai_chat_memory_task",
            t["id"],
            state="COMPLETED",
            lease_token=None,
            lease_until=None,
            payload_json=None,
            result_json=None,
            error_code=None,
            updated_at=now(),
        )


async def summarize(t):
    async with engine().begin() as c:
        await check(await Access(c).as_user(t["user_id"]), t)
    if t["result_json"]:
        result = MemoryExtraction.model_validate_json(t["result_json"])
    else:
        settings = Settings.from_env()
        settings.require_llm()
        llm = LLMClient(
            settings.llm_model,
            settings.llm_base_url,
            settings.llm_api_key,
            settings.llm_timeout,
        )
        try:
            result = await extract(llm, t["id"], json.loads(t["payload_json"]))
        finally:
            await llm.close()
        async with engine().begin() as c:
            db = await Access(c).as_user(t["user_id"])
            await check(db, t)
            await db.update(
                "ai_chat_memory_task", t["id"], result_json=result.model_dump_json()
            )
    await apply(t, result)


async def sync(t):
    from ..platform.local import LocalPlatform

    platform = LocalPlatform(worker_user=t["user_id"])
    resources = RagResources()
    try:
        index = resources.memory(Settings.from_env())
        mid = t["memory_id"]
        row = await platform.get_user_memory(mid)
        if row["version"] != t["desired_version"]:
            raise LeaseLost(mid)
        if (
            row["status"] == "ACTIVE"
            and safe(row["content"])
            and not VOLATILE.search(row["content"])
        ):
            await index.upsert(t["user_id"], row)
            if not await platform.verify_user_memories(
                [{"id": mid, "version": row["version"]}]
            ):
                await index.delete(t["user_id"], mid, row["version"])
        else:
            await index.delete(t["user_id"], mid, row["version"])
        async with engine().begin() as c:
            await Access(c).run(
                """UPDATE ai_memory_index_task SET state='COMPLETED',lease_token=NULL,lease_until=NULL,error_code=NULL
               WHERE memory_id=:i AND lease_token=:l AND desired_version=:v AND lease_until>UTC_TIMESTAMP(6)""",
                i=mid,
                l=t["lease_token"],
                v=row["version"],
            )
    finally:
        await resources.close()
        await platform.close()


async def once(index=False):
    if not index:
        await enqueue()
    t = await claim(index)
    if not t:
        return False
    try:
        async with asyncio.timeout(120):
            await (sync(t) if index else summarize(t))
    except Exception as exc:
        table, key = (
            ("ai_memory_index_task", "memory_id")
            if index
            else ("ai_chat_memory_task", "id")
        )
        async with engine().begin() as c:
            await Access(c).run(
                f"""UPDATE {table} SET state=:s,lease_token=NULL,lease_until=NULL,error_code=:e,next_attempt_at=:d
                WHERE {key}=:i AND lease_token=:l""",
                s="RETRY" if t["attempts"] < 4 else "FAILED",
                e=type(exc).__name__[:80],
                d=now() + timedelta(seconds=30 * min(16, 2 ** min(4, t["attempts"]))),
                i=t[key],
                l=t["lease_token"],
            )
        raise
    return True

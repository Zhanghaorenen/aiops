import asyncio
import json
import logging
import os
from datetime import timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import Field, NonNegativeFloat, NonNegativeInt
from redis.asyncio import Redis
from redis.exceptions import RedisError

from .db import encode, engine, iso, now
from .monitor import AGENT, Payload
from .security import DB, Access, bearer, transaction
from .training import budget
from .workloads import observe, own, prediction, reconcile

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
GUARD = "/servers/{node}/resource-guard"


class Guard(Payload):
    mode: Literal["DISABLED", "OBSERVE", "AUTO"] = "DISABLED"
    business_uids: list[Annotated[int, Field(ge=1000)]] = Field(
        default_factory=list, max_length=32
    )
    min_available_mb: int = Field(1024, ge=256, le=65536)
    min_available_percent: int = Field(5, ge=1, le=15)
    memory_psi_threshold: int = Field(10, ge=1, le=100)
    sustain_seconds: int = Field(10, ge=4, le=300)
    cooldown_seconds: int = Field(60, ge=30, le=3600)
    max_actions_per_hour: int = Field(3, ge=1, le=10)
    grace_seconds: int = Field(5, ge=1, le=30)
    min_rss_mb: int = Field(256, ge=128, le=65536)


class Event(Payload):
    id: UUID
    at: float = Field(gt=0)
    status: str = Field(
        pattern="^(PREPARED|NO_ELIGIBLE_PROCESS|WOULD_TERMINATE|UNSUPPORTED_PIDFD|IDENTITY_CHANGED|CANCELLED_NO_SIGNAL|EXITED_AFTER_TERM|TERM_SENT_NO_ESCALATION|EXITED_AFTER_KILL|KILL_SENT_UNCONFIRMED|FAILED_[A-Za-z]+)$"
    )
    details: dict = Field(max_length=8)


class Sync(Payload):
    events: list[Event] = Field(max_length=50)
    status: dict = Field(max_length=16)


async def ensure(db, node):
    await db.run(
        "INSERT INTO ops_resource_guard(node_id,policy_json) VALUES(:s,:p) ON DUPLICATE KEY UPDATE node_id=node_id",
        s=node,
        p=Guard().model_dump_json(by_alias=True),
    )
    return await db.require(
        "SELECT * FROM ops_resource_guard WHERE node_id=:s FOR UPDATE", s=node
    )


@router.get(GUARD)
async def guard(node: int, db=DB):
    await db.node(node)
    row = (
        await db.one("SELECT * FROM ops_resource_guard WHERE node_id=:s", s=node) or {}
    )
    t = row.get("last_seen_at")
    events = await db.all(
        "SELECT event_json,received_at FROM ops_resource_guard_event WHERE node_id=:s ORDER BY received_at DESC LIMIT 50",
        s=node,
    )
    return {
        "policy": json.loads(row["policy_json"])
        if row
        else Guard().model_dump(by_alias=True),
        "agentStatus": json.loads(row.get("status_json") or "{}"),
        "lastSeenAt": iso(t),
        "agentOnline": bool(t and t > now() - timedelta(seconds=30)),
        "events": events,
        "executionBoundary": "由采集端本地授权和压力检查决定，平台不能指定进程",
    }


@router.put(GUARD)
async def configure(node: int, body: Guard, db=DB):
    n = await db.node(node, "admin")
    if body.mode == "AUTO" and not body.business_uids:
        raise HTTPException(400, "必须指定业务 UID")
    await ensure(db, node)
    await db.run(
        "UPDATE ops_resource_guard SET policy_json=:v WHERE node_id=:s",
        v=body.model_dump_json(by_alias=True),
        s=node,
    )
    await db.audit(n["cluster_id"], "RESOURCE_GUARD_POLICY", node, body.mode)


@router.post(GUARD + "/check")
async def check(node: int, db=DB):
    n = await db.node(node, "admin")
    row = await ensure(db, node)
    if row["requested_at"] and row["requested_at"] > now() - timedelta(seconds=30):
        raise HTTPException(429, "请等待上次检查")
    rid = str(uuid4())
    await db.run(
        "UPDATE ops_resource_guard SET request_id=:r,requested_at=UTC_TIMESTAMP(6) WHERE node_id=:s",
        r=rid,
        s=node,
    )
    await db.audit(n["cluster_id"], "RESOURCE_GUARD_CHECK", node, rid)
    return {
        "requestId": rid,
        "requested": True,
        "executed": False,
        "message": "仅排队一次本地压力检查",
    }


@router.post("/agent/resource-guard/sync")
async def sync(body: Sync, db=AGENT):
    node, aid = db.agent["node_id"], db.agent["id"]
    row = await ensure(db, node)
    for e in body.events:
        old = await db.one(
            "SELECT * FROM ops_resource_guard_event WHERE event_id=:i", i=str(e.id)
        )
        if old and (old["node_id"] != node or old["agent_id"] != aid):
            raise HTTPException(409)
        if not old:
            await db.insert(
                "ops_resource_guard_event",
                event_id=str(e.id),
                agent_id=aid,
                node_id=node,
                event_json=e.model_dump_json(),
                received_at=now(),
            )
    await db.run(
        "UPDATE ops_resource_guard SET status_json=:v,last_seen_at=UTC_TIMESTAMP(6) WHERE node_id=:s",
        v=encode(body.status),
        s=node,
    )
    result = {"policy": json.loads(row["policy_json"])}
    if row["requested_at"] and row["requested_at"] > now() - timedelta(seconds=60):
        result["checkRequest"] = row["request_id"]
    return result


class Subscription(Payload):
    server_id: int
    gpu_index: NonNegativeInt
    required_vram_mb: NonNegativeFloat
    required_ram_mb: NonNegativeFloat
    run_id: UUID | None = None
    cooldown_seconds: int = Field(ge=60, le=86400)


@router.get("/resources/subscriptions")
async def subscriptions(db=DB):
    return await db.all(
        "SELECT * FROM ops_resource_subscription WHERE user_id=:u ORDER BY created_at DESC LIMIT 200",
        u=db.uid,
    )


@router.post("/resources/subscriptions")
async def subscribe(body: Subscription, db=DB):
    await db.node(body.server_id)
    if body.run_id:
        await own(db, body.server_id, body.run_id)
    await db.require("SELECT id FROM sys_user WHERE id=:u FOR UPDATE", u=db.uid)
    if (
        await db.require(
            "SELECT COUNT(*) n FROM ops_resource_subscription WHERE user_id=:u AND status='ACTIVE'",
            u=db.uid,
        )
    )["n"] >= 50:
        raise HTTPException(409)
    id = str(uuid4())
    await db.insert(
        "ops_resource_subscription",
        **body.model_dump(mode="json"),
        id=id,
        user_id=db.uid,
        created_at=now(),
    )
    return {"id": id}


@router.delete("/resources/subscriptions/{id}")
async def cancel(id: UUID, db=DB):
    if not (
        await db.run(
            "UPDATE ops_resource_subscription SET status='CANCELLED' WHERE id=:i AND user_id=:u",
            i=str(id),
            u=db.uid,
        )
    ).rowcount:
        raise HTTPException(404)


@router.get("/resources/notifications")
async def notices(db=DB):
    return await db.all(
        """SELECT n.id,n.kind,n.content_json,n.is_read,n.created_at FROM ops_user_notification n
         JOIN ops_resource_subscription s ON s.id=n.subscription_id AND s.user_id=n.user_id
         JOIN ops_node o ON s.server_id=o.id JOIN ops_cluster c ON c.id=o.cluster_id JOIN ops_cluster_member m ON m.cluster_id=c.id
         WHERE n.user_id=:u AND m.user_id=:u AND c.status='ACTIVE' AND m.status='ACTIVE' ORDER BY n.created_at DESC LIMIT 100""",
        u=db.uid,
    )


@router.post("/resources/notifications/{id}/read")
async def read(id: UUID, db=DB):
    if not (
        await db.run(
            "UPDATE ops_user_notification SET is_read=1 WHERE id=:i AND user_id=:u",
            i=str(id),
            u=db.uid,
        )
    ).rowcount:
        raise HTTPException(404)


class RedisPool:
    def __init__(self):
        self.client = None
        self.hits = self.misses = self.errors = 0
        self.prefix = os.getenv("AIOPS_REDIS_KEY_PREFIX", "aiops:") + "platform:"

    def connect(self):
        if not self.client:
            self.client = Redis(
                host=os.getenv("AIOPS_REDIS_HOST", "127.0.0.1"),
                port=int(os.getenv("AIOPS_REDIS_PORT", "6379")),
                password=os.getenv("AIOPS_REDIS_PASSWORD") or None,
                db=int(os.getenv("AIOPS_REDIS_DB", "0")),
                decode_responses=True,
                socket_timeout=0.5,
                socket_connect_timeout=0.5,
            )
        return self.client

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client = None

    async def call(self, method, *args, **kwargs):
        if os.getenv("AIOPS_REDIS_ENABLED", "true").lower() != "true":
            return None
        try:
            async with asyncio.timeout(0.7):
                return await getattr(self.connect(), method)(*args, **kwargs)
        except (RedisError, TimeoutError, OSError):
            self.errors += 1
            return None

    async def cached(self, key, load):
        key = self.prefix + key
        raw = await self.call("get", key)
        if raw:
            self.hits += 1
            return json.loads(raw)
        self.misses += 1
        data = await load()
        await self.call(
            "set",
            key,
            encode(data),
            ex=max(1, int(os.getenv("AIOPS_CACHE_TTL_SECONDS", "5"))),
        )
        return data


pool = RedisPool()


@router.get("/redis/status")
async def redis_status(db=DB):
    await db.workspace(level="admin")
    return {
        "available": bool(await pool.call("ping")),
        "hits": pool.hits,
        "misses": pool.misses,
        "errors": pool.errors,
    }


@router.get("/resources/notifications/stream")
async def stream(authorization: str = Header()):
    token = bearer(authorization)
    async with transaction(token) as db:
        uid = db.uid

    async def send():
        yield "event: refresh\ndata: {}\n\n"
        try:
            if await pool.call("ping"):
                async with pool.connect().pubsub() as pub:
                    await pub.subscribe(
                        pool.prefix + f"user:{uid}", pool.prefix + "alerts"
                    )
                    while True:
                        msg = await pub.get_message(
                            ignore_subscribe_messages=True, timeout=10
                        )
                        async with transaction(token):
                            if msg:
                                yield_name = (
                                    "alerts_changed"
                                    if msg["channel"].endswith("alerts")
                                    else "notifications_changed"
                                )
                            else:
                                yield_name = None
                        yield (
                            f"event: {yield_name}\ndata: {{}}\n\n"
                            if yield_name
                            else ": keepalive\n\n"
                        )
        except HTTPException:
            return
        except (OSError, RedisError, TimeoutError):
            log.warning("Notification channel unavailable, polling MySQL")
        while True:
            await asyncio.sleep(15)
            try:
                async with transaction(token):
                    event = "event: refresh\ndata: {}\n\n"
            except HTTPException:
                return
            yield event

    return StreamingResponse(
        send(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def notify(db, row):
    sid = row["server_id"]
    await db.as_user(row["user_id"])
    c = await budget(
        db, sid, row["gpu_index"], row["required_vram_mb"], row["required_ram_mb"]
    )
    if c["allowed"]:
        kind = "ACTUALLY_AVAILABLE"
        data = {
            "message": "当前预算满足需求，启动前请重新检查",
            "serverId": sid,
            "capacity": c,
        }
    elif row["run_id"]:
        pred = await prediction(sid, row["run_id"], db)
        if not pred.get("latestAt"):
            return False
        kind = "EXPECTED_AVAILABLE"
        data = {
            "message": "任务有预计完成时间，尚未确认释放",
            "serverId": sid,
            "prediction": pred,
        }
    else:
        return False
    if await db.one(
        "SELECT id FROM ops_user_notification WHERE subscription_id=:i AND kind=:k AND created_at>:cut",
        i=row["id"],
        k=kind,
        cut=now() - timedelta(seconds=row["cooldown_seconds"]),
    ):
        return False
    key = f"{row['id']}:{kind}:{int(now().timestamp()) // row['cooldown_seconds']}"
    await db.insert(
        "ops_user_notification",
        id=str(uuid4()),
        user_id=db.uid,
        subscription_id=row["id"],
        kind=kind,
        content_json=encode(data),
        dedup_key=key,
        created_at=now(),
    )
    await db.update("ops_resource_subscription", row["id"], last_notified_at=now())
    return True


async def run():
    async with engine().connect() as c:
        db = Access(c)
        ids = await db.all("SELECT id FROM ops_node WHERE status='ONLINE'")
        subscriptions = await db.all(
            "SELECT id FROM ops_resource_subscription WHERE status='ACTIVE'"
        )
    for node in ids:
        async with engine().begin() as c:
            await observe(Access(c), node["id"])
            await reconcile(Access(c), node["id"])
    for item in subscriptions:
        try:
            async with engine().begin() as c:
                db = Access(c)
                row = await db.one(
                    "SELECT * FROM ops_resource_subscription WHERE id=:i AND status='ACTIVE' FOR UPDATE SKIP LOCKED",
                    i=item["id"],
                )
                if not row or not await notify(db, row):
                    continue
            await pool.call(
                "publish", pool.prefix + f"user:{row['user_id']}", "refresh"
            )
        except HTTPException as exc:
            if exc.status_code not in (401, 403, 404):
                raise

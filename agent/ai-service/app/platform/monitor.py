import json
import secrets
from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
)

from .db import camel, dto, encode, engine, iso, now, timestamp
from .security import DB, Access, bearer, digest

router = APIRouter(prefix="/api")
Pct = Annotated[float, Field(ge=0, le=100)]
Key = Annotated[str, Field(min_length=1, max_length=100)]
Version = Annotated[str, Field(min_length=1, max_length=32)]


class Payload(BaseModel):
    model_config = ConfigDict(
        alias_generator=camel, allow_inf_nan=False, str_strip_whitespace=True
    )


class Enrollment(Payload):
    enrollment_token: Key
    node_key: Key
    display_name: str = Field(min_length=1, max_length=160)
    hostname: str = Field(min_length=1, max_length=160)
    ip: str | None = Field(None, max_length=64)
    os_name: str | None = Field(None, max_length=120)
    os_version: str | None = Field(None, max_length=160)
    architecture: str | None = Field(None, max_length=80)
    cpu_cores: PositiveInt | None = None
    memory_bytes: PositiveInt | None = None
    agent_key: Key
    agent_version: Version


class Heartbeat(Payload):
    agent_version: Version | None = None


class Process(Payload):
    pid: PositiveInt
    process_name: str | None = Field(None, max_length=255)
    username: str | None = Field(None, max_length=160)
    gpu_memory_usage_bytes: NonNegativeInt | None = None
    task_type: str | None = Field(None, max_length=80)
    gpu_index: NonNegativeInt | None = None
    details: dict | None = None


class Gpu(Payload):
    gpu_index: NonNegativeInt
    gpu_uuid: str = Field(min_length=1, max_length=160)
    gpu_name: str | None = Field(None, max_length=255)
    memory_total_bytes: PositiveInt | None = None
    memory_used_bytes: NonNegativeInt | None = None
    memory_free_bytes: NonNegativeInt | None = None
    utilization_percent: Pct | None = None
    memory_utilization_percent: Pct | None = None
    temperature_c: NonNegativeFloat | None = None
    power_usage_w: NonNegativeFloat | None = None
    fan_speed_percent: Pct | None = None
    clock_speed_mhz: NonNegativeFloat | None = None
    processes: list[Process] | None = Field(None, max_length=256)
    details: dict | None = None


class Sample(Payload):
    cpu_percent: Pct
    memory_total_bytes: PositiveInt
    memory_used_bytes: NonNegativeInt
    disk_total_bytes: PositiveInt
    disk_used_bytes: NonNegativeInt
    collected_at: str | None = None
    gpu_status: (
        Literal["AVAILABLE", "NO_GPU", "UNAVAILABLE", "FAILED", "UNKNOWN", "UNREPORTED"]
        | None
    ) = None
    gpu_error: str | None = Field(None, max_length=1024)
    gpus: list[Gpu] | None = Field(None, max_length=128)
    details: dict | None = None


FIELDS = {
    "host": "load1 load5 load15 memoryAvailableBytes memoryCachedBytes swapTotalBytes swapUsedBytes swapPercent temperatureStatus cpuPsiAvg10 memoryPsiAvg10 ioPsiAvg10 oomKillCount shmTotalBytes shmUsedBytes shmPercent",
    "gpu": "powerLimitW memoryClockMhz",
    "process": "cpuPercent memoryRssBytes memoryUssBytes linuxUid numThreads startedAt status executablePath workingDirectory parentPid readBytes writeBytes readBytesPerSecond writeBytesPerSecond processTreeStatus processTreeTruncated",
    "processTree": "pid parentPid name startedAt memoryRssBytes memoryUssBytes linuxUid cpuPercent readBytes writeBytes readBytesPerSecond writeBytesPerSecond",
    "temperatures": "sensor label category currentCelsius highCelsius criticalCelsius",
    "processExits": "pid startedAt observedAt status",
    "disks": "device mountpoint fstype totalBytes usedBytes freeBytes percent readBytesPerSecond writeBytesPerSecond readIops writeIops busyPercent",
    "network": "name bytesReceived bytesSent receiveBytesPerSecond sendBytesPerSecond errorsIn errorsOut dropsIn dropsOut",
}


def details(kind, obj):
    if obj is None:
        return None

    def pick(key, item):
        if not isinstance(item, dict):
            raise HTTPException(400, "指标格式错误")
        result = {k: item[k] for k in FIELDS[key].split() if item.get(k) is not None}
        for k, v in result.items():
            if k in [
                "temperatureStatus",
                "startedAt",
                "observedAt",
                "status",
                "executablePath",
                "workingDirectory",
                "processTreeStatus",
                "name",
                "sensor",
                "label",
                "category",
                "device",
                "mountpoint",
                "fstype",
            ]:
                if not isinstance(v, str) or len(v) > 1024:
                    raise HTTPException(400, "无效的采集字段")
            elif not isinstance(v, (int, float)):
                raise HTTPException(400, "指标必须为数值")
        return result

    out = pick(kind, obj)
    for key in {
        "host": ["temperatures", "processExits", "disks", "network"],
        "process": ["processTree"],
    }.get(kind, []):
        rows = obj.get(key) or []
        if not isinstance(rows, list) or len(rows) > 1024:
            raise HTTPException(400, "指标列表无效")
        out[key] = [pick(key, row) for row in rows]
    cores = obj.get("perCorePercent")
    if (
        kind == "host"
        and isinstance(cores, list)
        and len(cores) <= 1024
        and all(isinstance(n, (int, float)) and 0 <= n <= 100 for n in cores)
    ):
        out["perCorePercent"] = cores
    return encode(out)


async def agent(authorization: str | None = Header(None)):
    async with engine().begin() as conn:
        db = Access(conn)
        db.agent = await db.one(
            "SELECT * FROM ops_agent WHERE credential_hash=:d AND status<>'DISABLED' FOR UPDATE",
            d=digest(bearer(authorization)),
        )
        if not db.agent:
            raise HTTPException(401, "采集凭证不可用")
        yield db


AGENT = Depends(agent, scope="function")


async def enroll(db, body):
    token = await db.one(
        """SELECT * FROM ops_agent_enroll_token WHERE token_hash=:d AND used_at IS NULL
    AND revoked_at IS NULL AND expires_at>UTC_TIMESTAMP(6) FOR UPDATE""",
        d=digest(body.enrollment_token),
    )
    if not token or not token["cluster_id"] or not token["issued_by_user_id"]:
        raise HTTPException(401, "注册令牌无效")
    await db.as_user(token["issued_by_user_id"])
    cid = token["cluster_id"]
    await db.workspace(cid, "admin")
    await db.update("ops_agent_enroll_token", token["id"], used_at=now())
    row = await db.one(
        "SELECT * FROM ops_node WHERE node_key=:k FOR UPDATE", k=body.node_key
    )
    if row and row["cluster_id"] != cid:
        raise HTTPException(403)
    fields = body.model_dump(exclude={"agent_key", "agent_version", "enrollment_token"})
    sid = (
        row["id"]
        if row
        else await db.insert(
            "ops_node", **fields, created_at=now(), updated_at=now(), cluster_id=cid
        )
    )
    raw = secrets.token_urlsafe(32)
    agent = await db.one(
        "SELECT * FROM ops_agent WHERE agent_key=:k FOR UPDATE", k=body.agent_key
    )
    if agent and agent["node_id"] != sid:
        raise HTTPException(409, "Agent 已绑定其他服务器")
    values = {
        "credential_hash": digest(raw),
        "version": body.agent_version,
        "status": "ONLINE",
        "last_heartbeat_at": now(),
        "updated_at": now(),
    }
    if agent:
        aid = agent["id"]
        await db.update("ops_agent", aid, **values)
    else:
        aid = await db.insert(
            "ops_agent",
            node_id=sid,
            agent_key=body.agent_key,
            created_at=now(),
            **values,
        )
    await db.update(
        "ops_node", sid, status="ONLINE", last_seen_at=now(), updated_at=now()
    )
    await db.audit(cid, "AGENT_ENROLL", aid, body.agent_version)
    return {"nodeId": sid, "agentId": aid, "credential": raw}


async def touch(db, version=None):
    t = now()
    await db.update(
        "ops_agent",
        db.agent["id"],
        version=version or db.agent["version"],
        status="ONLINE",
        last_heartbeat_at=t,
        updated_at=t,
    )
    await db.update(
        "ops_node", db.agent["node_id"], status="ONLINE", last_seen_at=t, updated_at=t
    )


async def record(db, s):
    t = now()
    at = timestamp(s.collected_at) if s.collected_at else t
    if (
        at > t + timedelta(seconds=60)
        or s.disk_used_bytes > s.disk_total_bytes
        or s.memory_used_bytes > s.memory_total_bytes
    ):
        raise HTTPException(400, "无效采样时间或资源用量")
    if bool(s.gpus) != (s.gpu_status == "AVAILABLE"):
        raise HTTPException(400, "GPU 状态不匹配")
    await touch(db)
    common = {
        "node_id": db.agent["node_id"],
        "agent_id": db.agent["id"],
        "collected_at": at,
        "received_at": t,
    }
    await db.insert(
        "metric_host_sample",
        **common,
        **s.model_dump(
            include={
                "cpu_percent",
                "memory_total_bytes",
                "memory_used_bytes",
                "disk_total_bytes",
                "disk_used_bytes",
            }
        ),
        disk_percent=round(100 * s.disk_used_bytes / s.disk_total_bytes, 2),
        memory_percent=round(100 * s.memory_used_bytes / s.memory_total_bytes, 2),
        details_json=details("host", s.details),
    )
    snapshot = await db.insert(
        "metric_gpu_snapshot",
        **common,
        collection_status=s.gpu_status or "UNREPORTED",
        error_message=s.gpu_error,
    )
    indices = set()
    uuids = set()
    for g in s.gpus or []:
        if (
            g.gpu_index in indices
            or g.gpu_uuid in uuids
            or g.memory_total_bytes
            and max(g.memory_used_bytes or 0, g.memory_free_bytes or 0)
            > g.memory_total_bytes
        ):
            raise HTTPException(400, "GPU 标识重复或显存异常")
        indices.add(g.gpu_index)
        uuids.add(g.gpu_uuid)
        await db.insert(
            "metric_gpu_sample",
            **common,
            snapshot_id=snapshot,
            **g.model_dump(exclude={"processes", "details"}),
            details_json=details("gpu", g.details),
        )
        for p in g.processes or []:
            if p.gpu_index is not None and p.gpu_index != g.gpu_index:
                raise HTTPException(400, "GPU 进程归属错误")
            await db.insert(
                "metric_gpu_process_sample",
                snapshot_id=snapshot,
                node_id=common["node_id"],
                gpu_index=g.gpu_index,
                gpu_uuid=g.gpu_uuid,
                collected_at=at,
                received_at=t,
                **p.model_dump(exclude={"gpu_index", "details"}),
                details_json=details("process", p.details),
            )


async def servers(db, sid=None):
    rows = await db.all(
        """SELECT n.id,n.display_name name,n.ip,n.status,n.hostname,n.os_name,n.os_version,n.architecture,n.cpu_cores,n.memory_bytes,n.last_seen_at,
    h.cpu_percent cpu_usage,h.memory_percent memory_usage,h.disk_percent disk_usage,h.collected_at latest_metric_at
    FROM ops_node n JOIN ops_cluster_member m ON m.cluster_id=n.cluster_id JOIN ops_cluster c ON c.id=n.cluster_id
    LEFT JOIN metric_host_sample h ON h.id=(SELECT x.id FROM metric_host_sample x WHERE x.node_id=n.id ORDER BY x.collected_at DESC,x.id DESC LIMIT 1)
    WHERE m.user_id=:u AND m.status='ACTIVE' AND c.status='ACTIVE' AND m.role IN ('ADMIN','OPERATOR','VIEWER') AND (:s IS NULL OR n.id=:s) ORDER BY n.id""",
        u=db.uid,
        s=sid,
    )
    return [dto(row) for row in rows]


def host(row):
    raw = row.pop("details_json")
    return dto(row) | {"details": json.loads(raw or "{}")}


GPU_FIELDS = {
    "gpuIndex": "gpu_index",
    "gpuName": "gpu_name",
    "gpuUuid": "gpu_uuid",
    "gpuMemoryTotal": "memory_total_bytes",
    "gpuMemoryFree": "memory_free_bytes",
    "gpuMemoryUsed": "memory_used_bytes",
    "utilization": "utilization_percent",
    "memoryUtilization": "memory_utilization_percent",
    "temperature": "temperature_c",
    "powerUsage": "power_usage_w",
    "fanSpeed": "fan_speed_percent",
    "clockSpeed": "clock_speed_mhz",
}


def card(row):
    return {
        "serverId": row["node_id"],
        "collectedAt": iso(row["collected_at"]),
        "receivedAt": iso(row["received_at"]),
        "details": json.loads(row["details_json"] or "{}"),
    } | {
        field: float(row[col])
        if row[col] is not None and col.endswith(("_percent", "_c", "_w", "_mhz"))
        else row[col]
        for field, col in GPU_FIELDS.items()
    }


async def snapshot(db, sid):
    await db.node(sid)
    return await db.require(
        "SELECT * FROM metric_gpu_snapshot WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1",
        s=sid,
    )


async def devices(db, sid, mode, index=None):
    snap = await snapshot(db, sid)
    if mode == "processes":
        rows = await db.all(
            "SELECT node_id server_id,gpu_index,gpu_uuid,pid,process_name,username,gpu_memory_usage_bytes gpu_memory_usage,task_type,collected_at,received_at FROM metric_gpu_process_sample WHERE snapshot_id=:i ORDER BY gpu_index,pid",
            i=snap["id"],
        )
        return [dto(r) for r in rows]
    from .resources import pool

    async def load():
        return await render(db, snap, sid, mode, index)

    return await pool.cached(f"gpu:{sid}:{snap['id']}:{mode}:{index}", load)


async def render(db, snap, sid, mode, index):
    cards = [
        card(row)
        for row in await db.all(
            "SELECT * FROM metric_gpu_sample WHERE snapshot_id=:i ORDER BY gpu_index",
            i=snap["id"],
        )
    ]
    if mode == "latest":
        for row in cards:
            if row["gpuIndex"] == index:
                return row
        raise HTTPException(404, "未找到指定显卡")
    status = snap["collection_status"]
    base = {
        "serverId": sid,
        "gpuCount": len(cards),
        "collectionStatus": status,
        "collectedAt": iso(snap["collected_at"]),
        "receivedAt": iso(snap["received_at"]),
    }
    if mode == "list":
        names = {"gpuIndex": "gpuIndices", "gpuName": "gpuNames", "gpuUuid": "gpuUuids"}
        return base | {
            names.get(k, k): [g[k] for g in cards] for k in [*GPU_FIELDS, "details"]
        }

    def aggregate(key, avg=False):
        values = [g[key] for g in cards]
        if None in values or avg and not values:
            return None
        return round(sum(values) / len(values), 2) if avg else sum(values)

    return base | {
        "status": {
            "NO_GPU": "no_gpu",
            "UNAVAILABLE": "unavailable",
            "FAILED": "unavailable",
            "UNREPORTED": "unreported",
        }.get(status, "ok" if cards else "unknown"),
        "gpus": cards,
        "totalGpuMemory": aggregate("gpuMemoryTotal"),
        "usedGpuMemory": aggregate("gpuMemoryUsed"),
        "freeGpuMemory": aggregate("gpuMemoryFree"),
        "averageGpuUtilization": aggregate("utilization", True),
        "averageMemoryUtilization": aggregate("memoryUtilization", True),
    }


async def history(db, sid, start, end, limit, index=None):
    await db.node(sid)
    a, b = timestamp(start), timestamp(end)
    if a > b or b > now() or index is not None and index < 0:
        raise HTTPException(400, "时间范围或 GPU 编号无效")
    table = "metric_host_sample" if index is None else "metric_gpu_sample"
    extra = "" if index is None else " AND gpu_index=:idx"
    rows = await db.all(
        f"SELECT * FROM {table} WHERE node_id=:s AND collected_at BETWEEN :a AND :b {extra} ORDER BY collected_at,id LIMIT :n",
        s=sid,
        a=a,
        b=b,
        idx=index,
        n=max(1, min(1440, limit)),
    )
    return [host(r) if index is None else card(r) for r in rows]


@router.post("/agent/enrollment-tokens")
async def issue(db=DB):
    c = await db.workspace(level="admin")
    raw = secrets.token_urlsafe(32)
    expiry = now() + timedelta(minutes=30)
    pk = await db.insert(
        "ops_agent_enroll_token",
        token_hash=digest(raw),
        expires_at=expiry,
        created_at=now(),
        cluster_id=c["id"],
        issued_by_user_id=db.uid,
    )
    await db.audit(c["id"], "ISSUE_TOKEN", pk, None)
    return {"token": raw, "expiresAt": iso(expiry)}


@router.get("/agent/enrollment-tokens")
async def tokens(db=DB):
    c = await db.workspace(level="admin")
    return [
        dto(r)
        for r in await db.all(
            "SELECT id,issued_by_user_id,created_at,expires_at,used_at,revoked_at FROM ops_agent_enroll_token WHERE cluster_id=:c ORDER BY id DESC LIMIT 100",
            c=c["id"],
        )
    ]


@router.delete("/agent/enrollment-tokens/{id}")
async def revoke(id: int, db=DB):
    c = await db.workspace(level="admin")
    result = await db.run(
        "UPDATE ops_agent_enroll_token SET revoked_at=UTC_TIMESTAMP(6) WHERE id=:i AND cluster_id=:c AND used_at IS NULL AND revoked_at IS NULL",
        i=id,
        c=c["id"],
    )
    if not result.rowcount:
        raise HTTPException(404)
    await db.audit(c["id"], "REVOKE_TOKEN", id, None)


@router.get("/managed-agents")
async def agents(db=DB):
    c = await db.workspace(level="admin")
    return [
        dto(r)
        for r in await db.all(
            "SELECT a.id,a.node_id,n.display_name,a.agent_key,a.version,a.status,a.last_heartbeat_at FROM ops_agent a JOIN ops_node n ON n.id=a.node_id WHERE n.cluster_id=:c",
            c=c["id"],
        )
    ]


@router.post("/managed-agents/{id}/disable")
async def disable(id: int, db=DB):
    c = await db.workspace(level="admin")
    await db.require(
        "SELECT a.id FROM ops_agent a JOIN ops_node n ON n.id=a.node_id WHERE n.cluster_id=:c AND a.id=:i FOR UPDATE",
        c=c["id"],
        i=id,
    )
    await db.update("ops_agent", id, status="DISABLED", updated_at=now())
    await db.audit(c["id"], "AGENT_DISABLE", id, None)


@router.post("/agent/enroll", status_code=201)
async def register(body: Enrollment):
    async with engine().begin() as c:
        return await enroll(Access(c), body)


@router.post("/agent/heartbeat", status_code=204)
async def heartbeat(body: Heartbeat | None = None, db=AGENT):
    await touch(db, body.agent_version if body else None)


@router.post("/agent/metrics", status_code=202)
async def metrics(body: Sample, db=AGENT):
    await record(db, body)


@router.get("/servers")
async def listing(db=DB):
    return await servers(db)


@router.get("/servers/{id}")
async def single(id: int, db=DB):
    await db.node(id)
    rows = await servers(db, id)
    if not rows:
        raise HTTPException(403)
    return rows[0]


@router.get("/servers/{nodeId}/metrics/latest")
async def latest(nodeId: int, db=DB):
    await db.node(nodeId)
    from fastapi.encoders import jsonable_encoder

    from .resources import pool

    row = await db.require(
        "SELECT id FROM metric_host_sample WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1",
        s=nodeId,
    )

    async def load():
        return jsonable_encoder(
            host(
                await db.require(
                    "SELECT * FROM metric_host_sample WHERE id=:i AND node_id=:s",
                    i=row["id"],
                    s=nodeId,
                )
            )
        )

    return await pool.cached(f"host:{nodeId}:{row['id']}", load)


@router.get("/servers/{nodeId}/metrics")
async def samples(
    nodeId: int, to: str, start: str = Query(alias="from"), limit: int = 500, db=DB
):
    return await history(db, nodeId, start, to, limit)


@router.get("/servers/{serverId}/gpus")
async def gpus(serverId: int, db=DB):
    return await devices(db, serverId, "list")


@router.get("/servers/{serverId}/gpus/overview")
async def overview(serverId: int, db=DB):
    return await devices(db, serverId, "overview")


@router.get("/servers/{serverId}/gpus/processes")
async def processes(serverId: int, db=DB):
    return await devices(db, serverId, "processes")


@router.get("/servers/{serverId}/gpus/{gpuId}/latest")
async def gpu(serverId: int, gpuId: int, db=DB):
    return await devices(db, serverId, "latest", gpuId)


@router.get("/servers/{serverId}/gpus/{gpuId}/history")
async def gpu_history(
    serverId: int,
    gpuId: int,
    to: str,
    start: str = Query(alias="from"),
    limit: int = 500,
    db=DB,
):
    return await history(db, serverId, start, to, limit, gpuId)

"""Adapters for dashboard, legacy inventory, trend queries and authorized legacy saves."""

import json
import os
import secrets
from collections import defaultdict
from datetime import timedelta
from statistics import mean

from fastapi import APIRouter, Header, HTTPException, Query
from pydantic import Field

from .db import dto, encode, iso, now, timestamp
from .monitor import Payload, card, host, servers
from .saver import Lease, import_legacy, sanitize
from .security import DB

router = APIRouter(prefix="/api")


@router.get("/dashboard/summary")
async def dashboard(db=DB):
    rows = await servers(db)
    counts = await db.all(
        """SELECT a.status,COUNT(*) n FROM ops_agent a JOIN ops_node n ON n.id=a.node_id JOIN ops_cluster c ON c.id=n.cluster_id
        JOIN ops_cluster_member m ON c.id=m.cluster_id WHERE c.status='ACTIVE' AND m.status='ACTIVE' AND m.user_id=:u GROUP BY a.status""",
        u=db.uid,
    )

    def avg(k):
        values = [r[k] for r in rows if r[k] is not None]
        return mean(values) if values else 0

    count = {r["status"]: r["n"] for r in counts}
    return {
        "totalServers": len(rows),
        "onlineServers": sum(r["status"] == "ONLINE" for r in rows),
        "offlineServers": sum(r["status"] == "OFFLINE" for r in rows),
        "totalAgents": sum(count.values()),
        "onlineAgents": count.get("ONLINE", 0),
        "offlineAgents": count.get("OFFLINE", 0),
        "averageCpuUsage": avg("cpuUsage"),
        "averageMemoryUsage": avg("memoryUsage"),
        "generatedAt": iso(now()),
    }


async def trends(db, sid, start, to, gpu=None):
    await db.node(sid)
    a, b = timestamp(start), timestamp(to)
    if b < a or b > now() or b - a > timedelta(days=7) or gpu is not None and gpu < 0:
        raise HTTPException(400, "时间窗口或 GPU 编号无效")
    table = "metric_host_sample" if gpu is None else "metric_gpu_sample"
    extra = "" if gpu is None else "AND gpu_index=:g"
    rows = await db.all(
        f"SELECT * FROM {table} WHERE node_id=:s AND collected_at BETWEEN :a AND :b {extra} ORDER BY collected_at,id LIMIT 130001",
        a=a,
        b=b,
        g=gpu,
        s=sid,
    )
    if len(rows) > 130000:
        raise HTTPException(422, "采样过密，请缩小时间范围")
    fields = (
        ["cpuPercent", "memoryPercent", "diskPercent"]
        if gpu is None
        else ["utilization", "gpuMemoryUsed", "temperature", "powerUsage"]
    )
    stats = {}
    bucket = max(1, int((b - a).total_seconds() / 720))
    buckets = defaultdict(list)
    values = []
    for r in rows:
        d = host(r) if gpu is None else card(r)
        point = {key: d[key] for key in [*fields, "details", "collectedAt"]}
        values.append(point)
        buckets[int((r["collected_at"] - a).total_seconds() / bucket)].append(point)
    for k in fields:
        valid = [v for v in values if v[k] is not None]
        stats[k] = {}
        if valid:
            peak = max(valid, key=lambda v: v[k])
            stats[k] = {
                "average": mean(v[k] for v in valid),
                "maximum": peak[k],
                "peakAt": peak["collectedAt"],
                "count": len(valid),
            }
    samples = []
    for group in buckets.values():
        sample = dict(group[-1])
        for key in fields:
            observed = [v[key] for v in group if v[key] is not None]
            sample[key] = mean(observed) if observed else None
        samples.append(sample)
    return {
        "samples": samples,
        "stats": stats,
        "rawCount": len(values),
        "bucketSeconds": bucket,
        "from": start,
        "to": to,
    }


@router.get("/servers/{serverId}/metrics/trends")
async def host_trend(serverId: int, to: str, start: str = Query(alias="from"), db=DB):
    return await trends(db, serverId, start, to)


@router.get("/servers/{serverId}/gpus/{gpuId}/trends")
async def gpu_trend(
    serverId: int, gpuId: int, to: str, start: str = Query(alias="from"), db=DB
):
    return await trends(db, serverId, start, to, gpuId)


class Inventory(Payload):
    name: str = Field(min_length=1, max_length=100)
    ip: str = Field(min_length=1, max_length=64)
    hostname: str | None = Field(None, max_length=100)
    status: str | None = Field(None, max_length=32)
    version: str | None = Field(None, max_length=32)


@router.get("/agents")
async def agents(db=DB):
    await db.workspace(level="admin")
    return [dto(r) for r in await db.all("SELECT * FROM agents ORDER BY id")]


@router.get("/agents/{id}")
async def agent(id: int, db=DB):
    await db.workspace(level="admin")
    return dto(await db.require("SELECT * FROM agents WHERE id=:i", i=id))


@router.post("/agents", status_code=201)
async def register(body: Inventory, db=DB):
    await db.workspace(level="admin")
    pk = await db.insert(
        "agents",
        name=body.name,
        hostname=body.hostname or body.name,
        ip=body.ip,
        status=body.status or "ONLINE",
        version=body.version or "unknown",
        last_heartbeat_at=now(),
        created_at=now(),
        updated_at=now(),
    )
    return await agent(pk, db)


@router.put("/agents/{id}")
async def update(id: int, body: Inventory, db=DB):
    await agent(id, db)
    await db.update(
        "agents", id, **body.model_dump(exclude_none=True), updated_at=now()
    )
    return await agent(id, db)


@router.delete("/agents/{id}", status_code=204)
async def remove(id: int, db=DB):
    await agent(id, db)
    await db.run("DELETE FROM agents WHERE id=:i", i=id)


@router.post("/agents/{id}/heartbeat")
async def retired_heartbeat(id: int, db=DB):
    raise HTTPException(410, "改用独立 Agent 凭据调用 /api/agent/heartbeat")


@router.post("/metrics")
async def retired_metrics(db=DB):
    raise HTTPException(410, "改用独立 Agent 凭据调用 /api/agent/metrics")


@router.get("/metrics/recent")
async def recent(limit: int = 20, db=DB):
    await db.workspace(level="admin")
    return [
        dto(r)
        for r in await db.all(
            "SELECT * FROM metrics ORDER BY collected_at DESC,id DESC LIMIT :n",
            n=min(200, max(limit, 1)),
        )
    ]


@router.get("/metrics/agents/{agentId}/history")
async def history(agentId: int, db=DB):
    await agent(agentId, db)
    return [
        dto(r)
        for r in await db.all(
            "SELECT * FROM metrics WHERE agent_id=:i ORDER BY collected_at DESC,id DESC LIMIT 200",
            i=agentId,
        )
    ]


@router.get("/metrics/agents/{agentId}/latest")
async def latest(agentId: int, db=DB):
    await db.workspace(level="admin")
    return dto(
        await db.require(
            "SELECT * FROM metrics WHERE agent_id=:i ORDER BY collected_at DESC,id DESC LIMIT 1",
            i=agentId,
        )
    )


@router.get("/metrics/agents/{agentId}/details")
async def details(agentId: int, db=DB):
    rows = await history(agentId, db)
    return {
        "agent": await agent(agentId, db),
        "latestMetric": rows[0] if rows else None,
    }


@router.get("/metrics/agents/{agentId}/overview")
async def overview(agentId: int, db=DB):
    d = await details(agentId, db)
    return {
        "agentId": agentId,
        "hostname": d["agent"]["hostname"],
        "status": d["agent"]["status"],
        "latestMetric": d["latestMetric"],
    }


@router.get("/metrics/clusters/{clusterId}/details")
async def cluster(clusterId: int, db=DB):
    await db.workspace(clusterId)
    ids = {
        r["id"]
        for r in await db.all(
            "SELECT id FROM ops_node WHERE cluster_id=:i", i=clusterId
        )
    }
    return [r for r in await servers(db) if r["id"] in ids]


@router.get("/metrics/clusters/{clusterId}/overview")
async def summary(clusterId: int, db=DB):
    rows = await cluster(clusterId, db)
    return {
        "clusterId": clusterId,
        "totalServers": len(rows),
        "onlineServers": sum(r["status"] == "ONLINE" for r in rows),
    }


class Progress(Payload):
    stage: str = Field(min_length=1, max_length=500)
    tool_calls: int = Field(ge=0, le=12)
    round: int = Field(ge=0, le=4)
    checks: list[dict] = Field(max_length=20)


SERVICE = Header(alias="X-AI-Service-Key")
TOKEN = Header(alias="X-Investigation-Lease")


async def protect(db, id, token, key):
    expected = os.getenv("AIOPS_AI_SERVICE_KEY", "")
    if len(expected) < 32 or not secrets.compare_digest(expected, key):
        raise HTTPException(403)
    row = await db.require(
        """SELECT lease_generation FROM ops_investigation_run WHERE id=:i AND requested_by=:u
       AND lease_token=:t AND status='RUNNING' AND lease_until>UTC_TIMESTAMP(6) FOR UPDATE""",
        i=id,
        u=db.uid,
        t=token,
    )
    await Lease(db.uid, str(id), token, row["lease_generation"]).fence(db)


@router.post("/investigation-tasks/{id}/progress")
async def progress(
    id: int, body: Progress, key: str = SERVICE, lease: str = TOKEN, db=DB
):
    await protect(db, id, lease, key)
    await db.update(
        "ops_investigation_run", id, progress_json=body.model_dump_json(by_alias=True)
    )


class Write(Payload):
    task: str = Field(max_length=64)
    path: str = Field(max_length=500)
    idx: int
    channel: str = Field(max_length=160)
    value: object


class Entry(Payload):
    id: str = Field(min_length=1, max_length=64)
    parent: str | None = None
    checkpoint: dict | None = None
    metadata: dict | None = None
    writes: list[Write] | None = Field(None, max_length=1024)


@router.get("/investigation-tasks/{id}/checkpoint")
async def read_checkpoint(
    id: int,
    checkpoint: str | None = None,
    key: str = SERVICE,
    lease: str = TOKEN,
    db=DB,
):
    await protect(db, id, lease, key)
    row = await db.one(
        """SELECT * FROM ops_graph_checkpoint WHERE run_id=:r AND (:c IS NULL OR checkpoint_id=:c)
        ORDER BY checkpoint_id DESC LIMIT 1""",
        r=id,
        c=checkpoint,
    )
    if not row:
        return {}
    writes = await db.all(
        "SELECT * FROM ops_graph_write WHERE run_id=:r AND checkpoint_id=:c ORDER BY task_path,task_id,write_index",
        r=id,
        c=row["checkpoint_id"],
    )
    return {
        "parent": row["parent_id"],
        "metadata": json.loads(row["metadata_json"]),
        "checkpoint": json.loads(row["checkpoint_json"]),
        "writes": [
            [w["task_id"], w["channel_name"], json.loads(w["value_json"])]
            for w in writes
        ],
    }


@router.post("/investigation-tasks/{id}/checkpoint")
async def save_checkpoint(
    id: int, body: Entry, key: str = SERVICE, lease: str = TOKEN, db=DB
):
    await protect(db, id, lease, key)
    if body.checkpoint and body.checkpoint.get("id") == body.id:
        await db.run(
            """INSERT INTO ops_graph_checkpoint(run_id,checkpoint_id,parent_id,checkpoint_json,metadata_json)
            VALUES(:r,:i,:p,:c,:m) ON DUPLICATE KEY UPDATE checkpoint_id=checkpoint_id""",
            r=id,
            i=body.id,
            p=body.parent,
            c=encode(sanitize(body.checkpoint)),
            m=encode(sanitize(body.metadata or {})),
        )
    elif not body.writes:
        raise HTTPException(400)
    for w in body.writes or []:
        await db.run(
            """INSERT INTO ops_graph_write(run_id,checkpoint_id,task_id,task_path,write_index,channel_name,value_json)
            VALUES(:r,:i,:t,:p,:idx,:n,:v) ON DUPLICATE KEY UPDATE write_index=write_index""",
            r=id,
            i=body.id,
            t=w.task,
            p=w.path,
            idx=w.idx,
            n=w.channel,
            v=encode(sanitize(w.value)),
        )
    await import_legacy(db, id)

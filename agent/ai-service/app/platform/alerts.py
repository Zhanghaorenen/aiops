from collections import defaultdict
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import Field

from .db import encode, engine, iso, now
from .incidents import investigate_alert
from .monitor import Payload
from .security import DB, Access

router = APIRouter(prefix="/api")
PRESETS = {
    "SERVER_OFFLINE": ("服务器离线", 90, 30, 0),
    "CPU_HIGH": ("CPU 高占用", 90, 75, 60),
    "MEMORY_HIGH": ("内存高占用", 90, 75, 60),
    "DISK_HIGH": ("磁盘空间不足", 90, 80, 60),
    "GPU_TEMP_HIGH": ("GPU 温度过高", 85, 80, 60),
    "GPU_MEMORY_HIGH": ("GPU 显存紧张", 95, 85, 60),
}


class Rule(Payload):
    name: str = Field(min_length=1, max_length=160)
    server_id: int
    metric: Literal[
        "CPU_HIGH",
        "MEMORY_HIGH",
        "DISK_HIGH",
        "GPU_TEMP_HIGH",
        "GPU_MEMORY_HIGH",
        "SERVER_OFFLINE",
        "GPU_COLLECTION_FAILED",
    ]
    comparison: Literal["GE", "GT"]
    threshold: float = Field(gt=0)
    recovery_threshold: float = Field(ge=0)
    duration_seconds: int = Field(ge=0, le=86400)
    freshness_seconds: int = Field(ge=15, le=3600)
    max_gap_seconds: int = Field(ge=5, le=3600)
    cooldown_seconds: int = Field(ge=0, le=86400)
    severity: Literal["INFO", "WARNING", "CRITICAL"]
    enabled: bool


class Preset(Payload):
    server_ids: list[int] = Field(min_length=1, max_length=100)
    preset_key: str
    threshold: float | None = Field(None, gt=0)


class Policy(Payload):
    enabled: bool
    min_severity: Literal["WARNING", "CRITICAL"]
    cooldown_seconds: int = Field(ge=60, le=86400)
    max_per_day: int = Field(ge=1, le=20)


@router.get("/alert-presets")
async def presets(db=DB):
    return [
        {
            "key": k,
            "name": v[0],
            "threshold": v[1],
            "recoveryThreshold": v[2],
            "durationSeconds": v[3],
            "unit": "秒"
            if k == "SERVER_OFFLINE"
            else "°C"
            if k == "GPU_TEMP_HIGH"
            else "%",
            "description": "按新鲜样本与持续时间判定",
        }
        for k, v in PRESETS.items()
    ]


async def save(db, r, id=None, preset=None):
    node = await db.node(r.server_id, "operate", True)
    if r.recovery_threshold >= r.threshold:
        raise HTTPException(400, "恢复阈值必须小于触发阈值")
    fields = r.model_dump(exclude={"threshold"}) | {
        "threshold_value": r.threshold,
        "updated_at": now(),
    }
    if id is None:
        id = await db.insert(
            "ops_alert_rule",
            cluster_id=node["cluster_id"],
            created_at=now(),
            preset_key=preset,
            **fields,
        )
    else:
        old = await db.require(
            "SELECT * FROM ops_alert_rule WHERE id=:i AND server_id=:s FOR UPDATE",
            i=id,
            s=r.server_id,
        )
        if (
            old["metric"] != r.metric
            or not r.enabled
            or old["comparison"] != r.comparison
        ) and await db.one(
            "SELECT id FROM ops_alert_event WHERE rule_id=:i AND active_key IS NOT NULL",
            i=id,
        ):
            raise HTTPException(409, "请先确认并处理正在触发的告警")
        await db.update("ops_alert_rule", id, **fields)
    await db.audit(node["cluster_id"], "ALERT_RULE_SAVE", id, r.metric)


@router.post("/alert-presets/apply")
async def apply(body: Preset, db=DB):
    if body.preset_key not in PRESETS:
        raise HTTPException(400)
    name, threshold, recovery, duration = PRESETS[body.preset_key]
    value = body.threshold or threshold
    count = 0
    for sid in sorted(set(body.server_ids)):
        await db.node(sid, "operate", True)
        if await db.one(
            "SELECT id FROM ops_alert_rule WHERE server_id=:s AND metric=:m",
            s=sid,
            m=body.preset_key,
        ):
            continue
        await save(
            db,
            Rule(
                name=name,
                serverId=sid,
                metric=body.preset_key,
                comparison="GE",
                threshold=value,
                recoveryThreshold=min(recovery, value * 0.9),
                durationSeconds=duration,
                freshnessSeconds=90,
                maxGapSeconds=45,
                cooldownSeconds=300,
                severity="INFO" if body.preset_key == "GPU_MEMORY_HIGH" else "WARNING",
                enabled=True,
            ),
            preset=body.preset_key,
        )
        count += 1
    return {"added": count, "skipped": len(body.server_ids) - count}


async def visible(db, table):
    return await db.all(
        f"""SELECT a.* FROM {table} a JOIN ops_cluster_member m ON a.cluster_id=m.cluster_id JOIN ops_cluster c ON c.id=m.cluster_id
        WHERE m.user_id=:u AND m.status='ACTIVE' AND c.status='ACTIVE' ORDER BY a.id DESC LIMIT 500""",
        u=db.uid,
    )


@router.get("/alert-rules")
async def rules(db=DB):
    return await visible(db, "ops_alert_rule")


@router.post("/alert-rules")
async def create(body: Rule, db=DB):
    await save(db, body)


@router.put("/alert-rules/{id}")
async def update(id: int, body: Rule, db=DB):
    await save(db, body, id)


@router.get("/alerts")
async def events(db=DB):
    return await visible(db, "ops_alert_event")


@router.get("/alerts/{id}")
async def event(id: int, db=DB):
    row = await db.require("SELECT * FROM ops_alert_event WHERE id=:i", i=id)
    await db.workspace(row["cluster_id"])
    return row


@router.post("/alerts/{id}/acknowledge")
async def ack(id: int, db=DB):
    row = await event(id, db)
    await db.workspace(row["cluster_id"], "operate")
    if not (
        await db.run(
            "UPDATE ops_alert_event SET status='ACKNOWLEDGED',acknowledged_at=UTC_TIMESTAMP(6),acknowledged_by=:u WHERE id=:i AND status='FIRING'",
            u=db.uid,
            i=id,
        )
    ).rowcount:
        raise HTTPException(409)
    await db.audit(row["cluster_id"], "ALERT_ACKNOWLEDGE", id, None)


@router.get("/servers/{server}/investigation-policy")
async def policy(server: int, db=DB):
    await db.node(server, "admin")
    return await db.one(
        "SELECT enabled,min_severity,cooldown_seconds,max_per_day FROM ops_investigation_policy WHERE server_id=:s",
        s=server,
    ) or {
        "enabled": False,
        "min_severity": "CRITICAL",
        "cooldown_seconds": 900,
        "max_per_day": 3,
    }


@router.put("/servers/{server}/investigation-policy")
async def set_policy(server: int, body: Policy, db=DB):
    node = await db.node(server, "admin", True)
    await db.run(
        """INSERT INTO ops_investigation_policy(server_id,requested_by,enabled,min_severity,cooldown_seconds,max_per_day)
        VALUES(:s,:u,:enabled,:min_severity,:cooldown_seconds,:max_per_day) ON DUPLICATE KEY UPDATE requested_by=:u,enabled=:enabled,
        min_severity=:min_severity,cooldown_seconds=:cooldown_seconds,max_per_day=:max_per_day""",
        s=server,
        u=db.uid,
        **body.model_dump(),
    )
    await db.audit(
        node["cluster_id"], "INVESTIGATION_POLICY", server, encode(body.model_dump())
    )


def decide(r, points, at):
    values = {}
    for t, v in points:
        if t <= at:
            values[t] = v if t not in values or values[t] == v else None
    if not values:
        return None
    last = max(values)
    current = values[last]
    if current is None or (at - last).total_seconds() > r["freshness_seconds"]:
        return None
    if current <= r["recovery_threshold"]:
        return "RESOLVED", last, current
    prior = last
    for t, value in sorted(values.items(), reverse=True):
        if (
            value is None
            or value < r["threshold_value"]
            or value == r["threshold_value"]
            and r["comparison"] == "GT"
            or (prior - t).total_seconds() > r["max_gap_seconds"]
        ):
            break
        prior = t
        if (last - t).total_seconds() >= r["duration_seconds"]:
            return "FIRING", last, current
    return "OBSERVED", last, current


async def evaluate(db, r):
    at = now()
    sid = r["server_id"]
    metric = r["metric"]
    groups = defaultdict(list)
    host = {
        "CPU_HIGH": "cpu_percent",
        "MEMORY_HIGH": "memory_percent",
        "DISK_HIGH": "disk_percent",
    }
    if metric == "SERVER_OFFLINE":
        seen = (
            await db.require("SELECT last_seen_at FROM ops_node WHERE id=:i", i=sid)
        )["last_seen_at"]
        if seen:
            groups[-1].append((at, (at - seen).total_seconds()))
            r = r | {
                "duration_seconds": 0,
                "threshold_value": r["threshold_value"] + r["duration_seconds"],
            }
    else:
        if metric in host:
            sql = f"SELECT collected_at,-1 gpu,{host[metric]} val FROM metric_host_sample WHERE node_id=:s"
        elif metric == "GPU_COLLECTION_FAILED":
            sql = """SELECT collected_at,-1 gpu,CASE WHEN collection_status IN ('FAILED','UNAVAILABLE') THEN 1
                WHEN collection_status IN ('NO_GPU','AVAILABLE') THEN 0 END val FROM metric_gpu_snapshot WHERE node_id=:s"""
        else:
            expr = (
                "temperature_c"
                if metric == "GPU_TEMP_HIGH"
                else "memory_used_bytes*100/NULLIF(memory_total_bytes,0)"
            )
            sql = f"SELECT collected_at,gpu_index gpu,{expr} val FROM metric_gpu_sample WHERE node_id=:s"
        for item in await db.all(
            sql + " AND collected_at>=:start AND collected_at<=:end",
            s=sid,
            start=at
            - timedelta(
                seconds=sum(
                    r[k]
                    for k in (
                        "freshness_seconds",
                        "duration_seconds",
                        "max_gap_seconds",
                    )
                )
            ),
            end=at,
        ):
            groups[item["gpu"]].append(
                (
                    item["collected_at"],
                    float(item["val"]) if item["val"] is not None else None,
                )
            )
    changed = False
    for gpu, points in groups.items():
        result = decide(r, points, at)
        if not result:
            continue
        status, t, v = result
        key = f"{r['id']}:{sid}:{gpu}"
        old = await db.one(
            "SELECT * FROM ops_alert_event WHERE active_key=:k FOR UPDATE", k=key
        )
        evidence = encode(
            {
                "metric": metric,
                "value": v,
                "sampledAt": iso(t),
                "threshold": r["threshold_value"],
                "durationSeconds": r["duration_seconds"],
            }
        )
        if old and t >= old["last_observed_at"]:
            fields = (
                {"active_key": None, "resolved_at": at, "status": "RESOLVED"}
                if status == "RESOLVED"
                else {}
            )
            changed |= status == "RESOLVED"
            await db.update("ops_alert_event", old["id"], last_observed_at=t, **fields)
        elif not old and status == "FIRING":
            if await db.one(
                "SELECT id FROM ops_alert_event WHERE fingerprint=:k AND resolved_at>:t",
                k=key,
                t=at - timedelta(seconds=r["cooldown_seconds"]),
            ):
                continue
            changed = True
            await db.insert(
                "ops_alert_event",
                cluster_id=r["cluster_id"],
                server_id=sid,
                rule_id=r["id"],
                gpu_index=None if gpu < 0 else gpu,
                fingerprint=key,
                active_key=key,
                severity=r["severity"],
                status=status,
                first_triggered_at=t,
                last_observed_at=t,
                evidence=evidence,
            )

    return changed


async def run_rules():
    async with engine().begin() as c:
        db = Access(c)
        for table, col in (
            ("ops_node", "last_seen_at"),
            ("ops_agent", "last_heartbeat_at"),
        ):
            await db.run(
                f"UPDATE {table} SET status='OFFLINE',updated_at=UTC_TIMESTAMP(6) WHERE status='ONLINE' AND {col}<UTC_TIMESTAMP(6)-INTERVAL 90 SECOND"
            )
        ids = await db.all("SELECT id FROM ops_alert_rule WHERE enabled=1")
    for row in ids:
        async with engine().begin() as c:
            db = Access(c)
            rule = await db.one(
                "SELECT r.* FROM ops_alert_rule r JOIN ops_cluster c ON c.id=r.cluster_id WHERE r.id=:i AND r.enabled AND c.status='ACTIVE' FOR UPDATE SKIP LOCKED",
                i=row["id"],
            )
            changed = rule and await evaluate(db, rule)
        if changed:
            from .resources import pool

            await pool.call("publish", pool.prefix + "alerts", "refresh")


async def run_policies():
    async with engine().begin() as c:
        rows = await Access(c).all(
            "SELECT server_id FROM ops_investigation_policy WHERE enabled"
        )
    for row in rows:
        async with engine().begin() as c:
            db = Access(c)
            sid = row["server_id"]
            p = await db.one(
                "SELECT * FROM ops_investigation_policy WHERE server_id=:s AND enabled FOR UPDATE SKIP LOCKED",
                s=sid,
            )
            if (
                not p
                or p["last_triggered_at"]
                and (now() - p["last_triggered_at"]).total_seconds()
                < p["cooldown_seconds"]
            ):
                continue
            try:
                await db.as_user(p["requested_by"])
                await db.node(sid, "admin")
            except HTTPException:
                continue
            used = await db.require(
                "SELECT COUNT(*) n FROM ops_investigation_run r JOIN ops_incident i ON r.incident_id=i.id WHERE i.server_id=:s AND r.created_at>=UTC_DATE()",
                s=sid,
            )
            if used["n"] >= p["max_per_day"]:
                continue
            alert = await db.one(
                """SELECT a.id FROM ops_alert_event a WHERE server_id=:s AND status='FIRING' AND last_observed_at>=UTC_TIMESTAMP()-INTERVAL 5 MINUTE
                AND (severity='CRITICAL' OR (severity='WARNING' AND :m='WARNING')) AND NOT EXISTS(SELECT 1 FROM ops_incident i WHERE i.source_alert_id=a.id)
                ORDER BY id DESC LIMIT 1""",
                s=sid,
                m=p["min_severity"],
            )
            if alert:
                await investigate_alert(
                    alert["id"], f"automatic-{alert['id']}", False, db
                )
                await db.run(
                    "UPDATE ops_investigation_policy SET last_triggered_at=UTC_TIMESTAMP(6) WHERE server_id=:s",
                    s=sid,
                )

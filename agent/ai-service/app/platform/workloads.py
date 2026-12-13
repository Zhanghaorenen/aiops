"""Snapshot identity, scoped summaries, historical profiles and aligned contention evidence."""

import json
from collections import defaultdict
from datetime import timedelta
from itertools import combinations
from math import ceil
from statistics import median
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import Field, PositiveInt

from .db import encode, iso, now, timestamp
from .monitor import Payload
from .security import DB, digest
from .training import MB, fresh, job, policy

router = APIRouter(prefix="/api/servers/{serverId}/training")
PATH = "/workloads"


class Confirm(Payload):
    task_type: str = Field(min_length=1, max_length=80)
    configuration_key: str = Field(min_length=1, max_length=160)
    environment_key: str = Field(min_length=1, max_length=160)
    job_id: PositiveInt | None = None


def groups(rows):
    # Never group solely by PID. Require a complete, unambiguous same-UID parent edge.
    nodes = {}
    cards = defaultdict(dict)
    by_pid = defaultdict(set)
    for r in rows:
        d = json.loads(r["details_json"] or "{}")
        key = (r["pid"], d.get("startedAt"), d.get("linuxUid"))
        nodes[key] = d | {"username": r.get("username")}
        by_pid[key[0]].add(key)
        cards[key][r["gpu_index"]] = (r["gpu_uuid"], r["gpu_memory_usage_bytes"])

    def parent(key):
        choices = by_pid[nodes[key].get("parentPid")]
        if len(choices) == 1 and key[1] and key[2] is not None:
            p = next(iter(choices))
            if p[1] and p[2] == key[2] and p[1] <= key[1] and p != key:
                return p

    sets = defaultdict(set)
    for k in nodes:
        root = k
        seen = set()
        while (p := parent(root)) is not None:
            if p in seen:
                root = k
                break
            seen.add(root)
            root = p
        sets[root].add(k)
    result = []
    for root, keys in sets.items():
        members = {k: nodes[k] for k in keys}
        for k in keys:
            tree = nodes[k].get("processTree", [])
            for item in tree:
                identity = (
                    item.get("pid"),
                    item.get("startedAt"),
                    item.get("linuxUid"),
                )
                if (
                    None not in identity
                    and identity[2] == k[2]
                    and k[1]
                    and identity[1] >= k[1]
                    and identity not in nodes
                ):
                    members.setdefault(identity, item)
        indices = sorted({idx for k in keys for idx in cards[k]})
        by_uuid = defaultdict(list)
        for k in keys:
            for uuid, memory in cards[k].values():
                by_uuid[uuid].append(memory)

        def total(values):
            return sum(values) if values and None not in values else None

        metrics = {
            name: total([d.get(name) for d in members.values()])
            for name in (
                "cpuPercent",
                "memoryRssBytes",
                "memoryUssBytes",
                "readBytesPerSecond",
                "writeBytesPerSecond",
            )
        }
        metrics.update(
            gpuMemoryByUuid={k: total(v) for k, v in by_uuid.items()},
            gpuMemoryBytes=total([v for group in by_uuid.values() for v in group]),
            rssEstimateBytes=metrics["memoryRssBytes"],
            processCount=len(members),
        )
        result.append((root, indices, metrics, nodes[root].get("username")))
    return result


async def observe(db, sid):
    await db.require("SELECT id FROM ops_node WHERE id=:s FOR UPDATE", s=sid)
    snap = await db.one(
        "SELECT * FROM metric_gpu_snapshot WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1",
        s=sid,
    )
    if (
        not snap
        or snap["collection_status"] != "AVAILABLE"
        or not fresh(snap["collected_at"])
    ):
        return
    rows = await db.all(
        "SELECT * FROM metric_gpu_process_sample WHERE snapshot_id=:i", i=snap["id"]
    )
    at = snap["collected_at"]
    for (pid, start, uid), indices, metrics, name in groups(rows):
        if not start:
            continue
        run = await db.one(
            "SELECT * FROM ops_workload_run WHERE server_id=:s AND root_pid=:p AND process_started_at=:a",
            s=sid,
            p=pid,
            a=start,
        )
        if run:
            if (
                run["linux_uid"] != uid
                or run["last_seen"] >= at
                or run["state"] not in ("RUNNING", "MISSING")
            ):
                continue
            id = run["id"]
            await db.update("ops_workload_run", id, last_seen=at, state="RUNNING")
        else:
            id = str(uuid4())
            identity = await db.all(
                "SELECT user_id FROM ops_training_linux_identity WHERE server_id=:s AND linux_uid=:u AND linux_username=:n",
                s=sid,
                u=uid,
                n=name,
            )
            user = identity[0]["user_id"] if len(identity) == 1 else None
            await db.insert(
                "ops_workload_run",
                id=id,
                server_id=sid,
                root_pid=pid,
                process_started_at=start,
                linux_uid=uid,
                linux_username=name,
                user_id=user,
                state="RUNNING",
                grouping_json=encode({"gpuIndices": indices}),
                first_seen=at,
                last_seen=at,
            )
        await db.insert(
            "ops_workload_sample",
            run_id=id,
            snapshot_id=snap["id"],
            sampled_at=at,
            metrics_json=encode(metrics | {"gpuIndices": indices}),
        )
    await db.run(
        "UPDATE ops_workload_run SET state='MISSING' WHERE server_id=:s AND state='RUNNING' AND last_seen<:t",
        t=at,
        s=sid,
    )


async def own(db, sid, id, write=False):
    n = await db.node(sid, "operate" if write else "read", write)
    r = await db.require(
        "SELECT * FROM ops_workload_run WHERE id=:i AND server_id=:s", i=str(id), s=sid
    )
    if r["user_id"] != db.uid and n["role"] != "ADMIN":
        raise HTTPException(403)
    return r


@router.get(PATH)
async def listing(serverId: int, active: bool = True, db=DB):
    n = await db.node(serverId)
    rows = await db.all(
        """SELECT r.*,m.metrics_json FROM ops_workload_run r LEFT JOIN ops_workload_sample m ON m.id=
       (SELECT id FROM ops_workload_sample x WHERE x.run_id=r.id ORDER BY sampled_at DESC,id DESC LIMIT 1)
       WHERE server_id=:s AND (:active=0 OR state IN ('RUNNING','MISSING')) ORDER BY last_seen DESC LIMIT 200""",
        s=serverId,
        active=int(active),
    )
    result = []
    for row in rows:
        private = n["role"] == "ADMIN" or row["user_id"] == db.uid
        metrics = json.loads(row.pop("metrics_json") or "{}")
        entry = {
            "id": row["id"],
            "runId": row["id"],
            "state": row["state"],
            "confirmed": bool(row["confirmed"]),
            "privateDetails": private,
            "fresh": fresh(row["last_seen"]),
            "sampledAt": iso(row["last_seen"]),
            "resources": metrics,
            "gpuIndices": metrics.get("gpuIndices", []),
            "identityStatus": "TRACKED"
            if row["linux_uid"] is not None
            else "UID_UNAVAILABLE",
            "displayName": "共享 GPU 任务",
        }
        if private:
            entry.update(
                run=row,
                pid=row["root_pid"],
                displayName=f"GPU 任务 · PID {row['root_pid']}",
            )
        result.append(entry)
    return result


@router.get(PATH + "/{id}")
async def detail(serverId: int, id: UUID, db=DB):
    run = await own(db, serverId, id)
    samples = await db.all(
        "SELECT * FROM ops_workload_sample WHERE run_id=:r ORDER BY sampled_at DESC LIMIT 300",
        r=str(id),
    )
    return {"run": run, "samples": samples, "profile": await profile(serverId, id, db)}


@router.post(PATH + "/{id}/confirm")
async def confirm(serverId: int, id: UUID, body: Confirm, db=DB):
    run = await own(db, serverId, id, True)
    owner = run["user_id"]
    if owner is None:
        raise HTTPException(409, "请先配置唯一的 Linux 用户映射")
    if body.job_id:
        current = await job(serverId, body.job_id, db)
        if (
            current["pid"] != run["root_pid"]
            or current["process_started_at"] != run["process_started_at"]
            or owner != current["user_id"]
        ):
            raise HTTPException(409, "任务进程关联不匹配")
        owner = current["user_id"]
    first = await db.one(
        "SELECT snapshot_id,metrics_json FROM ops_workload_sample WHERE run_id=:r ORDER BY sampled_at LIMIT 1",
        r=str(id),
    )
    models = set()
    if first:
        uuids = json.loads(first["metrics_json"]).get("gpuMemoryByUuid") or {}
        cards = await db.all(
            "SELECT gpu_uuid,gpu_name FROM metric_gpu_sample WHERE snapshot_id=:s",
            s=first["snapshot_id"],
        )
        models = {g["gpu_name"] or "null" for g in cards if g["gpu_uuid"] in uuids}
    config = digest(body.configuration_key)
    names = "[" + ", ".join(sorted(models)) + "]"
    key = digest(f"{owner}|{body.task_type}|{config}|{body.environment_key}|{names}")
    await db.update(
        "ops_workload_run",
        str(id),
        task_type=body.task_type,
        environment_key=body.environment_key,
        configuration_key=config,
        job_id=body.job_id or run["job_id"],
        confirmed=True,
        profile_key=key,
    )
    await refresh(db, key, owner)


def quantile(values, q):
    xs = sorted(values)
    p = (len(xs) - 1) * q
    i = int(p)
    return xs[i] + (xs[min(i + 1, len(xs) - 1)] - xs[i]) * (p - i)


@router.get(PATH + "/{id}/profile")
async def profile(serverId: int, id: UUID, db=DB):
    r = await own(db, serverId, id)
    key = r["profile_key"]
    stored = await db.one(
        "SELECT statistics_json FROM ops_workload_profile WHERE profile_key=:k AND user_id=:u",
        k=key,
        u=r["user_id"],
    )
    if stored:
        return json.loads(stored["statistics_json"])
    if not key:
        return {"confidence": "LOW_CONFIDENCE", "missingEvidence": ["尚无同配置画像"]}
    return await calculate(db, key, r["user_id"])


async def refresh(db, key, uid):
    if not key or not uid:
        return
    summary = await calculate(db, key, uid)
    await db.run(
        """INSERT INTO ops_workload_profile(profile_key,user_id,statistics_json,updated_at)
        VALUES(:k,:u,:v,:t) ON DUPLICATE KEY UPDATE statistics_json=:v,updated_at=:t""",
        k=key,
        u=uid,
        v=encode(summary),
        t=now(),
    )


async def calculate(db, key, uid):
    rows = await db.all(
        """SELECT w.id,w.first_seen,w.ended_at,s.metrics_json FROM ops_workload_run w JOIN ops_workload_sample s ON s.run_id=w.id
         WHERE w.profile_key=:k AND w.user_id=:u AND w.confirmed=1 AND w.state='SUCCEEDED' ORDER BY s.id DESC LIMIT 10000""",
        k=key,
        u=uid,
    )
    durations = {
        row["id"]: (row["ended_at"] - row["first_seen"]).total_seconds()
        for row in rows
        if row["ended_at"]
    }
    metrics = [json.loads(row["metrics_json"]) for row in rows]
    result = {
        "runCount": len(durations),
        "sampleCount": len(rows),
        "successfulDurationsSeconds": list(durations.values()),
        "confidence": "STATISTICAL"
        if len(durations) >= 3 and len(rows) >= 10
        else "LOW_CONFIDENCE",
    }
    result["predictionQuality"] = await db.all(
        """SELECT p.method,COUNT(*) AS sampleCount,AVG(p.absolute_error_seconds) AS meanAbsoluteErrorSeconds
    FROM ops_workload_prediction p JOIN ops_workload_run r ON p.run_id=r.id WHERE r.profile_key=:k AND r.user_id=:u AND p.actual_at IS NOT NULL GROUP BY p.method""",
        k=key,
        u=uid,
    )
    return result | summarize(metrics)


def summarize(metrics):
    result = {}
    for field in (
        "gpuMemoryBytes",
        "cpuPercent",
        "rssEstimateBytes",
        "readBytesPerSecond",
        "writeBytesPerSecond",
    ):
        values = [m[field] for m in metrics if m.get(field) is not None]
        if values:
            result[field] = {
                "p50": median(values),
                "p95": quantile(values, 0.95),
                "peak": max(values),
                "samples": len(values),
            }
    return result


@router.get(PATH + "/{id}/prediction")
async def prediction(serverId: int, id: UUID, db=DB):
    r = await own(db, serverId, id)
    return await forecast(db, r)


async def forecast(db, r):
    if r["state"] != "RUNNING" or not fresh(r["last_seen"]):
        return {"confidence": "UNAVAILABLE", "reason": "任务未运行或采样过期"}
    t = now()
    estimates = []
    method = "PROGRESS"
    if r["job_id"]:
        samples = await db.all(
            "SELECT * FROM ops_training_progress WHERE job_id=:j ORDER BY id DESC LIMIT 10",
            j=r["job_id"],
        )
        if samples and fresh(samples[0]["collected_at"]):
            last = json.loads(samples[0]["payload_json"])
            if last.get("totalSteps") and last.get("step") is not None:
                for row in samples:
                    data = json.loads(row["payload_json"])
                    if data.get("phase") == last.get("phase") and data.get("stepTime"):
                        estimates.append(
                            (last["totalSteps"] - last["step"]) * data["stepTime"]
                        )
    if len(estimates) < 3:
        method = "HISTORY"
        age = (t - r["first_seen"]).total_seconds()
        estimates = [
            v - age
            for v in (await statistics_for(db, r)).get("successfulDurationsSeconds", [])
            if v > age
        ]
    if len(estimates) < 3 or min(estimates) <= 0 or max(estimates) > 31536000:
        return {
            "confidence": "LOW_CONFIDENCE",
            "reason": "有效进度或历史样本不足",
            "sampleCount": len(estimates),
        }
    earliest = t + timedelta(seconds=quantile(estimates, 0.1))
    latest = t + timedelta(seconds=quantile(estimates, 0.9))
    return {
        "confidence": "ESTIMATED",
        "method": method,
        "sampleCount": len(estimates),
        "remainingSeconds": [
            (earliest - t).total_seconds(),
            (latest - t).total_seconds(),
        ],
        "earliestAt": iso(earliest),
        "latestAt": iso(latest),
    }


async def statistics_for(db, r):
    if not r["profile_key"] or not r["user_id"]:
        return {}
    row = await db.one(
        "SELECT statistics_json FROM ops_workload_profile WHERE profile_key=:k AND user_id=:u",
        k=r["profile_key"],
        u=r["user_id"],
    )
    return json.loads(row["statistics_json"]) if row else {}


async def reconcile(db, sid):
    # Caller holds the node lock. Close only on explicit outcomes, never on missing metrics.
    runs = await db.all(
        """SELECT r.*,j.state AS reported,u.updated_at AS reported_at FROM ops_workload_run r
    LEFT JOIN ops_training_job j ON j.id=r.job_id LEFT JOIN ops_gpu_usage u ON j.id=u.id AND u.user_id=r.user_id
    AND u.server_id=r.server_id WHERE r.server_id=:s AND r.state IN ('RUNNING','MISSING') AND r.user_id IS NOT NULL""",
        s=sid,
    )
    for r in runs:
        rid = r["id"]
        at = r["reported_at"]
        if at and at >= r["first_seen"] and r["reported"] in ("SUCCEEDED", "FAILED"):
            await db.update(
                "ops_workload_run",
                rid,
                state=r["reported"],
                ended_at=at,
                outcome_source="USER_OR_SDK",
            )
            for p in await db.all(
                "SELECT * FROM ops_workload_prediction WHERE run_id=:r AND actual_at IS NULL",
                r=rid,
            ):
                midpoint = p["earliest_at"] + (p["latest_at"] - p["earliest_at"]) / 2
                err = abs((at - midpoint).total_seconds())
                await db.update(
                    "ops_workload_prediction",
                    p["id"],
                    actual_at=at,
                    absolute_error_seconds=err,
                    relative_error=err
                    / max(1, (at - p["predicted_at"]).total_seconds()),
                )
            await refresh(db, r["profile_key"], r["user_id"])
            continue
        if r["state"] != "RUNNING" or not fresh(r["last_seen"]):
            continue
        t = now()
        if await db.one(
            "SELECT id FROM ops_workload_prediction WHERE run_id=:r AND predicted_at>:t LIMIT 1",
            r=rid,
            t=t - timedelta(seconds=60),
        ):
            continue
        estimate = await forecast(db, r)
        if estimate.get("earliestAt"):
            await db.insert(
                "ops_workload_prediction",
                id=str(uuid4()),
                run_id=rid,
                method=estimate["method"],
                predicted_at=t,
                earliest_at=timestamp(estimate["earliestAt"]),
                latest_at=timestamp(estimate["latestAt"]),
            )


@router.get("/resource-presets")
async def presets(serverId: int, db=DB):
    await db.node(serverId)
    rows = await db.all(
        """SELECT r.*,u.task_name FROM ops_workload_run r LEFT JOIN ops_gpu_usage u ON u.id=r.job_id
    WHERE r.server_id=:s AND r.user_id=:u ORDER BY r.last_seen DESC LIMIT 60""",
        s=serverId,
        u=db.uid,
    )
    drafts = {}
    for r in rows:
        k = r["profile_key"] or r["id"]
        if k in drafts:
            continue
        d = await draft(db, r)
        if {"expectedVramMb", "expectedRamMb"} & d["suggested"].keys():
            drafts[k] = d
    return sorted(
        drafts.values(),
        key=lambda d: (d["source"] != "CONFIRMED_PROFILE", -d["runCount"]),
    )[:12]


@router.get(PATH + "/{id}/resource-suggestion")
async def suggestion(serverId: int, id: UUID, db=DB):
    return await draft(db, await own(db, serverId, id))


async def draft(db, r):
    rows = await db.all(
        "SELECT sampled_at,metrics_json FROM ops_workload_sample WHERE run_id=:r ORDER BY sampled_at DESC LIMIT 200",
        r=r["id"],
    )
    metrics = [json.loads(x["metrics_json"]) for x in rows]
    stats = await statistics_for(db, r)
    confirmed = bool(r["confirmed"] and stats.get("sampleCount"))
    if not confirmed:
        stats = summarize(metrics)
    suggested = {}
    missing = []
    evidence = {}
    for k, label in (
        ("gpuMemoryBytes", "expectedVramMb"),
        ("rssEstimateBytes", "expectedRamMb"),
        ("cpuPercent", "expectedCpuCores"),
        ("readBytesPerSecond", "expectedDiskReadMbps"),
        ("writeBytesPerSecond", "expectedDiskWriteMbps"),
    ):
        v = stats.get(k) or {}
        amount = max((v.get("p95") or 0) * 1.15, v.get("peak") or 0)
        if amount <= 0:
            missing.append(f"{label} 暂无有效观测")
            continue
        evidence[label] = v
        suggested[label] = (
            ceil(amount / 50) / 2
            if k == "cpuPercent"
            else ceil(amount / 100000) / 10
            if k.endswith("PerSecond")
            else ceil(amount / MB / 256) * 256
        )
    multi = any(len(m.get("gpuMemoryByUuid") or {}) > 1 for m in metrics)
    if metrics and metrics[0].get("gpuIndices") and not multi:
        suggested["gpuIndex"] = metrics[0]["gpuIndices"][0]
    return {
        "id": r["profile_key"] if confirmed else r["id"],
        "sourceRunId": r["id"],
        "label": r.get("task_name") or f"GPU 进程 · PID {r['root_pid']}",
        "source": "CONFIRMED_PROFILE" if confirmed else "OBSERVED_RUN",
        "confidence": stats.get("confidence", "LOW_CONFIDENCE"),
        "runCount": stats.get("runCount", 1),
        "sampleCount": stats.get("sampleCount", len(rows)),
        "sampledAt": iso(rows[0]["sampled_at"]) if rows else None,
        "suggested": suggested,
        "evidence": evidence,
        "missingEvidence": missing,
        "multipleGpus": multi,
        "taskType": r["task_type"],
        "basis": "同配置历史 P95 加 15% 与峰值取较大值"
        if confirmed
        else "本次运行观测，不能保证未来峰值",
        "ramBasis": "RSS 可能重复计算共享页",
        "limitations": ["仅用于规划，仍需实时准入"],
    }


@router.get("/workload-analysis")
async def analyze(
    serverId: int,
    runId: UUID | None = None,
    snapshotId: int | None = None,
    pid: int | None = None,
    db=DB,
):
    node = await db.node(serverId)
    if runId and snapshotId is None and pid is None:
        data = await detail(serverId, runId, db)
        return {
            "runId": str(runId),
            "state": data["run"]["state"],
            "resources": [json.loads(s["metrics_json"]) for s in data["samples"][:30]],
            "profile": data["profile"],
            "prediction": await prediction(serverId, runId, db),
        }
    if not runId and snapshotId and pid and node["role"] == "ADMIN":
        rows = await db.all(
            "SELECT * FROM metric_gpu_process_sample WHERE node_id=:s AND snapshot_id=:i AND pid=:p",
            s=serverId,
            i=snapshotId,
            p=pid,
        )
        if rows:
            return {
                "snapshotId": snapshotId,
                "pid": pid,
                "resources": [g[2] for g in groups(rows)],
                "sampledAt": iso(rows[0]["collected_at"]),
            }
        raise HTTPException(404)
    raise HTTPException(403 if pid else 400)


def sustained(points):
    first = prev = None
    count = 0
    for t, flag in points:
        if prev and t <= prev:
            continue
        if not flag or prev and (t - prev).total_seconds() > 90:
            count = 0
        if flag:
            if not count:
                first = t
            count += 1
            if count >= 3:
                return {"start": first, "end": t}
        prev = t


async def performance(db, run, left, right):
    if not run or not run.get("job_id") or not run["confirmed"]:
        return [], []
    rows = await db.all(
        """SELECT collected_at,payload_json FROM ops_training_progress WHERE job_id=:j
        AND collected_at>=:a AND collected_at<=:b ORDER BY collected_at""",
        j=run["job_id"],
        a=max(left - timedelta(minutes=10), run["first_seen"]),
        b=right,
    )
    series = defaultdict(lambda: [{}, {}])
    trend = []
    for row in rows:
        t = row["collected_at"]
        data = json.loads(row["payload_json"])
        if data.get("samplesPerSecond") is not None:
            trend.append({"at": iso(t), "samplesPerSecond": data["samplesPerSecond"]})
        if data.get("phase"):
            for metric in ("stepTime", "samplesPerSecond"):
                if data.get(metric) is not None:
                    series[data["phase"], metric][int(t >= left)][t] = data[metric]
    comparisons = []
    for (phase, key), (a, b) in series.items():
        if min(len(a), len(b)) >= 3:
            x, y = median(a.values()), median(b.values())
            degraded = y > 1.3 * x if key == "stepTime" else y < 0.7 * x
            comparisons.append(
                {
                    "taskId": run["id"],
                    "phase": phase,
                    "metric": key,
                    "baselineMedian": x,
                    "concurrentMedian": y,
                    "baselineCount": len(a),
                    "concurrentCount": len(b),
                    "degraded": degraded,
                }
            )
    return comparisons, trend


@router.get("/runtime-contention")
async def contention(serverId: int, db=DB):
    n = await db.node(serverId)
    end = now()
    start = end - timedelta(minutes=30)
    params = {"s": serverId, "a": start, "b": end}
    snaps = await db.all(
        "SELECT id,collected_at,collection_status FROM metric_gpu_snapshot WHERE node_id=:s AND collected_at BETWEEN :a AND :b ORDER BY collected_at DESC,id DESC LIMIT 601",
        **params,
    )
    truncated = len(snaps) > 600
    snaps = snaps[:600][::-1]
    host = await db.all(
        "SELECT * FROM metric_host_sample WHERE node_id=:s AND collected_at BETWEEN :a AND :b ORDER BY collected_at,id",
        **(params | {"a": start - timedelta(seconds=30)}),
    )
    raw = defaultdict(list)
    cards = defaultdict(list)
    for table, target in (
        ("metric_gpu_sample", cards),
        ("metric_gpu_process_sample", raw),
    ):
        for row in await db.all(
            f"SELECT * FROM {table} WHERE node_id=:s AND collected_at BETWEEN :a AND :b",
            **params,
        ):
            target[row["snapshot_id"]].append(row)
    runs = {
        (r["root_pid"], r["process_started_at"], r["linux_uid"]): r
        for r in await db.all(
            "SELECT * FROM ops_workload_run WHERE server_id=:s AND last_seen>=:a",
            **params,
        )
    }
    threshold = (await policy(serverId, db))["psi_threshold"]
    signals = defaultdict(list)
    pairs = defaultdict(list)
    observed = {}
    private = {}
    missing = set()
    trends = []
    active = []
    cursor = 0
    for step, snap in enumerate(snaps):
        sid = snap["id"]
        at = snap["collected_at"]
        while cursor < len(host) and host[cursor]["collected_at"] <= at:
            cursor += 1
        h = (
            host[cursor - 1]
            if cursor and (at - host[cursor - 1]["collected_at"]).total_seconds() <= 30
            else {}
        )
        d = json.loads(h.get("details_json") or "{}")
        flags = {}
        for metric, key in (
            ("ioPsiAvg10", "HOST_IO_PRESSURE"),
            ("cpuPsiAvg10", "HOST_CPU_PRESSURE"),
            ("memoryPsiAvg10", "RAM_PRESSURE"),
        ):
            if d.get(metric) is None:
                missing.add(metric + "_UNKNOWN")
            flags[key] = d.get(metric) is not None and d[metric] >= threshold
        if (
            h.get("memory_total_bytes")
            and d.get("memoryAvailableBytes") is not None
            and d["memoryAvailableBytes"] / h["memory_total_bytes"] <= 0.1
        ):
            flags["RAM_PRESSURE"] = True
        flags["HIGH_CPU_LOAD"] = (
            h.get("cpu_percent") is not None and h["cpu_percent"] >= 90
        )
        for key, value in flags.items():
            signals[key, None].append((h.get("collected_at", at), value))
        active = []
        for key, indices, metrics, _ in groups(raw[sid]):
            r = runs.get(key)
            owner = n["role"] == "ADMIN" or r and r["user_id"] == db.uid
            rid = (
                r["id"]
                if r
                else digest(encode([serverId, key, sid if not key[1] else None]))[:20]
            )
            item = {
                "id": rid,
                "displayName": "GPU 任务 " + rid[:6],
                "gpuIndices": indices,
                "resources": metrics,
                "sampledAt": iso(at),
                "trainingConfirmed": bool(r and r["confirmed"]),
                "identityStatus": "TRACKED"
                if key[1] and key[2] is not None
                else "SNAPSHOT_ONLY",
            }
            if owner:
                item.update(pid=key[0], startedAt=key[1], linuxUid=key[2])
                private[rid] = r
            active.append(item)
            observed[rid] = item
        if not active:
            missing.add("PROCESS_VISIBILITY_UNKNOWN")
        involved = {g for item in active for g in item["gpuIndices"]}
        for card in cards[sid]:
            gpu = card["gpu_index"]
            if gpu not in involved:
                continue
            util = card["utilization_percent"]
            if util is None:
                missing.add("GPU_UTILIZATION_UNKNOWN")
            signals["LOW_GPU_UTILIZATION", gpu].append(
                (at, util is not None and util <= 20)
            )
            signals["HIGH_GPU_LOAD", gpu].append((at, util is not None and util >= 90))
            signals["VRAM_PRESSURE", gpu].append(
                (
                    at,
                    card["memory_free_bytes"] is not None
                    and card["memory_total_bytes"]
                    and card["memory_free_bytes"] / card["memory_total_bytes"] <= 0.05,
                )
            )
        trends.append(
            {
                "at": iso(at),
                "hostAt": iso(h.get("collected_at")),
                "ioPsi": d.get("ioPsiAvg10"),
                "gpus": [
                    {"index": g["gpu_index"], "utilization": g["utilization_percent"]}
                    for g in cards[sid]
                ],
            }
        )
        for a, b in combinations(active, 2):
            resources = set()
            if set(a["gpuIndices"]) & set(b["gpuIndices"]):
                resources.add("GPU")
            for k, label in (
                ("cpuPercent", "CPU"),
                ("rssEstimateBytes", "RAM"),
                ("readBytesPerSecond", "IO"),
                ("writeBytesPerSecond", "IO"),
            ):
                if all((x["resources"].get(k) or 0) > 0 for x in (a, b)):
                    resources.add(label)
            if resources:
                pairs[tuple(sorted([a["id"], b["id"]]))].append(
                    (step, at, resources, set(a["gpuIndices"] + b["gpuIndices"]))
                )

    def pressure(points):
        out = []
        for (kind, gpu), data in points.items():
            period = sustained(data)
            if period:
                out.append(
                    {
                        "type": kind,
                        "gpuIndex": gpu,
                        "scope": "HOST" if gpu is None else "WHOLE_GPU",
                        "from": iso(period["start"]),
                        "to": iso(period["end"]),
                    }
                )
        return out

    alerts = pressure(signals)
    comparisons = []
    series = {}
    overlaps = []
    for ids, items in pairs.items():
        intervals = []
        prior = None
        for step, t, domains, gpus in items:
            if (
                prior is None
                or prior != step - 1
                or (t - intervals[-1][1]).total_seconds() > 90
            ):
                intervals.append([t, t])
            intervals[-1][1] = t
            prior = step
        aligned = []
        checks = []
        for a, b in intervals:
            involved = set.union(*(v[3] for v in items if a <= v[1] <= b))
            aligned.extend(
                pressure(
                    {
                        k: [v for v in data if a <= v[0] <= b]
                        for k, data in signals.items()
                        if k[1] is None or k[1] in involved
                    }
                )
            )
            for rid in ids:
                values, trend = await performance(db, private.get(rid), a, b)
                checks.extend(values)
                if trend:
                    series[rid] = trend
        comparisons.extend(checks)
        level = (
            "PERFORMANCE_DEGRADATION"
            if any(c["degraded"] for c in checks)
            else "RESOURCE_PRESSURE"
            if aligned
            else "RESOURCE_OVERLAP"
        )
        periods = [{"from": iso(a), "to": iso(b)} for a, b in intervals]
        overlaps.append(
            {
                "runIds": ids,
                "sharedResources": sorted(set.union(*(x[2] for x in items))),
                "intervals": periods,
                "level": level,
                "observedOverlapSeconds": sum(
                    (b - a).total_seconds() for a, b in intervals
                ),
                "window": {"from": periods[0]["from"], "to": periods[-1]["to"]},
                "performanceComparisons": checks,
                "pressureSignals": aligned,
                "conclusion": "仅表示资源共现，不能证明因果或数据集竞争",
            }
        )
    latest = snaps[-1]["collected_at"] if snaps else None
    valid = fresh(latest) and snaps[-1]["collection_status"] == "AVAILABLE"
    adequate = valid and not truncated and len(snaps) >= 3
    degraded = any(c["degraded"] for c in comparisons)
    level = "UNKNOWN"
    if adequate:
        level = (
            "PERFORMANCE_DEGRADATION"
            if degraded
            else "RESOURCE_PRESSURE"
            if alerts
            else "UNKNOWN"
            if missing
            else "RESOURCE_OVERLAP"
            if overlaps
            else "NO_OVERLAP"
        )
    conclusion = {
        "UNKNOWN": "证据不足",
        "PERFORMANCE_DEGRADATION": "存在性能下降证据",
        "RESOURCE_PRESSURE": "发现压力",
        "RESOURCE_OVERLAP": "正常共用",
        "NO_OVERLAP": "未观察到任务并发",
    }[level]
    status = (
        "UNKNOWN"
        if not adequate or level == "UNKNOWN"
        else "OBSERVED_PRESSURE"
        if alerts
        else "NO_PRESSURE_OBSERVED"
        if overlaps
        else "NO_OVERLAP_OBSERVED"
    )
    if not comparisons:
        missing.add("TRAINING_PROGRESS_UNKNOWN")
    if not valid:
        missing.add("采样缺失或已过期")
    perf = {
        "status": "PERFORMANCE_DEGRADATION"
        if degraded
        else "NO_DEGRADATION"
        if comparisons
        else "UNKNOWN",
        "comparisons": comparisons,
        "trends": [{"id": k, "points": v} for k, v in series.items()],
    }
    return {
        "serverId": serverId,
        "status": status,
        "summary": {
            "level": level,
            "conclusion": conclusion,
            "activeTaskCount": len(active) if valid else None,
            "overlappingPairCount": len(overlaps),
            "pressureSignalCount": len(alerts),
        },
        "window": {
            "from": iso(start),
            "to": iso(end),
            "fresh": valid,
            "latestSampleAt": iso(latest),
        },
        "activeTasks": active if valid else [],
        "observedRuns": list(observed.values()),
        "overlappingPairs": overlaps,
        "overlappingRuns": overlaps,
        "pressureSignals": alerts,
        "performanceEvidence": perf,
        "trends": trends,
        "missingEvidence": sorted(missing),
        "sampleCount": len(snaps),
        "gpuUtilizationScope": "WHOLE_GPU_NOT_PER_PROCESS",
        "recommendations": [
            "核对同阶段进度、进程 IO 与压力的时间关系。整卡指标不能归因于单个进程。"
        ],
    }

"""Training reservation and admission. Never dispatch or signal a process here."""

import json
from datetime import timedelta
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field, NonNegativeFloat, NonNegativeInt, PositiveFloat, PositiveInt

from .db import dto, encode, engine, iso, now, timestamp
from .monitor import Payload, card
from .security import DB, Access

router = APIRouter(prefix="/api/servers/{serverId}")
JOBS = "/training/jobs"
MB = 1048576


class Booking(Payload):
    task_name: str = Field(min_length=1, max_length=160)
    gpu_index: NonNegativeInt
    starts_at: str
    expected_end_at: str


class Usage(Booking):
    status: Literal["PLANNED", "RUNNING"]
    purpose: str | None = Field(None, max_length=1000)
    notes: str | None = Field(None, max_length=2000)


class UsageState(Payload):
    status: Literal["PLANNED", "RUNNING", "COMPLETED", "CANCELLED"]


class Training(Booking):
    description: str | None = Field(None, max_length=1000)
    mode: Literal["SHARED", "EXCLUSIVE"]
    expected_vram_mb: PositiveFloat
    expected_ram_mb: PositiveFloat
    expected_cpu_cores: PositiveFloat | None = None
    expected_disk_read_mbps: PositiveFloat | None = None
    expected_disk_write_mbps: PositiveFloat | None = None
    expected_network_mbps: PositiveFloat | None = None
    dataset: str | None = Field(None, max_length=1000)
    run_configuration: str | None = Field(None, max_length=2000)
    task_type: str | None = Field(None, max_length=80)
    queue_if_unavailable: bool = False


class Progress(Payload):
    epoch: NonNegativeInt | None = None
    step: NonNegativeInt | None = None
    step_time: PositiveFloat | None = None
    samples_per_second: PositiveFloat | None = None
    loss: float | None = None
    phase: str | None = Field(None, max_length=160)
    total_steps: PositiveInt | None = None
    total_epochs: PositiveInt | None = None


class Policy(Payload):
    ram_reserve_mb: NonNegativeFloat = 2048
    vram_reserve_mb: NonNegativeFloat = 512
    psi_threshold: float = Field(10, gt=0, le=100)
    disk_read_mbps: PositiveFloat | None = None
    disk_write_mbps: PositiveFloat | None = None
    network_mbps: PositiveFloat | None = None


class Identity(Payload):
    user_id: PositiveInt
    linux_username: str = Field(min_length=1, max_length=160)
    linux_uid: NonNegativeInt | None = None


class Link(Payload):
    pid: PositiveInt
    started_at: str = Field(min_length=1, max_length=64)


class State(Payload):
    state: Literal["CANCELLED", "SUCCEEDED", "FAILED", "STARTING"]


def fresh(t):
    return t is not None and -60 <= (now() - t).total_seconds() <= 90


@router.get("/training/policy")
async def policy(serverId: int, db=DB):
    await db.node(serverId)
    return (
        await db.one("SELECT * FROM ops_training_policy WHERE server_id=:s", s=serverId)
        or Policy().model_dump()
    )


@router.put("/training/policy")
async def set_policy(serverId: int, body: Policy, db=DB):
    n = await db.node(serverId, "admin", True)
    values = body.model_dump()
    updates = ",".join(f"{k}=:{k}" for k in values)
    await db.run(
        f"INSERT INTO ops_training_policy SET server_id=:s,{updates} ON DUPLICATE KEY UPDATE {updates}",
        s=serverId,
        **values,
    )
    await db.audit(n["cluster_id"], "TRAINING_POLICY", serverId, encode(values))


@router.put("/training/identity")
async def identity(serverId: int, body: Identity, db=DB):
    n = await db.node(serverId, "admin", True)
    await db.require(
        "SELECT id FROM ops_cluster_member WHERE cluster_id=:c AND user_id=:u AND status='ACTIVE'",
        c=n["cluster_id"],
        u=body.user_id,
    )
    await db.run(
        """INSERT INTO ops_training_linux_identity(server_id,user_id,linux_username,linux_uid)
      VALUES(:s,:user_id,:linux_username,:linux_uid) ON DUPLICATE KEY UPDATE linux_username=:linux_username,linux_uid=:linux_uid""",
        s=serverId,
        **body.model_dump(),
    )
    await db.audit(n["cluster_id"], "TRAINING_IDENTITY", body.user_id, str(serverId))


async def owner(db, sid, id, manual=False):
    node = await db.node(sid)
    row = await db.require(
        "SELECT * FROM ops_gpu_usage WHERE server_id=:s AND id=:i", s=sid, i=id
    )
    if row["user_id"] != db.uid and node["role"] != "ADMIN":
        raise HTTPException(403)
    if manual and row["reservation_kind"] == "TRAINING":
        raise HTTPException(409, "训练任务必须通过训练接口更新")
    return row


@router.get("/gpu-usage")
async def usage(
    serverId: int,
    start: str | None = Query(None, alias="from"),
    to: str | None = None,
    db=DB,
):
    node = await db.node(serverId)
    rows = await db.all(
        """SELECT g.*,u.username FROM ops_gpu_usage g JOIN sys_user u ON u.id=g.user_id WHERE g.server_id=:s
        AND (:a IS NULL OR expected_end_at>:a) AND (:b IS NULL OR starts_at<:b) ORDER BY starts_at DESC LIMIT 500""",
        s=serverId,
        a=timestamp(start) if start else None,
        b=timestamp(to) if to else None,
    )
    for r in rows:
        r.update(
            verification="TRAINING_JOB"
            if r["reservation_kind"] == "TRAINING"
            else "UNVERIFIED",
            reserves_gpu=False,
        )
        if node["role"] != "ADMIN" and r["user_id"] != db.uid:
            for key in ("notes", "purpose"):
                r.pop(key, None)
    return rows


async def overlap(db, sid, a, b, ignore):
    return await db.all(
        """SELECT g.*,j.state,j.mode,j.request_json FROM ops_gpu_usage g LEFT JOIN ops_training_job j ON g.id=j.id WHERE
        g.server_id=:s AND g.id<>:i AND g.starts_at<:b AND g.expected_end_at>:a AND
        (j.state IN ('RESERVED','STARTING','RUNNING') OR (g.reservation_kind='RESERVATION' AND g.status IN ('PLANNED','RUNNING')))""",
        s=sid,
        a=a,
        b=b,
        i=ignore or 0,
    )


async def save_booking(db, sid, body, id=None):
    await db.node(sid, lock=True)
    a, b = timestamp(body.starts_at), timestamp(body.expected_end_at)
    if b <= a or b <= now() or body.status != "PLANNED":
        raise HTTPException(400, "预约区间或状态无效")
    if id and (await owner(db, sid, id, True))["status"] != "PLANNED":
        raise HTTPException(409)
    if any(
        row["gpu_index"] == body.gpu_index for row in await overlap(db, sid, a, b, id)
    ):
        raise HTTPException(409, "预约时间重叠")
    fields = body.model_dump() | {
        "starts_at": a,
        "expected_end_at": b,
        "updated_at": now(),
        "reservation_kind": "RESERVATION",
    }
    if id:
        await db.update("ops_gpu_usage", id, **fields)
    else:
        id = await db.insert(
            "ops_gpu_usage", server_id=sid, user_id=db.uid, created_at=now(), **fields
        )
    return await owner(db, sid, id)


@router.post("/gpu-usage")
async def book(serverId: int, body: Usage, db=DB):
    return await save_booking(db, serverId, body)


@router.put("/gpu-usage/{id}")
async def change_booking(serverId: int, id: int, body: Usage, db=DB):
    return await save_booking(db, serverId, body, id)


@router.patch("/gpu-usage/{id}/status")
async def booking_status(serverId: int, id: int, body: UsageState, db=DB):
    await db.node(serverId, lock=True)
    row = await owner(db, serverId, id, True)
    if body.status not in {
        "PLANNED": ["RUNNING", "CANCELLED"],
        "RUNNING": ["COMPLETED", "CANCELLED"],
    }.get(row["status"], []):
        raise HTTPException(409)
    if (
        body.status == "RUNNING"
        and not row["starts_at"] <= now() < row["expected_end_at"]
    ):
        raise HTTPException(409)
    await db.update("ops_gpu_usage", id, status=body.status, updated_at=now())


@router.get(JOBS)
async def jobs(serverId: int, db=DB):
    n = await db.node(serverId)
    rows = await db.all(
        """SELECT u.*,j.state,j.mode,j.pid,j.process_started_at,j.linux_username FROM ops_gpu_usage u
        JOIN ops_training_job j ON j.id=u.id WHERE server_id=:s ORDER BY u.id DESC LIMIT 500""",
        s=serverId,
    )
    for row in rows:
        row["privateDetails"] = n["role"] == "ADMIN" or row["user_id"] == db.uid
        if not row["privateDetails"]:
            row["task_name"] = "共享训练任务"
            for key in (
                "purpose",
                "notes",
                "pid",
                "process_started_at",
                "linux_username",
            ):
                row.pop(key, None)
    return rows


@router.get(JOBS + "/{id}")
async def job(serverId: int, id: int, db=DB):
    usage = await owner(db, serverId, id)
    data = await db.require("SELECT * FROM ops_training_job WHERE id=:i", i=id)
    req = json.loads(data.pop("request_json"))
    admission = json.loads(data.pop("admission_json") or "{}")
    events = await db.all(
        "SELECT * FROM ops_training_event WHERE job_id=:i ORDER BY id DESC LIMIT 200",
        i=id,
    )
    progress = await db.all(
        "SELECT * FROM ops_training_progress WHERE job_id=:i ORDER BY id DESC LIMIT 200",
        i=id,
    )
    return (
        usage
        | data
        | {
            "request": req,
            "admission": admission,
            "executionMode": "MANUAL_PID",
            "events": events,
            "history": events,
            "username": (
                await db.require(
                    "SELECT username FROM sys_user WHERE id=:u", u=usage["user_id"]
                )
            )["username"],
            "progress": progress,
        }
    )


async def budget(db, sid, gpu, vram, ram, request=None, ignore=None):
    n = await db.node(sid)
    p = await policy(sid, db)
    t = now()
    a, b = (
        (timestamp(request.starts_at), timestamp(request.expected_end_at))
        if request
        else (t, t + timedelta(minutes=90))
    )
    live = a <= t + timedelta(seconds=90)
    h = await db.one(
        "SELECT * FROM metric_host_sample WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1",
        s=sid,
    )
    g = await db.one(
        """SELECT * FROM metric_gpu_sample WHERE gpu_index=:g AND snapshot_id=
        (SELECT id FROM metric_gpu_snapshot WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1)""",
        g=gpu,
        s=sid,
    )
    d = json.loads(h["details_json"] or "{}") if h else {}
    missing = []
    reasons = []
    warnings = []
    if b <= t or b <= a:
        reasons.append("预约窗口无效或已结束")
    if n["status"] != "ONLINE" or not fresh(n["last_seen_at"]):
        reasons.append("服务器心跳已过期")
    if not h or not g or not fresh(h["collected_at"]) or not fresh(g["collected_at"]):
        missing.append("主机或显卡采样缺失或过期")

    def mib(value):
        return value / MB if value is not None else None

    available = mib(d.get("memoryAvailableBytes"))
    free = mib(g and g["memory_free_bytes"])
    host_limit = available if live else mib(h and h["memory_total_bytes"])
    gpu_limit = free if live else mib(g and g["memory_total_bytes"])
    if host_limit is None or gpu_limit is None:
        missing.append("缺少 RAM 或显存可用容量")
    if (
        live
        and g
        and request
        and request.mode == "EXCLUSIVE"
        and await db.one(
            "SELECT id FROM metric_gpu_process_sample WHERE snapshot_id=:i AND gpu_index=:g",
            i=g["snapshot_id"],
            g=gpu,
        )
    ):
        reasons.append("该卡存在计算进程")
    pressure = {k: d.get(k) for k in ("cpuPsiAvg10", "memoryPsiAvg10", "ioPsiAvg10")}
    for k, v in pressure.items():
        if v is None:
            warnings.append(k + " 未采集")
        elif v >= p["psi_threshold"]:
            block = live and (
                k == "memoryPsiAvg10"
                or k == "ioPsiAvg10"
                and request
                and (
                    request.expected_disk_read_mbps or request.expected_disk_write_mbps
                )
            )
            (reasons if block else warnings).append(k + " 压力偏高")
    pending_ram = pending_vram = 0
    costs = {
        k: 0 for k in ("cpu_cores", "disk_read_mbps", "disk_write_mbps", "network_mbps")
    }
    for row in await overlap(db, sid, a, b, ignore):
        same = row["gpu_index"] == gpu
        if same and (
            row["mode"] in ("EXCLUSIVE", None)
            or request
            and request.mode == "EXCLUSIVE"
        ):
            reasons.append("与独占预约冲突")
        if not row["request_json"] or live and row["state"] == "RUNNING":
            continue
        q = Training.model_validate_json(row["request_json"])
        pending_ram += q.expected_ram_mb
        if same:
            pending_vram += q.expected_vram_mb
        for k in costs:
            costs[k] += getattr(q, "expected_" + k) or 0
    for k, used in costs.items():
        limit = n["cpu_cores"] if k == "cpu_cores" else p[k]
        need = getattr(request, "expected_" + k, None)
        if need and limit is not None and need + used > limit:
            reasons.append(k + " 承诺超过容量")
        elif need and limit is None:
            warnings.append(k + " 容量未配置")
    safe_ram = (
        max(0, host_limit - p["ram_reserve_mb"] - pending_ram)
        if host_limit is not None
        else None
    )
    safe_gpu = (
        max(0, gpu_limit - p["vram_reserve_mb"] - pending_vram)
        if gpu_limit is not None
        else None
    )
    if safe_ram is not None and ram > safe_ram:
        reasons.append("主机内存预算不足")
    if safe_gpu is not None and vram > safe_gpu:
        reasons.append("显存预算不足")
    evidence = {
        "collectedAt": iso(h and h["collected_at"]),
        "gpuCollectedAt": iso(g and g["collected_at"]),
        "hostDetails": d,
        "gpu": card(g) if g else None,
        "basis": "LIVE_AVAILABLE" if live else "FUTURE_CAPACITY_RECHECK_AT_START",
    }
    return {
        "allowed": not reasons and not missing,
        "reasons": missing + reasons,
        "warnings": warnings,
        "safety": p,
        "evidence": evidence,
        "availableRamMb": safe_ram,
        "availableVramMb": safe_gpu,
        "pendingRamMb": pending_ram,
        "pendingVramMb": pending_vram,
        "pendingCpuCores": costs["cpu_cores"],
        "currentAvailableRamMb": available,
        "currentFreeVramMb": free,
        "hostPressure": pressure,
        "missingEvidence": missing,
        "observed": {"ramMb": available, "vramMb": free},
        "estimatedSafeBudget": {"ramMb": safe_ram, "vramMb": safe_gpu},
        "risks": missing + reasons,
        "sampledAt": evidence["collectedAt"],
        "gpuSampledAt": evidence["gpuCollectedAt"],
        "confidence": "UNAVAILABLE" if missing else "OBSERVED_WITH_LIMITS",
    }


@router.get("/training/capacity")
async def capacity(
    serverId: int,
    gpuIndex: NonNegativeInt = 0,
    vramMb: NonNegativeFloat = 0,
    ramMb: NonNegativeFloat = 0,
    runId: UUID | None = None,
    db=DB,
):
    if runId:
        from .workloads import detail

        await detail(serverId, runId, db)
    return await budget(db, serverId, gpuIndex, vramMb, ramMb)


async def transition(db, id, state):
    usage = {
        "RESERVED": "PLANNED",
        "STARTING": "PLANNED",
        "RUNNING": "RUNNING",
        "SUCCEEDED": "COMPLETED",
        "FAILED": "COMPLETED",
        "EXITED_UNKNOWN": "COMPLETED",
    }.get(state, "CANCELLED")
    await db.update("ops_training_job", id, state=state)
    await db.update("ops_gpu_usage", id, status=usage, updated_at=now())
    await db.insert(
        "ops_training_event",
        job_id=id,
        actor_id=db.uid,
        event_type=state,
        detail="手动模式，不执行进程操作",
        created_at=now(),
    )


async def evaluate(db, sid, id, r, starting=False):
    report = await budget(
        db, sid, r.gpu_index, r.expected_vram_mb, r.expected_ram_mb, r, id
    )
    report["requested"] = r.model_dump(by_alias=True)
    await db.update("ops_training_job", id, admission_json=encode(report))
    state = "STARTING" if starting else "RESERVED"
    if not report["allowed"]:
        state = (
            "QUEUED"
            if r.queue_if_unavailable and timestamp(r.expected_end_at) > now()
            else "REJECTED"
        )
    await transition(db, id, state)


async def save(db, sid, r, id=None):
    await db.node(sid, "operate", True)
    a, b = timestamp(r.starts_at), timestamp(r.expected_end_at)
    if a >= b or b <= now():
        raise HTTPException(400, "时间区间无效")
    fields = {
        "task_name": r.task_name,
        "gpu_index": r.gpu_index,
        "purpose": r.description,
        "starts_at": a,
        "expected_end_at": b,
        "updated_at": now(),
    }
    data = {"mode": r.mode, "request_json": r.model_dump_json(by_alias=True)}
    if id:
        old = await job(sid, id, db)
        if old["state"] not in {"PENDING", "QUEUED", "RESERVED", "REJECTED"}:
            raise HTTPException(409)
        await db.update("ops_gpu_usage", id, **fields)
        await db.update("ops_training_job", id, **data)
    else:
        id = await db.insert(
            "ops_gpu_usage",
            server_id=sid,
            user_id=db.uid,
            status="PLANNED",
            created_at=now(),
            reservation_kind="TRAINING",
            **fields,
        )
        await db.insert("ops_training_job", id=id, state="PENDING", **data)
    await evaluate(db, sid, id, r)
    return await job(sid, id, db)


@router.post(JOBS)
async def create(serverId: int, body: Training, db=DB):
    return await save(db, serverId, body)


@router.put(JOBS + "/{id}")
async def change(serverId: int, id: int, body: Training, db=DB):
    return await save(db, serverId, body, id)


@router.post(JOBS + "/{id}/recheck")
async def recheck(serverId: int, id: int, db=DB):
    await db.node(serverId, "operate", True)
    current = await job(serverId, id, db)
    if current["state"] not in ("PENDING", "RESERVED", "REJECTED", "QUEUED"):
        raise HTTPException(409)
    await evaluate(db, serverId, id, Training.model_validate(current["request"]))
    return await job(serverId, id, db)


@router.post(JOBS + "/{id}/state")
async def state(serverId: int, id: int, body: State, db=DB):
    await db.node(serverId, "operate", True)
    old = await job(serverId, id, db)
    allowed = {
        "STARTING": ["RESERVED"],
        "FAILED": ["RUNNING", "EXITED_UNKNOWN"],
        "SUCCEEDED": ["RUNNING", "EXITED_UNKNOWN"],
        "CANCELLED": [
            "RESERVED",
            "PENDING",
            "QUEUED",
            "STARTING",
            "RUNNING",
            "REJECTED",
        ],
    }
    if old["state"] not in allowed[body.state]:
        raise HTTPException(409)
    if body.state == "STARTING":
        if not old["starts_at"] <= now() < old["expected_end_at"]:
            raise HTTPException(409)
        await evaluate(db, serverId, id, Training.model_validate(old["request"]), True)
    else:
        await transition(db, id, body.state)
    return await job(serverId, id, db)


@router.post(JOBS + "/{id}/process")
async def link(serverId: int, id: int, body: Link, db=DB):
    n = await db.node(serverId, "operate", True)
    old = await job(serverId, id, db)
    if old["state"] != "STARTING":
        raise HTTPException(409)
    process = await db.require(
        """SELECT * FROM metric_gpu_process_sample WHERE gpu_index=:g AND pid=:p AND snapshot_id=
        (SELECT id FROM metric_gpu_snapshot WHERE node_id=:s ORDER BY collected_at DESC,id DESC LIMIT 1)""",
        g=old["gpu_index"],
        p=body.pid,
        s=serverId,
    )
    data = json.loads(process["details_json"] or "{}")
    if not fresh(process["collected_at"]) or data.get("startedAt") != body.started_at:
        raise HTTPException(409, "进程身份无效或过期")
    uid = await db.one(
        "SELECT * FROM ops_training_linux_identity WHERE server_id=:s AND user_id=:u",
        s=serverId,
        u=old["user_id"],
    )
    if n["role"] != "ADMIN" and (
        not uid
        or uid["linux_username"] != process["username"]
        or uid["linux_uid"] is None
        or uid["linux_uid"] != data.get("linuxUid")
    ):
        raise HTTPException(403)
    if await db.one(
        """SELECT j.id FROM ops_training_job j JOIN ops_gpu_usage g ON g.id=j.id
         WHERE g.server_id=:s AND j.pid=:p AND j.process_started_at=:a AND j.state='RUNNING'""",
        s=serverId,
        p=body.pid,
        a=body.started_at,
    ):
        raise HTTPException(409)
    await db.update(
        "ops_training_job",
        id,
        pid=body.pid,
        process_started_at=body.started_at,
        linux_username=process["username"],
    )
    await transition(db, id, "RUNNING")
    return await job(serverId, id, db)


@router.post(JOBS + "/{id}/progress")
async def progress(serverId: int, id: int, body: Progress, db=DB):
    await db.node(serverId, "operate", True)
    current = await job(serverId, id, db)
    if current["state"] != "RUNNING":
        raise HTTPException(409)
    await db.insert(
        "ops_training_progress",
        job_id=id,
        payload_json=body.model_dump_json(by_alias=True),
        collected_at=now(),
    )


@router.get(JOBS + "/{id}/analysis")
async def analysis(serverId: int, id: int, db=DB):
    current = await job(serverId, id, db)
    a = iso(max(now() - timedelta(minutes=30), current["starts_at"]))
    b = iso(now())
    from .monitor import history

    hosts = await history(db, serverId, a, b, 1440) if a <= b else []
    gpu = (
        await history(db, serverId, a, b, 1440, current["gpu_index"]) if a <= b else []
    )
    proc = await db.all(
        """SELECT collected_at,gpu_memory_usage_bytes,details_json FROM metric_gpu_process_sample WHERE node_id=:s
        AND gpu_index=:g AND pid=:p AND collected_at>=:a ORDER BY collected_at DESC LIMIT 300""",
        s=serverId,
        g=current["gpu_index"],
        p=current["pid"],
        a=timestamp(a),
    )
    actual = []
    for row in proc:
        d = json.loads(row.pop("details_json") or "{}")
        if (
            current["process_started_at"]
            and d.get("startedAt") == current["process_started_at"]
        ):
            actual.append(dto(row) | {"details": d})
    missing = [
        name
        for name, data in [
            ("进程采样", actual),
            ("主机采样", hosts),
            ("显卡采样", gpu),
            ("训练进度", current["progress"]),
        ]
        if not data
    ]
    risks = []
    for key in ("memoryPsiAvg10", "cpuPsiAvg10", "ioPsiAvg10"):
        if not hosts or hosts[-1]["details"].get(key) is None:
            missing.append(key)
        elif hosts[-1]["details"][key] >= (await policy(serverId, db))["psi_threshold"]:
            risks.append(key + " 超出主机压力阈值")
    return {
        "hostEvidence": hosts,
        "processHistory": actual,
        "gpuEvidence": gpu,
        "gpuUtilizationAttribution": "整卡指标不归因于具体进程",
        "progress": current["progress"],
        "progressSource": "USER_REPORTED",
        "observations": risks,
        "missing": missing,
        "generatedAt": iso(now()),
        "otherJobs": [
            r
            for r in await jobs(serverId, db)
            if r["id"] != id and r["state"] == "RUNNING"
        ],
    }


async def maintain():
    async with engine().connect() as c:
        rows = await Access(
            c
        ).all("""SELECT j.id,g.user_id,g.server_id FROM ops_training_job j JOIN ops_gpu_usage g ON g.id=j.id
            WHERE j.state IN ('QUEUED','RUNNING','STARTING','RESERVED') ORDER BY j.id""")
    for row in rows:
        try:
            async with engine().begin() as c:
                db = await Access(c).as_user(row["user_id"])
                sid, id = row["server_id"], row["id"]
                await db.node(sid, "operate", True)
                current = await job(sid, id, db)
                if current["state"] == "QUEUED":
                    await recheck(sid, id, db)
                elif current["state"] == "RUNNING":
                    h = await db.one(
                        "SELECT * FROM metric_host_sample WHERE node_id=:s ORDER BY collected_at DESC LIMIT 1",
                        s=sid,
                    )
                    if (
                        h
                        and fresh(h["collected_at"])
                        and any(
                            e.get("pid") == current["pid"]
                            and e.get("startedAt") == current["process_started_at"]
                            for e in json.loads(h["details_json"] or "{}").get(
                                "processExits", []
                            )
                        )
                    ):
                        await transition(db, id, "EXITED_UNKNOWN")
                elif (
                    current["state"] in ("RESERVED", "STARTING")
                    and current["expected_end_at"] <= now()
                ):
                    await transition(db, id, "REJECTED")
        except HTTPException as exc:
            if exc.status_code not in (401, 403, 404):
                raise

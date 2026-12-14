import asyncio
import os
import socket
from contextlib import AsyncExitStack
from datetime import timedelta
from uuid import uuid4

from fastapi import HTTPException

from ..agents.incident_graph import IncidentGraph
from ..agents.main_graph import Workflow
from ..agents.multi_agent.supervisor import MultiAgentSupervisor
from ..config import Settings
from ..llm.client import LLMClient
from ..platform.db import encode, engine, now
from ..platform.local import LocalPlatform
from ..platform.saver import AsyncMySQLSaver, Lease, LeaseLost
from ..platform.security import Access
from ..rag.resources import RagResources
from ..tools.gpu_manager import GPUManager
from ..tools.gpu_tool import GpuTool
from ..tools.server_manager import ServerManager
from ..tools.server_tool import ServerTool

WORKER = f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
TTL = 60


async def claim(worker=WORKER):
    async with engine().begin() as conn:
        db = Access(conn)
        row = await db.one("""SELECT * FROM ops_investigation_run WHERE status='PENDING' OR
            (status='RUNNING' AND lease_until<UTC_TIMESTAMP(6)) ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED""")
        if not row:
            return None
        recovery = row["recovery_attempts"] + int(row["status"] == "RUNNING")
        lease = Lease(
            row["requested_by"],
            str(row["id"]),
            str(uuid4()),
            row["lease_generation"] + 1,
        )
        try:
            await db.as_user(lease.uid)
            target = await db.require(
                "SELECT server_id FROM ops_incident WHERE id=:i", i=row["incident_id"]
            )
            await db.node(target["server_id"])
        except HTTPException:
            await db.update(
                "ops_investigation_run",
                row["id"],
                status="FAILED",
                error_code="ACCESS_REVOKED",
                finished_at=now(),
            )
            return None
        if recovery > 3:
            await db.update(
                "ops_investigation_run",
                row["id"],
                status="FAILED",
                error_code="WORKER_LEASE_EXPIRED",
                finished_at=now(),
            )
            return None
        await db.update(
            "ops_investigation_run",
            row["id"],
            status="RUNNING",
            started_at=row["started_at"] or now(),
            worker_id=worker,
            lease_generation=lease.generation,
            lease_token=lease.token,
            lease_until=now() + timedelta(seconds=TTL),
            recovery_attempts=recovery,
        )
        return lease


async def renew(lease, progress=None):
    async with engine().begin() as conn:
        db = Access(conn)
        await lease.fence(db)
        extra = {"progress_json": encode(progress)} if progress is not None else {}
        await db.update(
            "ops_investigation_run",
            lease.key,
            lease_until=now() + timedelta(seconds=TTL),
            **extra,
        )


async def commit(lease, report=None, error=None):
    async with engine().begin() as conn:
        db = Access(conn)
        row = await db.require(
            "SELECT * FROM ops_investigation_run WHERE id=:r FOR UPDATE", r=lease.key
        )
        if (
            row["status"] == "SUCCEEDED"
            and row["lease_generation"] == lease.generation
            and row["lease_token"] == lease.token
            and row["requested_by"] == lease.uid
        ):
            return
        await lease.fence(db)
        if not report and not error:
            raise ValueError("Empty investigation")
        if report:
            from ..platform.memory import remember_report

            await remember_report(db, row["incident_id"], report)
            await db.insert(
                "ops_diagnosis_report",
                run_id=int(lease.key),
                incident_id=row["incident_id"],
                report_json=encode(report),
                created_at=now(),
            )
        state = "SUCCEEDED" if report else "FAILED"
        trace = (report or {}).get("executionTrace", {}).get("traceId")
        await db.update(
            "ops_investigation_run",
            lease.key,
            status=state,
            finished_at=now(),
            error_code=error,
            result_trace_id=trace,
            lease_until=None,
        )
        await db.run(
            "UPDATE ai_graph_thread SET status=:s WHERE thread_id=:t",
            s=state,
            t=lease.thread,
        )


async def execute(lease, platform, llm, resources, settings):
    from ..telemetry import current, identify, request_trace

    async with engine().connect() as conn:
        row = await Access(conn).require(
            "SELECT trace_parent,incident_id FROM ops_investigation_run WHERE id=:r",
            r=lease.key,
        )

    async def work():
        identify(
            userId=lease.uid,
            incidentId=row["incident_id"],
            taskId=lease.key,
            threadId=lease.thread,
        )
        report = await investigate(lease, platform, llm, resources, settings)
        if current():
            report["executionTrace"] = current().snapshot()
        return report

    if current():
        return await work()
    with request_trace(
        {"traceparent": row["trace_parent"]} if row["trace_parent"] else {}
    ):
        return await work()


async def investigate(lease, platform, llm, resources, settings):
    async with engine().begin() as conn:
        db = Access(conn)
        run = await lease.fence(db)
        row = await db.require(
            "SELECT * FROM ops_incident WHERE id=:i", i=run["incident_id"]
        )
        alerts = await db.all(
            """SELECT a.evidence,a.severity,a.first_triggered_at FROM ops_alert_event a
         JOIN ops_incident_alert l ON l.alert_id=a.id WHERE l.incident_id=:i LIMIT 20""",
            i=row["id"],
        )

    async def progress(value):
        await renew(lease, value)

    incident = IncidentGraph(
        platform,
        llm,
        *resources.get(settings),
        embedded=True,
        progress=progress,
        max_rounds=settings.investigation_rounds,
        max_calls=settings.investigation_calls,
        seconds=settings.investigation_seconds,
    )
    incident.run_id = row["source_run_id"]
    chat = MultiAgentSupervisor(
        llm,
        ServerTool(ServerManager(platform)),
        GpuTool(GPUManager(platform)),
        platform=platform,
    )
    from fastapi.encoders import jsonable_encoder

    flow = Workflow(chat, incident, AsyncMySQLSaver(lease))
    return await flow.investigate(
        incident_id=row["id"],
        server_id=row["server_id"],
        run_id=row["source_run_id"],
        question=row["title"] + " " + (row["description"] or ""),
        alert_evidence=jsonable_encoder(alerts),
    )


async def heartbeat(lease):
    while True:
        await asyncio.sleep(TTL / 3)
        await renew(lease)


async def once():
    settings = Settings.from_env()
    settings.require_llm()
    lease = await claim()
    if not lease:
        return False
    async with AsyncExitStack() as stack:
        platform = LocalPlatform(worker_user=lease.uid)
        llm = LLMClient(
            settings.llm_model,
            settings.llm_base_url,
            settings.llm_api_key,
            settings.llm_timeout,
        )
        resources = RagResources()
        for obj in (platform, llm, resources):
            stack.push_async_callback(obj.close)
        beat = asyncio.create_task(heartbeat(lease))
        job = asyncio.create_task(execute(lease, platform, llm, resources, settings))
        try:
            done, _ = await asyncio.wait(
                [beat, job],
                timeout=settings.investigation_seconds + 5,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if beat in done:
                await beat
            if job not in done:
                raise TimeoutError()
            await commit(lease, await job)
        except (LeaseLost, HTTPException):
            raise
        except (ValueError, TimeoutError) as exc:
            await commit(lease, error=type(exc).__name__)
            raise
        finally:
            for pending in (job, beat):
                pending.cancel()
            await asyncio.gather(job, beat, return_exceptions=True)
    return True

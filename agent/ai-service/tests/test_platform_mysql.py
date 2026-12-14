import os
import secrets
import unittest
from pathlib import Path

import httpx


@unittest.skipUnless(os.getenv("AIOPS_TEST_DATADIR"), "use tests/mysql_sandbox.py")
class Platform(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.main import app
        from app.platform.db import engine
        from app.platform.security import bootstrap

        self.engine = engine()
        async with self.engine.connect() as conn:
            directory = (await conn.exec_driver_sql("SELECT @@datadir")).scalar()
            self.assertTrue(Path(directory).samefile(os.environ["AIOPS_TEST_DATADIR"]))
            self.assertEqual(
                (await conn.exec_driver_sql("SELECT DATABASE()")).scalar(),
                "migration_test",
            )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test/api/"
        )
        from app.platform.resources import pool

        self.addAsyncCleanup(pool.close)
        self.addAsyncCleanup(self.engine.dispose)
        self.addAsyncCleanup(self.client.aclose)
        self.admin = await self.account()
        async with self.engine.connect() as conn:
            init = (
                await conn.exec_driver_sql(
                    "SELECT bootstrap_completed_at FROM ops_cluster"
                )
            ).scalar()
        if not init:
            await bootstrap(self.admin["username"])
        else:
            from app.platform.db import Repository, now

            async with self.engine.begin() as conn:
                db = Repository(conn)
                cid = (await db.require("SELECT id FROM ops_cluster"))["id"]
                await db.insert(
                    "ops_cluster_member",
                    user_id=self.admin["id"],
                    cluster_id=cid,
                    role="ADMIN",
                    status="ACTIVE",
                    created_at=now(),
                    updated_at=now(),
                )
        self.client.headers.update(self.admin["headers"])

    async def account(self):
        cred = {"username": secrets.token_hex(6), "password": secrets.token_hex(12)}
        self.assertEqual(
            (await self.client.post("auth/register", json=cred)).status_code, 201
        )
        token = (
            (await self.client.post("auth/login", json=cred))
            .raise_for_status()
            .json()["accessToken"]
        )
        headers = {"Authorization": "Bearer " + token}
        return (
            await self.client.get("auth/me", headers=headers)
        ).raise_for_status().json() | {"headers": headers}

    async def test_auth(self):
        c = self.client
        self.assertEqual((await c.get("health")).status_code, 200)
        self.assertEqual((await c.get("workspace")).json()["role"], "ADMIN")
        user = await self.account()
        h = user["headers"]
        self.assertEqual((await c.get("workspace", headers=h)).status_code, 403)
        (
            await c.post(
                "workspace/members",
                json={"username": user["username"], "role": "VIEWER"},
            )
        ).raise_for_status()
        self.assertEqual((await c.get("workspace", headers=h)).json()["role"], "VIEWER")
        self.assertEqual((await c.get("workspace/members", headers=h)).status_code, 403)
        (await c.delete(f"workspace/members/{user['id']}")).raise_for_status()
        self.assertEqual((await c.get("workspace", headers=h)).status_code, 403)
        self.assertEqual((await c.post("auth/logout", headers=h)).status_code, 204)
        self.assertEqual((await c.get("auth/me", headers=h)).status_code, 401)

    async def enroll(self):
        c = self.client
        token = (
            (await c.post("agent/enrollment-tokens")).raise_for_status().json()["token"]
        )
        key = secrets.token_hex(8)
        body = {
            "enrollmentToken": token,
            "nodeKey": key,
            "displayName": key,
            "hostname": key,
            "agentKey": key,
            "agentVersion": "1",
        }
        result = (await c.post("agent/enroll", json=body)).raise_for_status().json()
        self.assertEqual((await c.post("agent/enroll", json=body)).status_code, 401)
        return result["nodeId"], {"Authorization": "Bearer " + result["credential"]}

    async def test_monitor(self):
        c = self.client
        sid, h = await self.enroll()
        self.assertEqual((await c.post("agent/heartbeat", headers=h)).status_code, 204)
        self.assertEqual((await c.get("servers", headers=h)).status_code, 401)
        g = {
            "gpuIndex": 3,
            "gpuUuid": secrets.token_hex(10),
            "gpuName": "sample",
            "utilizationPercent": 30,
            "processes": [
                {"pid": 2345, "details": {"linuxUid": 10, "memoryUssBytes": 42}}
            ],
        }
        body = {
            "cpuPercent": 12,
            "memoryTotalBytes": 100,
            "memoryUsedBytes": 22,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
            "gpuStatus": "AVAILABLE",
            "gpus": [g],
            "details": {"cpuPsiAvg10": 1, "untrusted": "drop"},
        }
        (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
        base = f"servers/{sid}/"
        bad = body | {"gpus": [g, g], "cpuPercent": 78}
        self.assertEqual(
            (await c.post("agent/metrics", json=bad, headers=h)).status_code, 400
        )
        self.assertEqual((await c.get(base + "gpus")).json()["gpuIndices"], [3])
        self.assertEqual(
            (await c.get(base + "gpus/3/latest")).json()["utilization"], 30
        )
        self.assertEqual((await c.get(base + "gpus/processes")).json()[0]["pid"], 2345)
        self.assertEqual((await c.get(base + "gpus/overview")).json()["gpuCount"], 1)
        latest = (await c.get(base + "metrics/latest")).json()
        self.assertNotIn("untrusted", latest["details"])
        self.assertEqual(latest["cpuPercent"], 12)
        foreign = await self.account()
        self.assertEqual(
            (await c.get(base + "gpus", headers=foreign["headers"])).status_code, 403
        )

    async def turn(self):
        from uuid import uuid4

        from app.platform.saver import AsyncMySQLSaver, Lease

        sid = (
            (await self.client.post("ai/sessions", json={"title": "Graph"}))
            .raise_for_status()
            .json()["id"]
        )
        rid = str(uuid4())
        data = {"requestId": rid, "question": "test"}
        lease = (
            (await self.client.post(f"ai/sessions/{sid}/turns", json=data))
            .raise_for_status()
            .json()["lease"]
        )
        self.assertEqual(
            (await self.client.post(f"ai/sessions/{sid}/turns", json=data)).status_code,
            409,
        )
        return AsyncMySQLSaver(Lease(self.admin["id"], sid, lease, request=rid))

    async def test_chat_resume(self):
        import json
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.agents.incident_graph import IncidentGraph
        from app.agents.main_graph import Workflow
        from app.agents.multi_agent.schemas import AgentResult
        from app.agents.multi_agent.supervisor import MultiAgentSupervisor
        from app.platform.local import LocalPlatform

        sid, _ = await self.enroll()
        saver = await self.turn()
        service = LocalPlatform(worker_user=self.admin["id"])
        tasks = [
            {"agent": x, "task_id": x, "server_id": sid, "objective": "probe"}
            for x in ["monitoring", "knowledge", "workload"]
        ]
        llm = SimpleNamespace(
            chat=AsyncMock(
                return_value=SimpleNamespace(
                    content=json.dumps({"intent": "monitoring", "tasks": tasks})
                )
            )
        )
        calls = []

        class Supervisor(MultiAgentSupervisor):
            async def execute_one(self, task, ctx):
                calls.append(task.agent)
                if task.agent == "knowledge" and calls.count("knowledge") == 1:
                    raise RuntimeError("transient")
                return AgentResult(agent=task.agent, status="success", summary="ok")

            async def synthesize(self, state):
                return {
                    "final_answer": ",".join(state["agent_results"]),
                    "findings": [],
                }

        tools = SimpleNamespace(get_tools=list)

        def flow():
            return Workflow(
                Supervisor(llm, tools, tools, platform=service),
                IncidentGraph(service, llm, None, None, embedded=True),
                saver,
            )

        with self.assertRaisesRegex(RuntimeError, "transient"):
            await flow().answer("test", [])
        saved = [
            (
                row.config["configurable"]["checkpoint_ns"],
                [(w[1], w[0]) for w in row.pending_writes],
            )
            async for row in saver.alist(None)
        ]
        answer = await flow().answer("test", [])
        self.assertEqual(calls.count("knowledge"), 2)
        self.assertEqual(calls.count("monitoring"), 1, (saved, calls))
        self.assertEqual(calls.count("workload"), 1)
        self.assertEqual(llm.chat.await_count, 1)
        self.assertEqual(answer, await flow().answer("test", []))
        ns = {
            x.config["configurable"]["checkpoint_ns"] async for x in saver.alist(None)
        }
        self.assertIn("", ns)
        self.assertTrue(any(key.startswith("chat:") for key in ns))
        lease = saver.lease
        await service.finish_chat_turn(
            lease.key, lease.request, "COMPLETED", answer, lease=lease.token
        )
        replay = await service.begin_chat_turn(lease.key, lease.request, "test")
        self.assertEqual(replay["replay"], answer)
        self.assertEqual(
            len((await self.client.get(f"ai/sessions/{lease.key}/messages")).json()), 2
        )

    async def test_specialists_and_scoped_cleanup(self):
        import json
        from types import SimpleNamespace

        from app.agents.incident_graph import IncidentGraph
        from app.agents.main_graph import Workflow
        from app.agents.multi_agent.supervisor import MultiAgentSupervisor
        from app.platform.local import LocalPlatform
        from app.tools.server_manager import ServerManager
        from app.tools.server_tool import ServerTool

        sid, _ = await self.enroll()
        saver = await self.turn()
        platform = LocalPlatform(worker_user=self.admin["id"])
        self.addAsyncCleanup(platform.close)
        actions = {
            "monitoring": ("get_server_status", {"server_id": sid}),
            "workload": ("get_active_workloads", {"server_id": sid}),
            "knowledge": (
                "search_similar_incidents",
                {"server_id": sid, "query": "cpu"},
            ),
        }
        tasks = [
            {
                "task_id": domain,
                "agent": domain,
                "objective": "inspect",
                "server_id": sid,
            }
            for domain in actions
        ]

        class Boundary:
            async def chat(self, messages, tools=None, **kwargs):
                if kwargs.get("json_mode"):
                    data = (
                        {"intent": "monitoring", "tasks": tasks}
                        if kwargs["max_tokens"] == 1800
                        else {"findings": []}
                    )
                    return SimpleNamespace(content=json.dumps(data))
                if any(m["role"] == "tool" for m in messages):
                    return SimpleNamespace(content="done", tool_calls=[])
                names = {t["function"]["name"] for t in tools}
                name, params = next(x for x in actions.values() if x[0] in names)
                return SimpleNamespace(
                    content="",
                    tool_calls=[
                        {
                            "id": name,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(params)},
                        }
                    ],
                )

        async def cases(server, query):
            return {"results": await platform.get_incident_cases(server)}

        llm = Boundary()
        supervisor = MultiAgentSupervisor(
            llm,
            ServerTool(ServerManager(platform), cases),
            SimpleNamespace(get_tools=list),
            platform=platform,
        )
        flow = Workflow(
            supervisor, IncidentGraph(platform, llm, None, None, embedded=True), saver
        )
        await flow.answer("test", [])
        state = (await flow.graph.aget_state(flow.config)).values
        results = state["agent_results"]
        self.assertEqual(set(results), set(actions))
        for name, (tool, _) in actions.items():
            result = results[name]
            self.assertFalse(result.error_code, (name, result.error_code))
            self.assertEqual([e.source_tool for e in result.evidence], [tool])
            self.assertNotEqual(result.evidence[0].status, "UNAVAILABLE")
        self.assertEqual(state["tool_calls_total"], 3)
        foreign = {"configurable": {"thread_id": "incident:1"}}
        with self.assertRaises(ValueError):
            await saver.aget_tuple(foreign)
        with self.assertRaises(ValueError):
            await saver.adelete_thread("incident:1")
        self.assertTrue([x async for x in saver.alist(None, limit=1)])
        await saver.adelete_thread(saver.thread)
        from app.platform.db import Repository

        async with self.engine.connect() as conn:
            for table in ("ai_graph_thread", "ai_graph_checkpoint", "ai_graph_write"):
                self.assertIsNone(
                    await Repository(conn).one(
                        f"SELECT thread_id FROM {table} WHERE thread_id=:t",
                        t=saver.thread,
                    )
                )

    async def test_investigation(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.platform.local import LocalPlatform
        from app.platform.saver import AsyncMySQLSaver, LeaseLost
        from app.workers.investigation import claim, commit, execute

        sid, h = await self.enroll()
        body = {
            "cpuPercent": 12,
            "memoryTotalBytes": 100,
            "memoryUsedBytes": 22,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
        }
        (
            await self.client.post("agent/metrics", json=body, headers=h)
        ).raise_for_status()
        iid = (
            (
                await self.client.post(
                    "incidents", json={"serverId": sid, "title": "cpu", "alertIds": []}
                )
            )
            .raise_for_status()
            .json()["id"]
        )

        async def enqueue():
            return (
                (
                    await self.client.post(
                        f"incidents/{iid}/investigations",
                        headers={"Idempotency-Key": "test-1234"},
                    )
                )
                .raise_for_status()
                .json()
            )

        first, second = await asyncio.gather(enqueue(), enqueue())
        self.assertEqual(first, second)
        rows = await asyncio.gather(claim("A"), claim("B"))
        self.assertEqual(rows.count(None), 1)
        old = next(x for x in rows if x)
        async with self.engine.begin() as c:
            await c.exec_driver_sql(
                "UPDATE ops_investigation_run SET lease_until=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE id=%s",
                (int(old.key),),
            )
        new = await claim("C")
        self.assertGreater(new.generation, old.generation)
        saver = AsyncMySQLSaver(old)
        with self.assertRaises(LeaseLost):
            await saver.aput_writes(saver.config("", "test"), [("a", 1)], "test")
        with self.assertRaises(LeaseLost):
            await commit(old, {"invalid": True})
        platform = LocalPlatform(worker_user=new.uid)
        llm = SimpleNamespace(
            model="contract",
            chat=AsyncMock(
                return_value=SimpleNamespace(
                    content='{"possible_causes":[],"missing_evidence":["history"],"suggested_steps":["check"],"sufficient":true}'
                )
            ),
        )
        report = await execute(
            new,
            platform,
            llm,
            SimpleNamespace(get=lambda _: (None, None)),
            SimpleNamespace(
                investigation_rounds=2, investigation_calls=6, investigation_seconds=30
            ),
        )
        self.assertEqual(report["evidence"][0]["data"]["cpu"]["percent"], 12)
        saver = AsyncMySQLSaver(new)
        self.assertTrue(
            any(
                [
                    x.config["configurable"]["checkpoint_ns"].startswith("incident:")
                    async for x in saver.alist(None)
                ]
            )
        )
        with self.assertRaises(ValueError):
            await saver.aget_tuple({"configurable": {"thread_id": "chat:x:y"}})
        (
            await self.client.put("ai/memory/settings", json={"automatic": True})
        ).raise_for_status()
        await commit(new, report)
        await commit(new, report)
        cases = (
            (await self.client.get(f"servers/{sid}/training/incident-cases"))
            .raise_for_status()
            .json()
        )
        self.assertEqual(
            [(x["status"], x["scope"]) for x in cases], [("CANDIDATE", "PRIVATE")]
        )
        self.assertEqual(
            len((await self.client.get(f"incidents/{iid}")).json()["reports"]), 1
        )

    async def test_private_data(self):
        from app.memory.schemas import MemoryExtraction
        from app.platform.local import LocalPlatform
        from app.platform.saver import LeaseLost
        from app.workers.memory import apply, claim, enqueue

        c = self.client
        foreign = (await self.account())["headers"]
        admin = LocalPlatform(worker_user=self.admin["id"])
        kb = (
            (await c.post("knowledge-bases", json={"name": "private"}))
            .raise_for_status()
            .json()["id"]
        )
        self.assertEqual(
            (await c.get(f"knowledge-bases/{kb}", headers=foreign)).status_code, 404
        )
        self.assertEqual((await admin.list_knowledge_bases())[0]["id"], kb)
        self.assertFalse((await c.get("ai/chat-memory/settings")).json()["automatic"])
        (
            await c.put("ai/chat-memory/settings", json={"automatic": True})
        ).raise_for_status()
        lease = (await self.turn()).lease
        await admin.finish_chat_turn(
            lease.key, lease.request, "COMPLETED", "yes", lease=lease.token
        )
        (
            await c.patch(f"ai/sessions/{lease.key}", json={"status": "ARCHIVED"})
        ).raise_for_status()
        await enqueue()
        t = await claim()
        self.assertEqual(t["session_id"], lease.key)
        (
            await c.put("ai/chat-memory/settings", json={"automatic": False})
        ).raise_for_status()
        with self.assertRaises(LeaseLost):
            await apply(t, MemoryExtraction(summary="stale"))
        (
            await c.post("ai/memories", json={"content": "我喜欢简短的中文回答"})
        ).raise_for_status()
        item = (await c.get("ai/memories")).json()[0]
        refs = {"references": [{"id": item["id"], "version": item["version"]}]}
        self.assertEqual(
            (await c.post("ai/memories/verify", json=refs, headers=foreign)).json(), []
        )
        self.assertEqual(len(await admin.verify_user_memories(refs["references"])), 1)
        (
            await c.patch(
                "ai/memories/" + item["id"], json={"content": "我偏好详细解释"}
            )
        ).raise_for_status()
        self.assertEqual(await admin.verify_user_memories(refs["references"]), [])
        (await c.delete("ai/memories")).raise_for_status()
        self.assertEqual(await admin.get_private_memories(), [])

    async def test_alert(self):
        from app.platform.alerts import run_rules

        sid, h = await self.enroll()
        c = self.client
        rule = {
            "name": "CPU",
            "serverId": sid,
            "metric": "CPU_HIGH",
            "comparison": "GE",
            "threshold": 80,
            "recoveryThreshold": 60,
            "durationSeconds": 0,
            "freshnessSeconds": 90,
            "maxGapSeconds": 45,
            "cooldownSeconds": 90,
            "severity": "WARNING",
            "enabled": True,
        }
        (await c.post("alert-rules", json=rule)).raise_for_status()

        async def sample(pct):
            body = {
                "cpuPercent": pct,
                "memoryTotalBytes": 100,
                "memoryUsedBytes": 22,
                "diskUsedBytes": 10,
                "diskTotalBytes": 20,
            }
            (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
            await run_rules()

        await sample(90)
        await sample(92)
        alert = (await c.get("alerts")).json()[0]
        self.assertEqual(alert["status"], "FIRING")
        (await c.post(f"alerts/{alert['id']}/acknowledge")).raise_for_status()
        await sample(42)
        self.assertEqual(
            (await c.get(f"alerts/{alert['id']}")).json()["status"], "RESOLVED"
        )

    async def test_training(self):
        import asyncio
        from datetime import timedelta

        from app.platform.db import iso, now
        from app.platform.security import Access
        from app.platform.workloads import observe

        c = self.client
        sid, h = await self.enroll()
        base = f"servers/{sid}/training/"
        (
            await c.put(
                base + "identity",
                json={
                    "linuxUsername": "user",
                    "linuxUid": 1201,
                    "userId": self.admin["id"],
                },
            )
        ).raise_for_status()
        gpu = {
            "gpuIndex": 0,
            "gpuUuid": secrets.token_hex(8),
            "gpuName": "card",
            "memoryTotalBytes": 16 * 2**30,
            "memoryUsedBytes": 2**30,
            "memoryFreeBytes": 15 * 2**30,
            "utilizationPercent": 10,
            "processes": [
                {
                    "pid": i,
                    "gpuMemoryUsageBytes": 256 * 2**20,
                    "username": "user",
                    "details": {
                        "linuxUid": 1201 if i == 9 else 1202,
                        "startedAt": iso(now() - timedelta(hours=2)),
                        "cpuPercent": 20,
                        "readBytesPerSecond": 90,
                        "memoryUssBytes": 50,
                    },
                }
                for i in (9, 10)
            ],
        }
        for i in (30, 15, 0):
            body = {
                "cpuPercent": 59,
                "memoryTotalBytes": 32 * 2**30,
                "memoryUsedBytes": 2**30,
                "diskUsedBytes": 10,
                "diskTotalBytes": 20,
                "collectedAt": iso(now() - timedelta(seconds=i)),
                "gpuStatus": "AVAILABLE",
                "gpus": [gpu],
                "details": {
                    "ioPsiAvg10": 35,
                    "cpuPsiAvg10": 0,
                    "memoryPsiAvg10": 0,
                    "memoryAvailableBytes": 30 * 2**30,
                },
            }
            (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
            async with self.engine.begin() as conn:
                await observe(Access(conn), sid)
        self.assertEqual(len((await c.get(base + "workloads")).json()), 2)
        report = (await c.get(base + "runtime-contention")).raise_for_status().json()
        self.assertEqual(report["summary"]["level"], "RESOURCE_PRESSURE")
        self.assertEqual(report["performanceEvidence"]["status"], "UNKNOWN")
        self.assertEqual(len(report["overlappingPairs"]), 1)

        async def create():
            data = {
                "taskName": "task",
                "gpuIndex": 0,
                "mode": "SHARED",
                "startsAt": iso(now()),
                "expectedEndAt": iso(now() + timedelta(hours=1)),
                "expectedRamMb": 4096,
                "expectedVramMb": 10000,
            }
            return (
                (await c.post(base + "jobs", json=data))
                .raise_for_status()
                .json()["state"]
            )

        states = await asyncio.gather(create(), create())
        self.assertEqual(sorted(states), ["REJECTED", "RESERVED"])
        from app.platform.db import encode
        from app.platform.workloads import reconcile

        runs = {r["pid"]: r["id"] for r in (await c.get(base + "workloads")).json()}
        key = {
            "taskType": "train",
            "configurationKey": "experiment",
            "environmentKey": "gpu",
        }
        self.assertEqual(
            (
                await c.post(base + f"workloads/{runs[10]}/confirm", json=key)
            ).status_code,
            409,
        )
        rid = runs[9]
        (await c.post(base + f"workloads/{rid}/confirm", json=key)).raise_for_status()
        draft = (
            (await c.get(base + f"workloads/{rid}/resource-suggestion"))
            .raise_for_status()
            .json()
        )
        self.assertEqual(draft["suggested"]["expectedCpuCores"], 0.5)
        self.assertEqual(draft["sourceRunId"], rid)
        async with self.engine.begin() as conn:
            db = Access(conn)
            row = await db.require("SELECT * FROM ops_workload_run WHERE id=:r", r=rid)
            self.assertNotEqual(row["configuration_key"], key["configurationKey"])
            jid = (
                await db.require(
                    "SELECT j.id FROM ops_training_job j JOIN ops_gpu_usage u ON j.id=u.id WHERE u.server_id=:s AND j.state='RESERVED'",
                    s=sid,
                )
            )["id"]
            await db.update("ops_workload_run", rid, job_id=jid)
            await db.update("ops_training_job", jid, state="RUNNING")
            for step in range(3):
                await db.insert(
                    "ops_training_progress",
                    job_id=jid,
                    payload_json=encode(
                        {
                            "phase": "train",
                            "step": step,
                            "totalSteps": 40,
                            "stepTime": 2,
                        }
                    ),
                    collected_at=now(),
                )
            await reconcile(db, sid)
            await reconcile(db, sid)
            self.assertEqual(
                len(
                    await db.all(
                        "SELECT id FROM ops_workload_prediction WHERE run_id=:r", r=rid
                    )
                ),
                1,
            )
            await db.update("ops_training_job", jid, state="SUCCEEDED")
            await db.update("ops_gpu_usage", jid, updated_at=now())
            await reconcile(db, sid)
            self.assertIsNotNone(
                (
                    await db.require(
                        "SELECT absolute_error_seconds e FROM ops_workload_prediction WHERE run_id=:r",
                        r=rid,
                    )
                )["e"]
            )
        profile = (
            (await c.get(base + f"workloads/{rid}/profile")).raise_for_status().json()
        )
        self.assertEqual(profile["runCount"], 1)
        self.assertEqual(profile["sampleCount"], 3)
        self.assertEqual(
            (await c.get(base + "resource-presets"))
            .raise_for_status()
            .json()[0]["source"],
            "CONFIRMED_PROFILE",
        )

    async def test_process_recovery(self):
        import asyncio
        import json
        import subprocess
        import sys
        from uuid import uuid4

        async def child(data, crash):
            env = dict(
                os.environ,
                AIOPS_LLM_BASE_URL="http://127.0.0.1:1",
                AIOPS_LLM_MODEL="contract",
                AIOPS_LLM_API_KEY=secrets.token_hex(16),
                AIOPS_MULTI_AGENT_ENABLED="false",
                AIOPS_ADAPTIVE_AGENT_ENABLED="false",
                AIOPS_CRASH_AT_MODEL="1" if crash else "",
            )
            result = await asyncio.to_thread(
                subprocess.run,
                [sys.executable, "tests/platform_crash_child.py"],
                env=env,
                input=json.dumps(data).encode(),
                timeout=90,
            )
            self.assertEqual(result.returncode, 79 if crash else 0)

        c = self.client
        sid = (
            (await c.post("ai/sessions", json={"title": "recovery"}))
            .raise_for_status()
            .json()["id"]
        )
        rid = str(uuid4())
        data = {
            "kind": "chat",
            "headers": self.admin["headers"],
            "body": {"session_id": sid, "request_id": rid, "question": "hello"},
        }
        await child(data, True)
        async with self.engine.begin() as conn:
            thread = f"chat:{sid}:{rid}"
            count = (
                await conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM ai_graph_checkpoint WHERE thread_id=%s AND ns<>''",
                    (thread,),
                )
            ).scalar()
            self.assertGreater(count, 1)
            await conn.exec_driver_sql(
                "UPDATE ai_chat_session SET lease_until=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE id=%s",
                (sid,),
            )
        await child(data, False)
        messages = (await c.get(f"ai/sessions/{sid}/messages")).json()
        self.assertEqual([v["content"] for v in messages], ["hello", "resumed"])
        server, h = await self.enroll()
        body = {
            "cpuPercent": 35,
            "memoryTotalBytes": 100,
            "memoryUsedBytes": 22,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
        }
        (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
        iid = (
            (
                await c.post(
                    "incidents",
                    json={"serverId": server, "title": "recovery", "alertIds": []},
                )
            )
            .raise_for_status()
            .json()["id"]
        )
        run = (
            (
                await c.post(
                    f"incidents/{iid}/investigations",
                    headers={"Idempotency-Key": "crash-run"},
                )
            )
            .raise_for_status()
            .json()["id"]
        )
        data = {"kind": "incident", "run": run}
        await child(data, True)
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(
                "UPDATE ops_investigation_run SET lease_until=UTC_TIMESTAMP()-INTERVAL 1 SECOND WHERE id=%s",
                (run,),
            )
        (
            await c.post("agent/metrics", json=body | {"cpuPercent": 86}, headers=h)
        ).raise_for_status()
        await child(data, False)
        result = (await c.get(f"incidents/{iid}")).raise_for_status().json()
        self.assertEqual(len(result["reports"]), 1)
        self.assertEqual(result["runs"][0]["recovery_attempts"], 1)
        self.assertEqual(
            json.loads(result["reports"][0]["report_json"])["evidence"][0]["data"][
                "cpu"
            ]["percent"],
            35,
        )

    async def test_legacy_resume(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from app.agents.incident_graph import IncidentGraph
        from app.platform.db import Repository, encode
        from app.platform.local import LocalPlatform
        from app.platform.saver import import_legacy
        from app.workers.investigation import claim, commit, execute
        from langgraph.checkpoint.memory import InMemorySaver

        c = self.client
        server, h = await self.enroll()
        body = {
            "cpuPercent": 38,
            "memoryTotalBytes": 100,
            "memoryUsedBytes": 22,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
        }
        (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
        iid = (
            (
                await c.post(
                    "incidents",
                    json={"serverId": server, "title": "restore", "alertIds": []},
                )
            )
            .raise_for_status()
            .json()["id"]
        )
        rid = (
            (
                await c.post(
                    f"incidents/{iid}/investigations",
                    headers={"Idempotency-Key": "legacy-id"},
                )
            )
            .raise_for_status()
            .json()["id"]
        )
        lease = await claim("migration")
        self.assertEqual(int(lease.key), rid)
        platform = LocalPlatform(worker_user=lease.uid)
        llm = SimpleNamespace(
            model="contract",
            chat=AsyncMock(
                return_value=SimpleNamespace(
                    content='{"possible_causes":[],"missing_evidence":["history"],"suggested_steps":["check"],"sufficient":true}'
                )
            ),
        )
        old = InMemorySaver()
        graph = IncidentGraph(
            platform, llm, None, None, checkpointer=old, thread_id=rid
        )
        cfg = {"configurable": {"thread_id": str(rid), "checkpoint_ns": ""}}
        await graph.graph.ainvoke(
            {
                "incident_id": iid,
                "server_id": server,
                "alert_evidence": [],
                "question": "restore",
            },
            cfg,
            interrupt_before=["hypothesis"],
        )
        last = await old.aget_tuple(cfg)
        async with self.engine.begin() as conn:
            db = Repository(conn)
            await db.insert(
                "ops_graph_checkpoint",
                run_id=rid,
                checkpoint_id=last.checkpoint["id"],
                checkpoint_json=encode(last.checkpoint),
                metadata_json=encode(last.metadata),
            )
            await import_legacy(db, rid)
            await import_legacy(db, rid)
        (
            await c.post("agent/metrics", json=body | {"cpuPercent": 96}, headers=h)
        ).raise_for_status()
        report = await execute(
            lease,
            platform,
            llm,
            SimpleNamespace(get=lambda _: (None, None)),
            SimpleNamespace(
                investigation_rounds=2, investigation_calls=6, investigation_seconds=30
            ),
        )
        self.assertEqual(report["evidence"][0]["data"]["cpu"]["percent"], 38)
        await commit(lease, report)

    async def test_contract(self):
        import re

        from app.main import app

        document = (
            Path(__file__).resolve().parents[3]
            / "docs/migration/python-migration-audit.md"
        ).read_text(encoding="utf8")
        inventory = re.findall(
            r"\| (GET|POST|PUT|PATCH|DELETE) \| (/api/[^ ]+) \|", document
        )
        self.assertEqual(len(inventory), 147)
        paths = app.openapi()["paths"]
        self.assertEqual(
            [(m, p) for m, p in inventory if m.lower() not in paths.get(p, {})], []
        )

    async def test_chat_sse(self):
        from dataclasses import replace
        from uuid import uuid4

        from app.config import Settings
        from app.main import create_app
        from platform_crash_child import Model

        app = create_app(
            replace(
                Settings.from_env(),
                llm_model="contract",
                llm_base_url="http://127.0.0.1:1",
                llm_api_key=secrets.token_hex(16),
            ),
            llm_factory=Model,
        )
        sid = (
            (await self.client.post("ai/sessions", json={"title": "stream"}))
            .raise_for_status()
            .json()["id"]
        )
        data = {"session_id": sid, "request_id": str(uuid4()), "question": "hello"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for _ in range(2):
                response = await client.post(
                    "/api/chat/stream", headers=self.admin["headers"], json=data
                )
                self.assertIn("resumed", response.raise_for_status().text)
                self.assertIn("done", response.text)
        messages = (await self.client.get(f"ai/sessions/{sid}/messages")).json()
        self.assertEqual(len(messages), 2)
        await app.state.chat_limiter.close()
        await app.state.rag_resources.close()

    async def test_subscription(self):
        from app.platform.resources import run

        c = self.client
        sid, h = await self.enroll()
        gpu = {
            "gpuIndex": 0,
            "gpuUuid": secrets.token_hex(10),
            "memoryTotalBytes": 16 * 2**30,
            "memoryUsedBytes": 2**30,
            "memoryFreeBytes": 15 * 2**30,
        }
        body = {
            "cpuPercent": 10,
            "memoryTotalBytes": 32 * 2**30,
            "memoryUsedBytes": 2**30,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
            "gpuStatus": "AVAILABLE",
            "gpus": [gpu],
            "details": {"memoryAvailableBytes": 30 * 2**30},
        }
        (await c.post("agent/metrics", json=body, headers=h)).raise_for_status()
        (
            await c.post(
                "resources/subscriptions",
                json={
                    "serverId": sid,
                    "gpuIndex": 0,
                    "requiredVramMb": 1024,
                    "requiredRamMb": 1024,
                    "cooldownSeconds": 120,
                },
            )
        ).raise_for_status()
        await run()
        await run()
        notices = (await c.get("resources/notifications")).raise_for_status().json()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["kind"], "ACTUALLY_AVAILABLE")
        (
            await c.post("resources/notifications/" + notices[0]["id"] + "/read")
        ).raise_for_status()
        self.assertTrue((await c.get("resources/notifications")).json()[0]["is_read"])
        policy = (
            (
                await c.post(
                    "agent/resource-guard/sync",
                    json={"status": {}, "events": []},
                    headers=h,
                )
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(policy["policy"]["mode"], "DISABLED")

    @unittest.skipUnless(
        os.getenv("AIOPS_TEST_REDIS"), "use tests/platform_containers.py"
    )
    async def test_real_redis(self):
        import asyncio
        from dataclasses import replace

        from app.config import Settings
        from app.platform.resources import pool, stream
        from app.redis_support import ChatRateLimiter

        limiter = ChatRateLimiter(replace(Settings.from_env(), chat_rate_per_minute=2))
        self.addAsyncCleanup(limiter.close)
        result = await asyncio.gather(
            *(limiter.check(self.admin) for _ in range(10)), return_exceptions=True
        )
        self.assertEqual(result.count(None), 2)
        self.assertTrue(
            all(
                error.status_code == 429 and int(error.headers["Retry-After"]) >= 1
                for error in result
                if error
            )
        )
        sid, h = await self.enroll()
        body = {
            "cpuPercent": 59,
            "memoryTotalBytes": 100,
            "memoryUsedBytes": 20,
            "diskUsedBytes": 10,
            "diskTotalBytes": 20,
        }
        (
            await self.client.post("agent/metrics", json=body, headers=h)
        ).raise_for_status()
        url = f"servers/{sid}/metrics/latest"
        first = (await self.client.get(url)).json()
        count = pool.hits
        self.assertEqual(first, (await self.client.get(url)).json())
        self.assertEqual(pool.hits, count + 1)
        (
            await self.client.post(
                "agent/metrics", json=body | {"cpuPercent": 33}, headers=h
            )
        ).raise_for_status()
        self.assertEqual((await self.client.get(url)).json()["cpuPercent"], 33)
        response = await stream(self.admin["headers"]["Authorization"])
        events = response.body_iterator
        self.assertIn("refresh", await anext(events))
        await anext(events)
        await pool.call("publish", pool.prefix + f"user:{self.admin['id']}", "refresh")
        async with asyncio.timeout(5):
            while "notifications_changed" not in await anext(events):
                await asyncio.sleep(0.01)
        await events.aclose()

    async def test_benchmark(self):
        import math
        import statistics
        import time

        sid, _ = await self.enroll()
        values = []
        for _ in range(30):
            start = time.perf_counter()
            result = await self.client.get(f"servers/{sid}")
            self.assertEqual(result.raise_for_status().json()["id"], sid)
            values.append((time.perf_counter() - start) * 1000)
        print(
            f"ASGI + MySQL server detail n=30 median={statistics.median(values):.2f}ms p95={sorted(values)[math.ceil(0.95 * len(values)) - 1]:.2f}ms"
        )

"""In-process service facade. Each concurrent tool gets an independent transaction."""

from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from . import monitor, sessions
from .security import transaction


class LocalPlatform:
    def __init__(self, backend_url=None, token=None, timeout=None, *, worker_user=None):
        self.token = token
        self.worker_user = worker_user
        self.closed = False

    async def close(self):
        self.token = None
        self.worker_user = None
        self.closed = True

    def server_now(self):
        return datetime.now(UTC)

    async def call(self, action, *args, **kwargs):
        if self.closed:
            raise RuntimeError("Service scope closed")
        try:
            async with transaction(self.token, worker_user=self.worker_user) as db:
                return jsonable_encoder(await action(db, *args, **kwargs))
        except HTTPException as exc:
            # Preserve the tool error contract without a network request.
            request = httpx.Request("GET", "local://platform")
            response = httpx.Response(
                exc.status_code, request=request, json={"detail": exc.detail}
            )
            raise httpx.HTTPStatusError(
                str(exc.detail), request=request, response=response
            ) from exc

    async def get_current_user(self):
        from .security import me

        return await self.call(me)

    async def begin_chat_turn(self, session_id, request_id, question):
        return await self.call(
            sessions.start, str(session_id), str(request_id), question
        )

    async def finish_chat_turn(
        self, session_id, request_id, status, answer=None, metadata=None, lease=None
    ):
        return await self.call(
            sessions.finish,
            str(session_id),
            str(request_id),
            sessions.Finish(
                lease=lease, status=status, answer=answer, metadata=metadata
            ),
        )

    async def get_cluster_overview(self):
        from .compat import summary

        async def overview(db):
            return await summary((await db.workspace())["id"], db)

        return await self.call(overview)

    async def get_server_list(self):
        return await self.call(monitor.servers)

    async def get_server(self, server_id):
        async def fetch(db):
            return await monitor.single(server_id, db)

        return await self.call(fetch)

    get_server_overview = get_server
    get_server_snapshot = get_server

    async def get_server_latest_metrics(self, server_id):
        async def fetch(db):
            return await monitor.latest(server_id, db)

        return await self.call(fetch)

    async def get_server_metric_history(
        self, server_id, metric_name, start_time, end_time
    ):
        if metric_name not in {"cpu", "memory", "disk"}:
            raise ValueError("Unsupported metric")
        return await self.call(monitor.history, server_id, start_time, end_time, 1440)

    async def get_server_gpus(self, server_id):
        return await self.call(monitor.devices, server_id, "list")

    async def get_server_gpu_overview(self, server_id):
        return await self.call(monitor.devices, server_id, "overview")

    async def get_gpu_latest(self, server_id, gpu_id):
        return await self.call(monitor.devices, server_id, "latest", gpu_id)

    async def get_gpu_history(self, server_id, gpu_id, start_time, end_time):
        return await self.call(
            monitor.history, server_id, start_time, end_time, 1440, gpu_id
        )

    async def get_gpu_processes(self, server_id):
        return await self.call(monitor.devices, server_id, "processes")

    async def get_gpu_process(self, server_id, gpu_id):
        return [
            row
            for row in await self.get_gpu_processes(server_id)
            if row["gpuIndex"] == gpu_id
        ]

    def chat_workflow(self, agent, llm, turn, user, resources, settings):
        from ..agents.incident_graph import IncidentGraph
        from ..agents.main_graph import Workflow
        from .saver import AsyncMySQLSaver, Lease

        saver = None
        if turn.lease:
            saver = AsyncMySQLSaver(
                Lease(
                    user["id"],
                    str(turn.payload.session_id),
                    turn.lease,
                    request=str(turn.payload.request_id),
                )
            )
        incident = IncidentGraph(self, llm, *resources.get(settings), embedded=True)
        return Workflow(agent, incident, saver)

    async def invoke(self, action, *args, **kwargs):
        async def run(db):
            return await action(*args, db=db, **kwargs)

        return await self.call(run)

    async def list_knowledge_bases(self):
        from .knowledge import bases

        return await self.call(bases)

    async def get_knowledge_base(self, kb):
        from .knowledge import own

        return await self.call(own, kb)

    async def list_knowledge_documents(self, kb):
        from .knowledge import documents

        return await self.invoke(documents, kb)

    async def get_knowledge_document(self, kb, doc):
        from .knowledge import document

        return await self.call(document, kb, doc)

    async def register_knowledge_document(self, kb, body, key):
        from .knowledge import Document, rag_key, register

        rag_key(key)
        return await self.invoke(register, kb, Document(**body))

    async def prepare_knowledge_reindex(self, kb, doc, key):
        from .knowledge import rag_key, reindex

        rag_key(key)
        return await self.invoke(reindex, kb, doc)

    async def set_knowledge_status(self, doc, body, key):
        from .knowledge import Index, index, rag_key

        rag_key(key)
        return await self.invoke(index, doc, Index(**body))

    async def mark_knowledge_document_deleting(self, kb, doc):
        from .knowledge import delete_doc

        return await self.invoke(delete_doc, kb, doc)

    async def mark_knowledge_base_deleting(self, kb):
        from .knowledge import delete_base

        return await self.invoke(delete_base, kb)

    async def purge_knowledge_document(self, doc, key):
        from .knowledge import purge_doc, rag_key

        rag_key(key)
        return await self.invoke(purge_doc, doc)

    async def purge_knowledge_base(self, kb, key):
        from .knowledge import purge_base, rag_key

        rag_key(key)
        return await self.invoke(purge_base, kb)

    async def get_memory_task(self, task_id, lease, service_key):
        from .memory import task

        return await self.invoke(task, task_id, lease, service_key)

    async def get_user_memory(self, memory_id):
        from .memory import memory

        return await self.invoke(memory, memory_id)

    async def get_private_memories(self):
        from .memory import listing

        return await self.call(listing)

    async def verify_user_memories(self, references):
        from .memory import Verify, verify

        return await self.invoke(verify, Verify(references=references))

    async def get_incident_cases(self, server_id, verified=True):
        from .memory import read_cases

        return await self.call(read_cases, server_id, verified)

    async def get_incident_case(self, server_id, case_id):
        from .memory import case

        return await self.invoke(case, server_id, case_id)

    async def get_active_workloads(self, server_id):
        from .workloads import listing

        return await self.invoke(listing, server_id)

    async def get_resource_presets(self, server_id):
        from .workloads import presets

        return await self.invoke(presets, server_id)

    async def analyze_active_workload(
        self, server_id, run_id=None, snapshot_id=None, pid=None
    ):
        from .workloads import analyze

        return await self.invoke(analyze, server_id, run_id, snapshot_id, pid)

    async def get_workload_profile(self, server_id, run_id):
        from .workloads import profile

        return await self.invoke(profile, server_id, run_id)

    async def estimate_available_capacity(
        self, server_id, gpu_index=0, vram_mb=0, ram_mb=0, run_id=None
    ):
        from .training import capacity

        return await self.invoke(
            capacity, server_id, gpu_index, vram_mb, ram_mb, run_id
        )

    async def predict_workload_completion(self, server_id, run_id):
        from .workloads import prediction

        return await self.invoke(prediction, server_id, run_id)

    async def get_training_jobs(self, server_id):
        from .training import jobs

        return await self.invoke(jobs, server_id)

    async def get_training_analysis(self, server_id, job_id):
        from .training import analysis

        return await self.invoke(analysis, server_id, job_id)

    async def runtime_contention(self, server_id):
        from .workloads import contention

        return await self.invoke(contention, server_id)

    async def get_resource_guard_status(self, server_id):
        from .resources import guard

        return await self.invoke(guard, server_id)

    async def request_resource_relief(self, server_id):
        from .resources import check

        return await self.invoke(check, server_id)

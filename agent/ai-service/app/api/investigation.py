import asyncio
import logging
import secrets
from contextlib import AsyncExitStack
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, ConfigDict
from uuid import UUID
import httpx
from .chat import auth_scheme, get_settings
from .knowledge import resources
from ..agents.incident_graph import IncidentGraph
from ..agents.checkpoint import CheckpointUnavailable

router = APIRouter(prefix="/api/internal", tags=["受控事件调查"])


class InvestigationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: int | None = Field(default=None,gt=0)
    lease: str | None = Field(default=None,max_length=64)
    run_id: UUID | None = None
    incident_id: int = Field(gt=0)
    server_id: int = Field(gt=0)
    question: str = Field(min_length=1, max_length=2400)
    alert_evidence: list[dict] = Field(default_factory=list, max_length=20)


@router.post("/investigate")
async def investigate(
    payload: InvestigationRequest,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(auth_scheme),
    service_key: str | None = Header(default=None, alias="X-AI-Service-Key"),
):
    settings = get_settings(request)
    if len(settings.ai_service_key) < 32 or not secrets.compare_digest(
        service_key or "", settings.ai_service_key
    ):
        raise HTTPException(403, "需要独立的调查服务凭据")
    if credentials is None:
        raise HTTPException(401, "需要发起调查的用户身份")
    async with AsyncExitStack() as stack:
        platform = request.app.state.platform_factory(
            settings.backend_url, credentials.credentials, settings.backend_timeout
        )
        stack.push_async_callback(platform.close)
        try:
            from ..telemetry import identify
            user = await platform.get_current_user()
            identify(userId=user.get('id'), incidentId=payload.incident_id, taskId=payload.task_id,
                     runId=payload.task_id, threadId=payload.task_id)
            # 对固定目标先核权；服务密钥不能代替用户的服务器访问权限。
            await platform.get_server(payload.server_id)
            settings.require_llm()
            if hasattr(platform,"chat_workflow"):
                if not payload.task_id or not payload.lease:
                    raise HTTPException(400,"需要有效的调查任务租约")
                from ..platform.db import engine,Repository
                from ..platform.saver import Lease
                from ..workers.investigation import execute
                async with engine().connect() as c:
                    row=await Repository(c).require("""SELECT r.lease_generation FROM ops_investigation_run r JOIN ops_incident i ON r.incident_id=i.id
                    WHERE r.id=:r AND i.id=:i AND i.server_id=:s AND r.requested_by=:u AND r.lease_token=:t AND r.status='RUNNING'
                    AND r.lease_until>UTC_TIMESTAMP(6)""",r=payload.task_id,i=payload.incident_id,s=payload.server_id,u=user['id'],t=payload.lease)
                lease=Lease(user["id"],str(payload.task_id),payload.lease,row["lease_generation"])
                client=request.app.state.llm_factory(settings.llm_model,settings.llm_base_url,settings.llm_api_key,settings.llm_timeout)
                stack.push_async_callback(client.close)
                return await asyncio.wait_for(execute(lease,platform,client,request.app.state.rag_resources,settings),settings.investigation_seconds+5)
            llm = request.app.state.llm_factory(
                settings.llm_model,
                settings.llm_base_url,
                settings.llm_api_key,
                settings.llm_timeout,
            )
            stack.push_async_callback(llm.close)
            embedding, store = resources(request, settings)
            async def progress(value):
                if payload.task_id and payload.lease:
                    response=await platform.client.post(f"api/investigation-tasks/{payload.task_id}/progress",
                        json=value,headers={"X-AI-Service-Key":service_key,"X-Investigation-Lease":payload.lease})
                    response.raise_for_status()
            from ..telemetry import enabled
            from ..agents.checkpoint import PlatformSaver
            saver = None
            if enabled('AIOPS_CHECKPOINT_ENABLED') and payload.task_id and payload.lease:
                saver = PlatformSaver(platform,payload.task_id,payload.lease,service_key)
            report = await asyncio.wait_for(
                IncidentGraph(platform, llm, embedding, store,
                    max_rounds=settings.investigation_rounds,max_calls=settings.investigation_calls,
                    seconds=settings.investigation_seconds,progress=progress,checkpointer=saver,thread_id=payload.task_id).run(
                    payload.incident_id,
                    payload.server_id,
                    payload.question,
                    payload.alert_evidence,
                    str(payload.run_id) if payload.run_id else None,
                ),
                timeout=settings.investigation_seconds+5,
            )
            from ..telemetry import current
            if current():
                report['executionTrace'] = current().snapshot()
            return report
        except HTTPException:
            raise
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                exc.response.status_code
                if exc.response.status_code in (401, 403, 404, 409)
                else 502,
                "平台拒绝调查请求或依赖异常",
            ) from exc
        except CheckpointUnavailable as exc:
            raise HTTPException(503,'调查节点存储暂不可用，等待恢复') from exc
        except TimeoutError as exc:
            raise HTTPException(504, "调查超时") from exc
        except Exception as exc:
            logging.getLogger(__name__).warning("Investigation failed incident=%s server=%s type=%s",
                payload.incident_id,payload.server_id,type(exc).__name__)
            raise HTTPException(
                502, "调查未完成，请检查模型配置、监控证据和检索服务"
            ) from exc

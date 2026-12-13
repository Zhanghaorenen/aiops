import asyncio
import json
import logging
from contextlib import AsyncExitStack
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import APIError, APITimeoutError

from ..agents.graph_agent import GraphAgent
from ..agents.session_turn import session_turn
from ..rag.incident_memory import IncidentMemorySearch
from ..agents.diagnosis_agent import ToolRoundLimitError
from ..client.platform_client import PlatformProtocolError
from ..config import Settings
from ..telemetry import identify, current
from ..llm.client import ModelResponseError
from ..schemas.chat import ChatRequest, ChatResponse
from ..tools.server_manager import ServerManager
from ..tools.server_tool import ServerTool
from ..tools.gpu_manager import GPUManager
from ..tools.gpu_tool import GpuTool
from ..memory.recall import UserMemoryRecall

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["AI 对话"])
auth_scheme = HTTPBearer(auto_error=False)


def build_agent(llm,server_tools,gpu_tools,max_rounds,*,settings,platform,**kwargs):
    if settings.multi_agent_enabled:
        from ..agents.multi_agent.supervisor import MultiAgentSupervisor
        return MultiAgentSupervisor(llm,server_tools,gpu_tools,max_rounds,platform=platform,
            chat_timeout=settings.chat_timeout,**kwargs)
    return GraphAgent(llm,server_tools,gpu_tools,max_rounds,**kwargs)

def get_limiter(request, settings):
    from ..redis_support import ChatRateLimiter
    if request.app.state.chat_limiter is None:
        request.app.state.chat_limiter = ChatRateLimiter(settings)
    return request.app.state.chat_limiter


@router.get('/ai/redis/status')
async def redis_status(request: Request,
                       credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth_scheme)]):
    if credentials is None:
        raise HTTPException(401, '需要用户登录凭证')
    settings = get_settings(request)
    platform = request.app.state.platform_factory(settings.backend_url, credentials.credentials, settings.backend_timeout)
    try:
        await platform.get_current_user()
        return await get_limiter(request, settings).stats()
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, '用户凭证无效') from exc
    except (httpx.RequestError, PlatformProtocolError) as exc:
        raise HTTPException(502, '无法验证用户身份') from exc
    finally:
        await platform.close()


def get_settings(request: Request) -> Settings:
    try:
        return request.app.state.settings or Settings.from_env()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/chat", response_model=ChatResponse)
async def chat(payload: ChatRequest, request: Request,
               credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth_scheme)]):
    if credentials is None:
        raise HTTPException(status_code=401, detail="需要用户登录凭证", headers={"WWW-Authenticate": "Bearer"})
    settings = get_settings(request)
    async with AsyncExitStack() as stack:
        platform = request.app.state.platform_factory(settings.backend_url, credentials.credentials, settings.backend_timeout)
        stack.push_async_callback(platform.close)
        try:
            user = await platform.get_current_user()
            identify(userId=user.get('id'), threadId=payload.session_id)
            await get_limiter(request, settings).check(user)
            try:
                settings.require_llm()
            except ValueError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            llm = request.app.state.llm_factory(settings.llm_model, settings.llm_base_url,
                                               settings.llm_api_key, settings.llm_timeout)
            stack.push_async_callback(llm.close)
            from .knowledge import rag_tool
            agent = build_agent(
                llm,
                ServerTool(ServerManager(platform), IncidentMemorySearch(platform, settings, request.app.state.rag_resources).search),
                GpuTool(GPUManager(platform)),
                settings.max_rounds, settings=settings,platform=platform,rag_tools=rag_tool(platform,settings,request.app.state.rag_resources),
                memory_recall=UserMemoryRecall(platform,settings,request.app.state.rag_resources,verified_user=user),
            )
            async with session_turn(platform, payload) as turn:
                if turn.replay is not None:
                    return ChatResponse(answer=turn.replay)
                if hasattr(platform,"chat_workflow"):
                    agent=platform.chat_workflow(agent,llm,turn,user,request.app.state.rag_resources,settings)
                answer = await asyncio.wait_for(agent.answer(payload.question, turn.history), timeout=settings.chat_timeout)
                await turn.complete(answer)
                return ChatResponse(answer=answer)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in (401, 403, 404, 409):
                raise HTTPException(status_code=status, detail="用户凭证无效、已过期或无权访问") from exc
            raise HTTPException(status_code=502, detail="平台服务响应异常") from exc
        except (httpx.TimeoutException, APITimeoutError, TimeoutError) as exc:
            raise HTTPException(status_code=504, detail="查询或模型响应超时，请稍后重试") from exc
        except httpx.RequestError as exc:
            raise HTTPException(status_code=502, detail="无法连接平台服务") from exc
        except ToolRoundLimitError as exc:
            raise HTTPException(status_code=508, detail=str(exc)) from exc
        except (APIError, ModelResponseError, PlatformProtocolError) as exc:
            logger.warning("Chat dependency failed (%s)", type(exc).__name__)
            raise HTTPException(status_code=502, detail="模型或平台响应异常，请稍后重试") from exc


def execution_step(event: dict):
    """Store only public progress fields, never tool arguments or model drafts."""
    kind = event.get("type")
    if kind == "plan":
        return {"type": kind, "execution_mode": event["execution_mode"],
                "clarification": bool(event.get("clarification")),
                "tasks": [{"agent": task["agent"], "objective": task["objective"][:240]}
                          for task in event["tasks"]]}
    if kind in ("planning", "synthesis"):
        return {"type": kind}
    if kind in ("agent_start", "agent_result", "tool_start", "tool_end") and event.get("agent"):
        return {key: event[key] for key in
                ("type", "agent", "status", "name", "ok", "tool_calls", "elapsed_ms") if key in event}
    return None


def _sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False, separators=(',', ':'))}\n\n"


@router.post("/chat/stream")
async def chat_stream(payload: ChatRequest, request: Request,
                      credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth_scheme)]):
    if credentials is None:
        raise HTTPException(status_code=401, detail="需要用户登录凭证",
                            headers={"WWW-Authenticate": "Bearer"})
    settings = get_settings(request)
    # Complete identity validation and limiting BEFORE sending HTTP 200 / SSE headers.
    preflight = request.app.state.platform_factory(settings.backend_url, credentials.credentials, settings.backend_timeout)
    try:
        user = await preflight.get_current_user()
        identify(userId=user.get('id'), threadId=payload.session_id)
        await get_limiter(request, settings).check(user)
    except httpx.HTTPStatusError as exc:
        raise HTTPException(exc.response.status_code, '用户凭证无效或无权访问') from exc
    except (httpx.RequestError, PlatformProtocolError) as exc:
        raise HTTPException(502, '无法验证用户身份') from exc
    finally:
        await preflight.close()
    try:
        settings.require_llm()
    except ValueError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    async def event_stream():
        async with AsyncExitStack() as stack:
            platform = request.app.state.platform_factory(
                settings.backend_url, credentials.credentials, settings.backend_timeout
            )
            stack.push_async_callback(platform.close)
            try:
                stream_user=await platform.get_current_user()
                llm = request.app.state.llm_factory(
                    settings.llm_model, settings.llm_base_url,
                    settings.llm_api_key, settings.llm_timeout,
                )
                stack.push_async_callback(llm.close)
                from .knowledge import rag_tool
                agent = build_agent(
                    llm, ServerTool(ServerManager(platform), IncidentMemorySearch(platform, settings, request.app.state.rag_resources).search),
                    GpuTool(GPUManager(platform)), settings.max_rounds, settings=settings,platform=platform,rag_tools=rag_tool(platform,settings,request.app.state.rag_resources),
                    memory_recall=UserMemoryRecall(platform,settings,request.app.state.rag_resources,verified_user=stream_user),
                )
                import anyio
                async with session_turn(platform, payload) as turn:
                    if turn.replay is not None:
                        yield _sse({"type": "token", "text": turn.replay})
                    else:
                        answer, sources, resource_results = '', [], []
                        execution = []
                        if hasattr(platform,"chat_workflow"):
                            agent=platform.chat_workflow(agent,llm,turn,stream_user,request.app.state.rag_resources,settings)
                        with anyio.fail_after(settings.chat_timeout):
                            async for event in agent.astream(payload.question, turn.history):
                                if event.get('type') == 'token':
                                    answer += event.get('text', '')
                                elif event.get('type') == 'sources':
                                    sources.extend(event.get('results', []))
                                elif event.get('type') == 'resource_result':
                                    resource_results.append({'name': event['name'], 'data': event['data']})
                                elif event.get('type') == 'answer':
                                    answer = event.get('text', answer)
                                step = execution_step(event)
                                if step is not None:
                                    execution.append(step)
                                yield _sse(event)
                        await turn.complete(answer, sources, resource_results, execution)
                    yield _sse({"type": "done", **({'trace_id': current().trace_id} if current() else {})})
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                message = ("用户登录凭证无效或已过期" if status == 401 else
                           "没有权限访问该服务器" if status == 403 else "平台服务响应异常")
                yield _sse({"type": "error", "status": status, "message": message})
            except (httpx.TimeoutException, APITimeoutError, TimeoutError):
                yield _sse({"type": "error", "status": 504, "message": "查询或模型响应超时"})
            except httpx.RequestError:
                yield _sse({"type": "error", "status": 502, "message": "无法连接平台服务"})
            except ToolRoundLimitError as exc:
                yield _sse({"type": "error", "status": 508, "message": str(exc)})
            except (APIError, ModelResponseError, PlatformProtocolError) as exc:
                logger.warning("Streaming chat failed (%s)", type(exc).__name__)
                yield _sse({"type": "error", "status": 502, "message": "模型或平台响应异常"})
            except Exception as exc:
                logger.warning("Streaming chat failed (%s)", type(exc).__name__)
                yield _sse({"type": "error", "status": 500, "message": "智能体执行失败"})

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

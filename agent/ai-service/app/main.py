from fastapi import FastAPI
from contextlib import asynccontextmanager
from .rag.resources import RagResources
from fastapi.middleware.cors import CORSMiddleware

from .api.chat import router as chat_router
from .client.platform_client import PlatformClient
from .config import Settings
from .llm.client import LLMClient


def create_app(settings: Settings | None = None, platform_factory=PlatformClient,
               llm_factory=LLMClient) -> FastAPI:
    manager = RagResources()
    @asynccontextmanager
    async def lifespan(app):
        if settings is None and app.state.platform_factory is PlatformClient:
            raise RuntimeError("AIOPS_DATABASE_URL is required to start the unified FastAPI backend")
        try:
            yield
        finally:
            try:
                if getattr(app.state, "database", None) is not None:
                    await app.state.platform_cache.close()
                    await app.state.database.dispose()
                await manager.close()
            finally:
                if application.state.chat_limiter is not None:
                    await application.state.chat_limiter.close()

    application = FastAPI(lifespan=lifespan, title="AIOps", version="0.1.0", description="Monitoring, training and AI diagnostics")
    application.state.rag_resources = manager
    application.state.settings = settings
    application.state.platform_factory = platform_factory
    application.state.llm_factory = llm_factory
    application.state.chat_limiter = None
    import os
    if os.getenv("AIOPS_DATABASE_URL"):
        from .platform import install
        install(application)
    origin = os.getenv("AIOPS_WEB_ALLOWED_ORIGIN", "http://localhost:5173")
    application.add_middleware(CORSMiddleware, allow_origins=[origin], allow_methods=["GET", "POST", "DELETE", "PUT", "PATCH"],
                               allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Trace-ID"], expose_headers=["Retry-After", "X-Trace-ID"])
    from .telemetry import TraceMiddleware
    application.add_middleware(TraceMiddleware)
    application.include_router(chat_router)
    from .api.chat_memory import router as chat_memory_router
    application.include_router(chat_memory_router)
    from .api.knowledge import router as knowledge_router
    application.include_router(knowledge_router)
    from .api.investigation import router as investigation_router
    application.include_router(investigation_router)

    @application.get("/api/ai/health")
    def health():
        try:
            configuration = settings or Settings.from_env()
            return {"status": "UP", "service": "aiops-ai-service", "llmConfigured": configuration.llm_configured}
        except ValueError:
            return {"status": "DEGRADED", "service": "aiops-ai-service", "llmConfigured": False}

    return application


app = create_app()

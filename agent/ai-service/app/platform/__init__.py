from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError


def install(app):
    from ..client.platform_client import PlatformClient
    from . import security
    from .db import engine
    from .local import LocalPlatform

    if app.state.platform_factory is PlatformClient:
        app.state.platform_factory = LocalPlatform
    security.key()
    app.state.database = engine()
    app.include_router(security.router)
    from . import monitor

    app.include_router(monitor.router)
    from . import incidents, sessions

    app.include_router(incidents.router)
    app.include_router(sessions.router)
    from . import knowledge, memory

    app.include_router(knowledge.router)
    app.include_router(memory.router)
    from . import alerts

    app.include_router(alerts.router)
    from . import training, workloads

    app.include_router(training.router)
    app.include_router(workloads.router)
    from . import resources

    app.include_router(resources.router)
    from . import traces

    app.include_router(traces.router)
    from . import compat

    app.include_router(compat.router)
    app.state.platform_cache = resources.pool

    @app.exception_handler(IntegrityError)
    async def conflict(request, exc):
        return JSONResponse({"detail": "记录冲突或关联对象不可用"}, 409)

    @app.get("/api/health")
    async def health():
        async with engine().connect() as c:
            await c.exec_driver_sql("SELECT thread_id FROM ai_graph_thread LIMIT 0")
        return {"status": "UP"}

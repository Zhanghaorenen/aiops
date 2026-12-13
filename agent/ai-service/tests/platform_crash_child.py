"""Terminated subprocess only. Model boundary is controlled, DB and graphs are real."""

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
from app.config import Settings
from app.main import create_app
from app.platform.db import engine
from app.platform.local import LocalPlatform
from app.workers import investigation


class Model:
    model = "contract"

    def __init__(self, *args):
        self.closed = False

    async def chat(self, *args, **kwargs):
        if os.environ.get("AIOPS_CRASH_AT_MODEL"):
            # The node immediately before this model call must already be durable.
            os._exit(79)
        if kwargs.get("json_mode"):
            return SimpleNamespace(
                content='{"possible_causes":[],"missing_evidence":["unknown"],"suggested_steps":["inspect"],"sufficient":true}'
            )
        return SimpleNamespace(content="resumed", tool_calls=[])

    async def stream_chat(self, **kwargs):
        yield {"type": "token", "text": "resumed"}

    async def close(self):
        self.closed = True


async def main(data):
    async with engine().connect() as c:
        info = (await c.exec_driver_sql("SELECT @@datadir,DATABASE()")).first()
        if (
            not Path(info[0]).samefile(os.environ["AIOPS_TEST_DATADIR"])
            or info[1] != "migration_test"
        ):
            raise RuntimeError("Temporary instance required")
    settings = Settings.from_env()
    if data["kind"] == "chat":
        app = create_app(settings, llm_factory=Model)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            r = await client.post(
                "/api/chat", headers=data["headers"], json=data["body"]
            )
            r.raise_for_status()
            assert r.json()["answer"] == "resumed"
    else:
        lease = await investigation.claim("subprocess")
        assert lease.key == str(data["run"])
        platform = LocalPlatform(worker_user=lease.uid)
        report = await investigation.execute(
            lease,
            platform,
            Model(),
            SimpleNamespace(get=lambda _: (None, None)),
            settings,
        )
        await investigation.commit(lease, report)
    await engine().dispose()


if __name__ == "__main__":
    asyncio.run(main(json.loads(sys.stdin.read())))

"""One independently deployable scheduler per process."""

import argparse
import asyncio
import logging
import os
from functools import partial

from ..platform import alerts, resources, training
from ..platform.db import Repository, engine
from . import investigation, memory


async def cleanup():
    days = int(os.getenv("AIOPS_CHECKPOINT_RETENTION_DAYS", "0"))
    async with engine().begin() as c:
        db = Repository(c)
        await db.run(
            "DELETE FROM ai_token_revocation WHERE expires_at<UTC_TIMESTAMP(6) LIMIT 500"
        )
        if days > 0:
            # Only terminal threads in the new storage. Original snapshots and business records stay intact.
            await db.run(
                """DELETE FROM ai_graph_thread WHERE status IN ('SUCCEEDED','COMPLETED','FAILED','CANCELLED')
               AND updated_at<TIMESTAMPADD(DAY,-:days,UTC_TIMESTAMP(6)) LIMIT 50""",
                days=days,
            )


TASKS = {
    "investigation": (investigation.once, 2),
    "alert": (alerts.run_rules, 15),
    "policy": (alerts.run_policies, 30),
    "memory": (memory.once, 10),
    "memory-index": (partial(memory.once, True), 5),
    "training": (training.maintain, 20),
    "resource": (resources.run, 10),
    "checkpoint-cleanup": (cleanup, 3600),
}


async def run(name, once=False):
    action, delay = TASKS[name]
    try:
        while True:
            try:
                busy = await action()
            except Exception as exc:
                if once:
                    raise
                logging.getLogger(__name__).error(
                    "Worker %s failed (%s)", name, type(exc).__name__
                )
                busy = False
            if once:
                break
            await asyncio.sleep(0.1 if busy else delay)
    finally:
        await resources.pool.close()
        await engine().dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("worker", choices=TASKS)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.worker, args.once))

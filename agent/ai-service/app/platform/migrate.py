"""Guarded hand-off from Flyway. Read-only unless --stamp/--import-legacy is explicit."""

import argparse
import asyncio
import json
from pathlib import Path

from alembic import command
from alembic.config import Config

from .db import Repository, engine
from .saver import import_legacy

MANIFEST = Path(__file__).with_name("baseline.json")


async def schema(db):
    result = {}
    for name, sql in {
        "columns": "SELECT table_name t,column_name k,column_type v,is_nullable n,extra e FROM information_schema.columns WHERE table_schema=DATABASE()",
        "keys": "SELECT table_name t,column_name k,referenced_table_name v,referenced_column_name n FROM information_schema.key_column_usage WHERE table_schema=DATABASE() AND referenced_table_name IS NOT NULL",
        "indexes": "SELECT table_name t,index_name k,seq_in_index s,column_name v,non_unique n FROM information_schema.statistics WHERE table_schema=DATABASE()",
    }.items():
        rows = await db.all(sql)
        result[name] = sorted(
            [
                list(row.values())
                for row in rows
                if row["t"] not in ("flyway_schema_history", "alembic_version")
            ]
        )
    return result


async def verify(db):
    actual = await schema(db)
    baseline = json.loads(MANIFEST.read_text(encoding="utf8"))
    for section, required in baseline.items():
        missing = [row for row in required if row not in actual[section]]
        if missing:
            raise RuntimeError(f"Baseline mismatch: {section} {missing[:5]}")
    versions = await db.all(
        "SELECT version,success FROM flyway_schema_history WHERE type='SQL' ORDER BY installed_rank"
    )
    if not all(v["success"] for v in versions) or [
        int(v["version"]) for v in versions
    ] != [i for i in range(1, 23) if i != 18]:
        raise RuntimeError("Unexpected Flyway history. Inspect manually before stamp.")
    if any(
        r[0].startswith("ai_graph_")
        or r[:2] == ["ops_investigation_run", "lease_generation"]
        for r in actual["columns"]
    ):
        raise RuntimeError("Detected v23 objects. Refusing to stamp again.")


async def run(legacy=False):
    try:
        async with engine().begin() as c:
            db = Repository(c)
            if not legacy:
                await verify(db)
                return
            if not await db.one(
                "SELECT version_num FROM alembic_version WHERE version_num='v23'"
            ):
                raise RuntimeError("Upgrade before legacy import")
            ids = await db.all("SELECT DISTINCT run_id FROM ops_graph_checkpoint")
        for row in ids:
            async with engine().begin() as c:
                await import_legacy(Repository(c), row["run_id"])
    finally:
        await engine().dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--stamp", action="store_true")
    group.add_argument("--import-legacy", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(args.import_legacy))
    if args.stamp:
        command.stamp(
            Config(str(Path(__file__).resolve().parents[2] / "alembic.ini")), "v22"
        )

"""Construct a V22 database exclusively on the sandbox server and verify the hand-off."""

import asyncio
import os
import sys
from pathlib import Path

from app.platform.db import Repository, engine


async def main():
    async with engine().begin() as c:
        db = Repository(c)
        info = await db.require("SELECT @@datadir d,DATABASE() n")
        if (
            not Path(info["d"]).samefile(os.environ["AIOPS_TEST_DATADIR"])
            or info["n"] != "baseline_test"
        ):
            raise RuntimeError("Temporary instance required")
        if "verify" in sys.argv:
            row = await db.require("SELECT id FROM sys_user WHERE username='legacy'")
            assert row["id"] == 716
            return
        await db.run(
            "CREATE TABLE flyway_schema_history(installed_rank INT PRIMARY KEY,version VARCHAR(20),type VARCHAR(10),success BOOLEAN)"
        )
        for i in range(1, 23):
            if i != 18:
                await db.run(
                    "INSERT INTO flyway_schema_history VALUES(:v,:v,'SQL',1)", v=i
                )
        await db.run(
            "INSERT INTO sys_user(id,username,password_hash,status,created_at,updated_at) VALUES(716,'legacy','disabled','DISABLED',NOW(),NOW())"
        )
        await db.run("DELETE FROM alembic_version WHERE version_num='v22'")


if __name__ == "__main__":
    asyncio.run(main())

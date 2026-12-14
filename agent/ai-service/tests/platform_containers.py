"""No shared volumes. Only temporary containers with random loopback ports."""

import asyncio
import os
import secrets
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def docker(*args, env=None):
    return subprocess.check_output(
        ["docker", *args], text=True, env=env, timeout=60
    ).strip()


async def probe(env, redis_port, qdrant_port):
    import httpx
    from qdrant_client import AsyncQdrantClient, models
    from redis.asyncio import Redis

    redis = Redis(host="127.0.0.1", port=int(redis_port))
    endpoint = f"http://127.0.0.1:{qdrant_port}"
    async with httpx.AsyncClient(timeout=1, trust_env=False) as http:
        for _ in range(50):
            try:
                if (
                    await http.get(endpoint + "/readyz")
                ).status_code == 200 and await redis.ping():
                    break
            except (httpx.HTTPError, OSError):
                await asyncio.sleep(0.2)
        else:
            raise RuntimeError("Temporary infrastructure not ready")
    await redis.aclose()
    client = AsyncQdrantClient(
        url=endpoint, api_key=env["QDRANT__SERVICE__API_KEY"], check_compatibility=False
    )
    try:
        await client.create_collection(
            "migration_probe",
            vectors_config=models.VectorParams(size=2, distance=models.Distance.COSINE),
        )
        await client.upsert(
            "migration_probe",
            points=[
                models.PointStruct(id=i, vector=[1.0, 0.0], payload={"uid": i})
                for i in [1, 2]
            ],
        )
        hits = await client.query_points(
            "migration_probe",
            query=[1.0, 0.0],
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(key="uid", match=models.MatchValue(value=2))
                ]
            ),
        )
        if [h.id for h in hits.points] != [2]:
            raise RuntimeError("Qdrant filter mismatch")
    finally:
        await client.close()
    print("Temporary Redis and Qdrant filter probe OK", flush=True)


def main():
    env = dict(os.environ, QDRANT__SERVICE__API_KEY=secrets.token_hex(32))
    with ExitStack() as stack:
        ports = []
        for image, port, args in [
            ("redis:8.2-alpine", 6379, []),
            ("qdrant/qdrant:v1.13.6", 6333, ["-e", "QDRANT__SERVICE__API_KEY"]),
        ]:
            cid = docker(
                "run",
                "--pull=never",
                "--rm",
                "--detach",
                "--name",
                "migration-" + uuid4().hex[:12],
                "-p",
                f"127.0.0.1::{port}",
                *args,
                image,
                env=env,
            )
            stack.callback(docker, "stop", "--time", "3", cid)
            ports.append(docker("port", cid, str(port) + "/tcp").split(":")[-1])
        asyncio.run(probe(env, *ports))
        env.update(
            AIOPS_REDIS_HOST="127.0.0.1",
            AIOPS_REDIS_PORT=ports[0],
            AIOPS_REDIS_PASSWORD="",
            AIOPS_REDIS_DB="0",
            AIOPS_TEST_REDIS="true",
            AIOPS_TEST_REDIS_PORT=ports[0],
            AIOPS_TEST_REDIS_PASSWORD="",
            AIOPS_TEST_QDRANT_URL=f"http://127.0.0.1:{ports[1]}",
            AIOPS_TEST_QDRANT_KEY=env["QDRANT__SERVICE__API_KEY"],
            PYTHONPATH=os.pathsep.join([str(ROOT), str(ROOT / "tests")]),
            PYTHONUTF8="1",
        )
        env.pop("AIOPS_DATABASE_URL", None)
        subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "-v",
                "test_rag_components.RealQdrantTests",
                "test_redis_support.RealRedisRateTests",
            ],
            cwd=ROOT,
            env=env,
            check=True,
        )
        subprocess.run(
            [sys.executable, "tests/mysql_sandbox.py", "--baseline"],
            cwd=ROOT,
            env=env,
            check=True,
        )


if __name__ == "__main__":
    main()

"""Bind an ephemeral loopback socket and check the actual Uvicorn lifespan."""

import asyncio
import socket

import httpx
import uvicorn


async def main():
    from app.main import app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(20):
                while not server.started:
                    if task.done():
                        raise RuntimeError("Server exited during startup")
                    await asyncio.sleep(0.05)
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False
                ) as c:
                    assert (await c.get("/api/health")).raise_for_status().json()[
                        "status"
                    ] == "UP"
                    assert (await c.get("/api/auth/me")).status_code == 401
        finally:
            server.should_exit = True
            await task
        print(
            "Uvicorn loopback startup, DB health, authentication and shutdown OK",
            flush=True,
        )


if __name__ == "__main__":
    asyncio.run(main())

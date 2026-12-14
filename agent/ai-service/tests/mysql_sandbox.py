"""Run the platform suite against a new private MySQL process, never a configured DSN."""

import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main():
    binary = (
        shutil.which("mysqld")
        or r"D:\Program Files\MySQL\MySQL Server 8.0\bin\mysqld.exe"
    )
    with tempfile.TemporaryDirectory(prefix="aiops_mysql_") as tmp:
        home = Path(tmp)
        data = home / "db"
        args = [binary, "--no-defaults", f"--datadir={data}"]
        if os.name != "nt":
            args.extend([f"--socket={home / 'mysql.sock'}", f"--pid-file={home / 'mysql.pid'}",
                         "--secure-file-priv=NULL"])
        subprocess.run([*args, "--initialize-insecure"], check=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        password = secrets.token_hex(24)
        init = home / "init.sql"
        init.write_text(
            f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}';\nCREATE DATABASE migration_test;\nCREATE DATABASE baseline_test;\n"
        )
        proc = subprocess.Popen(
            [
                *args,
                "--bind-address=127.0.0.1",
                "--mysqlx=OFF",
                f"--port={port}",
                f"--init-file={init}",
                "--console",
            ],
            stdout=subprocess.DEVNULL,
        )
        try:
            for _ in range(120):
                if proc.poll() is not None:
                    raise RuntimeError("mysqld exited")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                raise TimeoutError("test mysql")
            dsn = f"mysql+asyncmy://root:{password}@127.0.0.1:{port}/migration_test"
            env = dict(
                os.environ,
                AIOPS_REDIS_ENABLED=os.getenv("AIOPS_TEST_REDIS", "false"),
                AIOPS_DATABASE_URL=dsn,
                # Empty-queue worker startup validates settings. No external model or keys in this test.
                AIOPS_LLM_BASE_URL="http://127.0.0.1:1/v1",
                AIOPS_LLM_MODEL="isolated-no-provider",
                AIOPS_LLM_API_KEY=secrets.token_hex(16),
                AIOPS_JWT_SECRET=secrets.token_hex(32),
                AIOPS_TEST_DATADIR=str(data),
                PYTHONUTF8="1",
                PYTHONPATH=str(ROOT),
            )

            def run(*cmd):
                subprocess.run([sys.executable, *cmd], env=env, cwd=ROOT, check=True)

            import asyncio

            async def verify(shutdown=False):
                import asyncmy

                c = await asyncmy.connect(
                    host="127.0.0.1", port=port, user="root", password=password
                )
                try:
                    q = c.cursor()
                    await q.execute("SELECT @@datadir")
                    if not Path((await q.fetchone())[0]).samefile(data):
                        raise RuntimeError("not the temporary mysql instance")
                    if shutdown:
                        await q.execute("SHUTDOWN")
                finally:
                    c.close()

            asyncio.run(verify())
            if "--baseline" in sys.argv:
                env["AIOPS_DATABASE_URL"] = dsn.replace(
                    "/migration_test", "/baseline_test"
                )
                run("-m", "alembic", "upgrade", "v22")
                run("tests/legacy_sandbox.py")
                run("-m", "app.platform.migrate", "--stamp")
                run("-m", "alembic", "upgrade", "head")
                run("tests/legacy_sandbox.py", "verify")
                print("V22 hand-off and primary key preservation OK", flush=True)
                env["AIOPS_DATABASE_URL"] = dsn
            run("-m", "alembic", "upgrade", "head")
            run("-m", "alembic", "current")
            run("tests/platform_startup.py")
            for worker in (
                "alert",
                "policy",
                "investigation",
                "training",
                "resource",
                "checkpoint-cleanup",
                "memory",
                "memory-index",
            ):
                run("-m", "app.workers.runner", worker, "--once")
            print("All eight worker entry points OK (empty queues)", flush=True)
            run(
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
                "-p",
                "test_platform*.py",
                "-v",
            )
        finally:
            if proc.poll() is None and "verify" in locals():
                asyncio.run(verify(True))
            proc.wait(20)


if __name__ == "__main__":
    main()

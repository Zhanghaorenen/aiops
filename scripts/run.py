"""读取本地 .env，在当前终端启动一个开发服务，不修改系统环境。"""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def load_env(path):
    values = {}
    if not path.exists():
        return values
    for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not separator or not re.fullmatch(r"(?:AIOPS|VITE|OTEL|LANGFUSE)_[A-Z0-9_]+", key):
            raise ValueError(f".env 第 {number} 行格式或变量名无效")
        if value.startswith(("\"", "'")):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError(f".env 第 {number} 行引号不完整")
            value = value[1:-1]
        values[key] = value
    return values


WORKERS = ("investigation", "alert", "policy", "memory", "memory-index",
           "training", "resource", "checkpoint-cleanup")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=["backend", "ai", "frontend", "worker", "migrate", "bootstrap"])
    parser.add_argument("target", nargs="?", help="Worker 名称或已注册的管理员用户名")
    parser.add_argument("--port", type=int, default=8000, help="本地 FastAPI 监听端口")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间")
    if args.service == "worker" and args.target not in WORKERS:
        parser.error("请选择 Worker " + ", ".join(WORKERS))
    if args.service == "bootstrap" and not args.target:
        parser.error("请提供已注册的用户名")
    if args.service not in ("worker", "bootstrap") and args.target:
        parser.error("该命令不需要额外参数")
    try:
        values = load_env(ROOT / ".env")
    except ValueError as error:
        parser.error(str(error))
    env = {**values, **os.environ}
    cwd = ROOT / "agent/ai-service"
    if args.service != "frontend":
        required = ["AIOPS_DATABASE_URL"]
        if args.service in ("backend", "ai"):
            required.append("AIOPS_JWT_SECRET")
        missing = [key for key in required if not env.get(key)]
        if missing:
            parser.error("请在 .env 或终端设置 " + ", ".join(missing))
        python = [sys.executable, "-m"]
        if args.service == "worker":
            command = [*python, "app.workers.runner", args.target]
        elif args.service == "migrate":
            command = [*python, "alembic", "upgrade", "head"]
        elif args.service == "bootstrap":
            command = [*python, "app.platform.security", args.target]
        else:
            command = [*python, "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(args.port)]
    else:
        env = {**{k: v for k, v in values.items() if k.startswith("VITE_") or k in
                 ("AIOPS_PROXY_TARGET", "AIOPS_AI_PROXY_TARGET")}, **os.environ}
        npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
        if not npm:
            parser.error("未找到 npm，请先安装 Node.js")
        command = [npm, "run", "dev"]
        cwd = ROOT / "frontend"
    if os.name == "nt" and command[0].lower().endswith(".cmd"):
        # 固定开发命令，不把 .env 内容拼接为 Shell 指令。
        command = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", *command]
    try:
        return subprocess.call(command, cwd=cwd, env=env)
    except KeyboardInterrupt:
        return 130
    except OSError:
        parser.error("开发命令无法启动，请检查 Node.js 或虚拟环境")


if __name__ == "__main__":
    raise SystemExit(main())

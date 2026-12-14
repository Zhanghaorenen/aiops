# 启动统一 FastAPI 后端

API、AI 对话与 SSE 共用 8000 端口，Vue 开发服务使用 5173。需要 Python 3.12、MySQL 8 和 Node.js 22.12+。后台任务由 Python Worker 处理。[完整部署和数据库交接](migration/python-deployment.md)包含 Compose 和旧库操作步骤。

## 1. 安装依赖

在仓库根目录执行。Windows PowerShell 使用 `.\agent\.venv\Scripts\Activate.ps1` 激活虚拟环境。

```bash
python -m venv agent/.venv
source agent/.venv/bin/activate
python -m pip install -r agent/ai-service/requirements-platform.txt
npm ci --prefix frontend
```

## 2. 配置和数据库

将 [.env.example](../.env.example) 复制为根目录私有 .env，仅填写自己的环境配置。启动脚本不会执行或展开配置值，已导出的环境变量优先。AIOPS_DATABASE_URL 使用 mysql+asyncmy 连接串，密码须 URL 编码。AIOPS_JWT_SECRET 是至少 32 字节的随机密钥经标准 Base64 编码后的值。新环境可用 `python -c "import secrets,base64; print(base64.b64encode(secrets.token_bytes(32)).decode())"` 生成。升级时沿用原密钥。

先建立独立 MySQL 空库并授权。**仅新建空库或已交接的 Alembic 库**可运行 `python scripts/run.py migrate`。已有 Flyway 库必须先在备份副本按[旧库交接步骤](migration/python-deployment.md)校验、stamp 和导入检查点。配置 Redis 密码后可用 `docker compose --env-file .env -f compose.redis.yaml up -d` 启动 Redis。

## 3. 在两个终端启动

```bash
python scripts/run.py backend
python scripts/run.py frontend
```

检查 http://127.0.0.1:8000/api/health 与 http://localhost:5173 。旧命令 `ai` 是 `backend` 的别名，只需运行其中一个。Windows 可用根目录 start-local.ps1 启动 API 和前端。默认 API 仅监听本机，远端上报请通过受控内网地址或 HTTPS 反向代理。

## 4. 初始化工作空间并启动后台任务

首次创建环境时在页面注册，核实用户名后执行 `python scripts/run.py bootstrap USERNAME`。已有管理员的工作空间跳过此步。

在独立进程运行 `python scripts/run.py worker 名称`。可选名称为 investigation、alert、policy、memory、memory-index、training、resource 和 checkpoint-cleanup。调查和自动摘要需先配置模型。也可以按照部署说明直接运行完整 Python Compose。

## 5. 接入实际服务器

登录控制台，由 ADMIN 在 Agent 接入页签发一次性注册令牌。服务器仅需安装 `agent/requirements.txt` 并运行采集端：

```bash
cd agent
export AIOPS_BACKEND_URL=https://your-platform.example
export AIOPS_ENROLLMENT_TOKEN=your-one-time-enrollment-token
python -m aiops_agent
```

上面是占位示例，请从正常授权流程获取令牌。持久服务见 [Linux 部署说明](../agent/deploy/linux/README.md)。Agent Credential 和用户 JWT 不能互换；state 文件包含私有凭据，禁止提交。

## 6. 可选模型与 RAG

模型配置填入 `.env` 的 `AIOPS_LLM_BASE_URL`、`AIOPS_LLM_MODEL`、`AIOPS_LLM_API_KEY`，协议需兼容当前客户端。为内部服务配置 `AIOPS_AI_SERVICE_KEY`、`AIOPS_RAG_SERVICE_KEY`（每种使用独立的至少 32 字符随机值）。

RAG 需要本地 SentenceTransformer 模型目录及固定版本标识：`AIOPS_EMBEDDING_PATH`、`AIOPS_EMBEDDING_VERSION`。仓库不分发权重，也不会在运行时自动下载。配置 Qdrant 密钥后执行：

```bash
docker compose --env-file .env -f compose.rag.yaml up -d
```

重启相应服务，上传不含敏感数据的自有文档并等待 READY，再做检索测试。检索完成不等于真实模型已经验证；不同模型兼容性需要单独检查。

## 常见问题

- 401：确认用户 JWT 未过期，且未把 Agent Credential 当作用户令牌。
- 403：检查工作空间成员状态和角色；注册成功不代表具有集群访问权限。
- 训练准入拒绝：检查最新采样是否新鲜、RAM/显存安全预留与 Linux 身份映射。采集服务停止时不能承诺资源。
- 温度缺失：操作系统未必提供 CPU 传感器；NVMe 温度按存储类别展示。
- 模型缺失 / Qdrant 不可用：普通资产、监控和规则功能可独立使用；不要用模拟结果冒充真实模型回答。


## 可选的 Agent 工程能力

追踪、混合检索、节点恢复、MCP 和模型评估的调用链、配置与启动方法见[工程化升级交付](engineering-upgrade/README.md)。实测数据见[集中验证](engineering-upgrade/06-final-testing.md)。

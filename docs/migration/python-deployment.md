# 统一 FastAPI 的部署和数据交接

所有命令从仓库根目录执行，除非已进入 agent/ai-service。默认先操作测试环境，禁止直接在业务库试跑。新 Compose 不会启动 Java，不复用旧数据卷。已有环境必须单独指定库、向量服务、文档目录和模型，不能把空卷当作迁移后的旧数据。

## 1. 本机 Python 进程

使用独立虚拟环境。当前代码按 LangGraph 1.2.18、langgraph-checkpoint 4.3.1 测试。先从密钥管理器向 API 和各 Worker 的进程环境注入配置。不要把环境文件加入版本控制。

- AIOPS_DATABASE_URL 使用 mysql+asyncmy://用户:经 URL 编码的密码@主机:端口/数据库。设置后 app.main 启用 Python 业务接口和 LocalPlatform。主线启动需要此配置。数据库时区使用 UTC。
- AIOPS_JWT_SECRET 使用旧 JJWT 的 Base64 密钥，解码后至少 32 字节。新环境用独立随机密钥。AIOPS_AI_SERVICE_KEY 和 AIOPS_RAG_SERVICE_KEY 各用单独的高强度随机值，至少 32 字符。
- AIOPS_REDIS_HOST、AIOPS_REDIS_PORT、AIOPS_REDIS_PASSWORD 和 AIOPS_REDIS_KEY_PREFIX 配置隔离的 Redis。限流依赖 Redis，未配置时不能假定聊天可用。
- AIOPS_LLM_BASE_URL、AIOPS_LLM_MODEL、AIOPS_LLM_API_KEY 用于聊天、调查和摘要。调查 Worker 会校验模型配置。
- AIOPS_QDRANT_URL、AIOPS_QDRANT_KEY、AIOPS_EMBEDDING_PATH、AIOPS_EMBEDDING_VERSION、AIOPS_RAG_STORAGE_DIR 对应原 Qdrant、离线模型版本与可写文档路径。迁移时保留向量 schema 版本、向量维数和文档 ID。不要覆盖旧 collection。
- AIOPS_MULTI_AGENT_ENABLED 控制原有多智能体路径。OTEL_ENABLED 和 OTEL_EXPORTER_OTLP_ENDPOINT 可选。检查点清理默认关闭，AIOPS_CHECKPOINT_RETENTION_DAYS 设为正数后会清理超期终态线程及其快照。回滚窗口内保持为 0。

```sh
cd agent/ai-service
python -m pip install -r requirements-platform.txt
```

## 2. 两种数据库入口只能选一种

**新建的独立空库**执行以下命令。v22 仅允许在空 schema 中按顺序执行仓库现有 V1–V22 SQL，其中 V18 缺号。v23 新增通用图存储、凭据撤销和租约字段。

```sh
python -m alembic upgrade head
python -m alembic current
```

**已运行 Flyway 的旧库**先停止写入和任务领取，在受控备份的独立副本中演练。核对服务账号的权限、表记录数、主外键、索引、Flyway 校验和、时区、知识库文件和 Qdrant 快照。第一条命令只校验元数据与迁移版本，不会执行 stamp。若有差异，停止交接并逐项核对。禁止强制 stamp 或直接执行空库 SQL。

```sh
python -m app.platform.migrate
python -m app.platform.migrate --stamp
python -m alembic upgrade head
python -m alembic current
python -m app.platform.migrate --import-legacy
```

按 run_id 分事务导入旧 JSON 到 legacy 命名空间，保留 ops_graph_checkpoint 和 ops_graph_write。复核每个任务的检查点数、Pending Writes、父引用、恢复结果、旧业务主键及关联关系。MySQL 的 DDL 可能隐式提交，中断后先核实 alembic_version 和实际结构，不能假设整体回滚。

## 3. 启动及验证

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

访问 GET /api/health 验证数据库和 v23。新库先通过 /api/auth/register 注册预期管理员，只在未初始化的 default-cluster 运行下列命令一次，将 USERNAME 替换为已验证的账号。不要在已有集群重复引导。

```sh
python -m app.platform.security USERNAME
```

在独立终端或进程管理器中分别启动 Worker。加 --once 可只跑一轮，有队列时会执行真实任务。

```sh
python -m app.workers.runner investigation
python -m app.workers.runner alert
python -m app.workers.runner policy
python -m app.workers.runner memory
python -m app.workers.runner memory-index
python -m app.workers.runner training
python -m app.workers.runner resource
python -m app.workers.runner checkpoint-cleanup
```

在仓库 frontend 目录运行 npm ci 和 npm run dev。默认代理到 8000。Linux 采集程序继续独立运行，只把授权的采集客户端指向新地址，保留单独的 Agent Credential。不要同时向两个活动后端上报。

## 4. 新环境的 Compose 入口

参考 deploy/python/env.example，在仓库外准备私有环境文件。下面以 ../aiops-python.env 为例。MySQL 密码选 URL 安全随机字符，JWT 密钥使用 Base64。模型目录建议指定绝对路径。先确认 8000、5173 和 Redis 映射端口没有被其他项目使用。

```sh
docker compose --env-file ../aiops-python.env -f compose.python.yaml config --quiet
docker compose --env-file ../aiops-python.env -f compose.python.yaml build backend-api frontend
docker compose --env-file ../aiops-python.env -f compose.python.yaml run --rm backend-api python -m alembic upgrade head
docker compose --env-file ../aiops-python.env -f compose.python.yaml up -d
docker compose --env-file ../aiops-python.env -f compose.python.yaml ps
```

新库注册后可用 docker compose --env-file ../aiops-python.env -f compose.python.yaml exec backend-api python -m app.platform.security USERNAME 完成引导。前端在 http://127.0.0.1:5173，API 在 http://127.0.0.1:8000。Nginx 禁用 SSE 缓冲。Compose 配置已解析，构建和全栈联调仍需验证。

## 5. 切换与回退

1. 切换前在隔离副本同时比较旧实现与新实现的读结果。写测试必须使用不同副本。保留旧服务构建产物、配置、数据库备份和向量快照，演练恢复。
2. 暂停入口和采集写入，排空或冻结任务，停止原 Java 写进程，核对活跃租约。再次完成增量核对和导入后，只开放 Python 写入。先验证用户登录、权限隔离、上传、告警、任务、SSE、索引和工作队列。
3. 回退时先冻结 Python API 和全部 Worker。记录切换后的新增业务记录、撤销令牌、运行中的任务、会话和剩余租约。旧服务不能直接恢复 v23 新检查点，必须先完成或人工交接这些任务，避免重复执行。校验原服务对新增列的兼容性和权限差异，在隔离库验证新增写入的对账及回放后再切回。旧服务不识别新增的撤销表时须在入口作废已有会话。
4. 不执行 downgrade、DROP、TRUNCATE 或 compose down -v。若需要恢复快照，应恢复到独立库并协调新增数据，不能直接覆盖现库。如需回退到旧分流架构，先检出旧版本 2a307e3，再显式设置 AIOPS_PROXY_TARGET 指向旧业务地址，AIOPS_AI_PROXY_TARGET 指向不带 AIOPS_DATABASE_URL 的旧 AI 服务。

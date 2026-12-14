# AIOps 统一 FastAPI 后端迁移报告

> 2026-12-14 主线更新　FastAPI 已成为默认业务入口。原 Java 源码和构建文件移至 [legacy/spring-boot](../../legacy/spring-boot/)，仅供历史对照。下文记录合并前的迁移验证，部署以[当前快速开始](../quickstart.md)为准。

2026-12-13 · 迁移候选版本，尚未批准生产切换

**交付状态**　已在无 Spring Boot 进程依赖的隔离环境运行 API、数据库、两类图恢复和独立 Worker。单独的 Python Compose 不启动 Java。旧 Java 项目及回滚入口仍在。镜像构建、真实模型和硬件联调、原业务库副本及逐接口行为对照仍然缺失，不能据此认定已达到全部生产验收条件。

| 项目 | 记录 |
|---|---|
| 原代码基线 | df01f3c99fcbac49ea81fbebf57cebca39dccf17 |
| 迁移实现 | [9fd065e51945a971c8fcbe7770ad0acef1e98e45](https://github.com/Zhanghaorenen/aiops/commit/9fd065e51945a971c8fcbe7770ad0acef1e98e45) |
| 已推送分支 | [feat/fastapi-full-migration](https://github.com/Zhanghaorenen/aiops/tree/feat/fastapi-full-migration) |
| Git 目标 | https://github.com/Zhanghaorenen/aiops.git |
| 工作区保护 | 单独暂存迁移内容，三个混合修改文件仅提取相关差异。从暂存区导出独立副本测试。远端 main 多出的两个提交仅修改 README，未改写或合并 main |

## 架构及代码位置

原系统由 Vue 分别请求 Spring Boot 业务服务和 Python AI 服务。Java 维护 MySQL 业务事务、调度和调查租约，AI 工具通过 HTTP 回调平台。旧 PlatformSaver 依赖调查任务及旧 JSON 表。

新入口为 agent/ai-service/app/main.py。显式配置 AIOPS_DATABASE_URL 后，Vue 和采集端由同一个 FastAPI 应用承接。app/platform/local.py 让工具、知识服务、MCP 和调查直接进入本地服务事务。MySQL 仍是业务事实来源，Redis 提供短缓存、通知和限流，Qdrant 提供向量检索。Linux 采集程序保持独立。未启用统一后端的旧启动方式仍可用于回滚，严禁双写。

### Java 功能对照及验证程度

下表路径以 agent/ai-service/app 为起点。全部 Java 源文件、控制器路径和定时任务见[迁移前清单](python-migration-audit.md)。

| 原业务 | Python 对应实现 | 本次验证与边界 |
|---|---|---|
| Auth、JWT、ClusterPermission、成员与审计 | platform/security.py、db.py | 登录、撤销、成员禁用和权限隔离。未使用现网签发令牌 |
| Agent、Server、Metric、GPU | platform/monitor.py、compat.py | 独立凭据注册、采样、GPU、查询和历史。旧停用上报口仍返回 410。未连接物理 GPU |
| Alert、通知、策略 | platform/alerts.py、resources.py | 告警、订阅与 Redis。未做全链路浏览器断网恢复 |
| Incident、InvestigationTask、InvestigationWorker | platform/incidents.py、workers/investigation.py、agents/incident_graph.py | 幂等领取、报告、旧任务恢复、故障经验私人候选。未接实际外部模型 |
| TrainingJob、GPU 使用计划 | platform/training.py | 并发准入由 MySQL 行锁保护，不使用缓存作准入依据。未操作真实训练任务 |
| Workload、RuntimeContention、Advisor | platform/workloads.py | 任务身份、压力与缺测、预设、画像、预测去重和误差回填。未做历史任务全量对照 |
| 资源保护、订阅和通知 | platform/resources.py | 策略同步与订阅检查。未触发真实进程处置 |
| ChatSession、Chat API | platform/sessions.py、api/chat.py、agents/main_graph.py | 持久会话锁、请求重放、SSE、并行恢复 |
| UserMemory、LongTermMemory、索引任务 | platform/memory.py、workers/memory.py | 用户隔离、版本、开关、高水位与任务入口。未评估真实提取质量 |
| Knowledge、RAG、经验 | platform/knowledge.py、api/knowledge.py、rag/ | 沿用原向量及检索逻辑。真实 Qdrant 使用测试嵌入向量，未导入原文档 |
| Trace、MCP、评测 | platform/traces.py、trace_export.py、mcp_server/server.py、仓库 evaluation/report.py | 复用追踪与评测表。未接入外部 MCP 客户端或生产遥测接收端 |

前端仅修改 frontend/vite.config.ts 的默认转发。147 项原 Java HTTP 方法和路径均在 FastAPI OpenAPI 中匹配。该测试不能证明所有字段、分页、错误码、事件时序及写库副作用完全一致。

## 两类图如何恢复

- Main Graph 按服务端指定的 CHAT 或 INCIDENT 路由至编译后的子图，并复核租约类型。持久 Chat 每次请求使用 chat:{session_id}:{request_id}，会话历史由 MySQL 消息表共享。无会话的兼容请求不提供持久恢复。
- Chat 将计划、专业 Agent 的结果、汇总、综合、验证和输出分开。不同专业节点写独立通道。并行图中的失败节点恢复时可复用已保存的其他结果。模型或工具在节点提交前中断，仍有重复执行的可能。
- Incident 使用 incident:{run_id}。保留分诊、初始证据、假设、计划、探查、评估和报告。节点边界存入调用计数、剩余时间、已访问对象、证据与执行轨迹。
- platform/saver.py 的 AsyncMySQLSaver 使用 LangGraph typed serializer，禁用 pickle 回退。按线程、namespace、检查点 ID 读写，保存父引用、任务 ID、路径、通道、Pending Writes 和元数据。敏感字段及命中规则的内容经过过滤，原始快照仍应按敏感数据保护。
- Worker 通过 FOR UPDATE SKIP LOCKED 领取任务。租约 60 秒，每 20 秒续约，最多恢复 3 次。写入时重新核对用户、成员、状态、租约令牌、代数与过期时间，旧 Worker 无权覆盖新结果。成功报告幂等提交。开启故障积累只产生待核实私人候选。

## 数据与部署

新增 agent/ai-service/alembic、app/platform/baseline.json 和 migrate.py。新库 v22 使用原有 21 份 SQL，仓库未含 V18。旧库须先校验结构与版本再 stamp。v23 新增 ai_graph_thread、ai_graph_checkpoint、ai_graph_write、ai_token_revocation 及调查租约代数和 Worker 标识。旧 ops_graph_checkpoint 和 ops_graph_write 保留，导入写入 legacy 命名空间。

app/workers/runner.py 统一启动 investigation、alert、policy、memory、memory-index、training、resource 和 checkpoint-cleanup，各自独立进程。检查点历史清理默认关闭。compose.python.yaml 和 deploy/python/ 提供 API、Worker 共用镜像和前端 Nginx 配置。

[部署、迁移和回退操作](python-deployment.md)列出密钥格式、空库与旧库命令、引导管理员和进程启动。回退时先冻结 Python 写入，核对任务及数据增量，验证原服务权限和令牌撤销兼容性，恢复旧代理与服务。保留 v23 和旧表，不直接降级、删表或覆盖现库。

## 运行结果

| 验证项 | 实际结果 |
|---|---|
| 独立迁移副本 Python | 常规 212 通过，另 18 项在专用环境全部通过，共 230 项 |
| 临时基础设施 | MySQL 8.0.46 空库建表、V22 接管与主键保留，真实 Redis、Qdrant 通过 |
| Graph | 两类子进程中断后恢复、失效写者拒绝、并行 Pending Writes、旧 JSON 恢复、线程隔离与清理通过。模型边界受控 |
| 服务入口 | Uvicorn 回环端口启动与关闭、数据库健康、认证、八个 Worker 空队列单轮通过 |
| Vue | 30 项通过，生产构建成功 |
| 轻量性能 | ASGI 服务器详情查询 30 次，中位 24.61 ms，P95 32.41 ms。不外推至生产吞吐、GPU 或模型延迟 |
| Docker | Compose 配置通过。Docker Hub 匿名令牌请求超时，未完成镜像构建或整栈启动 |

更多测试命令和证据见[验证记录](validation.md)。仅使用临时数据库和独立容器，未迁移生产数据、未向外部模型发送真实监控信息。未做生产数据副本对账、真实模型与采集端联调、Java/Python 全接口差分、持续压测和正式回退演练。以上项目完成前保留旧入口，不进行生产替换。

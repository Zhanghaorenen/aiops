# 迁移验证记录 · 2026-12-13

测试对象为从 Git 暂存区单独导出的迁移源码，不包含工作区其他未提交功能。运行平台为 Windows、Python 3.14.6、MySQL 8.0.46、本机 Docker Linux 引擎的 Redis 8.2-alpine 和 Qdrant v1.13.6。Python 3.12 镜像环境尚未验证。

## 复跑

使用独立虚拟环境安装 agent/ai-service/requirements-platform.txt 和项目原有采集端测试依赖。将 mysqld 放在 PATH。Docker 需已缓存 redis:8.2-alpine 与 qdrant/qdrant:v1.13.6。测试勿设置生产库、生产 Redis、外部模型和追踪服务变量。以下从仓库根目录运行。

```powershell
$env:PYTHONUTF8='1'
$root=(Get-Location).Path
$env:PYTHONPATH="$root;$root/agent/ai-service;$root/agent/ai-service/tests;$root/agent"
foreach ($dir in 'scripts','tests/engineering','tests/agents/multi_agent','agent/tests','agent/ai-service/tests') {
    python -m unittest discover -s $dir -q
    if ($LASTEXITCODE) { throw "Tests failed in $dir" }
}
python agent/ai-service/tests/platform_containers.py
```

单独的 MySQL 演练可用 python agent/ai-service/tests/mysql_sandbox.py --baseline，此方式没有 Redis 容器，会跳过相应实测。平台套件在临时目录初始化单独的 MySQL，校验 @@datadir 和库名，结束后关闭临时进程。容器使用随机回环端口，不挂载业务卷。Uvicorn 使用临时回环端口验证启动、健康、未认证访问和关闭。

## 计数和范围

| 测试范围 | 结果 |
|---|---|
| scripts、工程、Multi-Agent、采集端、AI 服务 | 分别发现 6、7、33、45、139 项，合计 230 项 |
| 常规发现 | 212 通过，18 项要求隔离依赖 |
| 临时服务专测 | 上述 18 项全部通过。原 Redis 两项、Qdrant 一项，共 2.416 秒。平台 15 项共 30.909 秒 |
| 原工作区额外回归 | 含用户未提交功能，共发现 267 项，249 通过、18 环境跳过。不能与副本成绩相加 |
| 前端独立副本 | npm ci --offline、npm test 30/30、npm run build 成功。组件测试有路由与组件注入警告，未跑真实浏览器全流程 |
| 代码与部署 | 新模块 Ruff 通过，git diff --check 与暂存区检查通过。Compose config --quiet 通过。Docker 构建在拉取基础镜像时无法连接 auth.docker.io |
| 服务器详情查询 | 单机 ASGITransport + 实际 MySQL，连续 30 次，P50 24.61 ms、P95 32.41 ms。P50 取中位数，P95 取第 29 个有序值。无外部网络、无模型，不是并发吞吐 |

## 可复核用例

- test_auth、test_monitor 覆盖注册、凭据、成员权限、采集注册、指标和 GPU 查询。test_contract 读取审计清单，核对 147 项路由方法和路径，未逐项对比响应。
- test_chat_resume 使用可控节点故障，确认恢复后 monitoring 和 workload 各执行一次，knowledge 执行两次。test_specialists_and_scoped_cleanup 使用受控模型返回的计划，跑三个实际专业 Agent 和只读工具，核对来源、持久预算、禁止跨线程读删、线程级联清理。查询故障经验使用测试库可见记录，无外部向量召回。
- test_investigation 检查并发幂等、过期租约接管、旧写者拒绝、单报告、自动生成私人候选案例。test_process_recovery 让执行 ASGI 请求和调查的独立子进程在模型边界以退出码 79 退出，在测试库显式将租约置为已过期，另起进程恢复。没有等待完整墙钟 TTL，也没有杀死真实平台进程。
- test_legacy_resume 使用旧格式检查点导入并恢复。V22 演练用仓库 SQL 构造结构，写入模拟的 Flyway 版本历史和测试用户，验证原主键 716 未改变。未对真实客户数据或现网 Flyway 历史做核验。
- test_chat_sse 验证重放和消息数量。test_training 覆盖并发准入、压力证据、未映射身份拒绝、画像、预测去重与误差回填。test_private_data、test_alert、test_subscription、test_real_redis、test_benchmark 覆盖隔离、策略和资源查询等。
- 平台启动前验证八种 Worker --once 入口，队列为空。真实 Redis 原子限流和 Qdrant 过滤、重复写入、删除与保留旧集合另行运行。嵌入向量和模型回应使用受控测试边界，不计入真实模型质量或真实 GPU 性能结果。

## 过程中修复的问题

早期 Windows 临时 MySQL 退出存在文件锁，改用校验数据目录后的 SQL SHUTDOWN。并行图恢复曾重跑成功分支，改用独立状态通道和 Pending Writes。旧快照存在字符串版本号，增加兼容处理。训练预设测试曾未提供 GPU 显存或 RSS，补齐隔离测试采样后验证，生产缺测仍保留未知。调查 Worker 启动校验模型配置，隔离空队列测试只提供不可外连的回环地址。原工作区评测器在缺少 metrics 时抛异常，保留其本地修正，不将该工作区的独立评测改动混入迁移提交。

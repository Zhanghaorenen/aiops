# Redis

Redis 用于监控查询短缓存、Agent 用户级限流和通知刷新提示。MySQL 仍保存监控、告警、通知和会话；Qdrant、训练队列、GPU 准入与预约事务保持原链路。

## 本地启动

在项目根目录将 `.env.example` 复制为 `.env`，填写原有配置。使用 `python -c "import secrets; print(secrets.token_urlsafe(32))"` 生成 Redis 密码，填入 `AIOPS_REDIS_PASSWORD`。密码只保存在忽略的 `.env` 中，不提交。

```powershell
docker compose --env-file .env -f compose.redis.yaml up -d
agent/.venv/Scripts/python.exe -m pip install -r agent/ai-service/requirements-platform.txt
# 初始化数据库后，在两个终端运行
agent/.venv/Scripts/python.exe scripts/run.py backend
python scripts/run.py frontend
```

Redis 仅绑定 `127.0.0.1:6379`。跨机器部署应使用私有网络，不能直接开放公网；Compose 中 Redis 数据无需持久化，重启时缓存/限流窗口重置，通知由 MySQL 恢复。应用优雅关闭 Redis 客户端、连接池和订阅器。

## 配置和调用链

- API 与 Worker 使用 AIOPS_REDIS_HOST、AIOPS_REDIS_PORT、AIOPS_REDIS_DB、AIOPS_REDIS_PASSWORD 和 AIOPS_REDIS_KEY_PREFIX。不同环境使用独立前缀。
- 监控请求经 JWT 和成员角色校验后，以采样或快照 ID 区分缓存。AIOPS_CACHE_TTL_SECONDS 默认 5 秒。命中仍保留采集时间。连接失败时查询 MySQL，训练准入与预约直接读取事务数据。
- 两个聊天接口在验证身份后共享 Redis Lua 滑动窗口。AIOPS_CHAT_RATE_PER_MINUTE 默认 20，超限返回 429 和 Retry-After。启用限流时 Redis 故障返回 503。
- 通知和告警持久化在 MySQL。Pub/Sub 仅传递刷新提示。前端通过鉴权 SSE 接收事件，重连后重新查询本人有权限的记录。

## 验证

管理员访问 GET /api/redis/status 查看 available、hits、misses 和 errors，聊天限流状态见 GET /api/ai/redis/status。隔离集成测试见[迁移验证](migration/validation.md)。

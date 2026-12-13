# Python 迁移前审计 · df01f3c 与本地修改

逐文件扫描 142 个 Java 源文件、71 个 Python 应用文件和 21 份 SQL 脚本。实际 V18 缺号。现有 API 入口在 agent/ai-service/app/main.py。Vue 的 Vite 按 8000 和 8080 分流。采集端独立运行，保留 Agent 凭据与上报格式。原 Compose 分别负责 Redis、Qdrant，仓库没有统一 Python 镜像。

## 迁移前差距与目标

| 原业务 | 当前 Python 状态 | 后续落点与约束 |
|---|---|---|
| 身份、工作空间、审计 | 缺失 | 数据库重验成员和资源，兼容 JJWT 与 BCrypt |
| 服务器、Agent、指标、GPU | 只有采集端和查询工具 | 接管注册凭据、历史采样、权限与缓存 |
| 训练、画像、竞争、保护 | 工具依赖 Java | 节点行锁、进程身份与同阶段比较、保护策略和审计 |
| 告警、通知、自动调查 | 依赖 Java 定时器 | Python Worker 与提交后通知 |
| 调查任务、Checkpoint | IncidentGraph 已实现，PlatformSaver 仅支持空 namespace | 统一 typed saver、旧 JSON 转换和租约代数 |
| Chat、Session、Memory | 图与提取召回已实现，存储依赖 Java | 保存会话锁、版本与同意高水位。直接访问本地服务 |
| 知识、MCP、Trace、评估 | 索引和客户端可复用，权限和 Trace 存储依赖 Java | 复用向量集合、按授权版本核验、保留评估表 |

## Python 文件清单

| 位置 | 关键对象 | 审计结论 |
|---|---|---|
| __init__.py | 包与导入 | 保留 |
| agents/adaptive_agent.py | ReplanningSupervisor, AdaptiveAgent | 保留业务逻辑，注入本地平台服务 |
| agents/adaptive_routing.py | RouteDecision, Followup, route, one_id, followups | 保留 |
| agents/checkpoint.py | clean, CheckpointUnavailable, PlatformSaver | 需解除平台 HTTP 依赖 |
| agents/diagnosis_agent.py | tool_definition, ToolRoundLimitError, DiagnosisAgent, main | 保留业务逻辑，注入本地平台服务 |
| agents/gpu_agent.py | 包与导入 | 保留 |
| agents/graph_agent.py | GraphState, GraphAgent, GraphDiagnosisAgent | 保留 |
| agents/incident_graph.py | Cause, Analysis, State, IncidentGraph | 重构执行与恢复入口 |
| agents/investigation_tools.py | Probe, Action, GeneralAction, GpuHistoryAction, TrainingAction, WorkloadAction, bounded, compact, InvestigationTools, data_status | 保留业务逻辑，注入本地平台服务 |
| agents/multi_agent/__init__.py | 包与导入 | 保留 |
| agents/multi_agent/agents/__init__.py | 包与导入 | 保留 |
| agents/multi_agent/agents/base.py | ToolSet, DomainGraph, BaseAgent | 保留 |
| agents/multi_agent/agents/knowledge_agent.py | KnowledgeAgent | 保留 |
| agents/multi_agent/agents/monitoring_agent.py | MonitoringAgent | 保留 |
| agents/multi_agent/agents/workload_agent.py | WorkloadAgent | 保留 |
| agents/multi_agent/answer_evidence.py | scope, related, field_values, check_answer | 保留 |
| agents/multi_agent/budget.py | BudgetExceeded, Budget | 保留 |
| agents/multi_agent/events.py | writer, emit | 保留 |
| agents/multi_agent/evidence_validator.py | validate | 保留 |
| agents/multi_agent/graph.py | build | 重构执行与恢复入口 |
| agents/multi_agent/result_merger.py | merge | 保留 |
| agents/multi_agent/router.py | plan | 保留 |
| agents/multi_agent/schemas.py | Model, AgentTask, TaskPlan, EvidenceItem, Finding, AgentResult, Synthesis | 保留 |
| agents/multi_agent/shared_evidence.py | EvidencePool, bounded_evidence | 保留 |
| agents/multi_agent/state.py | SupervisorState | 重构执行与恢复入口 |
| agents/multi_agent/supervisor.py | MultiAgentSupervisor | 重构执行与恢复入口 |
| agents/session_turn.py | SessionTurn, session_turn | 需解除平台 HTTP 依赖 |
| api/chat.py | build_agent, get_limiter, redis_status, get_settings, chat, execution_step, _sse, chat_stream | 需解除平台 HTTP 依赖 |
| api/chat_memory.py | ExtractRequest, IndexRequest, authorize, extract_task, index_task | 需解除平台 HTTP 依赖 |
| api/investigation.py | InvestigationRequest, investigate | 需解除平台 HTTP 依赖 |
| api/knowledge.py | reindex_document, answer_knowledge, resources, rag_tool, session, upload_document, search_knowledge, delete_document, delete_base, download_document, IncidentQuery, search_incident_cases | 需解除平台 HTTP 依赖 |
| client/platform_client.py | PlatformProtocolError, TracedPlatformHTTP, PlatformClient | 需解除平台 HTTP 依赖 |
| config.py | http_url, Settings | 保留 |
| diagnostics.py | inspect, main | 保留 |
| llm/client.py | ModelResponseError, LLMClient | 保留 |
| main.py | create_app | 重构执行与恢复入口 |
| mcp_server/__init__.py | 包与导入 | 保留 |
| mcp_server/auth.py | https_env, Verifier, credentials | 保留 |
| mcp_server/server.py | ToolResult, create | 需解除平台 HTTP 依赖 |
| memory/__init__.py | 包与导入 | 保留 |
| memory/extraction.py | extract | 保留 |
| memory/index.py | UserMemoryIndex | 保留 |
| memory/recall.py | needs_memory, UserMemoryRecall | 保留业务逻辑，注入本地平台服务 |
| memory/schemas.py | safe, redact, MemoryCandidate, MemoryExtraction | 保留 |
| rag/__init__.py | 包与导入 | 保留 |
| rag/document_parser.py | parse_document | 保留 |
| rag/embedding_service.py | EmbeddingService | 保留 |
| rag/hybrid.py | terms, vector, fuse, LexicalIndex, LocalReranker | 保留 |
| rag/incident_memory.py | IncidentMemorySearch | 保留业务逻辑，注入本地平台服务 |
| rag/ingestion_service.py | IngestionService | 保留业务逻辑，注入本地平台服务 |
| rag/rebuild_sparse_index.py | inspect_index, matches_vector, save_cursor, rebuild | 保留 |
| rag/resources.py | RagResources | 保留 |
| rag/retrieval_service.py | RetrievalService | 保留业务逻辑，注入本地平台服务 |
| rag/schemas.py | SearchRequest, SearchResult | 保留 |
| rag/text_splitter.py | split_documents | 保留 |
| rag/vector_store.py | VectorStore | 保留 |
| redis_support.py | ChatRateLimiter | 保留 |
| schemas/__init__.py | 包与导入 | 保留 |
| schemas/chat.py | HistoryMessage, ChatRequest, ChatResponse | 保留 |
| shcemas/__init__.py | 包与导入 | 保留 |
| shcemas/chat.py | 包与导入 | 保留 |
| telemetry.py | enabled, RequestTrace, current, identify, provider, request_trace, span, fixture_content, traced, inject_platform, graph_config, TraceMiddleware | 保留 |
| tools/__init__.py | 包与导入 | 保留 |
| tools/gpu_manager.py | GPUCollectionError, GPUManager | 保留 |
| tools/gpu_tool.py | GpuTool | 保留 |
| tools/numeric_evidence.py | number, rounded, capacity, percent, gpu_evidence, result_summary | 保留 |
| tools/rag_tool.py | RagTool | 保留 |
| tools/server_manager.py | ServerManager | 保留 |
| tools/server_metrics.py | 包与导入 | 保留 |
| tools/server_tool.py | ServerTool | 保留 |
| trace_export.py | write_trace | 需解除平台 HTTP 依赖 |

## Java 业务、数据与调度清单

下表按类提取实体映射、调用入口及事务数。调度任务末列为方法名。所有 Java DB 访问在审计时均待迁移。

| 类 | 调用或数据表 | 事务 | 定时 |
|---|---|---:|---|
| BackendApplication.java | main | 0 |  |
| config/DataInitializer.java | DataInitializer | 0 |  |
| config/TaskSchedulerConfig.java | monitoring, investigation | 0 |  |
| controller/AgentAccessController.java | issueToken, enroll, heartbeat, metric, HeartbeatRequest | 0 |  |
| controller/AgentController.java | listAgents, registerAgent, getAgentById, updateAgent, heartbeat, deleteAgent | 0 |  |
| controller/AgentManagementController.java | agents, disable, tokens, revoke | 0 |  |
| controller/AlertController.java | presets, apply, rules, create, update, events, event, ack | 0 |  |
| controller/AuthController.java | login, logout, me, changePassword, register, LoginRequest, RegisterRequest, ChangePasswordRequest, LoginResponse | 0 |  |
| controller/ChatMemoryController.java | Setting, Edit, Ref, Verify, settings, settings, retry, edit, clear, get, verify, summary, task | 0 |  |
| controller/ChatSessionController.java | Create, Update, Begin, Finish, list, create, update, delete, messages, begin, finish | 0 |  |
| controller/CheckpointController.java | read, save | 0 |  |
| controller/DashboardController.java | getSummary | 0 |  |
| controller/GpuManagerController.java | getServerGpus, getGpuLatest, getServerGpuOverview, getGpuProcesses, getGpuHistory | 0 |  |
| controller/GpuUsageController.java | list, create, update, status, Status | 0 |  |
| controller/HealthController.java | health | 0 |  |
| controller/IncidentController.java | fromAlert, fromWorkload, trace, list, create, detail, status, investigate, review, State, Review | 0 |  |
| controller/InvestigationPolicyController.java | get, save | 0 |  |
| controller/InvestigationProgressController.java | Check, Progress, progress | 0 |  |
| controller/KnowledgeBaseController.java | list, create, get, update, delete | 0 |  |
| controller/KnowledgeDocumentController.java | list, get, register, delete, reindex | 0 |  |
| controller/KnowledgeInternalController.java | status, purge, purgeBase | 0 |  |
| controller/MetricController.java | recordMetric, listRecentMetrics, getLatestMetricByAgentId, getMetricHistoryByAgentId, getAgentDetails, getAgentOverview, getClusterOverview, getClusterDetails | 0 |  |
| controller/MonitoringTrendController.java | host, gpu | 0 |  |
| controller/OperationsResponseAdvice.java | supports, beforeBodyWrite | 0 |  |
| controller/RedisStatusController.java | status | 0 |  |
| controller/RequestTraceController.java | ops_request_trace, Step, Timeline, save, get, clean | 0 | clean |
| controller/ResourceGuardController.java | get, put, check, sync | 0 |  |
| controller/ResourceNotificationController.java | stream, Subscription, subscriptions, subscribe, cancel, notifications, read | 0 |  |
| controller/ServerController.java | listServers, getServerById | 0 |  |
| controller/ServerMetricController.java | latest, history | 0 |  |
| controller/TrainingJobController.java | list, create, get, update, recheck, Transition, state, Link, link, progress, analysis, policy, policy, Identity, identity | 0 |  |
| controller/UserMemoryController.java | Setting, Memory, Candidate, Review, settings, settings, list, remember, forget, cases, getCase, candidate, review, delete | 0 |  |
| controller/WorkloadAdvisorController.java | presets, suggestion, analyze | 0 |  |
| controller/WorkloadController.java | runtimeContention, list, detail, Confirm, confirm, profile, prediction, capacity | 0 |  |
| controller/WorkspaceController.java | audit, mine, list, add, role, status, remove, Add, Role, Status | 0 |  |
| DTO/knowledge/KnowledgeRequests.java | Base, Document, IndexStatus | 0 |  |
| Entity/AgentEnrollTokenEntity.java | getClusterId, getIssuedByUserId, getExpiresAt, getUsedAt, getRevokedAt, revoke, isUsableAt, markUsed, getId | 0 |  |
| Entity/AgentEntity.java | getId, getName, getHostname, getIp, getStatus, getVersion, getLastHeartbeatAt, getCreatedAt, getUpdatedAt, setId, setName, setHostname, setIp, setStatus, setVersion, setLastHeartbeatAt, setCreatedAt, setUpdatedAt | 0 |  |
| Entity/ClusterEntity.java | completeBootstrap, getId, getClusterName, getDescription, getStatus, getBootstrapCompletedAt, getBootstrapUserId, getCreatedAt, getUpdatedAt | 0 |  |
| Entity/ClusterMemberEntity.java | getId, getClusterId, getUserId, getRole, getStatus, getCreatedAt, getUpdatedAt | 0 |  |
| Entity/GpuProcessSampleEntity.java | setDetailsJson, getDetails, getId, getSnapshotId, getNodeId, getGpuIndex, getGpuUuid, getPid, getProcessName, getUsername, getGpuMemoryUsageBytes, getTaskType, getCollectedAt, getReceivedAt | 0 |  |
| Entity/GpuSampleEntity.java | setDetailsJson, getDetails, getId, getSnapshotId, getNodeId, getAgentId, getGpuIndex, getGpuUuid, getGpuName, getMemoryTotalBytes, getMemoryUsedBytes, getMemoryFreeBytes, getUtilizationPercent, getMemoryUtilizationPercent, getTemperatureC, getPowerUsageW, getFanSpeedPercent, getClockSpeedMhz, getCollectedAt, getReceivedAt | 0 |  |
| Entity/GpuSnapshotEntity.java | getId, getNodeId, getAgentId, getCollectionStatus, getErrorMessage, getCollectedAt, getReceivedAt | 0 |  |
| Entity/HostMetricSampleEntity.java | setDetailsJson, getDetails, getId, getNodeId, getCpuPercent, getMemoryTotalBytes, getMemoryUsedBytes, getMemoryPercent, getDiskTotalBytes, getDiskUsedBytes, getDiskPercent, getCollectedAt, getReceivedAt | 0 |  |
| Entity/KnowledgeBaseEntity.java | knowledge_base | 0 |  |
| Entity/KnowledgeDocumentEntity.java | knowledge_document | 0 |  |
| Entity/LoginLogEntity.java | getId | 0 |  |
| Entity/MetricEntity.java | getId, getAgentId, getHostname, getCpuUsage, getMemoryUsage, getDiskUsage, getGpuUsage, getNetworkInMbps, getNetworkOutMbps, getCollectedAt, getReceivedAt, setId, setAgentId, setHostname, setCpuUsage, setMemoryUsage, setDiskUsage, setGpuUsage, setNetworkInMbps, setNetworkOutMbps, setCollectedAt, setReceivedAt | 0 |  |
| Entity/NodeEntity.java | getClusterId, getOwnerUserId, assignCluster, markOnline, markOffline, getId, getNodeKey, getDisplayName, getHostname, getIp, getOsName, getOsVersion, getArchitecture, getCpuCores, getMemoryBytes, getStatus, getLastSeenAt | 0 |  |
| Entity/OpsAgentEntity.java | heartbeat, markOffline, rotateCredential, getId, getNodeId, getAgentKey, getCredentialHash, getStatus | 0 |  |
| Entity/UserEntity.java | getId, getUsername, getPasswordHash, getStatus, getCreatedAt, getUpdatedAt, setPasswordHash | 0 |  |
| exception/GlobalExceptionHandler.java | handleNotFound, handleBadRequest, handleResponseStatus, handleInvalidRequest | 0 |  |
| exception/ResourceNotFoundException.java | ResourceNotFoundException | 0 |  |
| mapper/AgentEnrollTokenMapper.java | ops_agent_enroll_token | 0 |  |
| mapper/AgentMapper.java | AgentMapper | 0 |  |
| mapper/ClusterMapper.java | ClusterMapper | 0 |  |
| mapper/ClusterMemberMapper.java | ClusterMemberMapper | 0 |  |
| mapper/GpuProcessSampleMapper.java | GpuProcessSampleMapper | 0 |  |
| mapper/GpuSampleMapper.java | metric_gpu_sample | 0 |  |
| mapper/GpuSnapshotMapper.java | GpuSnapshotMapper | 0 |  |
| mapper/HostMetricSampleMapper.java | metric_host_sample | 0 |  |
| mapper/KnowledgeBaseMapper.java | KnowledgeBaseMapper | 0 |  |
| mapper/KnowledgeDocumentMapper.java | KnowledgeDocumentMapper | 0 |  |
| mapper/LoginLogMapper.java | LoginLogMapper | 0 |  |
| mapper/MetricMapper.java | MetricMapper | 0 |  |
| mapper/NodeMapper.java | NodeMapper | 0 |  |
| mapper/OpsAgentMapper.java | OpsAgentMapper | 0 |  |
| mapper/UserMapper.java | UserMapper | 0 |  |
| persistence/MetricDetails.java | encode, decode | 0 |  |
| persistence/UtcInstantTypeHandler.java | ceilingToMicros, setNonNullParameter, getNullableResult, getNullableResult, getNullableResult | 0 |  |
| redis/NotificationEvents.java | ops_cluster, ops_cluster_member, subscribe, userAfterCommit, clusterAfterCommit, afterCommit, open, heartbeat, stats, close | 0 | subscribe, heartbeat |
| redis/ResourceCache.java | get, invalidateAfterCommit, afterCommit, stats | 0 |  |
| repository/AgentEnrollTokenRepository.java | lockByTokenHash, findByTokenHash, lockById | 1 |  |
| repository/AgentRepository.java | findAllByOrderByIdAsc | 0 |  |
| repository/ClusterMemberRepository.java | findMember, countForCluster | 0 |  |
| repository/ClusterRepository.java | findDefault, requireDefault, lockDefault | 0 |  |
| repository/GpuProcessSampleRepository.java | findBySnapshotId | 0 |  |
| repository/GpuSampleRepository.java | findAllBySnapshotId, findBySnapshotIdAndGpuIndex, findHistory | 0 |  |
| repository/GpuSnapshotRepository.java | findLatestByNodeId | 0 |  |
| repository/HostMetricSampleRepository.java | findTopByNodeIdOrderByCollectedAtDescIdDesc, findAllByNodeIdAndCollectedAtBetweenOrderByCollectedAtAscIdAsc, findAllByNodeIdAndCollectedAtBetweenOrderByCollectedAtDescIdDesc | 0 |  |
| repository/LoginLogRepository.java | LoginLogRepository | 0 |  |
| repository/MapperRepository.java | save, findById, existsById, findAll, count, delete, deleteById, deleteAll | 5 |  |
| repository/MetricRepository.java | findAllByOrderByCollectedAtDescIdDesc, findTopByAgentIdOrderByCollectedAtDescIdDesc, findAllByAgentIdOrderByCollectedAtDescIdDesc | 0 |  |
| repository/NodeRepository.java | save, findByClusterIds, findAllByOrderByIdAsc, findByNodeKey, findAllByStatusAndLastSeenAtBefore | 0 |  |
| repository/OpsAgentRepository.java | countForNodes, findByCredentialHash, lockById, lockDisconnectedById, existsByAgentKey, findByAgentKey, countByStatus, findAllByStatusAndLastHeartbeatAtBefore | 0 |  |
| repository/UserRepository.java | findByUsername | 0 |  |
| security/AgentAuthenticationFilter.java | AgentPrincipal | 0 |  |
| security/ClusterPermission.java | ClusterPermission | 0 |  |
| security/JwtAuthenticationFilter.java | JwtAuthenticationFilter | 0 |  |
| security/JwtService.java | issue, parse, expiresAt | 0 |  |
| security/SecurityConfig.java | SecurityConfig | 0 |  |
| service/AgentAccessService.java | issueEnrollmentToken, enroll, heartbeat, recordMetric, latestMetric, metricHistory, authenticate, markDisconnectedAgentsOffline, EnrollmentToken, EnrollmentResult, EnrollmentRequest, MetricRequest, GpuSampleRequest, GpuProcessRequest | 7 | markDisconnectedAgentsOffline |
| service/AgentManagementService.java | ops_agent, ops_node, agents, disable, tokens, revoke | 2 |  |
| service/AgentService.java | AgentService | 0 |  |
| service/AlertEvaluationScheduler.java | evaluate | 0 | evaluate |
| service/AlertEvaluationService.java | metric_gpu_sample, metric_gpu_snapshot, metric_host_sample, ops_alert_event, ops_alert_rule, ops_cluster, ops_node, enabledIds, evaluate | 1 |  |
| service/AlertRuleEngine.java | Sample, Decision, evaluate | 0 |  |
| service/AlertRuleService.java | ops_alert_event, ops_alert_rule, ops_node, PresetRequest, presets, applyPreset, Rule, rules, save, event, events, acknowledge | 3 |  |
| service/AuthService.java | login, currentUser, changePassword, register, LoginResult, UserProfile | 4 |  |
| service/ChatMemoryWorker.java | summarize, index | 0 | summarize, index |
| service/ChatSessionService.java | ai_chat_message, ai_chat_session, list, create, update, messages, begin, finish | 3 |  |
| service/ClusterBootstrapService.java | bootstrap | 1 |  |
| service/ClusterPermissionService.java | ops_action_audit, ops_cluster, ops_cluster_member, currentUser, require, requireNode, readableClusterIds, audit | 0 |  |
| service/DashboardService.java | getSummary | 0 |  |
| service/GpuManagerService.java | GpuManagerService | 0 |  |
| service/GpuUsageService.java | metric_gpu_sample, metric_gpu_snapshot, ops_gpu_usage, ops_node, ops_training_job, sys_user, Usage, list, list, create, update, status | 3 |  |
| service/HealthService.java | getHealthStatus | 0 |  |
| service/impl/AgentServiceImpl.java | listAgents, registerAgent, getAgentById, updateAgent, heartbeat, deleteAgent | 3 |  |
| service/impl/GpuManagerServiceImpl.java | ops_training_linux_identity, GpuData, getServerGpus, getGpuLatest, getServerGpuOverview, getGpuProcesses, getGpuHistory | 1 |  |
| service/impl/KnowledgeBaseServiceImpl.java | getOne, listMine, create, update, markDeleting, listDocuments, getDocument, registerDocument, markDocumentDeleting, prepareReindex, updateIndexStatus, purgeDocument, purgeBase | 1 |  |
| service/impl/MetricServiceImpl.java | recordMetric, listRecentMetrics, getLatestMetricByAgentId, getMetricHistoryByAgentId, getAgentDetails, getAgentOverview | 6 |  |
| service/impl/ServerServiceImpl.java | listServers, getServerById | 0 |  |
| service/IncidentService.java | ops_alert_event, ops_diagnosis_report, ops_incident, ops_incident_alert, ops_incident_history, ops_investigation_run, ops_workload_run, Create, fromAlert, get, list, create, status, investigate, trace, detail, review, fromWorkload | 6 |  |
| service/InvestigationCheckpointService.java | ops_graph_checkpoint, ops_graph_write, ops_incident, ops_investigation_run, read, Write, Entry, save, clean | 3 | clean |
| service/InvestigationPolicyService.java | ops_alert_event, ops_incident, ops_investigation_policy, ops_investigation_run, ops_node, sys_user, Policy, get, save, enabled, trigger | 2 |  |
| service/InvestigationPolicyWorker.java | poll | 0 | poll |
| service/InvestigationTaskService.java | ops_alert_event, ops_diagnosis_report, ops_incident, ops_incident_alert, ops_investigation_run, sys_user, claim, recoverAfterDisconnect, alertContext, progress, authorized, complete | 2 |  |
| service/InvestigationTrace.java | keys, get | 0 |  |
| service/InvestigationWorker.java | poll | 0 | poll |
| service/KnowledgeBaseService.java | KnowledgeBaseService | 0 |  |
| service/KnowledgeServiceCredential.java | verify | 0 |  |
| service/LongTermMemoryService.java | ai_chat_memory_task, ai_chat_message, ai_chat_session, ai_chat_summary, ai_memory_index_task, ai_user_memory, ai_user_memory_revision, ai_user_memory_setting, sys_user, settings, automatic, memories, get, manual, delete, clear, summary, verify, enqueue, claim, task, record, complete, finishIndex, retry, fail | 11 |  |
| service/MemorySafety.java | safe, durable, require | 0 |  |
| service/MetricService.java | MetricService | 0 |  |
| service/MonitoringQueryService.java | latest | 0 |  |
| service/MonitoringTrendService.java | trends | 0 |  |
| service/ProcessGroups.java | ProcessGroups | 0 |  |
| service/ResourceAnalysisWorker.java | ops_resource_subscription, ops_workload_run, sys_user, tick | 0 | tick |
| service/ResourceGuardService.java | ops_resource_guard, ops_resource_guard_event, Policy, Event, Sync, get, put, requestCheck, sync | 3 |  |
| service/ResourceNotificationService.java | ops_cluster, ops_cluster_member, ops_node, ops_resource_subscription, ops_user_notification, subscriptions, subscribe, cancel, notifications, read, check | 2 |  |
| service/RuntimeContentionService.java | metric_gpu_process_sample, metric_gpu_sample, metric_gpu_snapshot, metric_host_sample, ops_training_linux_identity, ops_training_policy, analyze | 1 |  |
| service/RuntimePerformance.java | ops_gpu_usage, ops_training_job, ops_training_progress, ops_workload_run | 0 |  |
| service/ServerService.java | ServerService | 0 |  |
| service/TrainingAnalysisService.java | metric_gpu_process_sample, metric_gpu_sample, metric_host_sample, ops_gpu_usage, ops_training_job, analyze | 0 |  |
| service/TrainingJobService.java | metric_gpu_process_sample, metric_gpu_sample, metric_gpu_snapshot, metric_host_sample, ops_cluster_member, ops_gpu_usage, ops_node, ops_training_event, ops_training_job, ops_training_linux_identity, ops_training_policy, ops_training_progress, sys_user, Request, Policy, Progress, list, get, policy, policy, identity, identity, save, capacity, recheck, transition, link, progress, observeExit | 10 |  |
| service/TrainingQueueWorker.java | ops_cluster, ops_cluster_member, ops_gpu_usage, ops_node, ops_training_job, sys_user, tick | 0 | tick |
| service/UserMemoryService.java | ai_user_memory_setting, ops_incident, ops_incident_case, sys_user, automatic, automatic, memories, remember, forget, cases, getCase, candidate, review, deleteCase, fromReport | 2 |  |
| service/WorkloadAdvisorService.java | metric_gpu_process_sample, metric_gpu_sample, ops_gpu_usage, ops_workload_profile, ops_workload_run, ops_workload_sample, analyze, presets, suggestion | 0 |  |
| service/WorkloadService.java | metric_gpu_process_sample, metric_gpu_sample, metric_gpu_snapshot, metric_host_sample, ops_cluster_member, ops_gpu_usage, ops_node, ops_training_job, ops_training_linux_identity, ops_training_progress, ops_workload_prediction, ops_workload_profile, ops_workload_run, ops_workload_sample, sys_user, observe, confirm, list, discoverAndList, completionSummary, detail, profile, quantile, predict | 4 |  |
| service/WorkspaceMemberService.java | ops_action_audit, ops_cluster_member, sys_user, audit, mine, list, add, update | 2 |  |
| vo/DashboardSummaryVO.java | getTotalServers, getOnlineServers, getOfflineServers, getTotalAgents, getOnlineAgents, getOfflineAgents, getAverageCpuUsage, getAverageMemoryUsage, getGeneratedAt | 0 |  |
| vo/ServerVO.java | getId, getName, getIp, getStatus, getCpuUsage, getMemoryUsage, getHostname, getOsName, getOsVersion, getArchitecture, getCpuCores, getMemoryBytes, getLastSeenAt, getDiskUsage, getLatestMetricAt | 0 |  |

## Flyway 结构基线

- V1__create_user_tables.sql · sys_user, sys_login_log
- V2__create_node_assets.sql · ops_node
- V3__create_agent_and_host_metrics.sql · ops_agent_enroll_token, ops_agent, metric_host_sample
- V4__preserve_prototype_tables.sql · agents, metrics
- V5__add_node_ownership.sql · ops_node, ops_agent_enroll_token
- V6__create_gpu_metrics.sql · metric_gpu_snapshot, metric_gpu_sample, metric_gpu_process_sample
- V7__create_knowledge_tables.sql · knowledge_base, knowledge_document
- V8__create_shared_cluster_tables.sql · ops_cluster, ops_cluster_member, ops_node, ops_agent_enroll_token
- V9__workspace_audit_and_token_revocation.sql · ops_action_audit, ops_agent_enroll_token
- V10__create_alert_rules_and_events.sql · ops_alert_rule, ops_alert_event
- V11__incidents_and_gpu_usage.sql · ops_incident, ops_incident_alert, ops_incident_history, ops_investigation_run, ops_diagnosis_report, ops_gpu_usage
- V12__monitoring_details_and_reservations.sql · metric_host_sample, metric_gpu_sample, metric_gpu_process_sample, ops_gpu_usage, ops_alert_rule, ops_incident
- V13__training_jobs.sql · ops_training_job, ops_training_event, ops_training_progress, ops_training_policy, ops_training_linux_identity
- V14__user_sessions_and_resource_memory.sql · ops_training_linux_identity, ai_chat_session, ai_chat_message, ai_user_memory_setting, ai_user_memory, ops_workload_run, ops_workload_sample, ops_workload_profile, ops_workload_prediction, ops_incident_case, ops_resource_subscription, ops_user_notification
- V15__resource_guard.sql · ops_resource_guard, ops_resource_guard_event
- V16__user_long_term_memory.sql · ai_user_memory_setting, ai_user_memory, ai_user_memory_revision, ai_chat_summary, ai_chat_memory_task, ai_memory_index_task
- V17__autonomous_investigation.sql · ops_incident, ops_investigation_run, ops_investigation_policy
- V19__investigation_trace.sql · ops_investigation_run
- V20__investigation_checkpoints.sql · ops_investigation_run, ops_graph_checkpoint, ops_graph_write
- V21__evaluation_runs.sql · ops_evaluation_run
- V22__request_trace.sql · ops_request_trace

## HTTP 对照基准

以原始方法和路径为准。安装后的覆盖率需读取 FastAPI 实际路由校验，命中路由仍要验证响应、授权与数据库变化。

| 方法 | URL | 原控制器与行 |
|---|---|---|
| POST | /api/agent/enroll | AgentAccessController:27 |
| POST | /api/agent/enrollment-tokens | AgentAccessController:24 |
| POST | /api/agent/heartbeat | AgentAccessController:33 |
| POST | /api/agent/metrics | AgentAccessController:40 |
| DELETE | /api/agents/{id} | AgentController:55 |
| GET | /api/agents | AgentController:29 |
| GET | /api/agents/{id} | AgentController:40 |
| POST | /api/agents | AgentController:34 |
| POST | /api/agents/{id}/heartbeat | AgentController:50 |
| PUT | /api/agents/{id} | AgentController:45 |
| DELETE | /api/agent/enrollment-tokens/{id} | AgentManagementController:31 |
| GET | /api/agent/enrollment-tokens | AgentManagementController:26 |
| GET | /api/managed-agents | AgentManagementController:16 |
| POST | /api/managed-agents/{id}/disable | AgentManagementController:21 |
| GET | /api/alert-presets | AlertController:17 |
| GET | /api/alert-rules | AlertController:27 |
| GET | /api/alerts | AlertController:42 |
| GET | /api/alerts/{id} | AlertController:47 |
| POST | /api/alert-presets/apply | AlertController:22 |
| POST | /api/alert-rules | AlertController:32 |
| POST | /api/alerts/{id}/acknowledge | AlertController:52 |
| PUT | /api/alert-rules/{id} | AlertController:37 |
| GET | /api/auth/me | AuthController:38 |
| POST | /api/auth/change-password | AuthController:43 |
| POST | /api/auth/login | AuthController:27 |
| POST | /api/auth/logout | AuthController:32 |
| POST | /api/auth/register | AuthController:48 |
| DELETE | /api/ai/memories | ChatMemoryController:28 |
| GET | /api/ai/chat-memory/settings | ChatMemoryController:24 |
| GET | /api/ai/chat-memory/tasks/{id} | ChatMemoryController:34 |
| GET | /api/ai/memories/{id} | ChatMemoryController:29 |
| GET | /api/ai/sessions/{id}/summary | ChatMemoryController:33 |
| PATCH | /api/ai/memories/{id} | ChatMemoryController:27 |
| POST | /api/ai/chat-memory/retry | ChatMemoryController:26 |
| POST | /api/ai/memories/verify | ChatMemoryController:30 |
| PUT | /api/ai/chat-memory/settings | ChatMemoryController:25 |
| DELETE | /api/ai/sessions/{id} | ChatSessionController:47 |
| GET | /api/ai/sessions | ChatSessionController:32 |
| GET | /api/ai/sessions/{id}/messages | ChatSessionController:52 |
| PATCH | /api/ai/sessions/{id} | ChatSessionController:42 |
| POST | /api/ai/sessions | ChatSessionController:37 |
| POST | /api/ai/sessions/{id}/turns | ChatSessionController:60 |
| POST | /api/ai/sessions/{id}/turns/{request}/finish | ChatSessionController:65 |
| GET | /api/investigation-tasks/{id}/checkpoint | CheckpointController:33 |
| POST | /api/investigation-tasks/{id}/checkpoint | CheckpointController:43 |
| GET | /api/dashboard/summary | DashboardController:20 |
| GET | /api/servers/{serverId}/gpus | GpuManagerController:37 |
| GET | /api/servers/{serverId}/gpus/overview | GpuManagerController:51 |
| GET | /api/servers/{serverId}/gpus/processes | GpuManagerController:57 |
| GET | /api/servers/{serverId}/gpus/{gpuId}/history | GpuManagerController:100 |
| GET | /api/servers/{serverId}/gpus/{gpuId}/latest | GpuManagerController:43 |
| GET | /api/servers/{serverId}/gpu-usage | GpuUsageController:18 |
| PATCH | /api/servers/{serverId}/gpu-usage/{id}/status | GpuUsageController:39 |
| POST | /api/servers/{serverId}/gpu-usage | GpuUsageController:26 |
| PUT | /api/servers/{serverId}/gpu-usage/{id} | GpuUsageController:31 |
| GET | /api/health | HealthController:18 |
| GET | /api/incidents | IncidentController:35 |
| GET | /api/incidents/{id} | IncidentController:45 |
| GET | /api/investigation-traces/{traceId} | IncidentController:32 |
| PATCH | /api/incidents/{id}/status | IncidentController:50 |
| POST | /api/alerts/{alertId}/investigation | IncidentController:18 |
| POST | /api/diagnosis-reports/{id}/review | IncidentController:61 |
| POST | /api/incidents | IncidentController:40 |
| POST | /api/incidents/{id}/investigations | IncidentController:55 |
| POST | /api/servers/{serverId}/training/workloads/{runId}/investigation | IncidentController:26 |
| GET | /api/servers/{server}/investigation-policy | InvestigationPolicyController:11 |
| PUT | /api/servers/{server}/investigation-policy | InvestigationPolicyController:12 |
| POST | /api/investigation-tasks/{id}/progress | InvestigationProgressController:26 |
| DELETE | /api/knowledge-bases/{id} | KnowledgeBaseController:17 |
| GET | /api/knowledge-bases | KnowledgeBaseController:13 |
| GET | /api/knowledge-bases/{id} | KnowledgeBaseController:15 |
| POST | /api/knowledge-bases | KnowledgeBaseController:14 |
| PUT | /api/knowledge-bases/{id} | KnowledgeBaseController:16 |
| DELETE | /api/knowledge-bases/{kb}/documents/{doc} | KnowledgeDocumentController:43 |
| GET | /api/knowledge-bases/{kb}/documents | KnowledgeDocumentController:22 |
| GET | /api/knowledge-bases/{kb}/documents/{doc} | KnowledgeDocumentController:27 |
| POST | /api/knowledge-bases/{kb}/documents | KnowledgeDocumentController:33 |
| POST | /api/knowledge-bases/{kb}/documents/{doc}/reindex | KnowledgeDocumentController:48 |
| DELETE | /api/internal/knowledge/bases/{kb} | KnowledgeInternalController:12 |
| DELETE | /api/internal/knowledge/documents/{doc} | KnowledgeInternalController:11 |
| PATCH | /api/internal/knowledge/documents/{doc}/index-status | KnowledgeInternalController:10 |
| GET | /api/metrics/agents/{agentId}/details | MetricController:48 |
| GET | /api/metrics/agents/{agentId}/history | MetricController:44 |
| GET | /api/metrics/agents/{agentId}/latest | MetricController:40 |
| GET | /api/metrics/agents/{agentId}/overview | MetricController:52 |
| GET | /api/metrics/clusters/{clusterId}/details | MetricController:60 |
| GET | /api/metrics/clusters/{clusterId}/overview | MetricController:56 |
| GET | /api/metrics/recent | MetricController:35 |
| POST | /api/metrics | MetricController:29 |
| GET | /api/servers/{serverId}/gpus/{gpuId}/trends | MonitoringTrendController:23 |
| GET | /api/servers/{serverId}/metrics/trends | MonitoringTrendController:17 |
| GET | /api/redis/status | RedisStatusController:16 |
| GET | /api/ai/traces/{traceId} | RequestTraceController:80 |
| POST | /api/ai/traces | RequestTraceController:59 |
| GET | /api/servers/{node}/resource-guard | ResourceGuardController:17 |
| POST | /api/agent/resource-guard/sync | ResourceGuardController:32 |
| POST | /api/servers/{node}/resource-guard/check | ResourceGuardController:27 |
| PUT | /api/servers/{node}/resource-guard | ResourceGuardController:22 |
| DELETE | /api/resources/subscriptions/{id} | ResourceNotificationController:54 |
| GET | /api/resources/notifications | ResourceNotificationController:59 |
| GET | /api/resources/notifications/stream | ResourceNotificationController:15 |
| GET | /api/resources/subscriptions | ResourceNotificationController:36 |
| POST | /api/resources/notifications/{id}/read | ResourceNotificationController:64 |
| POST | /api/resources/subscriptions | ResourceNotificationController:41 |
| GET | /api/servers | ServerController:21 |
| GET | /api/servers/{id} | ServerController:26 |
| GET | /api/servers/{nodeId}/metrics | ServerMetricController:36 |
| GET | /api/servers/{nodeId}/metrics/latest | ServerMetricController:30 |
| GET | /api/servers/{serverId}/training/jobs | TrainingJobController:22 |
| GET | /api/servers/{serverId}/training/jobs/{id} | TrainingJobController:33 |
| GET | /api/servers/{serverId}/training/jobs/{id}/analysis | TrainingJobController:76 |
| GET | /api/servers/{serverId}/training/policy | TrainingJobController:81 |
| POST | /api/servers/{serverId}/training/jobs | TrainingJobController:27 |
| POST | /api/servers/{serverId}/training/jobs/{id}/process | TrainingJobController:62 |
| POST | /api/servers/{serverId}/training/jobs/{id}/progress | TrainingJobController:68 |
| POST | /api/servers/{serverId}/training/jobs/{id}/recheck | TrainingJobController:46 |
| POST | /api/servers/{serverId}/training/jobs/{id}/state | TrainingJobController:54 |
| PUT | /api/servers/{serverId}/training/identity | TrainingJobController:94 |
| PUT | /api/servers/{serverId}/training/jobs/{id} | TrainingJobController:38 |
| PUT | /api/servers/{serverId}/training/policy | TrainingJobController:86 |
| DELETE | /api/ai/memories/{id} | UserMemoryController:55 |
| DELETE | /api/servers/{server}/training/incident-cases/{id} | UserMemoryController:85 |
| GET | /api/ai/memories | UserMemoryController:45 |
| GET | /api/ai/memory/settings | UserMemoryController:35 |
| GET | /api/servers/{server}/training/incident-cases | UserMemoryController:60 |
| GET | /api/servers/{server}/training/incident-cases/{id} | UserMemoryController:66 |
| POST | /api/ai/memories | UserMemoryController:50 |
| POST | /api/servers/{server}/training/incident-cases | UserMemoryController:71 |
| POST | /api/servers/{server}/training/incident-cases/{id}/review | UserMemoryController:79 |
| PUT | /api/ai/memory/settings | UserMemoryController:40 |
| GET | /api/servers/{serverId}/training/resource-presets | WorkloadAdvisorController:19 |
| GET | /api/servers/{serverId}/training/workload-analysis | WorkloadAdvisorController:29 |
| GET | /api/servers/{serverId}/training/workloads/{id}/resource-suggestion | WorkloadAdvisorController:24 |
| GET | /api/servers/{serverId}/training/capacity | WorkloadController:62 |
| GET | /api/servers/{serverId}/training/runtime-contention | WorkloadController:14 |
| GET | /api/servers/{serverId}/training/workloads | WorkloadController:24 |
| GET | /api/servers/{serverId}/training/workloads/{id} | WorkloadController:30 |
| GET | /api/servers/{serverId}/training/workloads/{id}/prediction | WorkloadController:53 |
| GET | /api/servers/{serverId}/training/workloads/{id}/profile | WorkloadController:48 |
| POST | /api/servers/{serverId}/training/workloads/{id}/confirm | WorkloadController:41 |
| DELETE | /api/workspace/members/{userId} | WorkspaceController:48 |
| GET | /api/workspace | WorkspaceController:23 |
| GET | /api/workspace/audit | WorkspaceController:18 |
| GET | /api/workspace/members | WorkspaceController:28 |
| PATCH | /api/workspace/members/{userId}/role | WorkspaceController:38 |
| PATCH | /api/workspace/members/{userId}/status | WorkspaceController:43 |
| POST | /api/workspace/members | WorkspaceController:33 |

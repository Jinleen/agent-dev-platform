# U8 Definition of Done 审计矩阵

## Product Contract 追踪

下表是本轮收尾审计的范围级追踪；“本地证据”指当前工作树中的实现与测试，“边界”指计划明确延后的部署或平台演练，不把后者误报为已完成。

| 要求/流程 | 实现与本地证据 | 结论 |
| --- | --- | --- |
| R1-R6、F1、AE3、AE5 | `workspace/discovery.py`、`workspace/registry.py`、`workspace/context.py`、`tests/test_workspace_discovery.py`、`tests/test_workspace_registry.py`、`tests/test_workspace_portability.py` | pass；独立仓库、Monorepo、稳定身份、只读导入、导出/rebind 已覆盖 |
| R7-R11、F2、AE6 | Capsule/Context Compiler、InstructionManifest、规则冲突检测；`tests/test_context_compiler.py`、`tests/test_codex_app_server_provider.py` | pass；来源、版本、hash 漂移和冲突均结构化阻塞 |
| R12-R14、F2/F3、AE4 | `scheduler.py`、`coordinator.py`、DAG/Lease/CAS/fencing；`ControlService.worker_start` 提供 claim -> isolated Checkout -> WorkerProvider 链路；`tests/test_scheduler.py`、`tests/test_coordinator.py`、`tests/test_run_recovery.py` | pass；静态 DAG、受限并发、恢复和迟到结果已验证；正常 Run 也可从 daemon 入口启动 Worker |
| R15-R18、R32、F3、AE7/AE9 | `workspace/git.py`、`workspace/registry.py`、`tests/test_git_repository_inspector.py`、`tests/test_checkout_manager.py` | pass；unborn/dirty 仅允许发现和规划，写入必须使用确认基线的隔离 Checkout |
| R19-R20、F3、AE4 | Provider ports、Fake Provider、Codex App Server Provider；`tests/test_worker_provider_contract.py`、`tests/test_fake_worker_provider.py`、`tests/test_codex_app_server_provider.py`、真实 smoke | pass；Provider 不承担领域状态写入，Handoff/Artifact 有来源绑定 |
| R21-R25、F4、AE1-AE3、AE8 | `execution/integrator.py`、`verification.py`、`experiments.py`、`learning.py`、`tests/test_integrator.py`、`tests/test_verification_pipeline.py`、`tests/test_cross_project_experiments.py`、`tests/test_learning_ownership.py` | pass；集成、验证、Commit Grant、跨项目 provenance、知识归属闭环 |
| R26-R28、F5、AE4/AE8 | daemon、CLI、MCP JSON-RPC、HTTP、SQLite 事件与 fencing；`tests/test_daemon_api.py`、`tests/test_cli.py`、`tests/test_mcp_bridge.py`、`tests/test_control_plane_end_to_end.py` | pass；Plugin 为薄入口，MCP 完成 initialize/tools/list/tools/call，状态在用户数据目录持久化，远程动作不被本地授权提升 |
| R29-R30、F1/F5、AE3/AE5 | `workspace/registry.py` portability、ControlService/CLI workspace-export/import、Plugin manifest/安装文档；`tests/test_workspace_portability.py`、`tests/test_plugin_bundle.py` | pass；导出排除密钥/绝对路径，用户入口可导出、导入并显式 rebind，Plugin 生命周期不触碰项目数据 |
| R31、F5 | Provider/remote-runner protocol 文档与端口边界；`docs/remote-runner-protocol.md`、`docs/architecture.md` | pass（兼容边界）；远程 Worker 生产实现明确延期 |

| F1-F5 总结 | discovery/import -> contract/DAG -> isolated worker -> integration/verification/learning -> resume/migration | pass（本地闭环） |
| AE1-AE9 总结 | 独立仓库、Monorepo、既有 Agent 文档、重启恢复、迁移、冲突、unborn、授权、dirty baseline | pass（本地 fake/临时 Git/真实 Codex 证据）；真实 benchmark、断电和其他平台为后续演练 |

| 条目 | 证据 | 状态 | 后续 |
| --- | --- | --- | --- |
| R7 Project Capsule 持久快照、revision、来源 | `ProjectCapsuleSnapshot`、ContextBundle 引用、持久化测试 | pass | 已完成 |
| R13/R17 重启恢复与租约回收 | daemon recovery tests、ProviderExecutionIdentity recovery tests、真实 Codex v2 start/reconcile smoke、endpoint 与 provider PID start-time 校验、安全旧进程 reaper、Lease+identity 单事务 adoption、真实 in-flight turn SIGKILL→新进程 `thread/resume` smoke、turn identity miss blocker、Provider callback durable fencing | pass (本地运行时) | 其他 Codex 版本/账号策略仍需显式 opt-in smoke；无法恢复的 rollout 必须记录 blocked/superseded |
| R26/R28 endpoint 与单写者 daemon | endpoint integrity tests、PID start-time fencing、启动/停止并发回归、lock/restart tests | pass | 仅保留其他 Codex 版本的兼容性演练为后续扩展 |
| F1 扫描边界 | discovery budget tests | pass | 已完成 |
| R22 CE plan/work/review/verification/compound | Run template metadata/gates | pass | 已完成顺序门禁 |
| R23 实验 provenance | ExperimentProvenance、raw/report Artifact 绑定、registry tests | pass | 真实 benchmark runner 的环境采集仍是后续扩展 |
| R25 知识归属与原子落盘 | learning ownership/materialize tests | pass | 已完成受控落盘；Artifact GC 采用 durable-first 和显式保守回收 |
| 查询与协议稳定性 | HTTP/MCP/CLI parity tests、稳定 cursor pagination tests、`/v1/capabilities` schema | pass | 后续版本可扩展 action 参数 schema |
| P1 remediation: grant binding / stale provider / HTTP drain / bounded cleanup | `IntegrationResult` approval binding、reconciliation exact-match、provider callback durable fencing、Artifact registration fencing、tracked HTTP request drain、HTTP body timeout、Git subprocess timeout、Provider stop finally cleanup、startup reconciliation isolation；`tests/test_integrator.py`、`tests/test_coordinator.py`、`tests/test_artifact_store.py`、`tests/test_http_server.py`、`tests/test_daemon_api.py` | pass | 真实多进程/断电演练仍为部署级后续 |
| P2 remediation: bounded locks / runtime maintenance | `workspace/locks.py`、Artifact/Integrator lock timeout、Inspector timeout 分类、Coordinator maintenance tick、daemon maintenance thread 与 bounded/deferred shutdown；`tests/test_file_locks.py`、`tests/test_integrator.py`、`tests/test_coordinator.py`、`tests/test_daemon_api.py` | pass | 真实网络文件系统、恶意 hook 与长时 Provider 压力仍需部署演练 |

## 风险表

| 风险 ID | 等级 | 影响 | 触发条件 | 当前缓解 | 验证证据 | Owner | 后续动作 | 阻塞交付 |
|---|---|---|---|---|---|---|---|---|
| U8-R1 | P1 | Codex 进程中断后可能无法证明 turn 终态或错误绑定历史 turn | daemon 重启、stdio 断连、PID 被复用、历史 turn ID 缺失 | 独立 ProviderExecutionIdentity、PID start-time、thread/turn、epoch/fencing；旧 PID 已退出时允许在 Lease/fencing 约束下调用 `thread/resume`；v2 增量 JSONL 缓冲和异步完成通知适配；恢复时读取嵌套 thread history 的 terminal turn；指定 turn ID 未命中直接 blocked；历史 `inProgress` 无法证明时直接 blocked/superseded | `tests/test_run_recovery.py`、`tests/test_codex_app_server_provider.py`、真实 Codex smoke、Codex preflight | 已完成当前机器 Codex 0.147.0 的真实进程中断/重连证据；其他版本或 rollout 尚未持久化时仍按设计阻断 | 否（本地运行时证据已满足） |
| U8-R2 | P2 | 远程测试脚本被替换或 payload 越界 | scripts/payload 目录权限异常、symlink 或路径逃逸 | owner、权限、regular-file、canonical path、白名单 command | `tests/test_remote_runner.py` | Runner | 部署级脚本清单和 callback 签名 | 否 |
| U8-R3 | P1 | Git 已 commit 但 SQLite 未完成可能出现状态分裂 | commit 后 daemon 崩溃、SQLite consume/CAS 失败、HEAD 漂移、同树异父或 grant 过期 | commit 后不回滚 Git；恢复必须同时满足 exact tree、`HEAD^ == integration.base_sha`、active grant 和 passed evidence；Grant 消费与 IntegrationResult finalize 使用同一 SQLite transaction；每个分支写结构化事件 | `tests/test_integrator.py` finalize/CAS/幂等注入、同树异父冲突；`tests/test_daemon_recovery_matrix.py` 真实 daemon stop→start committed、grant consumed blocked、HEAD drift conflict | Integrator/Daemon | 真实 SQLite 断电无法在标准 unittest 中安全模拟；连接级故障仍由应用层注入覆盖，部署前需运行文件系统级演练 | 否（当前本地矩阵已覆盖可安全自动化的 P1） |
| U8-R4 | P2 | 大列表分页漂移或跨查询复用 cursor | 多会话并发新增/删除实体，cursor 过期 | 稳定 ID 排序、scope 绑定、15 分钟 TTL、1-200 page size | `tests/test_control_service.py`、CLI/MCP parity | Protocol | 增加删除/并发快照语义与 action 参数 schema | 否 |
| U8-R5 | P2 | 性能实验结果无法复现或原始数据丢失 | 缺 build/toolchain/runtime/env/raw/report | ExperimentProvenance 强制统一，raw/report Artifact 绑定 | `tests/test_cross_project_experiments.py` | Experiments | 真实 benchmark runner 自动采集环境 | 否 |
| U8-R6 | P2 | 真实 Codex capability/schema 随版本变化 | Codex CLI 升级 | 启动实时 preflight、版本/schema digest、稳定 capability schema；报告以 0600 权限原子持久化供跨重启诊断，绝不替代实时门禁 | `codex_capabilities --check`、`tests/test_codex_capabilities.py` | Provider | 能力报告 TTL/版本迁移与目标环境演练 | 否 |
| U8-R7 | P2 | 知识写入冲突需人工处理 | LearningProposal 目标文件已被修改 | owner scope、批准 WorkItem、原子写入和冲突拒绝 | `tests/test_learning_ownership.py` | Learning | 增加可回滚知识 Artifact 与冲突 diff | 否 |
| U8-R8 | P3 | 多仓库/Monorepo 复杂共享文件场景覆盖不足 | 同一仓库多个 Project 并发修改共享路径 | repository 级锁、scope/CAS 检查 | checkout/integrator tests | 增加双 Project 真实端到端矩阵 | 否 |
| U8-R9 | P2 | 同 digest Artifact 并发发布或失败清理可能破坏共享文件，或旧 generation 注册已发布 metadata | 两个 Provider 同时首次写入同一内容；metadata 保存失败；GC 与发布并行；daemon 接管后的迟到注册 | durable-first；原子 create-if-absent；完整 digest 锁；非阻塞轮询与有界 SLA；发布后 hash 校验；metadata 不可查询时 GC 保守跳过；显式 GC 仅回收已验证孤儿文件；Coordinator 接收输出时在整个 SQLite transaction 提交前持有对应 digest 锁，所有 provider/Coordinator metadata 写入均携带 fencing token | `tests/test_artifact_store.py`、`tests/test_file_locks.py`：并发发布、失败/成功竞态、提交后异常、tamper、无 query API、显式 GC、register 完整性、旧 token 注册拒绝、锁超时 | ArtifactStore/Coordinator | 仍需部署级多进程/网络文件系统 stress；本地 Linux 文件锁语义已覆盖 | 否 |
| U8-R23 | P2 | 恢复后的 Provider/Lease 无运行期驱动可能长期保持 running | daemon 只在启动时恢复，未续租或 reconcile | Coordinator maintenance tick 与 daemon maintenance thread 周期性驱动续租、过期回收、Provider reconcile、Git reconciliation；每条记录失败隔离并写事件；停止等待有界，超时进入 deferred cleanup 并保留 lock 至 tick 退出 | `tests/test_coordinator.py::test_maintenance_tick_renews_lease_and_reconciles_provider`、`tests/test_daemon_api.py::test_maintenance_loop_drives_coordinator_and_integrator`、`tests/test_daemon_api.py::test_stop_defers_cleanup_when_maintenance_tick_exceeds_timeout` | Coordinator/Daemon | 真实长时 Provider、进程冻结和系统休眠演练 | 否 |
| U8-R24 | P2 | Provider 异常输出可能无限增长内存或破坏 UTF-8 边界 | 恶意/损坏 App Server 输出超大 JSONL 行、连续无换行数据或多字节字符跨 read chunk | transport 保留字节缓冲后按完整行 UTF-8 解码；单行 1 MiB、总缓冲 2 MiB 默认上限，可通过 Settings 显式调整且保持总量不小于单行 | `tests/test_codex_app_server_provider.py` 行上限与 split UTF-8 测试、Codex smoke | Provider | 真实高并发协议噪声压力测试 | 否 |
| U8-R25 | P1/P2 | Codex capability preflight 可能在 daemon 发布 endpoint 前被半包或无界命令输出卡住/耗尽内存 | 异常 App Server 不发送换行、`--help`/schema generation 持续输出 | preflight 使用非阻塞字节读取、deadline、256 KiB 总输出上限；transport 限制 pending notification 数量和字节数；超限结构化阻断 | `tests/test_codex_capabilities.py` partial JSONL、metadata output cap；Provider notification limit tests | Provider/Daemon | 目标环境高并发噪声压力测试 | 否 |
| U8-R10 | P1 | 未冻结 instruction source 或内容 hash 可能影响 Agent | App Server 返回额外 AGENTS/指令来源；checkout 内容漂移 | InstructionManifest 路径集合与 per-source SHA-256 严格校验；start/resume 前读取受控 checkout 文件 | `tests/test_codex_app_server_provider.py` extra/malformed/hash-drift blocker | Provider/Context | 已清零 | 否 |
| U8-R12 | P2 | 旧 daemon 可绕过 fencing 修改 IntegrationResult | 旧 generation 调用通用 CAS；Git/SQLite reconciliation 并发提交 | IntegrationResult 禁止通用 `compare_and_set`；await approval、conflict 和 reconciliation 使用 fenced write；reconciliation 在 repository lock 内完成 tree/grant/evidence/finalize | `tests/test_integrator.py`、`tests/test_daemon_recovery_matrix.py`、249 项全量回归 | Store/Integrator | 真实 SQLite 断电和高并发 Git stress 仍需部署演练 | 否 |
| U8-R16 | P2 | 恢复时可能将错误 Commit Grant 绑定到 IntegrationResult | 多个同仓库/同 tree/base/evidence Grant 并存；旧 IntegrationResult 没有授权绑定 | Commit 前持久化 grant/request 的 ID、principal、resource、parameters、scope；reconcile 要求精确匹配，旧未绑定记录在多 Grant 时 blocked | `tests/test_integrator.py::test_reconciliation_blocks_when_multiple_unbound_grants_match`、全量回归 | Integrator/Approvals | 迁移旧 durable rows 时保守人工 rebind | 否 |
| U8-R17 | P2 | 旧 generation Provider callback 在 fenced CAS 前发布 Artifact/事件 | daemon 接管后迟到 callback；provider reconcile 先执行 | callback 入口先校验 durable fencing；ArtifactStore 发布和已发布内容注册均使用当前 token；HTTP stop 的五秒 drain 阈值仅记录诊断，资源锁一直保持到在途 handler 退出 | `tests/test_coordinator.py::test_provider_reconcile_checks_durable_generation_before_provider_call`、`tests/test_artifact_store.py` fenced register、`tests/test_daemon_api.py` real in-flight drain、全量回归 | Coordinator/Provider/Daemon | 真实长请求和多进程 callback stress | 否 |
| U8-R13 | P2 | capsule refresh 的读写契约或自定义 endpoint 配置不一致 | refresh 改变持久 capsule；用户设置 `AGENT_DEV_ENDPOINT_PATH` | `capsule_refresh` 要求 command_id 并进入 MUTATING；CLI/MCP 使用 `load_settings()` endpoint；默认 DB 固定在用户 data dir；FastAPI 与 CLI 共用安全 token loader；approval_issue 获取 daemon lock 后才允许离线写入 | `tests.test_cli`、`tests.test_mcp_bridge`、`tests.test_control_service`、配置/全量回归、token/schema 专项回归 | Interfaces/Config | token loader 仍需部署级权限演练；离线 approval 仍是显式停 daemon 操作 | 否 |
| U8-R11 | P2 | HTTP stop 长时间 pending，或 start/stop 交叉导致无锁孤儿 daemon | stop 请求与后台清理存在竞态；启动初始化尚未完成；handler 或 maintenance tick 长时间未退出 | stop 完成事件、STARTING 状态与 owner、请求线程跟踪；request drain 五秒阈值后继续等待非 stop handler；maintenance stop 使用独立有限阈值，超时写事件并 deferred cleanup；在真正退出前不释放 server/service/endpoint/lock；并发 stop 等待启动完成 | `tests/test_daemon_api.py` 并发 start/stop 阻塞、真实 loopback in-flight request 在 stop drain 期间保持 lock、maintenance 超时后延迟清理、HTTP stop→立即 restart smoke | Daemon/API | 真实长请求 drain 压测、handler cancel policy 与运维超时告警仍需部署演练 | 否 |
| U8-R14 | P1 | endpoint PID 被回收复用后旧 endpoint 被误信任 | daemon 重启或 PID reuse；旧 endpoint 缺少启动时间 | endpoint 持久化 Linux `/proc/<pid>/stat` start-time，读取时严格比对；旧格式、权限异常、无法验证均 fail closed | `tests/test_daemon_api.py`、`tests/test_cli.py`、`tests/test_mcp_bridge.py` | Interfaces | 非 Linux 平台无法证明时按设计拒绝；需跨平台部署演练 | 否 |
| U8-R15 | P1/P2 | daemon 重启 resume 后旧 Codex 进程继续写 checkout，形成双执行 | 旧 PID 仍存活且 start-time 匹配；新 App Server resume 成功 | resume 成功后仅在 PID+start-time+独占 PGID 严格匹配时 SIGTERM/SIGKILL 回收；身份不完整/复用/权限异常时 fail closed 并记录 blocked | `tests/test_run_recovery.py`、Provider recovery 事件路径；真实 Codex 进程 smoke 需显式 opt-in | Coordinator/Provider | 仍需真实长时 in-flight reaper 演练 | 否 |
| U8-R18 | P1 | HTTP 半包请求可永久占用 daemon request thread，阻断 stop drain | `Content-Length` 大于已发送 body，客户端保持连接 | handler socket read timeout；超时返回结构化 `invalid_request`，request tracker 最终释放线程 | `tests/test_http_server.py::test_partial_request_body_times_out_and_server_can_drain`、daemon drain 回归 | HTTP/Daemon | 真实恶意客户端长连接压测 | 否 |
| U8-R19 | P1 | Git hook/损坏仓库导致 Integrator 子进程永久阻塞 | `git apply`、`commit`、`rev-parse` 或 restore 命令卡住 | 所有 Integrator Git 调用统一 30 秒 timeout；转换为 `git_timeout`，restore 超时不覆盖主错误 | `tests/test_integrator.py::test_git_timeout_is_reported_as_structured_integration_failure`、全量回归 | Integrator | 文件系统/恶意 hook 部署演练 | 否 |
| U8-R20 | P1 | `provider.stop()` 异常跳过 durable identity 终态与内存 handle 清理 | Provider 完成/失败/关闭时 stop 抛错 | 统一 `try/finally` stop helper；记录 `provider.stop_failed`，无论 stop 结果都更新 identity 并移除 handle；已持久化终态不回滚 | `tests/test_coordinator.py::test_provider_stop_failure_still_finalizes_identity_and_handle`、全量回归 | Coordinator | 外部 Provider 进程级 stop 压测 | 否 |
| U8-R21 | P1 | 单条损坏 IntegrationResult/Checkout 或 repository lock 异常阻断 daemon endpoint 发布 | daemon 启动 reconciliation 遇到坏记录或 Git 异常 | 每条 integration 独立保护并记录 blocked 事件；启动采用 fail-safe，仍发布 endpoint 供本地修复 | `tests/test_daemon_api.py::test_startup_reconciliation_failure_does_not_block_endpoint`、reconciliation 矩阵、全量回归 | Daemon/Integrator | 断电/损坏仓库启动演练 | 否 |
| U8-R22 | P2 | Codex Provider transport close 异常残留内存 run，后续恢复命中 stale already-started | Provider stop 时 transport.close 抛错 | Provider `stop()` 用 `try/finally` 移除 `_runs`；Coordinator 另行清理 durable identity 和 handle | `tests/test_codex_app_server_provider.py::test_stop_forgets_run_when_transport_close_fails`、全量回归 | Codex Provider | 真实进程 stop/stream close 压测 | 否 |

审计等级约定：P0/P1 必须清零；P2 要么本轮修复，要么写入 residual 文档并有明确 owner、验证和复查动作；P3 不扩大本轮范围。

## 本轮推荐方案实现（U8.x）

- 默认 `strict-local` 与可显式选择的 `compatible` 配置模式；daemon data/SQLite/Checkout/Artifact 路径检测已知 NFS、CIFS、FUSE 等非本地文件系统，严格模式在启动前拒绝。
- SQLite 固定 WAL + `synchronous=FULL`，启动执行 `integrity_check`；新增只读完整性、WAL checkpoint 与一致性 `backup_to()` 诊断接口。
- Artifact 临时文件写入后同步文件与父目录；保留 durable-first、完整 digest 锁和保守显式 GC。
- Git 子进程禁用 system/global 配置并设置 `core.hooksPath=/dev/null`；HTTP 增加 body/header/concurrency 配额。
- Provider 增加 monotonic runtime watchdog 与时钟异常审计；Codex preflight 固定已验证主版本范围并继续以实时 schema/canary 作为执行授权来源。
- Benchmark 环境快照采集、同仓库重叠 Monorepo Project 写入串行门禁、Experiment/Learning CLI/MCP action parity、资源审计和 Plugin manifest/pyproject/技能/MCP companion 一体化校验均已接入。

新增 `tests/test_risk_governance.py`；当前全量测试为 306 passed、2 skipped。

结论：U8-R1/U8-R3/U8-R10/U8-R11/U8-R12/U8-R14/U8-R18/U8-R19/U8-R20/U8-R21 以及 U8-R16/U8-R17 均已完成本地 P1 整改并有回归证据，U8-R24/U8-R25 已完成本地边界实现并保留真实压力演练。表中保留原始等级用于说明触发影响；当前剩余项均按 P2/P3 处理。Artifact GC 的多进程/网络文件系统语义、真实 SQLite 断电、其他 Codex 版本、恶意 hook/长连接部署压测和部署级 benchmark 仍属于 P2/P3 扩展，不阻塞当前本地交付审查。

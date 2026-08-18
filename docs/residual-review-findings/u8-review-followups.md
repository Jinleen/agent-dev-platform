# U8 审查后续项

> 状态说明：本文前半部分保留历次审查的收敛记录。2026-08-18 正式复审又确认了新的阻塞项，当前结论以文末“正式复审待办”为准；“P1 已清零”等历史描述不再代表当前状态。

U8 本轮已清零确认的 P1：CAS revision 单调性、daemon 启动恢复、状态/Event 事务一致性、HTTP stop 资源回收、查询旧值缓存、foreground shutdown、取消事务外 interrupt、标准 HTTP loopback/token 边界和 Grant issuance 角色隔离。

已在本轮收敛的项目：

- endpoint discovery 已增加 endpoint 文件 owner/0600、token 路径归属、PID 活性和 Linux PID start-time 校验；旧 endpoint、PID 复用或无法验证时 fail closed。回归证据：`tests/test_daemon_api.py`、`tests/test_cli.py`、`tests/test_mcp_bridge.py`。
- workspace discovery/register 已增加授权根、深度、仓库数量、总字节限制和敏感目录拒绝；回归证据：`tests/test_workspace_discovery.py`。
- FastAPI legacy surface 已统一 loopback + daemon token 校验；CLI/FastAPI 共用 owner、0600、regular-file、symlink、data-dir 边界校验；缺少 token 文件或 bearer token 时拒绝请求。

- RemoteRunner 的脚本目录和 payload 路径已增加 regular-file、symlink、权限和受控临时目录检查；仍需在真实远程执行器启用前进行部署级审计。
- daemon 重启已持久化 ProviderExecutionIdentity，恢复前校验 PID start-time；旧 PID 已退出时允许在 Lease/fencing 约束下调用 provider resume，PID 仍活跃但 start-time 不匹配时继续阻断。Codex v2 已适配嵌套 thread/turn、异步 `turn/completed` 和增量 JSONL 缓冲，恢复时会读取嵌套 thread history 的 terminal turn；persisted turn ID 未命中时直接 blocked，历史 `inProgress` 无法证明时直接 blocked/superseded。冻结 InstructionManifest 还记录 per-source SHA-256，start/resume 前验证 checkout 内容未漂移。已通过真实 Codex 0.147.0 的 in-flight turn SIGKILL→新进程 `thread/resume` 故障注入，终态为 interrupted 且 reconcile 幂等；其他版本/rollout 未持久化时仍记录 blocked/superseded。
- 跨系统 Git commit 与 SQLite 状态的崩溃恢复已增加 Integrator reconciliation、daemon 启动接线；commit 后 SQLite finalize 失败不再回滚 Git，且每个 blocked/conflict/pending/committed 分支均写结构化事件。应用层 SQLite finalize failure、无 grant 和幂等路径，以及真实 daemon stop→start 的 committed、grant consumed blocked、HEAD drift conflict 矩阵均有测试；真实 SQLite 断电仍保留为部署级演练。
- 查询接口已增加稳定 cursor 分页和 `/v1/capabilities` 版本化 action schema。实验已增加工具链/构建/运行环境快照、原始测量和规范化报告绑定。
- ArtifactStore 同 digest 并发发布已改为 durable-first 的原子 create-if-absent，使用完整 digest 锁并在发布后再次校验 hash；metadata 保存失败不删除已发布文件。显式 `reclaim_unreferenced()` 仅在 store 提供可用 query、文件名与内容 hash 一致且持有 digest 锁时回收孤儿文件；无 query API 或 metadata 查询失败时保守跳过。Coordinator 接收输出时在外层 SQLite transaction 提交前保持 digest 锁，避免 GC 看到未提交 metadata。回归覆盖并发首次发布、一方失败一方成功、提交后异常、tamper、无 query API 和显式 GC。
- ArtifactStore 接收已有 Artifact 时也通过 `ArtifactStore.register()` 在同一 digest 锁下校验和注册；仍需部署级多进程/网络文件系统 stress。
- 本轮进一步将 `ArtifactStore.register()` 与 Coordinator 输出接收路径接入当前 daemon fencing token：接管后的旧 token 即使面对已发布内容也不能注册 metadata。`tests/test_artifact_store.py` 覆盖旧 token 拒绝和新 generation 成功注册。
- IntegrationResult 已禁止通用 CAS，await approval、conflict 和 Git reconciliation 均使用 daemon fencing；reconciliation 在 repository lock 内重新读取 Git tree/HEAD，并校验 `HEAD^ == integration.base_sha`、active grant 与 passed verification Artifact 后才 finalize；Grant 消费与 IntegrationResult committed 写入使用同一 SQLite transaction。`capsule_refresh` 已归类为幂等写命令，CLI/MCP 使用配置中的 endpoint，默认 SQLite 位于用户 data dir。Daemon.stop 已增加并发幂等等待，STARTING 状态下 stop 会等待启动完成；CLI `approval_issue` 只在获取 daemon lock、确认 daemon 停止后离线写入；旧 schema 的 `integration_results.repository_id` 外键会在迁移时重建补齐。
- HTTP `/v1/daemon/stop` 已等待后台清理完成后再返回 `stopped`，`Daemon.stop()` 改为异常安全地释放 server、service、endpoint 和 lock；启动/停止交叉不会释放未完成启动所持有的 lock。请求 drain 在五秒阈值后写 `daemon.request_drain_timeout` 事件并继续等待，不会先释放 lock；真实 loopback 阻塞请求证明第二个 daemon 在 drain 期间仍被拒绝，待请求退出后才允许重启。
- Provider resume 成功后，Coordinator 仅在 PID、start-time 和独占 process group 严格匹配时回收旧 Codex 进程；Lease adoption 与 ProviderExecutionIdentity 更新在同一 SQLite transaction 中完成。无法证明旧进程身份时 fail closed 并记录 `provider.reaper_blocked`。
- 本轮可靠性复审新增的 HTTP 半包、Git 子进程无限等待、Provider stop 异常清理和启动 reconciliation 阻断问题已收敛：HTTP request socket 有有限读取超时并返回结构化 `invalid_request`；Integrator 的所有 Git 调用共享 30 秒 timeout 并将超时归类为 `git_timeout`；Coordinator 统一使用 `try/finally` 清理 Provider handle，即使 stop 抛错也记录事件、更新 durable identity 并释放内存句柄；daemon 启动 reconciliation 按记录隔离，单条损坏记录只产生 blocked 审计事件，不阻断 endpoint 发布。回归证据：`tests/test_http_server.py`、`tests/test_integrator.py`、`tests/test_coordinator.py`、`tests/test_daemon_api.py`。
- CLI approval 的身份边界仍是“当前 OS 用户 + 本地交互 TTY + daemon lock”，不能防御同一 Unix 用户下的恶意进程；这属于部署身份模型限制，不在本地单用户 daemon 内额外伪造进程级隔离。
- 复审又发现 Codex Provider 自身的 `stop()` 在 `transport.close()` 抛错时可能残留 `_runs`；现已用 `try/finally` 保证 provider 内存 run 也被移除，并由 `tests/test_codex_app_server_provider.py::test_stop_forgets_run_when_transport_close_fails` 覆盖。
- 本轮完成性审计发现并已收敛三个真实入口缺口：`agent-dev-mcp` 已实现 MCP JSON-RPC `initialize`/`tools/list`/`tools/call`（保留旧行协议兼容）；`workspace_export`/`workspace_import` 已进入 ControlService 与 CLI；`worker_start` 已接入 daemon 的 claim -> Checkout -> WorkerProvider 链路。CLI `daemon-stop` 对 `stop_pending` 输出状态并返回非零。回归证据：`tests/test_mcp_bridge.py`、`tests/test_cli.py`、`tests/test_control_service.py`。

这些项目不应被当前回归测试结果误报为“所有外部环境风险已完成”。截至该轮审查时本地 P1 证据曾被判断为已清零；该判断已被 2026-08-18 正式复审取代。Codex 其他版本、真实 SQLite 断电和部署级 benchmark 仍需在对应环境中显式演练。

## U8.x 收敛与部署边界

本轮已将 strict-local、SQLite 完整性/备份、Artifact 父目录同步、Git hook 隔离、HTTP 配额、Provider watchdog、Benchmark 环境采集、Monorepo ownership 串行门禁、Experiment/Learning 入口、资源审计和 Plugin bundle 校验接入代码与本地回归。以下仍不能由普通单元测试替代：真实断电与 WAL 恢复、NFS/CIFS/FUSE 目标挂载上的多进程压力、长连接/恶意 hook 压测、系统休眠/冻结后的 Provider 重连、其他 Codex rollout/版本，以及同一 Unix 用户下的恶意进程隔离。strict-local 的策略是识别到已知不安全挂载即阻断；未知或无法读取 mountinfo 时保留诊断并要求部署检查，不宣称已证明安全。

## 2026-08-18 正式复审待办

来源：`ce-code-review` run `20260818-171137-0622203f`。审查覆盖 93 个文件；独立验证保留 8 个 P1 和 2 个 P2。完整临时报告位于 `/tmp/compound-engineering-1000/ce-code-review/20260818-171137-0622203f/report.md`，本节是仓库内的持久权威待办。

### 合入与发布门禁

- 当前分支状态为 `Not ready`。
- 所有 P1 必须在 merge 或 release 前关闭，并由对应回归测试及完整测试套件证明。
- P2 只能在记录风险、责任人和后续处理条件后由用户明确接受延期；未明确接受时仍应修复。
- schema v6 发布前必须完成代表性数据库的升级、备份、完整性检查和恢复演练；代码回滚不等于数据回滚。
- 在以上门禁满足前，不得把当前实现用于真实项目的无人值守 Worker 执行。

### P1 阻塞项

#### CR-U8-003：Provider 停止失败后丢失清理所有权

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_plane/coordinator.py:190`
- **影响：** `provider.stop()` 失败后仍把 durable identity 标记为终态并删除内存 handle；仍存活的外部进程可能与新 Attempt 并行。
- **修复方向：** 持久化 `cleanup_pending`，保留可验证的 PID/start-time，并只在确认进程退出后释放 Lease 和允许重试。
- **回归要求：** 覆盖 stop/interrupt 同时失败、禁止并发 retry、daemon 重启后继续安全回收。
- **收敛证据：** Coordinator 在 stop 失败时持久化 `cleanup_pending` 和目标终态并保留 handle；Lease 过期与 watchdog 都先确认外部清理，失败时 WorkItem 保持非 retryable。恢复路径仅凭匹配的 PID/start-time 执行进程组 reaper，清理完成后才允许 stale recovery。`tests.test_coordinator` 覆盖普通 stop 失败、interrupt/stop 双失败、Lease 过期以及 daemon 重启安全回收。

#### CR-U8-004：串行阻塞 Provider 轮询可能造成 Lease 饥饿

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_plane/coordinator.py:822`
- **影响：** `maintenance_tick` 逐个同步调用 `provider.reconcile()`；一个 transport timeout 会推迟后续 Attempt 的续租。
- **修复方向：** 先批量续租，再以有界或非阻塞方式轮询 Provider；单个 Provider 不得耗尽整个 maintenance budget。
- **回归要求：** 至少两个长时间运行的 Provider 并发执行并跨越多个 transport timeout，Lease 仍持续有效。
- **收敛证据：** maintenance 在任何 Provider I/O 前批量续租，随后用受 Scheduler concurrency 限制的线程池并发 reconcile；等待长调用期间周期性续租全部仍受管的 active Lease。`test_maintenance_renews_all_leases_and_reconciles_providers_concurrently` 阻塞一个 Provider 跨越多个 1 秒 Lease 周期，验证另一个 Provider 仍完成 reconcile 且两条 Lease 持续有效。

#### CR-U8-005：Learning 未落盘仍可标记为已物化

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/execution/learning.py:66`
- **影响：** portable import 清空 `knowledge_root` 后，`materialize()` 会跳过文件写入但仍保存 `materialized=True`。
- **修复方向：** 缺少有效知识根时明确失败；rebind 必须显式恢复并持久化 Project 或 Workspace 的知识根。
- **回归要求：** 覆盖 export -> import -> rebind -> materialize，以及项目移动后不写入旧路径。
- **收敛证据：** `LearningProposalService.materialize()` 现在要求 owner 具有已存在且非文件系统根目录的 `knowledge_root`，否则保持 proposal 未物化并明确失败；文件 fsync、rename、父目录 fsync 与 Proposal CAS 在同一串行写事务中完成。普通 rebind 与 portable imported rebind 会在同一 SQLite 事务中更新 Binding 和 Project knowledge root，即使 Binding 路径未变化也会修复缺失根；import API 可通过显式 `workspace_knowledge_root` 恢复 Workspace 根。`tests.test_learning_ownership` 覆盖缺根 fail closed、事务内 CAS 和持久化顺序，`tests.test_workspace_portability` 覆盖 export/import/rebind 后只向移动后的 Project 根写入 learning。

#### CR-U8-006：GET events 忽略分页参数

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/http_server.py:71`
- **影响：** `GET /v1/events` 丢弃 `page_size` 和 `cursor`，客户端无法通过 GET 读取后续页面。
- **修复方向：** 只解析和转发受支持的分页字段，并继续由 ControlService 统一校验 cursor。
- **回归要求：** 使用真实 HTTP socket 创建多页事件，验证 next cursor 无重复、无漏项。
- **收敛证据：** authenticated `GET /v1/events` 仅接受单值 `page_size` 与 `cursor`，并将其转发给 ControlService 的统一 cursor 校验；未知、重复或空 cursor 参数均失败关闭。真实 daemon socket 测试以两条一页遍历全部事件，验证多页结果无重复且包含全部目标事件。

#### CR-U8-007：MCP 参数可以覆盖服务端工具 action

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/interfaces/mcp_bridge.py:45`
- **影响：** `arguments.action` 可以把声明的读取工具替换为其他 daemon action，形成 confused-deputy 风险。
- **修复方向：** 拒绝调用方提交 `action`，或在合并参数后由服务端最后写入工具名；所有普通和 events 分支使用同一规则。
- **回归要求：** 以 `resource_audit` 工具传入 `action=run_cancel` 时，必须拒绝请求或仍只执行 `resource_audit`。
- **收敛证据：** MCP bridge 在所有分支前统一拒绝保留字段 `action`；`tests.test_mcp_bridge.MCPBridgeTests.test_tool_arguments_cannot_override_the_declared_action` 同时覆盖普通命令和 `events` 分支，并断言请求不会到达 daemon。

#### CR-U8-008：内置 Provider 启动失败会永久占用幂等键

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_plane/coordinator.py:425`
- **影响：** staged idempotency 依赖 `confirmed_failure`，但内置 Codex Provider 的预检和启动异常不提供该语义；同一 command ID 无法安全重试。
- **修复方向：** 定义显式启动阶段和类型化失败结果，区分已确认无副作用、已确认清理完成和外部状态不确定。
- **回归要求：** 覆盖 capability、initialize、thread/start、turn/start 和 transport close 各阶段的同 command ID 重试。
- **收敛证据：** Provider 契约新增 `ProviderStartPhase`、`ProviderStartDisposition` 和 `ProviderStartError`。capability/transport factory 失败归类为无 Worker 副作用，initialize、thread/start、turn/start 在 transport 成功关闭后归类为已清理；close 失败则保留独立 cleanup handle、durable `cleanup_pending` identity、Attempt 和 Lease。前台相同 command ID 或后台 maintenance 只有在原 transport 与 Checkout 均完成清理后才释放 Pending intent 并创建新 Attempt。`test_codex_start_failures_retry_same_command_id_at_every_start_phase` 覆盖全部阶段、直接重试和 maintenance 交接；Provider 回归还覆盖构造中途失败的子进程回收与 close 失败后的重复清理。

#### CR-U8-009：Integrator 使用首条匹配记录解析依赖基线

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/execution/integrator.py:233`
- **影响：** 未按 Repository 过滤，也未要求恰好一个 committed 候选，可能拒绝有效结果或选取错误 SHA。
- **修复方向：** 与 `Coordinator.materialized_base_sha()` 共用唯一 committed-base resolver。
- **回归要求：** 覆盖失败记录加成功记录、多成功记录歧义，以及跨 Repository 同 ID。
- **收敛证据：** 新增 `control_plane.base_resolution.resolve_materialized_base_sha()` 作为 Coordinator 与 Integrator 的共同事实源；先按 Repository 限定候选，再要求恰好一个 `COMMITTED` 且含 `commit_sha` 的结果。Integrator 将 resolver 的 `missing_base`、`base_not_committed` 和 `base_ambiguous` 映射为结构化失败。`tests.test_integrator` 覆盖失败候选不遮蔽成功、多 committed 候选拒绝，以及跨 Repository 同 dependency ID 过滤。

#### CR-U8-012：Agent 无法通过公共接口编译 canonical ContextBundle

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_service.py:856`
- **影响：** `worker_start` 要求已持久化 bundle，但 CLI/MCP 没有 `context_compile` 或 `context_get`，Plugin Agent 无法独立完成主要执行链路。
- **修复方向：** 增加服务端 canonical 编译和读取动作，验证 Project Capsule、TaskContract、InstructionManifest、Artifact provenance 和 revision。
- **回归要求：** 增加从 Workspace discovery 到 context compile 再到 `worker_start` 的 MCP 端到端测试，并覆盖依赖漂移。
- **收敛证据：** `context_compile` 现在只接受 Run、WorkItem、Project Capsule 和 Artifact 的身份引用，服务端从 SQLite 权威快照重建 Capsule，并验证 Workspace/Project/Repository 唯一绑定、TaskContract、Capsule revision/digest、Artifact hash/base/dependency/producer provenance 后持久化 canonical `ContextBundle`；`context_get` 会重新执行相同执行前 provenance 校验。CLI 与 MCP 已公开 write/read 动作，`tests.test_mcp_bridge` 覆盖 discovery/register、capsule refresh、context compile/get 到 `worker_start` 的完整链路，`tests.test_control_service` 覆盖 Capsule、Artifact hash、未声明依赖和 caller-authored policy 漂移拒绝。

### P2 延期候选

#### CR-U8-010：部分分页接口仍全量读取快照

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_service.py:405`
- **影响：** `run_items` 和 `handoffs` 先反序列化全部匹配记录，再在内存中分页。
- **修复方向：** 使用 SQLite `query_page()`、索引过滤和 `page_size + 1`。
- **接受延期条件：** 明确限制单个 Run 的 WorkItem/Handoff 数量，并记录扩容前必须修复。
- **收敛证据：** `run_items` 与 `handoffs` 统一使用 `query_page(page_size + 1)` 和作用域绑定的 cursor；续页前以主键验证 anchor 仍存在且属于同一 Run/Attempt。schema v8 将 `work_items(run_id, entity_id)` 与 `handoffs(attempt_id, entity_id)` 建成覆盖稳定排序的索引，fresh/v7 upgrade 和查询计划均有回归测试。

#### CR-U8-011：README 示例将 bearer token 展开到进程参数

- **状态：** closed（2026-08-18）
- **位置：** `README.md:44`
- **影响：** 在允许其他 OS 用户读取进程参数的主机上，curl argv 可能暴露 token。
- **修复方向：** 优先使用已认证 CLI；必须使用 curl 时从 stdin 或权限受限的 header 文件读取。
- **接受延期条件：** 仅限确认无其他本地 OS 用户且 `/proc` 已限制的开发环境，不适用于发布文档。
- **收敛证据：** README 明确优先使用自动读取受限 token 文件的 `agent-dev` CLI；直接 HTTP 调试示例以 `umask 077` 创建临时 header 文件并通过 curl `--header @file` 读取，token 不再出现在 curl argv，且用 shell trap 清理临时文件。

#### CR-U8-013：Checkout 的 WorkItem 查询缺少 SQLite 投影与索引

- **状态：** closed（2026-08-18）
- **位置：** `src/agent_dev_platform/control_plane/_sqlite_codec.py:75`
- **影响：** `Checkout.work_item_id` 尚未投影到 normalized column；启动失败恢复按 WorkItem 清理 Checkout 时会全表读取并反序列化，长期运行后放大重试延迟。
- **修复方向：** 在下一版 schema migration 为 `checkouts` 增加 `work_item_id` 列与索引，回填现有 payload，并加入 `FILTER_COLUMNS_BY_TYPE` 和 projection writes。
- **接受延期条件：** 仅允许当前小规模本地 dogfood；正式端到端部署演练前必须修复，并验证旧数据库升级、查询计划与回滚恢复。
- **收敛证据：** schema v7 为 fresh 与既有数据库增加 nullable `checkouts.work_item_id` 查询投影和覆盖排序的 `checkouts_work_item_idx`，从有效 JSON payload 完整回填合法与孤立历史引用；该投影不施加外键，因为 CheckoutManager 合法支持 WorkItem 持久化前的预配 Checkout。codec 写入与 filter mapping 使用同一列，无法投影的损坏行会出现在 `schema_diagnostics().projection_gaps`。迁移测试覆盖 v6 合法/孤立/损坏 payload、重复迁移以及 `EXPLAIN QUERY PLAN` 命中索引且无临时排序。

#### CR-U8-014：Canonical context provenance 校验存在 N+1 查询

- **状态：** closed（2026-08-18，本地有界部署）
- **位置：** `src/agent_dev_platform/control_service.py:776`
- **影响：** `context_get`/`worker_start` 需要读取同一 Project 的全部 Capsule revision，并按 Artifact、producer Attempt 逐条查询；大量历史 Capsule 或依赖 Artifact 会线性放大启动延迟。
- **修复方向：** 让 `ContextBundle` 持久化 `capsule_id`，为 Capsule identity 增加复合唯一查询；为 Artifact/Attempt 提供有界 `get_many`，限制单个 bundle 的 Artifact 引用数量，并为已持久化输入提供不重复 INSERT 的 compiler 路径。
- **接受延期条件：** 当前仅允许有界小规模 dogfood；正式部署演练前必须加入引用数量限制和规模测试，schema 变更可与 CR-U8-013 合并验证。
- **收敛证据：** schema v7 以 fresh/upgrade 一致的 nullable 投影回填 `project_capsules.capsule_digest`，损坏历史行保留并通过 `schema_diagnostics().projection_gaps` 暴露；复合索引覆盖 Project/Repository/revision/digest 唯一性检查及 entity 排序。执行前用 `query_page(page_size=1)`（Store 实际有界读取最多两条）拒绝缺失或歧义 identity，不再加载全部历史 revision。公共 compile 复用选定的持久 Capsule，不再生成重复快照；Artifact 上限下沉到 `ContextCompiler` 并通过 capability 明示为 64，测试同时覆盖 65 条拒绝与 64 条完整编译。批量 `get_many` 仍可作为未来吞吐优化，但不再是本地部署的无界风险。

### 未升级为正式 finding 的验证项

- `experiment_environment` 的自由格式 `command` 已移除；公共 API 和 CLI 只接受固定 `toolchain` identifier，服务端映射为不可附加参数的版本探测 argv，并以无 shell、5 秒 timeout、仅 PATH 环境执行。回归覆盖 `python -c`、`node -e` 与绝对路径拒绝。
- MCP 动态工具仅公开宽泛 object schema。后续应为每个 action 提供 required fields、字段类型、revision、command ID 和示例，避免 Agent 依赖猜测或源码读取。
- IntegrationResult 表重建测试尚未注入中途 SQL 失败，不能替代真实事务回滚和恢复演练。

## 2026-08-19 本地 Plugin 部署收口后的延期项

来源：`ce-code-review` run `20260819-final-XPAcGc`。本轮 P0/P1 已通过回归测试、
435 项完整测试套件和隔离 install -> upgrade -> uninstall dogfood 清零。以下 P2 由用户
批准记录后延期，责任域为后续 deployment hardening；在公开发布、多用户主机或无人值守
部署前重新评估并关闭：

- Codex `plugin list` 与 `marketplace list` 目前只严格校验顶层 JSON object；嵌套字段
  缺失或变形可能被解释为空状态。后续应给两类响应建立严格 decoder，并增加损坏输出下
  不改变注册状态的测试。
- install 会写 HOME 与当前 XDG config 两个 discovery pointer，uninstall 只能枚举当前
  环境可见的 roots。切换 `XDG_CONFIG_HOME` 后可能留下无害但陈旧的 pointer；后续应把
  pointer 清单写入 activation manifest，卸载按记录清理。
- Plugin 注册补偿或旧 daemon 重启失败仍主要通过 warning 报告；异常路径虽保留关键
  recovery 文件，但尚无统一的 durable rollback-incomplete journal。进程崩溃/掉电后的
  自动恢复同样依赖未来的 versioned activation transaction。
- 自定义路径会拒绝 symlink、非 sticky 可写祖先以及不安全叶节点，但尚未用目录 fd 绑定
  全部路径操作；外部 UID 拥有的只读祖先仍存在窄 TOCTOU 窗口。当前只接受 private、
  strict-local、单用户目录部署。
- `install()` 的补偿流程仍由多个阶段 flag 驱动，InstallRecord、sidecar、discovery pointer
  和 launcher 环境构成多事实源；后续应收敛为显式 deployment transaction 与单一原子
  activation manifest。
- `CommandFailed` 目前作为通用子命令失败类型，同时用于 daemon-start 的“已确认失败”
  判定。后续新增 transport 时应引入 daemon-specific start outcome，避免把非零退出之外的
  副作用语义错误外推。

审查覆盖限制：独立 Claude Opus 5 peer 在 1200 秒硬上限内未产出 schema-shaped 结果，
已回收；本轮最终门禁以 correctness、security、reliability、API contract、testing、
maintainability 和 agent-native 本地 reviewer 及可复现验证为准。

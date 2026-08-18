# U8 审计缺口修复决策

- 状态：accepted-local
- 范围：Project Capsule、发现边界、endpoint 完整性、legacy HTTP 认证、知识落盘、Compound Engineering 门禁，以及 Provider 恢复、RemoteRunner、查询分页和实验 provenance
- 替代方案：只保留 residual 文档并推迟实现

## 决策

1. Project Capsule 作为独立的不可变持久快照保存，ContextBundle 只引用其 project、revision 和 digest。
2. Workspace discovery 使用显式授权根目录和扫描预算（深度、仓库数、文件总字节），超出预算返回诊断而不是继续扫描。
3. endpoint discovery 必须是当前用户拥有的 `0600` 普通文件，token 必须位于同一 data directory；读取时校验 endpoint 的 PID/epoch 仍对应当前 daemon。
4. legacy HTTP 兼容路由默认复用 daemon bearer token；无 token 的独立兼容服务仅允许测试显式创建，不作为生产入口。
5. LearningProposal 的 materialize 在批准的 work item 下原子写入受控知识文件，并以 Artifact/回滚备份记录覆盖冲突。
6. Compound Engineering 阶段作为 Run 模板和完成前检查的结构化 metadata，不把聊天记录当作门禁证据。
7. Provider 执行身份作为独立持久实体保存，不把 Codex PID/thread/turn 细节硬编码进 Attempt；旧 daemon epoch 只能被新 fencing token 显式恢复或标记为 superseded。
8. RemoteRunner 的脚本、payload 和临时目录必须通过 owner、权限、regular-file、symlink 和 canonical path 校验；协议只传递白名单 command ID。
9. 查询结果以稳定实体 ID 排序并提供带范围绑定和过期时间的 opaque cursor；跨项目实验必须绑定统一 provenance、原始测量 Artifact 和规范化报告 Artifact。
10. daemon 启动时执行保守的 Git/SQLite reconciliation：只有 checkout HEAD tree 与 awaiting-approval IntegrationResult、活动 Commit Grant 精确匹配时才补齐 committed 状态；其余状态进入 conflict/blocked，不自动猜测。
11. Provider 恢复必须先尝试重建 WorkerRequest、接管未过期 Lease 并调用 Provider resume；只有无法证明恢复时才进入 stale recovery。Codex v2 transport 以增量 JSONL 缓冲消费异步 `turn/completed`，兼容嵌套 thread/turn 与 final agent message。
12. Git commit 成功后 SQLite finalize 失败不得回滚 Git HEAD；保留提交证据，交由下一次 reconciliation 以精确 tree/grant 完成 durable finalize。
13. Artifact 发布采用 durable-first：内容文件使用同 digest 的原子 create-if-absent 发布并在 metadata 保存失败时保留；显式 GC 仅在可查询 metadata、文件名与内容 hash 一致且 digest 锁已持有时回收孤儿文件。digest 锁使用完整 SHA-256，避免不同内容共享 bucket。
14. endpoint 额外持久化 Linux PID start-time；读取旧 endpoint、PID 复用、权限异常或无法验证进程身份时一律 fail closed。daemon 启动使用 STARTING 状态与完成事件，任何并发 stop 必须等待启动状态收敛后才能清理 lock/server。
15. Git commit 恢复除了 exact tree/grant/evidence 外，必须验证 `HEAD^ == integration.base_sha`；Grant 消费和 IntegrationResult `COMMITTED` 写入始终使用同一 SQLite transaction，避免 durable half 状态不可恢复。
16. daemon 重启后 Codex resume 成功时，仅在 PID、start-time 和独占 process group 全部匹配时安全回收旧 provider 进程；无法证明身份则阻断并记录事件，不执行 PID 猜测式 kill。Lease adoption 与 ProviderExecutionIdentity 更新使用同一事务。
17. Coordinator 接收输出时在外层 SQLite transaction 完成前持有每个 Artifact digest 锁，使 GC 无法观察到未提交 metadata 并删除内容；跨进程和网络文件系统 stress 仍作为部署级验证项。
18. IntegrationResult 在 Commit 前持久化精确 ApprovalGrant 绑定（grant ID、principal、resource、parameters、scope）；reconciliation 只能消费完全相同的 Grant，旧的未绑定记录出现多个候选时必须 blocked，不能按相似字段猜测。
19. Provider callback 在调用 Provider 前先校验 SQLite 当前 fencing token；Provider 创建和 Coordinator 注册 Artifact metadata 均使用同一 token，阻止已失效 daemon generation 在最终状态 CAS 前留下 Artifact 或 Event 副作用。
20. HTTP stop 先以五秒作为可观测的 drain 阈值，超时写入审计 Event 后继续等待全部非 stop 请求退出；在此之前不得关闭 service、SQLite 或释放 daemon lock。`/v1/daemon/stop` 可在该等待期间返回 `stop_pending`，但不得把它表示为完成停机。
21. HTTP request body 读取必须设置有限 socket timeout；半包请求只返回结构化 `invalid_request`，不能永久占用 daemon request thread 或阻止锁释放。
22. Integrator 的 Git 子进程统一使用有限 timeout；超时转为 `git_timeout`，restore 只做 best effort，不能用清理异常覆盖主集成错误。
23. Provider stop 属于外部副作用，必须通过 `try/finally` 清理；stop 失败记录审计事件，但不重新标记已经持久化的完成状态，也不能遗留内存 handle 或未更新的 durable identity。
24. daemon 启动 reconciliation 按 IntegrationResult 逐条隔离；单条 repository lock、Checkout 或 Git 失败写入 blocked 事件并继续发布 endpoint，除非 fencing 或 SQLite 本身不可用。
25. Repository integration lock 和 Artifact digest lock 统一使用非阻塞轮询加有限 SLA；超时映射为结构化 `repository_lock_timeout` 或 `ArtifactLockTimeout`，不允许维护线程和请求线程永久等待。
26. daemon 发布 endpoint 后启动单独 maintenance loop，周期性驱动 Lease 过期、Lease renewal、Provider reconcile 和 Git commit reconciliation；每个 Provider/Integration 失败独立记录事件，停止时先停止 loop 并等待当前 tick 结束，再关闭 SQLite。
27. maintenance shutdown 使用有限的 caller-facing 等待；若 Provider 超时，记录 `daemon.maintenance_stop_timeout` 并由 deferred cleanup 等待 tick 结束后再关闭 service、删除 endpoint 和释放 daemon lock，不在活跃 tick 下强制关闭 SQLite。
28. Codex JSONL transport 使用字节级增量缓冲、单行/总缓冲上限，并将能力预检报告以 `0600` 权限原子写入 data directory；报告只用于跨重启诊断，实时 preflight 仍是执行授权来源。直接构造 `Settings` 也统一展开并规范化全部持久化路径。
29. 预检 stdio 与元数据命令统一采用非阻塞增量读取、deadline 和 256 KiB 总输出上限；Provider transport 还限制待处理 notification 的数量/字节数。SQLite `:memory:` 与 `file:` URI 保留原语义，能力报告路径强制位于 daemon data directory。
30. 所有公开 Codex preflight timeout（`run_preflight`、`probe_stdio`、`_run_text`）和进程回收 grace timeout 都拒绝非 finite/非正值；异常 metadata 输出被转换为结构化 preflight blocker，而不是向 daemon 恢复路径泄漏未分类异常。
31. MCP 入口采用标准 JSON-RPC 生命周期（`initialize`、`notifications/initialized`、`tools/list`、`tools/call`），同时保留旧 `{name, arguments}` 行协议作为本地兼容层。收益是 Codex Plugin 宿主可以真实握手和发现工具；风险是工具 schema 目前以控制面 action 的开放对象表示，细粒度参数 schema 后续再补。
32. 将 Workspace 导出/导入/rebind 与 Worker 启动提升为 ControlService 命令，并提供 CLI 专用子命令。收益是用户闭环不再依赖内部 Python API。后续安全加固将调用方提交完整 ContextBundle 收紧为只提交已持久化的 `context_bundle_id` 与 revision；daemon 从 SQLite 加载 canonical 快照并验证 provenance，避免调用方伪造 trust、manifest 或 Artifact。
33. CLI 对 `stop_pending` 输出状态并返回非零退出码。收益是脚本不会误判 daemon 已停机；风险是调用者需要在后台清理完成后重试或轮询 endpoint。

## 收益与风险

这些选择减少跨会话状态丢失、全盘扫描、脚本替换、分页漂移、不可复现实验和 Artifact 共享文件误删风险，并让知识写入可审计。Provider 恢复、Git reconciliation 和 durable-first Artifact 发布还保留了可重试证据，避免“清理现场”制造不可解释状态。有界锁和 maintenance loop 让长期运行失败回到控制面事件，而不是静默卡死；停机的 caller-facing 等待有界，但 deferred cleanup 会在外部 Provider 未返回时继续持有 daemon lock，避免新旧 generation 并发访问 SQLite。代价是锁竞争会更早暴露为 blocked/timeout，维护线程增加周期性 I/O 与 Provider 调用，极端 Provider 卡住时重启仍需等待其最终退出。旧的无认证 legacy 客户端需要迁移到 token，发现大目录可能得到“预算耗尽”诊断，RemoteRunner 部署目录必须满足权限契约，cursor 会过期，知识文件冲突需要人工处理，Artifact GC 需要显式触发且 metadata 不可查询时会保守保留文件；真实 Codex 仍受账号、模型和本机运行时影响，不能把 opt-in smoke 当成所有环境的保证。

精确 Grant 绑定增加了 durable record 字段，并让历史无绑定记录在歧义时需要人工 rebind；替代方案是按 repository/tree/base/evidence 匹配，但它可能消费错误授权。callback fencing 与 Artifact 注册 fencing 会使接管期间的迟到回调显式失败；替代方案是在最终 Attempt CAS 时才检测，但前置 Event/Artifact 已不可逆。HTTP drain 保持锁可能延长停机时间；替代方案是在固定超时后释放锁，代价是旧 handler 与新 daemon 同时访问同一控制面，不能接受。
JSONL 限制和字节级解码避免异常 Provider 输出造成内存增长或跨 chunk UTF-8 损坏；代价是合法但超大诊断消息会被结构化阻断。能力报告原子持久化提升版本漂移可观测性，但增加一次受控文件 I/O；报告不参与授权，写入失败不会改变实时 preflight 结果。统一 `Settings` 路径规范化减少嵌入调用方差异，但相对路径会被解析为当前进程绝对路径，因此部署者仍应传入明确路径。
预检的非阻塞读取与输出上限避免启动阶段被半包或噪声命令永久卡住；代价是超出预算的 Codex 被 fail closed。notification 上限防止永不匹配的异步消息耗尽 Provider 内存；代价是异常高事件量会阻断当前 Attempt。保留 SQLite URI 兼容嵌入调用方，同时普通状态路径继续规范化；能力报告路径约束减少越界写入，但不再支持把诊断快照放在 data directory 外。
统一 timeout 校验让嵌入调用方与 daemon 默认行为一致；代价是依赖无穷等待的调试调用必须改用明确的大有限值。输出超限现在保留 `CapabilityReport` 诊断形状，便于上层记录和展示，同时继续 fail closed。

## 验证证据

对应回归测试位于 `tests/test_context_compiler.py`、`tests/test_workspace_discovery.py`、`tests/test_daemon_api.py`、`tests/test_http_server.py`、`tests/test_learning_ownership.py`、`tests/test_artifact_store.py`、`tests/test_integrator.py` 和 `tests/test_coordinator.py`。本轮新增 `tests/test_file_locks.py`、Inspector/Repository lock timeout 覆盖和 maintenance loop 驱动覆盖。daemon API 以真实 loopback in-flight request 证明 drain 阈值期间 lock 不释放，ArtifactStore 覆盖接管后旧 token 的已发布 Artifact 注册拒绝。完整命令与结果写入最终审计报告。

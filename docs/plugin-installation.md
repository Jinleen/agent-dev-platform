# Plugin 安装与迁移

1. 安装 Python 包，使 `agent-dev` 和 `agent-dev-mcp` 位于 PATH。
2. 将仓库作为 Codex Plugin 安装；`.codex-plugin/plugin.json`、`.mcp.json` 和 `skills/control-plane/SKILL.md` 是入口。
3. `agent-dev daemon-start` 启动本地 daemon。token、endpoint、SQLite 和 Artifact 默认保存在 `~/.agent-dev-platform/`，可用 `AGENT_DEV_*_PATH` 覆盖。
4. CLI/MCP 只接受 loopback endpoint、当前用户拥有且权限为 `0600` 的 endpoint/token 文件；token 必须位于 endpoint 数据目录，endpoint 的 PID 必须仍然存活且 `/proc/<pid>/stat` 的 start-time（第 22 字段）必须与 endpoint 中持久化值严格匹配。缺失 start-time 或无法读取时 fail closed，防止 PID 重用冒充旧 daemon。多写命令使用 `command_id` 幂等执行，Run 状态改变使用 revision CAS。
5. 生产发现请求可使用 `AGENT_DEV_WORKSPACE_ROOT` 授权根，并用 `AGENT_DEV_DISCOVERY_MAX_DEPTH`、`AGENT_DEV_DISCOVERY_MAX_REPOSITORIES`、`AGENT_DEV_DISCOVERY_MAX_SCAN_BYTES`、`AGENT_DEV_DISCOVERY_MAX_DIRECTORIES`、`AGENT_DEV_DISCOVERY_MAX_ENTRIES` 限制扫描预算；超出预算会返回诊断而不是继续扫描。
6. 复制、升级或删除 Plugin 目录不会删除用户数据和项目文件。
7. daemon HTTP 请求体读取具有有限超时；客户端发送半包 JSON 会收到 `invalid_request`，不会永久阻塞 daemon 停止。Integrator 内部 Git 命令有 30 秒上限，超时会返回 `git_timeout` 并保留可审计失败记录。
8. daemon 启动 reconciliation 是 fail-safe 的：单个损坏 checkout 或 Git 记录会写入 `integration.reconciliation` blocker 事件，但 endpoint 仍会发布，便于通过本地 API 处理剩余记录。Provider 停止异常也会记录事件并完成本地句柄清理。
9. Repository integration lock 与 Artifact digest lock 使用有界非阻塞等待；超时会返回结构化 `repository_lock_timeout` 或 Artifact lock error，不会无限占用请求/维护线程。相关 SLA 可由 `AGENT_DEV_INTEGRATION_LOCK_TIMEOUT_SECONDS` 与 `AGENT_DEV_ARTIFACT_LOCK_TIMEOUT_SECONDS` 配置。
10. daemon 发布 endpoint 后会运行 maintenance loop，周期性续租 Lease、回收过期 Attempt、reconcile Provider 和 Git commit；停止 daemon 时先等待 `AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS`，若外部 Provider 仍未返回则记录 `daemon.maintenance_stop_timeout` 并转入 deferred cleanup，待 tick 结束后才关闭 SQLite 和释放 daemon lock。周期由 `AGENT_DEV_MAINTENANCE_INTERVAL_SECONDS` 配置。
11. `agent-dev-mcp` 使用 MCP JSON-RPC stdio：宿主应执行 `initialize`、发送 `notifications/initialized`，再使用 `tools/list` 和 `tools/call`；旧版 `{name, arguments}` 行输入仍可用于本地兼容脚本。`workspace-export`/`workspace-import` 提供可迁移包，导入后用 `--repository-path repository_id=/new/path` 显式 rebind。
12. `worker-start --payload '<json>'` 是执行入口，payload 必须包含 run/work item、源仓库路径、`context_bundle_id` 和 `context_bundle_revision`。ContextBundle 必须先由可信编译流程持久化；daemon 会从 SQLite 加载 canonical 快照，并重新校验 TaskContract、Capsule、Manifest、Artifact provenance、Lease、Git clean base、隔离 Checkout、写范围和 fencing。调用方提交完整 ContextBundle 内容会被拒绝。
13. 本地 approval 的信任边界是当前 Unix 用户和交互式 TTY；同一 Unix 用户下的恶意进程仍可访问该用户权限范围内的本地数据，部署时应使用独立 OS 用户或更强的系统隔离。
14. 验证通过后 IntegrationResult 保持在 `awaiting_approval`。MCP 创建精确 ApprovalRequest；停止 daemon 后由本地交互式 `approval_issue` 签发一次性 Grant，重启 daemon 后再调用 `integration_commit`。该 action 只接受 IntegrationResult identity/revision、Grant ID 和已批准 message，其余 principal、parameters、scope 和 evidence 全部从持久 Grant/IntegrationResult 加载。

默认不执行 Marketplace、Push、PR、Issue 或 Merge 操作。

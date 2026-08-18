# Control Plane Protocol

daemon 只监听 loopback。daemon 提供的 `/v1/*` 与 legacy 路由都需要 `Authorization: Bearer <local token>`；独立 legacy server 也只允许 loopback，避免把兼容写接口暴露到网络。`GET /v1/capabilities`（MCP/CLI 的 `capabilities`）返回版本化 action schema、授权边界和分页契约。

原子命令通过 `POST /v1/commands` 发送。所有改变状态的命令都必须携带稳定的 `command_id`；对已有 Run/WorkItem 的状态操作还必须携带当前 `revision`。相同 `command_id` 和相同 payload 会重放第一次结果，payload 不同返回 `idempotency_conflict`。

```json
{"action":"run_pause","run_id":"run_123","revision":2,"command_id":"pause-123"}
```

`worker_start` 只接受已经持久化的 canonical ContextBundle 身份，不接受调用方提交来源、trust、manifest 或 Artifact 内容。调用方必须提供 `context_bundle_id` 与 `context_bundle_revision`；daemon 会加载快照并校验其 TaskContract、Project Capsule、InstructionManifest 和 Artifact provenance 后再领取 Lease。

```json
{"action":"worker_start","command_id":"start-123","run_id":"run_123","work_item_id":"work_123","source_path":"/repo","context_bundle_id":"bundle_123","context_bundle_revision":1}
```

`integration_apply`、`verification_run` 和 `integration_commit` 使用 staged idempotency：SQLite 只在短事务中保存 intent 与最终结果，Git 和测试进程在事务外运行。验证通过后 IntegrationResult 进入 `awaiting_approval`。MCP 可创建精确绑定 tree、evidence、message 和 scope 的 ApprovalRequest，但只有本地可信 CLI 能签发一次性 Grant；随后 MCP 使用 Grant ID 调用 `integration_commit`。进程在外部操作期间崩溃时，Pending intent 会 fail closed，不能由同一命令盲目重放。

查询包括 `GET /v1/health`、`GET /v1/events`、`GET /v1/runs/<run_id>`，以及 `workspace_list`、`project_list`、`run_list`、`context_list`、`run_items`、`dag`、`blockers`、`artifacts`、`handoffs` 命令查询。新 Plugin 会话先用四个 list action 发现持久 Workspace、Project、Run 和 canonical ContextBundle，再按稳定 ID 恢复生命周期；`project_list` 可按 `repository_id` 过滤，`run_list` 可按 `workspace_id` 过滤。`capsule_refresh` 会持久化新的 Project Capsule Snapshot，因此属于幂等写命令并要求 `command_id`。集合查询支持 `page_size`（1-200）和 opaque `cursor`；结果按稳定实体 ID 排序，返回 `next_cursor`，cursor 绑定 action 与过滤范围，非法或跨范围使用返回 `invalid_request`。Workspace discover/register/rebind 与 Run freeze/start/pause/resume/cancel/retry/stage-complete 通过相同 action 契约提供。所有 mutating action 的公开 input schema 都将 `command_id` 标为 required，并与服务端幂等门禁保持一致。Run 默认阶段为 `plan -> work -> review -> verification -> compound`，只能按顺序完成；未完成阶段会阻止 completion gate。错误返回稳定的 `error.code` 与 `error.message`：`not_found`、`invalid_request`、`unsupported_action`、`command_id_required`、`revision_conflict`、`idempotency_conflict`、`state_conflict`，以及 Integrator 的结构化领域错误码。MCP bridge 只转发 Operator 命令，不缓存状态、不签发 ApprovalGrant、不执行 Push/PR/Merge；受控本地 commit 必须经过 daemon 的 Integration/verification/Grant 校验。CLI 是唯一的 daemon 生命周期和可信 Grant 签发入口。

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

查询包括 `GET /v1/health`、`GET /v1/events`、`GET /v1/runs/<run_id>`，以及 `run_items`、`dag`、`blockers`、`artifacts`、`handoffs` 命令查询。`capsule_refresh` 会持久化新的 Project Capsule Snapshot，因此属于幂等写命令并要求 `command_id`。集合查询支持 `page_size`（1-200）和 opaque `cursor`；结果按稳定实体 ID 排序，返回 `next_cursor`，cursor 绑定 action 与过滤范围，非法或跨范围使用返回 `invalid_request`。Workspace discover/register/rebind 与 Run freeze/start/pause/resume/cancel/retry/stage-complete 通过相同 action 契约提供。Run 默认阶段为 `plan -> work -> review -> verification -> compound`，只能按顺序完成；未完成阶段会阻止 completion gate。错误返回稳定的 `error.code` 与 `error.message`：`not_found`、`invalid_request`、`unsupported_action`、`command_id_required`、`revision_conflict`、`idempotency_conflict` 和 `state_conflict`。MCP bridge 只转发 Operator 命令，不缓存状态、不执行 Git/Worker、不签发 ApprovalGrant；CLI 是唯一的 daemon 生命周期和可信 Grant 签发入口。

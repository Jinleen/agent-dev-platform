# Codex App Server 兼容性基线

本文记录本地多项目 Agent 控制面在进入 Provider 实现前，对 Codex App Server 稳定协议表面的强制预检结果。该结论是当前环境的可复现快照；升级 Codex 后必须重新运行预检，不能沿用旧结论。

## 结论

- 检查日期：2026-08-11
- 运行环境：Linux x86_64
- Codex 版本：`codex-cli 0.147.0`
- Capability report 版本：`1`
- 能力诊断快照：默认原子写入 `~/.agent-dev-platform/codex-capabilities.json`，文件权限 `0600`；快照仅用于跨 daemon 重启诊断，不替代每次启动的实时预检。
- 协议 schema：`v2`
- Schema SHA-256：`7714a34f0d9731927c2feee8cbf608b17b573f36ec51a0140928f4c7114c31ce`
- 结论：`supported`
- 阻塞项：无

当前环境满足 U9 的 Provider 前置门槛，允许继续实现 U1–U8。U6 仍需通过显式真实 turn smoke 验证模型执行链路；本预检不启动模型、不修改目标 Project，也不创建 Worker Checkout。

## Capability Matrix

| 能力 | 证据 | 结果 |
| --- | --- | --- |
| JSONL stdio initialize | 无模型 `initialize`/`initialized` 握手成功 | supported |
| Thread 启动 | v2 schema 声明 `thread/start` | supported |
| Thread 恢复 | v2 schema 声明 `thread/resume` | supported |
| Turn 启动 | v2 schema 声明 `turn/start` | supported |
| Turn 中断 | v2 schema 声明 `turn/interrupt` | supported |
| Turn 终态 | v2 schema 声明 `turn/completed` | supported |
| 结构化输出 | `TurnStartParams.outputSchema` 存在 | supported |
| 禁止交互式批准 | `ThreadStartParams.approvalPolicy` 可表达 `never` | supported |
| 只读 sandbox | `TurnStartParams.sandboxPolicy` 可表达 `readOnly` | supported |
| 限定写入根 | `workspaceWrite` 与 `writableRoots` 同时存在 | supported |
| 默认网络限制 | sandbox 的 `networkAccess` 默认值为 `false` 或 `restricted` | supported |
| 指令来源证据 | Thread start/resume response 均提供 `instructionSources` | supported |
| 有界进程回收 | PID 身份校验、优雅终止和强制回收测试通过 | supported |

## 复现方式

在仓库根目录执行：

```bash
PYTHONPATH=src python3 -m agent_dev_platform.execution.providers.codex_capabilities --check
```

命令会执行以下只读检查：

1. 读取 `codex --version` 和 App Server help。
2. 在临时目录中调用未附加 experimental 参数的 `generate-json-schema`。
3. 对 v2 monolithic schema 与对应的 method schema 做作用域检查，而不是仅搜索同名字符串。
4. 通过 stdio 完成一次无模型 initialize，并在已知 PID 上有界终止子进程。
5. 只输出版本、schema 摘要、布尔能力和诊断；不输出临时路径、用户目录、token、环境 secret 或 Project 内容。

协议边界：Provider 以字节缓冲消费 JSONL，默认拒绝超过 1 MiB 的单行或超过 2 MiB 的未完成缓冲；可通过 `AGENT_DEV_CODEX_MAX_LINE_BYTES` 与 `AGENT_DEV_CODEX_MAX_BUFFER_BYTES` 调整，但总缓冲不能小于单行上限。

退出码约定：

- `0`：全部必需能力为 `supported`。
- `2`：至少一个必需能力为 `blocked` 或发生协议检查错误，后续 Provider 相关实现必须停止。

## 兼容性边界

当前 CLI help 仍将 `app-server` 工具标记为 `[experimental]`。本项目不启用 experimental fallback；兼容性判断只使用在未附加 experimental 参数时生成的 v2 协议 schema，并对所需稳定协议对象逐项验证。因此该标签保留为 warning，但不会在能力证据完整时单独阻塞实现。

以下内容不由 U9 证明，必须在后续单元处理：

- 真实模型 turn、流式 item 和结构化 Handoff 的端到端行为由 U6 验证。
- 控制面自身的 ApprovalGrant 可信签发、租约恢复和 daemon fencing 由 U1、U2、U5 实现并验证。
- 项目验证命令必须在独立受限 sandbox 执行，不能因 App Server 可用而直接继承宿主权限；该门禁由 U7 落实。

任何必需 method、字段、policy value、默认网络限制、initialize 或有界回收能力在未来版本中缺失时，预检都必须 fail closed，并暂停 U1–U8，而不是静默降级到 experimental 接口。

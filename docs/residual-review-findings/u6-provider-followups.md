# U6 Provider 后续风险与改进

U6 已完成稳定 Provider 契约、Fake Provider、Codex JSONL transport、Coordinator 接线和本地验证。以下项目不影响当前确定性测试，但在真实进程、daemon 重启和恶意输入场景仍需单独加强。

| 风险 | 影响 | 当前缓解 | 剩余风险 | 后续动作 |
|---|---|---|---|---|
| JSONL 半行读取 | 子进程异常输出可能突破请求超时 | selector + bounded request timeout | 已改为 selector + fd 增量缓冲；仍需单行大小上限和异常输出压力测试 | 增加最大行大小、协议噪声和高并发压力测试 |
| sandbox symlink/目录状态 | 真实路径可能在启动后漂移 | realpath/commonpath 校验 | 仍未建立独立 sandbox 物化层 | 在 CheckoutManager 与 Provider 间增加启动前 realpath 快照和存在性门禁 |
| Attempt 跨 daemon 恢复 | 进程 PID/thread/turn 目前主要在 Provider 内存句柄 | fencing token、thread/resume API、持久 identity、PID start-time、lease adoption、Codex v2 resume 接线 | 进程级中断后若 App Server 无可恢复 rollout，仍只能安全阻断并重试；真实故障注入不足 | 在稳定运行中的 rollout 上补进程终止/重连矩阵 |
| InstructionManifest hash drift | 当前协议主要比较路径 entries | manifest 精确绑定、路径漂移阻断 | App Server 返回的 per-source digest 尚未统一 | 扩展 manifest source digest schema 并补 hash 漂移测试 |
| Artifact 内容证明 | Fake 可在无 ArtifactStore 时使用内存引用 | URI/hash/provenance、Handoff 集合校验 | 真实 Provider 尚可配置无 Store 模式 | 生产 Provider 强制 ArtifactStore.get/hash 校验，禁止无后端完成 |
| Provider 能力探测成本 | 可调用探测结果已在 Provider 实例缓存 | capabilities cache | 跨 daemon/版本变更无 TTL | 按 executable+schema digest+epoch 持久化能力报告 |
| 事件写入开销 | Coordinator 会逐条写 ProviderEvent | 事件规范化且持久化 | 大量事件产生多次 SQLite commit | 增加批量 append_event 和按 sequence 分页读取 |

这些项目应在后续 U6.x/U7 计划中通过真实 subprocess、重启恢复、故障注入和性能基准补齐，不应以默认 smoke 绕过。

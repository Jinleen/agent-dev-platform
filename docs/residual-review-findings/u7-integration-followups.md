# U7 集成、验证与知识归属后续风险

U7 的后续项已在 U8 重新审计。下表仅保留外部环境或部署演练风险；原先依赖 U8 的 P1 不再作为当前未解决项。

| 风险级别 | 风险 | 当前缓解 | 剩余风险 | 后续动作 |
|---|---|---|---|---|
| P2 | Git 与 SQLite 仍不能跨真实断电形成原子事务 | U8 的 reconciliation、精确 Grant 绑定、`HEAD^`、fenced finalize 与幂等恢复已完成 | 文件系统/断电窗口不适合标准单元测试模拟 | 部署前执行文件系统级断电演练 |
| P2 | Verification/RemoteRunner 仍依赖宿主 shell 和受控脚本语义 | 白名单 command、owner/权限、regular-file、symlink、canonical path 与受控临时目录校验 | 宿主隔离、脚本业务语义和 callback 签名属于部署职责 | 上线前完成脚本清单和执行器审计 |
| P2 | 真实 benchmark runner 的环境采集尚未自动化 | ExperimentProvenance、raw/report Artifact 和结构化比较报告已完成 | 真实 toolchain/runtime/设备采集未由 runner 自动生成 | 为 benchmark runner 增加环境快照 |
| P2 | 其他 Codex 版本、账号策略和网络文件系统未完成部署演练 | preflight、schema digest、opt-in smoke、完整 digest lock 和保守 GC | 当前证据限于本机 Linux/Codex 版本 | 在目标环境执行 smoke 与多进程 stress |

## 本轮验证证据

- U8 已补充 integration/recovery/daemon/monorepo/learning 的回归；本轮最终验证命令与实际结果以 `docs/audit-matrix-u8.md` 为准。

这些风险不会被当前 U7 测试结果掩盖；在 U8 进入 daemon、CLI、MCP 和端到端闭环前必须逐项重新评估。

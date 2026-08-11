---
title: 本地多项目 Agent 控制面 - Plan
type: feat
date: 2026-08-10
topic: local-multi-project-agent-control-plane
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-brainstorm
execution: code
deepened: 2026-08-11
---

# 本地多项目 Agent 控制面 - Plan

## Goal Capsule

- **Objective:** 交付一个以 Codex Plugin 为入口的单机多项目 Agent 控制面，让用户能够导入独立仓库和 Monorepo 子项目，以结构化上下文、任务 DAG、隔离 worktree、验证门禁和经验沉淀完成端到端软件工程工作。
- **Product authority:** Product Contract 定义第一版单机完整闭环；Planning Contract 只决定如何在现有 Python 控制服务上实现，不扩展团队控制面、远程 Worker 生产实现或托管服务。
- **Execution profile:** Deep；Python 3.12+、SQLite、本地 loopback HTTP、Codex App Server stdio、Codex Plugin；按 U9 → U1 → U2 → U3 → U4 → U5 → U6 → U7 → U8 的依赖顺序执行。
- **Stop conditions:** 当前仓库没有基础 Commit；执行阶段可以继续检查和规划，但在用户批准并建立 Git 基线前不得创建 worktree 或修改代码。如果 Codex 稳定 App Server 能力、受限 sandbox 或服务端授权门禁无法成立，也必须暂停并报告。
- **Tail ownership:** Worker 和控制面不得自行 Commit、Push、创建 PR 或合并。最终本地 Commit 必须等待用户授权；远程交付操作不属于本计划的实现范围。

---

## Product Contract

### Summary

在现有 Python 控制服务旁增加持久 Coordinator、Workspace/Repository/Project 注册、上下文编译、隔离 Checkout、Codex Worker、Artifact/Handoff、验证集成和可恢复 Run。
Codex Plugin 通过短生命周期 MCP bridge 调用宿主无关控制面，权威状态保存在插件目录之外。

### Problem Frame

编码 Agent 的聊天上下文彼此隔离，导致并行开发时需要人工重复同步项目背景、决策和进度，仍无法保证不同 Agent 对项目形成一致理解。
一个工作目录可能同时包含多个独立仓库，也可能包含一个 Monorepo 的多个子项目，目录本身不能可靠代表项目边界或 Git 集成边界。
已有项目还可能已经积累 `AGENTS.md`、计划、架构文档和 Agent 经验，重新导入时若复制或覆盖这些内容，会制造多个事实来源并破坏可迁移性。
现有控制面已经具备本地任务、SQLite 状态、受限远程测试作业和结构化回调，但仍是顺序式单项目流程，缺少 Workspace、Project 图、上下文编译、任务 DAG、worktree 隔离和可恢复 Worker 生命周期。

### Key Decisions

- **采用组合式架构而非直接 Fork 单个上游。** (session-settled: user-directed — chosen over directly forking Gas Town, Symphony, or OpenHands: preserves the existing Python control plane and avoids inheriting one upstream's structural constraints.) Governs R19, R26, R31.
- **第一版交付单机完整闭环。** (session-settled: user-directed — chosen over team-first or simultaneous local-and-team delivery: solves the immediate workflow problem while retaining a remote-worker extension boundary.) Governs R12, R27, R28, R31.
- **独立仓库和 Monorepo 子项目都是一等场景。** (session-settled: user-directed — chosen over supporting only one repository shape: real workspaces may mix independent repositories with multiple projects inside one repository.) Governs R1, R2, R3, R16.
- **Codex Plugin 负责入口，宿主无关控制面负责持久状态。** (session-settled: user-approved — chosen over a skill-only plugin: durable orchestration, restart recovery, and future deployment modes require a stateful core.) Governs R13, R26, R27, R28.
- **Agent 共享结构化事实而非聊天记录。** 上下文包、契约、Artifact 和 Handoff 是跨会话协作的权威接口。Governs R7, R8, R9, R10, R20.

### Actors

- A1. **Operator:** 定义目标、确认范围与风险、批准受保护操作并验收最终结果。
- A2. **Coordinator:** 维护 Run 的权威状态，编排任务依赖、Worker 生命周期、门禁和集成顺序。
- A3. **Context Compiler:** 从 Workspace、Repository、Project、Task 和依赖产物生成有来源标记的最小上下文包。
- A4. **Worker Agent:** 在被分配的 Checkout 和写入范围内实现、测试、审查或分析任务。
- A5. **Integrator:** 消费 Handoff 和 Artifact，检查冲突、执行集成验证并生成跨项目结果。
- A6. **Local Control Plane:** 保存注册信息、运行状态、审计事件和可恢复执行记录，并向 Plugin、CLI 和 Worker 暴露稳定能力。

### Requirements

**Workspace and project model**

- R1. 系统必须允许一个 Workspace 引用任意数量的 Project，而不能把 Workspace 目录隐式视为单一 Project。
- R2. 系统必须将 Repository、Project 和 Checkout 建模为不同实体，使一个 Repository 能拥有多个 Project，一个 Project 也能拥有多个物理 Checkout。
- R3. 系统必须同时支持多个独立 Git Repository 和同一 Monorepo 内按相对根目录定义的多个 Project。
- R4. Project 和 Repository 的稳定身份必须独立于绝对路径，Workspace 移动后能够重新绑定路径而不生成错误的新身份。
- R5. 导入已有 Agent 项目必须默认只读，保留其现有规则、计划、架构文档和经验作为原始事实来源。
- R6. Workspace、Project 和 Run 必须分别保存自己拥有的持久事实，派生层只能引用或缓存，不得复制出相互竞争的权威内容。

**Context and contracts**

- R7. 系统必须为每个 Project 建立带来源和版本信息的 Project Capsule，并能从已有 Agent 文档与项目元数据中刷新它。
- R8. Context Compiler 必须按任务组合全局政策、Workspace 契约、Repository 约束、Project Capsule、Task Contract 和依赖 Artifact，而不是加载整个 Workspace。
- R9. Worker 之间必须通过契约、Decision、Artifact 和 Handoff 共享信息，聊天记录不得成为任务依赖的唯一来源。
- R10. 并行执行前必须冻结 Task Contract，至少明确目标、输入版本、依赖、允许写入范围、验收条件和输出契约。
- R11. 规则冲突必须在调度前显式报告，并按“安全限制取更严格值、Project 规范保持项目权威、Task Contract 不覆盖硬约束”的顺序解决。

**Orchestration and execution**

- R12. Run 必须支持带依赖关系的静态任务 DAG，并提供受限并发、暂停、取消、恢复和按策略重试。
- R13. Coordinator 必须维护单一权威 Run 状态，并在进程重启后通过幂等协调恢复或重新判定未完成任务。
- R14. 每个 Work Item 必须声明目标 Project、Repository、依赖、Worker 类型和允许写入范围。
- R15. 每个会写入代码的 Work Item 必须在隔离 Checkout 中执行，不同 Repository 的任务可以安全并行。
- R16. Monorepo 子项目可以并行分析，但写入任务必须使用 Repository 级隔离，最终集成和验证必须按 Repository 串行协调。
- R17. Worker 生命周期必须记录心跳、租约、尝试次数和终止原因，并将卡死、失败或需人工判断的状态结构化升级给 Operator。
- R18. 没有基础 Commit 的 Repository 可以被注册和规划，但在用户批准并建立基础 Commit 前不得启动依赖 worktree 的写入任务。
- R19. Codex 必须是第一版的首要 Worker Provider，同时控制面必须保留稳定 Provider 边界，避免把领域模型绑定到 Codex 进程细节。
- R20. Worker 完成任务时必须提交结构化 Handoff，说明变更、验证、决策、风险、未完成项和可定位的产物引用。
- R32. 工作树存在未确认修改时可以继续发现和规划，但任何写入 Work Item 必须在用户确认的干净 Git 基线或专用 Checkout 上启动。

**Integration, verification, and learning**

- R21. Integrator 必须在应用结果前校验依赖产物、写入范围、代码版本和冲突，并拒绝无法证明来源的结果。
- R22. 功能工作必须经过计划、实现、审查和完成前验证门禁；使用 Compound Engineering 时必须遵守其 P0/P1 清零和经验沉淀契约。
- R23. 跨项目实验必须生成统一结果，关联每个 Project 的代码版本、构建条件、运行环境和原始 Artifact。
- R24. 本地 Commit、Push、PR、远程 Issue 更新和合并必须遵守明确授权门禁，自动化不得因 Run 恢复而绕过既有批准。
- R25. 可复用知识必须沉淀到拥有该知识的 Project 或 Workspace；跨项目规则不得未经批准写入全局配置。

**Distribution, durability, and migration**

- R26. Codex Plugin 必须提供主要用户入口，控制面能力同时保持可由本地协议或无界面入口调用，以支持测试和未来宿主适配。
- R27. 第一版必须在单机完成项目导入、任务编排、Codex Worker 执行、验证、集成和经验沉淀，不得要求云端控制面。
- R28. 运行状态必须持久保存并形成可审计事件，使会话或控制面进程退出后仍能解释和恢复 Run。
- R29. Workspace、Project 绑定和 Run 记录必须使用版本化可迁移契约，并支持导出与导入且排除密钥、机器绝对路径和一次性缓存。
- R30. 安装、升级、禁用或移除 Plugin 不得覆盖或删除 Project 的代码、Agent 文档和持久知识。
- R31. 第一版必须定义远程 Worker 兼容边界，但不要求实现团队账号、远程调度或托管服务。

### Key Flows

- F1. **Workspace discovery and import**
  - **Trigger:** A1 在包含现有项目的新目录中初始化或打开 Workspace。
  - **Actors:** A1, A3, A6
  - **Steps:** 发现 Repository 和候选 Project，建立稳定绑定，索引已有 Agent 内容，向 A1 报告冲突和缺失信息。
  - **Outcome:** Workspace 可以引用原项目而不重写它们。
  - **Covered by:** R1-R7, R11, R30.
- F2. **Contract and DAG creation**
  - **Trigger:** A1 提交单项目或跨项目目标。
  - **Actors:** A1, A2, A3
  - **Steps:** 编译范围上下文，冻结契约，拆分 Work Item，建立依赖、写入范围和验收条件，并等待必要批准。
  - **Outcome:** A2 获得可调度且可审计的静态 DAG。
  - **Covered by:** R8-R14, R24.
- F3. **Parallel worker execution**
  - **Trigger:** Work Item 的依赖和门禁满足。
  - **Actors:** A2, A4, A6
  - **Steps:** 创建或分配隔离 Checkout，发送最小上下文包，监控 Worker，并收集结构化 Handoff 和 Artifact。
  - **Outcome:** 并行结果具有明确来源、状态和写入边界。
  - **Covered by:** R15-R20, R28, R32.
- F4. **Integration and compounding**
  - **Trigger:** Attempt 输出已接受，Work Item 进入 awaiting verification。
  - **Actors:** A1, A2, A5
  - **Steps:** 校验依赖和冲突，执行测试与审查门禁，生成单项目或跨项目结果，并将可复用知识归属到正确范围。
  - **Outcome:** A1 获得可验证结果，Project 和 Workspace 获得可复用知识。
  - **Covered by:** R21-R25.
- F5. **Resume and migration**
  - **Trigger:** Codex 会话、控制面进程或机器环境发生中断或迁移。
  - **Actors:** A1, A2, A6
  - **Steps:** 读取持久状态，重新绑定可用 Checkout，协调未完成任务，保留授权状态，并报告无法恢复的依赖。
  - **Outcome:** Run 不依赖原聊天会话即可继续或安全停止。
  - **Covered by:** R13, R17, R24, R28-R31.

### Acceptance Examples

- AE1. **Covers R1-R5, R10, R15, R23.**
  - **Given:** 一个 Workspace 包含独立的 QML Repository 和 Tauri Repository。
  - **When:** A1 发起相同性能场景的跨项目比较。
  - **Then:** 系统冻结共同契约，在各自隔离 Checkout 中并行执行，并生成关联两边代码版本和环境的统一报告。
- AE2. **Covers R2, R3, R14-R16, R21.**
  - **Given:** 一个 Monorepo 包含 QML 和 Tauri 两个 Project，并共享基础模块。
  - **When:** 两个 Worker 分别修改对应 Project。
  - **Then:** 系统保留两个 Project 身份，在 Repository 级隔离写入，并在单一仓库集成门禁中检查共享文件冲突。
- AE3. **Covers R5-R7, R11, R30.**
  - **Given:** 导入项目已经包含 `AGENTS.md`、项目计划和历史经验。
  - **When:** Workspace 扫描并建立 Project Capsule。
  - **Then:** 原文件保持不变，来源被记录，冲突规则被报告而不是被静默改写。
- AE4. **Covers R9, R13, R17, R20, R28.**
  - **Given:** 两个 Worker 正在执行且原 Codex 协调会话关闭。
  - **When:** A1 在新会话中恢复 Run。
  - **Then:** Coordinator 从持久状态和 Handoff 恢复任务图，不要求 A1 重述完整项目背景，也不会重复已完成任务。
- AE5. **Covers R4, R6, R29.**
  - **Given:** Workspace 和项目目录被迁移到另一台机器或新的父目录。
  - **When:** A1 导入迁移包并重新绑定 Checkout。
  - **Then:** 稳定身份和历史引用保持一致，密钥与旧绝对路径不会随包迁移。
- AE6. **Covers R11, R14, R24.**
  - **Given:** Workspace 契约要求的操作与 Project 安全规则冲突。
  - **When:** Worker 准备开始任务。
  - **Then:** 系统阻止调度并向 A1 展示冲突来源，不选择任意一方静默继续。
- AE7. **Covers R18, R24.**
  - **Given:** 一个新导入 Repository 尚无基础 Commit。
  - **When:** A1 尝试启动需要 worktree 的写入任务。
  - **Then:** 系统允许继续规划但阻止执行，并要求 A1 通过现有 Commit 门禁建立基础版本。
- AE8. **Covers R24, R28.**
  - **Given:** 一个 Run 已获得本地实现授权但尚未获得 Push 或 PR 授权。
  - **When:** Run 在重启后恢复到交付阶段。
  - **Then:** 系统继续本地验证，但不会把本地授权提升为任何远程权限。
- AE9. **Covers R15, R21, R32.**
  - **Given:** Repository 的用户工作树包含未确认修改。
  - **When:** A1 尝试启动写入 Work Item。
  - **Then:** 系统保留发现和规划结果，但阻止复用该工作树并要求选择已确认基线或专用 Checkout。

### Success Criteria

- 用户能够从一个 Codex 入口初始化包含独立仓库和 Monorepo 子项目的 Workspace，并看到系统识别出的 Repository 与 Project 边界。
- QML 与 Tauri 示例能够从共同契约进入并行执行，并生成包含版本、环境、结果和剩余风险的可追溯比较报告。
- 在 Coordinator 或 Codex 会话中断后，Run 能从持久状态恢复且不重复已经确认完成的 Work Item。
- 导入、升级、迁移和卸载流程不会修改或删除已有项目的 Agent 文档与持久知识。
- Monorepo 共享文件冲突在集成前被发现，无法证明来源或违反写入范围的结果不会进入集成。
- 单机完整闭环无需云服务，后续规划可以在不改变核心领域模型的前提下增加远程 Worker。

### Scope Boundaries

#### Deferred for later

- 多用户身份、角色权限、团队共享控制面和 PostgreSQL 部署。
- 远程 Worker 的生产实现、云端 Sandbox、跨机器队列和 Kubernetes 调度。
- Web 管理界面、公共 Plugin Marketplace 发布和托管 SaaS。
- 动态自修改 DAG、完整 Issue Tracker 同步和所有 Coding Agent Provider 的深度适配。

#### Deferred to Follow-Up Work

- Windows 路径、进程和 worktree 语义的正式支持。
- 公共 Plugin Marketplace 发布流程、签名、版本升级通道和发行自动化。
- Push、PR、远程 Issue 和 Merge 执行器；第一版只建模其授权类型并拒绝未实现动作。
- 团队模式下的远程 Artifact Store、共享数据库和 Worker 队列。

#### Outside this product's identity

- 替代 Codex、Compound Engineering 或项目自己的工程规范。
- 成为通用分布式任务调度器、通用 Issue Tracker 或完整 IDE。
- 通过复制全部聊天记录模拟共享记忆。
- 未经明确授权自动 Commit、Push、创建 PR 或合并代码。

<!-- ce-section: work-relationships -->
### How This Work Fits Together

本计划只拥有单机多项目完整闭环；以下内容是当前关系理解，不是已承诺路线图。

- **Depends on:** 现有本地控制面、SQLite 状态、HTTP 服务和受限远程测试协议提供可演进基础。
- **Enables:** 远程 Worker 实现依赖本计划稳定的 Provider、Artifact、Handoff 和 Run 契约。
- **Enables:** 团队共享服务依赖本计划先证明恢复、授权和多项目边界在单机可靠。
- **Can proceed independently of:** Web UI 可以在控制面接口稳定后单独规划，不影响第一版 Plugin 与 CLI 入口。
- **Still to decide:** 公共 Marketplace 发布、托管服务和更多 Provider 适配需要各自独立的产品计划。

### Dependencies / Assumptions

- Git 是写入隔离和版本追踪的基础依赖，Project 本身可以是 Repository 根或 Repository 内的子目录。
- Codex Plugin、Codex Worker 运行接口和本地工具权限能够在用户明确授权范围内访问目标 Checkout。
- Compound Engineering 是首选工程闭环集成，但 Workspace 注册、上下文索引和 Run 状态不得因其未安装而损坏或丢失。
- 性能比较等跨项目任务的公平性指标由具体 Task Contract 定义，本计划只要求控制面保存和执行这些条件。
- 第一版正式支持 Linux；macOS 为 best-effort；Windows 延后。
- 当前仓库是 unborn `master` 且全部项目文件未纳入版本历史；执行前必须先由用户批准基础 Commit。

### Product Contract Preservation

changed: R32 and AE9 — 用户在计划范围确认中批准脏工作树写入门禁；R1-R31 的产品含义保持不变。

### Sources / Research

- `README.md`、`docs/architecture.md`、`src/agent_dev_platform/models.py`、`src/agent_dev_platform/orchestrator.py` 和 `src/agent_dev_platform/remote_runner.py` 描述当前本地控制面、顺序任务状态、SQLite、确定性 Agent Stub 和受限远程测试协议。
- `docs/solutions/design-patterns/threading-http-server-characterization-tests.md` 规定真实 loopback HTTP 边界测试、错误来源隔离和 socket/thread cleanup 模式。
- [OpenAI Symphony](https://github.com/openai/symphony) 及其 [SPEC.md](https://github.com/openai/symphony/blob/main/SPEC.md) 提供 Codex 调度、并发、重试、工作区生命周期和仓库内工作流契约参考。
- [Gas Town](https://github.com/gastownhall/gastown) 提供多项目 Workspace、持久任务账本、Agent Handoff、监控恢复和合并队列参考；其 [Monorepo Support issue](https://github.com/gastownhall/gastown/issues/254) 说明一等 Repository/Project 分离仍有差异化空间。
- [Compound Engineering](https://github.com/EveryInc/compound-engineering-plugin) 提供规划、实现、审查、验证和经验沉淀工作流。
- [OpenHands](https://github.com/OpenHands/OpenHands) 提供本地、容器和远程 Agent Server 以及 ACP Worker 适配参考。
- [OpenAI Plugin packaging](https://developers.openai.com/plugins/build/plugins) 定义 `.codex-plugin/plugin.json`、Skill、bundled MCP 和 Hook 的打包边界，并说明安装缓存不能作为持久状态目录。
- [OpenAI MCP Server guidance](https://developers.openai.com/plugins/build/mcp-server) 要求工具保持原子、结构化，并由服务端执行授权校验。
- [Codex App Server](https://learn.chatgpt.com/docs/app-server) 提供稳定的 initialize、thread、turn、interrupt 和审批接口；第一版不使用 WebSocket、experimental process API 或可绕过线程 sandbox 的 shell 接口。

---

## Planning Contract

### Key Technical Decisions

- KTD1. **保留 Python 控制服务并增加独立控制面模块。** 新的 Workspace、Run 和 Worker 领域不复用可变 `DevelopmentTask` 状态机；`ControlService` 继续作为框架无关应用边界，既有任务和远程 Test Runner 保持兼容。依赖方向固定为 `control_plane` 契约不导入 `workspace`、`execution` 或 `interfaces`，外层模块通过 U1 的 ports 实现能力。
- KTD2. **使用不可变领域快照和受控状态转换。** Workspace、Repository、ProjectBinding、Checkout、Run、WorkItem、TaskContract、ContextBundle、InstructionManifest、Attempt、Lease、Artifact、Handoff、ApprovalRequest 和 ApprovalGrant 使用显式 revision、时间戳和稳定 ID；状态转换通过领域服务和 Store 事务完成。Attempt 完成只表示输出已接收，WorkItem 通过集成与验证后才进入 succeeded。
- KTD3. **SQLite 保存规范化调度投影和追加事件。** 使用版本化 migration、外键、唯一幂等键、revision/CAS、daemon epoch 和单调 fencing token；状态、事件、Attempt、Lease、ContextBundle、Artifact/Handoff 元数据在同一事务提交，不采用完整 Event Sourcing。旧 Project 幂等映射为未绑定的 legacy Repository/Project，等待显式 rebind，不按相同 remote URL 自动合并。
- KTD4. **运行单写者 daemon，Plugin 只承载薄 MCP bridge。** (session-settled: user-approved — chosen over keeping state in a long-lived plugin process: plugin installs are cached and replaceable, while runs must survive host and plugin restarts.) daemon 通过 Linux 独占进程锁、实例 epoch 和 Store fencing 建立单写者；MCP bridge 通过带本地 token 的 loopback HTTP 调用 daemon，权威状态与 Artifact 保存在插件目录之外的用户级数据目录。Cites R13, R26-R30.
- KTD5. **写入前建立可证明的 Git 基线。** (session-settled: user-approved — chosen over reusing unborn or dirty user working trees: patch provenance and worktree isolation require a stable base SHA.) 发现和规划可在 unborn 或脏仓库继续，写入只在干净且确认过的 Repository 基线创建的专用 Checkout 中执行。Cites R15, R18, R21, R32.
- KTD6. **Codex Provider 使用每 Attempt 独立的 App Server stdio 连接。** (session-settled: user-approved — chosen over shelling out to free-form one-shot prompts or using experimental process APIs: stable JSON-RPC lifecycle methods provide structured control and interruption.) U9 先验证 stdio framing、稳定方法、output schema、受限读取配置、`instructionSources`、终态读取、interrupt 和 resume 语义；任一必需能力缺失都阻止实现继续。Provider 边界允许后续另行规划 SDK 适配，但第一版不静默切换协议。Cites R17, R19, R20.
- KTD7. **Worker 以最小读写权限运行。** Worker 使用 `approvalPolicy=never`、仅 Checkout 与物化 Context Bundle 的读取根、受限写入根、净化环境和默认禁网；Provider 不传递 daemon token、用户数据目录或 Operator MCP，也不暴露 `thread/shellCommand` 或 experimental `process/spawn`。默认只持久化规范化事件、最终结构化输出和必要 stderr 摘要，原始会话流仅在显式诊断模式下脱敏且限时保存。
- KTD8. **Worker 输出不可变 Patch Artifact，不自行 Commit。** (session-settled: user-approved — chosen over worker-created commits: central integration must validate base SHA, write scope, provenance, conflicts, and verification evidence before history changes.) Patch 必须支持二进制变更。TaskContract 冻结时规范化 Repository-relative write scope；同 Repository 的无依赖重叠写任务被拒绝，有依赖的任务必须以上游 IntegrationResult 物化新的执行输入。Integrator 在每个 Repository 的独立集成 Checkout 中串行应用 Patch，不同 Repository 可以并行。Cites R16, R20-R24.
- KTD9. **宿主审批和领域授权双重生效。** (session-settled: user-approved — chosen over relying only on Codex host approval prompts: host policy can change between sessions and cannot replace durable domain authorization.) `ApprovalRequest` 描述待批准动作；`ApprovalGrant` 绑定 principal、TaskContract revision、Repository/base SHA、Patch 或 integration tree hash、验证证据摘要、规范化参数、有效期和消费状态。daemon 的受保护动作重新校验摘要，并在同一事务消费 Grant 与记录动作；MCP 只能发起请求，可信 CLI 或宿主确认路径才能生成 Grant。Cites R24.
- KTD10. **Linux 是第一版正式支持平台。** (session-settled: user-approved — chosen over claiming simultaneous cross-platform parity: process supervision, Unix permissions, local sockets, and Git worktree cleanup need a reliable first target.) macOS 保持 best-effort；Windows 进入后续工作。
- KTD11. **测试以 fake Provider 和真实本地边界为主。** 调度、恢复和错误路径使用可控时钟、临时 Git 仓库、真实 SQLite 与真实 loopback HTTP；真实 Codex 只运行显式启用的兼容 smoke，避免核心测试依赖模型、网络或交互审批。
- KTD12. **远程 Test Runner 保持独立执行边界。** `RemoteRunnerProtocol` 继续只接受白名单命令和 Commit SHA；它可以作为验证后端，但不扩展为通用 Worker Provider，也不接收 Agent 自由命令。
- KTD13. **新控制面使用版本化本地 API，旧 HTTP 契约保持不变。** 新 Workspace/Run 端点进入独立 `/v1` namespace，并与 MCP 共享稳定错误 code。新路由按“路由识别、受保护路由认证、JSON/字段验证、领域校验、revision/状态冲突”分类；既有 `/projects`、`/tasks`、`/test-jobs` 和当前未知 POST 解析优先级不改变。

### High-Level Technical Design

#### Component topology

```mermaid
flowchart TB
  Plugin[Codex Plugin skills] --> Bridge[stdio MCP bridge]
  CLI[Local CLI] --> Daemon[Coordinator daemon]
  Bridge -->|token-auth loopback HTTP| Daemon
  Daemon --> Lock[process lock and daemon epoch]
  Daemon --> Service[ControlService application boundary]
  Service --> Coordinator[Coordinator and scheduler]
  Coordinator --> Store[(SQLite projections and events)]
  Coordinator --> Workspace[Workspace registry and context compiler]
  Workspace --> Git[Git checkout manager]
  Coordinator --> Provider[Worker Provider boundary]
  Provider --> Codex[Codex App Server per Attempt]
  Coordinator --> Integrator[Artifact verifier and Integrator]
  Integrator --> ArtifactStore[(Content-addressed artifacts)]
  Integrator --> Git
```

#### Run lifecycle sequence

```mermaid
sequenceDiagram
  participant O as Operator
  participant P as Plugin or CLI
  participant D as Daemon
  participant C as Coordinator
  participant W as Worker Provider
  participant I as Integrator
  O->>P: create goal and confirm allowed local scope
  P->>D: register workspace and create Run
  D->>C: freeze Task Contracts and DAG
  C->>C: persist Context Bundle and evaluate gates
  C->>W: lease ready Work Item with Context Bundle
  W-->>C: heartbeat, output, Patch Artifact, Handoff
  C->>C: accept Attempt output with fencing token
  C->>I: verify provenance and integrate by Repository
  I-->>C: verification and learning artifacts
  C->>C: mark Work Item succeeded after all gates
  C-->>O: create ApprovalRequest for protected action
  O-->>C: issue digest-bound ApprovalGrant
  C-->>D: completed or awaiting approval
  D-->>P: resumable structured status
```

#### Attempt state model

```mermaid
stateDiagram-v2
  [*] --> Created
  Created --> Running: provider started
  Running --> OutputSubmitted: fenced output received
  OutputSubmitted --> Completed: artifacts and handoff accepted
  Running --> Interrupted: timeout, cancel, or lost process
  Running --> Failed: provider failure
  Interrupted --> Superseded: retry creates new Attempt
  Completed --> [*]
  Failed --> [*]
  Superseded --> [*]
```

#### Work Item state model

```mermaid
stateDiagram-v2
  [*] --> Pending
  Pending --> Ready: dependencies satisfied
  Ready --> Blocked: context, baseline, scope, or approval gate
  Ready --> Leased: atomic claim
  Leased --> Running: Attempt started
  Running --> AwaitingVerification: Attempt output accepted
  AwaitingVerification --> ReadyForIntegration: required checks accepted
  ReadyForIntegration --> Integrating: Repository lock acquired
  Integrating --> Verified: Patch applied and verification passed
  Verified --> Succeeded: completion contract satisfied
  Running --> Retryable: Attempt failed or interrupted
  Retryable --> Ready: retry policy permits
  Retryable --> Failed: attempts exhausted
  Blocked --> Ready: operator resolves gate
  Pending --> CancelRequested
  Ready --> CancelRequested
  Running --> CancelRequested
  CancelRequested --> Canceled: Provider reconciled and Checkout sealed
  Succeeded --> [*]
  Failed --> [*]
  Canceled --> [*]
```

#### Context and artifact data flow

```mermaid
flowchart TB
  Policies[Global policies] --> Compiler[Context Compiler]
  WorkspaceFacts[Workspace contract] --> Compiler
  RepoFacts[Repository constraints] --> Compiler
  Capsule[Project Capsule] --> Compiler
  Contract[Frozen Task Contract] --> Compiler
  Dependencies[Dependency Artifacts] --> Compiler
  Instructions[Instruction source manifest] --> Compiler
  Compiler --> Bundle[Persisted versioned Context Bundle]
  Bundle --> Worker[Worker Attempt]
  Worker --> Patch[Patch Artifact based on base SHA]
  Worker --> Handoff[Structured Handoff]
  Patch --> Verify[Scope and provenance verification]
  Handoff --> Verify
  Verify --> Integration[Repository-serialized integration]
  Integration --> Result[Verification, report, and learning artifacts]
```

### Output Structure

```text
.codex-plugin/
  plugin.json
.mcp.json
skills/
  control-plane/
    SKILL.md
src/agent_dev_platform/
  control_plane/
    __init__.py
    models.py
    ports.py
    store.py
    migrations.py
    sqlite_store.py
    scheduler.py
    coordinator.py
  workspace/
    __init__.py
    discovery.py
    registry.py
    git.py
    context.py
  execution/
    __init__.py
    approvals.py
    artifacts.py
    integrator.py
    verification.py
    experiments.py
    providers/
      __init__.py
      codex_capabilities.py
      base.py
      fake.py
      codex_app_server.py
  interfaces/
    __init__.py
    daemon.py
    cli.py
    mcp_bridge.py
```

`src/agent_dev_platform/control_service.py`、`src/agent_dev_platform/http_server.py`、`src/agent_dev_platform/config.py` 和 `pyproject.toml` 继续作为现有入口与打包层，并逐步委托给以上模块。

### Action and Context Parity

| Capability | Operator CLI | Operator MCP | Worker Attempt | Gate |
|---|---|---|---|---|
| daemon start/stop/repair | yes | no | no | local human process control |
| Workspace discover/register/rebind and Capsule refresh | yes | yes | no | revision + idempotency key |
| Run create/freeze/start/pause/resume/cancel/retry | yes | yes | no | TaskContract revision and domain policy |
| Run/DAG/blocker/event/Artifact/Handoff queries | yes | yes | frozen own-WorkItem context only | stable cursor and scope filtering |
| heartbeat and Attempt output submission | no | no | yes | Lease owner + fencing token |
| approval request | yes | yes | no | exact action digest |
| ApprovalGrant issuance and protected action confirmation | trusted CLI or host path | request only | never | human confirmation + digest match |

Context parity does not mean copying the Operator view into the Worker.
Every leased Attempt receives the same stable entity IDs、revisions、base SHA、Checkout、write scope、InstructionManifest、dependency Artifact hashes、applicable approval summary and output contract that the Operator can inspect, but only for its own WorkItem.
Worker 没有实时控制面查询通道，只能读取冻结的 Context Bundle 与显式依赖 Artifact；heartbeat 和输出提交由 daemon 内的 Provider 代表 Attempt 执行。
MCP tools use atomic discover/get/list/refresh/create/freeze/start/pause/resume/cancel/retry/request-approval actions；通用 `execute`、通用 `update` 和 Worker 授权工具不属于第一版。

### Sequencing

1. U9 先验证本机 Codex App Server 合约；能力门槛不满足时停止，不投入后续架构实现。
2. U1 定义领域术语、状态、Clock/WorkerControl/ProcessIdentity 等 ports，避免后续单元形成依赖循环。
3. U2 建立迁移、事务、daemon epoch、fencing 和恢复所需的权威 Store。
4. U3 完成只读项目理解和持久 Context Bundle，U4 再基于已确认 Binding 建立写入隔离。
5. U5 在 Store、Workspace 与 Git 门禁上实现调度和恢复，只依赖 U1 ports。
6. U6 提供 fake/Codex Provider 实现并接入 Coordinator。
7. U7 实现集成、验证、跨项目结果和经验归属。
8. U8 暴露 daemon、CLI、MCP 和 Plugin，并用端到端场景闭合所有主流程。

### System-Wide Impact

- **Data lifecycle:** SQLite 从通用 JSON entity 表扩展为版本化规范表；Context Bundle、Artifact 和 Handoff 成为可持久引用的不可变对象。Artifact 内容进入独立用户数据目录，数据库只保存元数据、hash 和定位信息。
- **Security:** daemon 只监听 loopback，并要求本地 token；token、绝对路径和缓存不得进入导出包、Artifact 或默认日志。Worker 只读取 Checkout 与物化 Context Bundle，权限不能因 Codex 宿主策略变化而放宽领域门禁。
- **Git safety:** 用户工作树只用于发现和只读索引。所有 Agent 写入发生在受控 Checkout；集成按 Repository 串行并保留 base SHA 证据。
- **Compatibility:** 既有 `DevelopmentTask`、远程测试回调和 Feishu Stub 流程继续可用。新的 Run 流程不要求立即迁移旧任务记录。
- **Operations:** daemon 必须可发现、可健康检查、可优雅停止，并能识别陈旧 PID/endpoint 记录。独占锁、实例 epoch 与 fencing token 防止旧 daemon 在恢复后继续产生外部副作用。
- **Agent parity:** Plugin MCP 与 CLI 共享 Operator 领域动作和查询，但 daemon lifecycle、Grant issuance 与 Worker capability 按角色分离；MCP 工具只做原子调用，不在 Skill Prompt 内重建控制逻辑。

### Risks & Dependencies

- **当前仓库无 Git 基线:** U4 及后续写入无法安全执行。缓解方式是把基础 Commit 作为执行前置门禁，并由用户批准。
- **Codex App Server 合约演进:** 当前本机 `codex-cli 0.147.0` 已提供所需稳定方法，但未来版本可能变更 schema。缓解方式是启动时版本与能力探测、协议适配层和可选真实 smoke。
- **SQLite 并发争用与双 Coordinator:** daemon、HTTP handler 和 scheduler 可能并发写入，两个 daemon 还可能同时通过健康检查。缓解方式是短事务、WAL、busy timeout、独占进程锁、daemon epoch、revision/CAS 和 fencing token；Git 或 Worker 进程不在事务内运行。
- **进程崩溃后的不确定状态:** daemon 退出时 Worker 可能仍在运行。缓解方式是持久 Attempt/Lease、PID 身份、thread/turn ID、租约过期协调和幂等 Artifact 接收；无法证明终态时封存旧 Attempt 并以新 fencing token 重试。
- **Patch 漂移与冲突:** Worker 结果可能基于过时 SHA。缓解方式是绑定 `base_sha`、先验证再应用、每 Repository 独立集成 Checkout，并把冲突结构化升级给 Operator。
- **权限绕过:** MCP 宿主审批或本地 token 不能代表 Commit/远程授权。缓解方式是区分 ApprovalRequest/Grant，并在 daemon 内重新验证 TaskContract、代码树、Patch、验证证据和规范化参数摘要。
- **指令源漂移:** Codex 会从 Checkout 发现项目指令，实际来源可能与冻结 Context 不同。缓解方式是持久 InstructionManifest，并在 thread start/resume 后核对 `instructionSources`；新增、缺失或 hash 漂移都进入 context blocked。
- **日志与上下文泄漏:** 原始 App Server JSONL 可能包含提示、命令输出或秘密。缓解方式是默认只保存规范化领域事件和必要摘要，诊断原始流必须显式启用、脱敏并设置保留期限。
- **插件生命周期:** Codex 可能替换安装缓存。缓解方式是让 Plugin 保持无状态，并把数据库、Artifact 和 endpoint discovery 放入用户级数据目录。
- **跨平台差异:** Unix 权限、signals 和 worktree cleanup 在 Windows 不等价。缓解方式是第一版正式限制 Linux，macOS best-effort，Windows 测试和适配后置。

### Documentation and Operational Notes

- `docs/control-plane-protocol.md` 必须记录 `/v1` HTTP 与 MCP 的动作、错误 code、revision、幂等和 cursor 契约；既有 legacy HTTP 行为单独标注为兼容面。
- `docs/plugin-installation.md` 必须说明 Plugin 缓存与用户数据目录分离、daemon 单实例、token 文件权限、升级/卸载和故障恢复。
- `docs/workspace-model.md` 必须说明 Repository/Project/Binding/Checkout 所有权、unborn/dirty 门禁、InstructionManifest 和导出/rebind 流程。
- 默认运行日志不保存原始模型会话；Artifact 与诊断日志的 retention、清理和审计事件必须可配置并有安全默认值。
- FastAPI `src/agent_dev_platform/api.py` 在第一版保持 legacy surface，不扩展新 `/v1` 控制面；标准库 daemon HTTP 是 Plugin 的 canonical transport。

### Alternative Approaches Considered

- **直接 Fork Symphony、Gas Town 或 OpenHands:** 能更快获得部分调度能力，但会把项目模型、部署形态和宿主假设绑定到单一上游，且难以保留当前 Python 控制服务。
- **只做 Skills 与 Handoff 文件:** 部署最简单，但无法提供跨会话权威状态、租约、幂等恢复、并发门禁和集成锁。
- **让 Plugin MCP 进程直接保存状态:** 省去 daemon，但 Plugin 进程短生命周期且安装目录可被替换，无法稳定托管长 Run。
- **完整 Event Sourcing:** 审计能力强，但第一版的迁移、投影和调试成本过高；规范化投影加追加事件已满足恢复与解释需求。
- **Worker 直接 Commit 后再合并:** 贴近传统多 Agent 工作树流程，但难以在历史改变前统一验证权限、写入范围和 Artifact 来源。
- **把远程 Test Runner 改造成通用 Worker:** 可以复用远程协议，但会破坏其白名单、无模型运行时和最小攻击面边界。

---

## Implementation Units

### U9. 验证 Codex App Server 兼容性门槛

- **Goal:** 在实现控制面之前确认本机 Codex 稳定 stdio 合约、sandbox 配置和恢复语义满足 KTD6，避免领域与调度层完成后才发现 Provider 方向不可用。
- **Requirements:** R17, R19, R20, R27, R31；F3, F5；KTD6, KTD7, KTD11。
- **Dependencies:** 无；当前仓库建立用户批准的基础 Commit 后首先执行。
- **Files:** `src/agent_dev_platform/execution/__init__.py`（新增）、`src/agent_dev_platform/execution/providers/__init__.py`（新增）、`src/agent_dev_platform/execution/providers/codex_capabilities.py`（新增）、`tests/test_codex_capabilities.py`（新增）、`docs/codex-app-server-compatibility.md`（新增）。
- **Approach:**
  1. 记录 `codex --version`，读取本机生成的稳定 App Server schema，并验证 JSONL stdio framing、initialize、thread start/resume、turn start/interrupt 与终态读取方法存在。
  2. 验证 output schema、`approvalPolicy=never`、受限 `readOnlyAccess`/写入根、默认禁网和 `instructionSources` 证据能由当前稳定配置表达。
  3. 通过无模型握手或 fake transport 验证启动、协议错误、优雅终止和强制回收语义；真实 turn 留给 U6 的显式 smoke。
  4. 输出版本化 capability matrix 和兼容性结论，U6 只消费通过的能力；缺少任一必需能力时停止计划执行并重新审视 Provider 实现，不使用 experimental fallback。
- **Execution note:** 该单元是实现门禁而非可选 smoke；它不修改目标 Project、不创建 Worker Checkout，也不运行真实模型。
- **Patterns to follow:** 官方 Codex App Server 稳定接口和本机生成 schema；兼容性事实记录在 Provider 边界，不写入领域模型。
- **Test scenarios:**
  - 支持的 schema 包含 initialize、thread start/resume、turn start/interrupt 和终态读取能力时，capability matrix 标记可实现。
  - 缺少 output schema、`instructionSources`、受限读取配置或 interrupt 中任一能力时，preflight 返回 capability blocked。
  - 非法 JSONL、协议版本不匹配和提前 EOF 被分类为可诊断错误，不进入静默降级。
  - fake App Server 无法优雅退出时，进程身份校验后执行有界回收并留下终止证据。
  - capability report 不包含环境 secret、daemon token、用户数据目录或目标 Repository 内容。
- **Verification:** fake/schema 单元测试通过；执行环境的只读 preflight 生成当前 Codex 版本兼容性说明且结论为 supported，失败时 U1-U8 不得启动。

### U1. 建立控制面领域模型与状态契约

- **Goal:** 定义 Workspace 到 Handoff 的不可变领域快照、稳定 ID、状态转换和扩展 Protocol，作为所有持久化与执行模块的共同语言。
- **Requirements:** R1-R4, R6, R9, R10, R12-R14, R17, R19, R20, R24, R28, R29；A1-A6；F2, F5。
- **Dependencies:** U9。
- **Files:** `src/agent_dev_platform/control_plane/__init__.py`（新增）、`src/agent_dev_platform/control_plane/models.py`（新增）、`src/agent_dev_platform/control_plane/ports.py`（新增）、`src/agent_dev_platform/control_plane/store.py`（新增）、`tests/test_control_plane_models.py`（新增）、`tests/test_control_plane_ports.py`（新增）。
- **Approach:**
  1. 定义 Workspace、Repository、Project、ProjectBinding、Checkout、Run、WorkItem、TaskContract、ContextBundle、InstructionManifest、Attempt、Lease、Artifact、Handoff、ApprovalRequest、ApprovalGrant、Decision 和 Event 快照。
  2. 为 Run、WorkItem、Attempt、Checkout 和 ApprovalGrant 定义明确终态、合法转换和 revision 规则；Attempt 的 output accepted 与 WorkItem 的 integrated/verified/succeeded 分离。
  3. 让 Repository/Project 身份与路径分离；路径只存在于版本化 Binding 和 Checkout。
  4. 用 `ControlPlaneStore` Protocol 表达事务、查询、CAS、幂等命令、事件和租约能力，不暴露 SQLite 细节。
  5. 在 `ports.py` 定义 Clock、WorkerControl、ProcessIdentity、Git、Artifact 和受保护动作端口；Coordinator 只依赖这些 inward-facing 契约。
  6. 保留 `src/agent_dev_platform/models.py` 的既有 MVP 类型，避免新旧状态机相互污染。
- **Execution note:** 先以领域测试冻结状态和验证规则，再让后续 Store 与 Coordinator 实现这些契约。
- **Patterns to follow:** `src/agent_dev_platform/models.py` 的 frozen dataclass、`StrEnum`、UTC 时间和显式 validation；新领域不沿用可变 `DevelopmentTask`。
- **Test scenarios:**
  - Workspace 绑定两个独立 Repository 和一个 Monorepo 的两个 Project 时，实体身份保持不同且关系可追踪。
  - 同一 Repository 移动到新绝对路径后，新的 ProjectBinding 引用原稳定 ID，不生成重复 Repository 或 Project。
  - Project 相对根为空值、包含父级逃逸或落在 Repository 外时，Task Contract 冻结前被拒绝。
  - WorkItem 从 pending 进入 ready、leased、running、awaiting verification、integrating、verified 和 succeeded 的合法路径生成新 revision，原快照保持不变。
  - WorkItem 从 succeeded 回到 running、Attempt 从 failed 回到 running 等非法转换被拒绝且不产生新状态。
  - TaskContract 必须包含固定 base revision，或包含指向显式上游 IntegrationResult 的 base source；两者均缺失，或缺少依赖、允许写入范围、验收条件、输出契约时不能冻结。
  - 同 Repository 的两个无依赖写范围发生父子目录、文件/目录或共享根重叠时不能冻结；显式依赖任务保存上游 IntegrationResult 作为 base source。
  - ContextBundle 缺少来源 revision/hash/trust、InstructionManifest 或输入 Artifact hash 时不能被 Lease 引用。
  - Handoff 缺少 Attempt、base SHA、验证摘要或 Artifact 引用时不能进入可集成状态。
  - Attempt output accepted 不会把 WorkItem 标成 succeeded；只有集成与验证状态完成后才解除下游依赖。
  - ApprovalGrant 的动作、资源、摘要、范围和有效期不能被子对象隐式扩大。
- **Verification:** 领域测试能证明身份、快照不可变性、分层状态、写范围重叠、契约验证和 ports 依赖方向；既有 `tests/test_models.py` 保持通过。

### U2. 实现版本化 SQLite 权威 Store

- **Goal:** 提供支持事务一致性、幂等协调、租约恢复和导出审计的持久 Store，并保留既有 MVP 数据兼容性。
- **Requirements:** R6, R12, R13, R17, R24, R28, R29；F5；AE4, AE5, AE8；KTD2, KTD3。
- **Dependencies:** U1。
- **Files:** `src/agent_dev_platform/control_plane/migrations.py`（新增）、`src/agent_dev_platform/control_plane/sqlite_store.py`（新增）、`src/agent_dev_platform/sqlite_store.py`（修改）、`src/agent_dev_platform/control_service.py`（修改）、`tests/test_control_plane_store.py`（新增）、`tests/test_sqlite_store.py`（修改）、`tests/test_control_service.py`（修改）。
- **Approach:**
  1. 增加 schema version 表和顺序 migration，创建 Workspace、Repository、Project、Binding、Checkout、Run、WorkItem、ContextBundle、InstructionManifest、Attempt、Lease、Artifact、Handoff、ApprovalRequest、ApprovalGrant、daemon instance、Event 和幂等命令表。
  2. 在单个 Store 事务内提交状态投影、revision、daemon epoch/fencing token、领域事件和关联 Attempt/Lease/Context/Artifact 元数据。
  3. 对状态更新使用 expected revision；对创建、回调和协调命令使用调用方提供的幂等键。
  4. 启用外键、WAL 和有限 busy timeout；Git、Worker 和文件 IO 不在数据库事务内执行。
  5. 保留当前 `entities` 与 `audit_logs` 表及其 API；每个旧 Project 幂等生成保留原 `project_id` 的 repo-root Project 和独立 legacy Repository，`repo_url` 只作 remote hint，Binding 保持 unresolved 直到 U3 rebind，同 URL 不自动合并。
  6. 旧 Task、TestJob 和 TestResult 保持 legacy 可读，不伪造 Run/Attempt 历史。
  7. 提供可流式读取的版本化导出投影，敏感值和机器路径由上层导出器排除。
- **Execution note:** 先完成 migration 和 Store 契约测试，再修改 `ControlService` 的构造，使新控制面与旧流程共享同一数据库文件但使用独立表。
- **Patterns to follow:** `src/agent_dev_platform/sqlite_store.py` 的显式 initialize/close 和线程访问测试；`docs/solutions/design-patterns/threading-http-server-characterization-tests.md` 的资源 cleanup 原则。
- **Test scenarios:**
  - 空数据库从 schema 0 迁移到当前版本，所有表、索引和外键存在，重复 initialize 不产生重复数据。
  - 包含既有 `entities` 与 `audit_logs` 数据的数据库升级后，旧 Project、Task、TestJob 和 TestResult 仍能读取。
  - 两个旧 Project 使用相同 `repo_url` 时迁移成两个未绑定 legacy Repository；重复 migration 不产生重复映射。
  - legacy Project rebind 后进入新 Workspace 图，原 `project_id` 与旧 API 读取结果保持不变。
  - WorkItem 状态、Event 和 Attempt 在一次事务成功时全部可见；注入中途失败时全部回滚。
  - 两个协调者使用相同 expected revision 更新同一 WorkItem 时，只允许一个提交，另一个收到冲突结果。
  - 重复提交相同幂等键和相同 payload 返回原结果；同一键配不同 payload 被拒绝。
  - Lease 领取在并发线程中只产生一个 owner，心跳只延长当前 revision 的有效 Lease。
  - 新 daemon epoch 获得单调 fencing token 后，旧 epoch 的 Lease 心跳、Attempt completion 和受保护动作写入全部被拒绝。
  - Store 关闭并重新打开后，Run DAG、Attempt、ApprovalGrant、Artifact 元数据和事件顺序保持一致。
  - threaded HTTP handler 与 scheduler 同时访问数据库时不发生跨线程连接错误，锁争用按可识别错误返回。
- **Verification:** migration、事务、CAS、幂等和重启测试通过；现有 SQLite 与 HTTP 测试不回归；数据库中不保存 Plugin 缓存路径或 token 明文。

### U3. 实现 Workspace 发现、稳定绑定与 Context Compiler

- **Goal:** 从任意工作目录发现独立 Repository 和 Monorepo Project，建立可迁移绑定，并为每个 WorkItem 编译有来源的最小上下文包。
- **Requirements:** R1-R11, R14, R25, R29, R30；F1, F2, F5；AE1-AE6；KTD2。
- **Dependencies:** U1, U2。
- **Files:** `src/agent_dev_platform/workspace/__init__.py`（新增）、`src/agent_dev_platform/workspace/discovery.py`（新增）、`src/agent_dev_platform/workspace/registry.py`（新增）、`src/agent_dev_platform/workspace/context.py`（新增）、`src/agent_dev_platform/config.py`（修改）、`tests/test_config.py`（修改）、`tests/test_workspace_discovery.py`（新增）、`tests/test_workspace_registry.py`（新增）、`tests/test_context_compiler.py`（新增）、`tests/test_workspace_portability.py`（新增）。
- **Approach:**
  1. 扫描显式 Workspace root 下的 Git root、submodule 和候选 Project manifest，但把发现结果视为建议，Project 相对根由注册命令确认。
  2. 为 Repository 和 Project 生成持久稳定 ID；Binding 保存机器路径、Repository fingerprint、验证时间和版本，不把绝对路径写入可迁移身份。
  3. 扫描显式排除 `.git/`、`.venv/`、缓存、SQLite、`logs/` 和 `test-results/`，但仍有目的地发现可能被 ignore 的 Agent 文档。
  4. 只读索引 `AGENTS.md`、Compound Engineering 文档、架构/计划/经验文件和项目 manifest，记录来源路径、内容 hash、trust 与版本，不复制或改写原文件。
  5. 生成 Project Capsule，明确领域术语、构建/测试入口、规则来源、Repository 约束和已知缺口。
  6. Context Compiler 按 KTD 顺序组合全局政策、Workspace 契约、Repository 约束、Project Capsule、冻结 Task Contract 和依赖 Artifact；每个片段带 source、hash、revision、trust 和 scope。
  7. 在 Lease 领取前把 ContextBundle 与 InstructionManifest 作为不可变对象持久化；来源变化只生成新 Bundle，不能重新解释已启动 Attempt。
  8. 规则冲突生成结构化诊断并阻止调度；缺少 Compound Engineering 时保留注册能力并报告有限能力，不损坏状态。
  9. 导出稳定实体、相对关系和内容 hash；导入后要求显式路径 rebind，并排除 token、绝对路径、Checkout 和缓存。
- **Execution note:** 使用临时目录和临时 Git Repository 构造发现与迁移场景，不依赖用户真实项目。
- **Patterns to follow:** 当前配置模块的环境注入方式；Project Capsule 只引用原始事实，遵守 R5、R6 的单一权威来源。
- **Test scenarios:**
  - **Covers AE1.** Workspace 同时包含独立 QML 与 Tauri Repository 时，发现两个 Repository 并允许各自注册 Project。
  - **Covers AE2.** 单一 Monorepo 注册 QML 与 Tauri 相对根时，两个 Project 共享 Repository ID 但拥有独立 Project ID 和 Capsule。
  - nested Git Repository、submodule 和普通子目录被区分，不把包含 `.git` 文本的无关目录误判为 Repository。
  - **Covers AE3.** 已有 `AGENTS.md`、计划和经验被索引后原文件字节、mtime 和 Git 状态保持不变。
  - `.git/`、`.venv/`、SQLite、日志和测试产物不进入 Capsule；被 ignore 的 `AGENTS.md` 仍能按明确规则发现。
  - 安全规则与 TaskContract 写入范围冲突时，Context Compiler 报告双方来源并拒绝生成 runnable bundle。
  - Context Bundle 只包含目标 Project、相关 Repository、依赖 Artifact 和适用政策，不携带其他 Workspace 项目的全文。
  - 相同输入生成相同 Context Bundle digest；Capsule、规则、代码输入或依赖 Artifact 变化后生成新 digest，已冻结 WorkItem 仍引用旧 Bundle。
  - **Covers AE5.** 导出、移动目录、导入和 rebind 后稳定 ID 保持一致，包内不存在旧绝对路径和本地 token。
  - Project root 通过 symlink 逃逸 Repository 时被拒绝，合法内部 symlink 只按安全策略索引。
- **Verification:** 独立仓库、Monorepo、只读导入、冲突、最小上下文和迁移测试通过；扫描不会修改用户目录。

### U4. 实现 Git 基线门禁与隔离 Checkout

- **Goal:** 为所有写入 Work Item 创建可追踪、可清理的专用 worktree，并阻止 unborn、脏基线或路径逃逸进入执行阶段。
- **Requirements:** R2, R4, R14-R18, R21, R24, R32；F3；AE1, AE2, AE7, AE9；KTD5, KTD8。
- **Dependencies:** U1, U2, U3。
- **Files:** `src/agent_dev_platform/workspace/git.py`（新增）、`src/agent_dev_platform/execution/artifacts.py`（新增）、`tests/test_git_repository_inspector.py`（新增）、`tests/test_checkout_manager.py`（新增）、`tests/test_artifact_store.py`（新增）。
- **Approach:**
  1. 用受控 Git adapter 读取 HEAD、status、worktree 列表、remote hints 和 Repository fingerprint；不接受 Worker 提供的自由 Git 命令。
  2. 在用户级数据目录下按 Repository ID 与 Checkout ID 创建 worktree，记录 base SHA、Project scope、owner WorkItem 和 lifecycle。
  3. 对写入任务要求已存在 HEAD，并要求来源工作树处于用户确认的基线；脏工作树只允许发现和规划。TaskContract 的 base source 可以是固定 SHA 或显式上游 IntegrationResult。
  4. 对 Checkout root、Project root 和允许写入路径做 realpath 与 Repository 相对路径校验，拒绝 symlink 或 `..` 逃逸。
  5. Artifact Store 使用内容 hash、媒体类型、producer Attempt、base SHA 和只读文件保存不可变内容；临时写入原子 rename 后再登记元数据。
  6. cleanup 按 Checkout 状态和 Repository lock 幂等执行，不删除用户原工作树，不在不确定 owner 状态下强制移除。
- **Execution note:** 先完成 fake Git Repository 的 characterization tests，再接入 scheduler；不要在当前 unborn 仓库上运行写入型 worktree smoke。
- **Patterns to follow:** `RemoteRunnerProtocol` 的命令白名单思想；测试资源一创建即注册 cleanup，避免临时 worktree 和进程泄漏。
- **Test scenarios:**
  - clean Repository 有基础 Commit 时创建 Checkout，Checkout HEAD 等于记录的 base SHA，用户工作树内容不变。
  - **Covers AE7.** unborn Repository 可以注册和生成计划，但创建写入 Checkout 返回结构化 baseline blocker。
  - **Covers AE9.** 脏用户工作树可以继续扫描，但不能作为写入 Checkout 的已确认基线。
  - 同一 Repository 的两个 WorkItem 获得不同 Checkout；不同 Repository 的 Checkout 可并行创建。
  - Monorepo Project 的写入根限制为声明的相对范围，尝试修改共享或兄弟 Project 文件时生成 scope violation Artifact。
  - Checkout root 或允许写入路径通过 symlink/父级路径逃逸时被拒绝。
  - 重复 cleanup 已移除 Checkout 时成功返回；未知 owner 或仍在运行的 Attempt 不被强制删除。
  - Artifact 相同内容去重但保留独立 producer 引用；内容被篡改后 hash 校验失败并拒绝消费。
  - Store 登记失败时临时 Artifact 不成为可见对象，残留临时文件可被安全清理。
- **Verification:** 临时 Git Repository 测试证明基线、隔离、路径安全、Artifact 不可变和 cleanup；当前用户仓库无任何 Git 状态变化。

### U5. 实现持久 DAG Scheduler、Lease、Approval 与恢复协调

- **Goal:** 让 Coordinator 能够安全调度静态 DAG、限制并发、处理暂停/取消/重试，并在 daemon 重启后幂等恢复。
- **Requirements:** R10-R18, R24, R28；F2, F3, F5；AE4, AE6-AE9；KTD2, KTD3, KTD5, KTD8, KTD9。
- **Dependencies:** U1, U2, U3, U4。
- **Files:** `src/agent_dev_platform/control_plane/scheduler.py`（新增）、`src/agent_dev_platform/control_plane/coordinator.py`（新增）、`src/agent_dev_platform/execution/approvals.py`（新增）、`tests/test_scheduler.py`（新增）、`tests/test_coordinator.py`（新增）、`tests/test_approvals.py`（新增）、`tests/test_run_recovery.py`（新增）。
- **Approach:**
  1. 创建 Run 时验证静态 DAG、Project/Repository 归属、写入范围、输出契约和 retry policy，并冻结 WorkItem 输入 revision。
  2. Scheduler 在短 Store 事务中计算 ready 集合并原子领取 Lease；默认并发上限保守且可配置，所有 Lease 和外部副作用携带当前 daemon epoch 的 fencing token。
  3. 同 Repository 的 write scope 在冻结与调度时规范化比较；无依赖重叠范围拒绝 Run，有依赖重叠范围等待前置 WorkItem 完成集成并物化新 base 输入。
  4. Attempt 启动、心跳、output submission、终止、超时和租约过期都记录结构化原因；重试创建新 Attempt，不复用失败 Attempt 的可变状态。
  5. Attempt output accepted 后 WorkItem 进入 awaiting verification；只有 U7 集成与验证完成后才标记 succeeded 并解锁依赖。
  6. pause 停止新领取；cancel 先进入 cancel requested，等待 Provider reconcile 和 Checkout 封存后才终态；resume 重新评估依赖和门禁。
  7. daemon 启动时扫描非终态 Run，核对 epoch、Lease、进程身份、Checkout、ContextBundle 和 Artifact；已完成幂等命令不重复执行，旧 fencing token 的迟到结果只保存为 superseded 证据。
  8. ApprovalRequest 由 Operator 或 MCP 创建；ApprovalGrant 只由可信 Operator 路径生成，服务端在 Commit、远程动作和超范围写入等边界按精确摘要重新校验。
  9. 第一版对 Push、PR、Issue 和 Merge 返回受支持但未实现的动作状态，不把授权等同于执行能力。
- **Execution note:** 使用 fake clock、fake process identity 和可控 Store failure 测试恢复；不得通过真实等待制造 lease 超时。
- **Patterns to follow:** `AgentOrchestrator` 的应用层入口只作参考；新 Coordinator 以 Store 事务和不可变状态为权威，不在内存对象上串行修改。
- **Test scenarios:**
  - 无环 DAG 的根节点进入 ready，依赖完成后下游节点才可领取；循环和未知依赖在 Run 创建时被拒绝。
  - 同 Repository 的父目录/子目录或共享文件写范围无依赖重叠时拒绝冻结；显式依赖任务等待上游 IntegrationResult 并使用其 integrated SHA。
  - 可配置并发上限为二时，三个 ready WorkItem 只产生两个有效 Lease。
  - 同一 WorkItem 的并发 claim 只成功一次；重复协调 tick 不创建重复 Attempt。
  - heartbeat 延长当前 Lease；过期 Lease 进入 retryable 并按策略生成新 Attempt，已上传的有效 Artifact 不重复接收。
  - pause 后不再领取新任务，运行中任务按策略继续或中断；resume 从持久状态继续。
  - cancel requested 中断 Worker 并把尚未开始的后代节点标记 canceled；Provider 未 reconcile 前不宣告运行项 canceled，迟到旧 fencing 结果不能覆盖新状态。
  - **Covers AE4.** daemon 在两个 Worker 期间退出并重启后，从 Store 重新协调且不重复已成功 WorkItem。
  - Git 基线、Context/InstructionManifest 冲突或缺少批准时 WorkItem 进入 blocked，并保留可操作原因；问题解除后重新进入 ready。
  - **Covers AE8.** 本地实现 ApprovalGrant 在重启后仍不能授权 Push 或 PR；过期、已消费或资源不匹配的 Grant 被拒绝。
  - Patch、integration tree 或验证证据摘要变化时原 ApprovalGrant 失效；对同一 Commit 动作重复提交幂等键只消费一次 Grant。
- **Verification:** DAG、重叠范围、分层完成状态、并发、fencing、Lease、暂停/取消、重试、重启和摘要授权测试通过；每个状态变化都有对应 Event 且无重复副作用。

### U6. 接入 Worker Provider 与 Codex App Server

- **Goal:** 通过稳定 Provider 边界运行 fake Worker 和受限 Codex Attempt，收集结构化事件、Patch Artifact 与 Handoff。
- **Requirements:** R8-R10, R14, R17, R19, R20, R27, R31；F3；AE1, AE4, AE6；KTD6-KTD8, KTD11。
- **Dependencies:** U9, U1-U5。
- **Files:** `src/agent_dev_platform/execution/providers/base.py`（新增）、`src/agent_dev_platform/execution/providers/fake.py`（新增）、`src/agent_dev_platform/execution/providers/codex_app_server.py`（新增）、`tests/test_worker_provider_contract.py`（新增）、`tests/test_fake_worker_provider.py`（新增）、`tests/test_codex_app_server_provider.py`（新增）、`tests/test_codex_compat_smoke.py`（新增）。
- **Approach:**
  1. 实现 U1 的 WorkerControl/ProcessIdentity ports，并消费 U9 capability matrix；Provider 返回领域事件，不直接修改 Run 状态。
  2. fake Provider 支持确定性成功、结构化失败、超时、迟到回调和中断，用于 Scheduler 与端到端测试。
  3. Codex Provider 每 Attempt 启动独立 `codex app-server` stdio 进程，执行 initialize、thread start/resume、turn start 和必要的 turn interrupt，并持久化 opaque handle、thread/turn ID、PID identity 和 fencing token。
  4. 在 turn 前核对 App Server 返回的 `instructionSources` 与冻结 InstructionManifest；新增、缺失或 hash 漂移时进入 context blocked。
  5. Worker 只获得 Checkout root、物化 Context Bundle 和冻结输出 schema；`approvalPolicy=never`，`readOnlyAccess` 仅包含必要根，sandbox 只写声明路径，净化环境且网络默认关闭。
  6. 默认只把规范化事件、最终结构化输出、必要 stderr 摘要和进程终止原因写为 Artifact；原始 JSONL 仅在显式诊断模式下脱敏并按 retention 清理。
  7. stdio 断连后先校验旧 PID identity，再读取持久 thread/turn 终态；无法证明完成时封存旧 Attempt 为 interrupted/superseded，并以新 fencing token 创建新 Attempt。
  8. Attempt 完成后由受控 Git adapter 生成相对 base SHA 的二进制安全 Patch Artifact，并要求 Handoff 引用该 Patch 与验证证据。
  9. Provider 不调用 Commit、Push、PR、`thread/shellCommand` 或 experimental `process/spawn`。
- **Execution note:** 先让所有 Coordinator 测试通过 fake Provider；真实 Codex smoke 通过环境开关显式启用，不能成为默认测试前置。
- **Patterns to follow:** 官方 Codex App Server 稳定生命周期；`RemoteRunnerProtocol` 的最小命令面和结构化 payload 思路。
- **Test scenarios:**
  - Provider contract suite 对 fake Provider 验证 capability、start、event、interrupt 和 reconcile 行为。
  - fake Provider 产生成功 Patch/Handoff 时 Attempt 进入 completed、WorkItem 进入 awaiting verification；缺少 Handoff 或 producer 不匹配时输出被拒绝。
  - fake Provider 超时或崩溃时 Attempt 记录终止原因，Lease 可被 Coordinator 安全回收。
  - App Server fake transport 验证 initialize 在 thread/turn 之前，turn 输出符合冻结 schema，interrupt 指向正确 thread/turn。
  - Codex 版本存在但 U9 capability matrix 缺少稳定方法、受限读取、output schema 或恢复证据时返回 capability blocker，不启动 WorkItem，也不尝试 experimental fallback。
  - App Server 返回的 `instructionSources` 与 InstructionManifest 一致时继续；新增、缺失或 hash 漂移时 turn 不启动。
  - Worker 配置始终使用 `approvalPolicy=never`、目标 Checkout、物化 Context Bundle 和受限读写 sandbox；额外读取根、写根、环境 secret 或网络请求被拒绝。
  - Worker 在 Checkout 中修改允许文件后生成绑定 base SHA 的 Patch；产生 Commit 或修改范围外文件时 Attempt 失败。
  - 默认 Artifact 不包含原始 JSONL、聊天或推理流；诊断模式会过滤本地 token、环境敏感值和用户数据目录绝对路径并应用 retention。
  - stdio 断连后已存在终态的 turn 不重复执行；无法确认终态时旧 Attempt 被 supersede，迟到输出因 fencing token 失效而不能集成。
  - 真实 Codex smoke 在未设置开关时 skip；显式启用且本机能力满足时完成最小只读或临时仓库 Attempt。
- **Verification:** fake Provider 全部确定性测试通过；Codex transport 测试不启动真实模型；可选兼容 smoke 记录版本和能力结果。

### U7. 实现集成、验证、跨项目报告与经验归属

- **Goal:** 校验 Worker 结果并按 Repository 串行集成，执行验证门禁，生成跨项目结果和可批准的经验沉淀产物。
- **Requirements:** R16, R20-R25, R27；F4；AE1-AE3, AE6, AE8；KTD8, KTD9, KTD12。
- **Dependencies:** U1-U6。
- **Files:** `src/agent_dev_platform/execution/integrator.py`（新增）、`src/agent_dev_platform/execution/verification.py`（新增）、`src/agent_dev_platform/execution/experiments.py`（新增）、`tests/test_integrator.py`（新增）、`tests/test_verification_pipeline.py`（新增）、`tests/test_cross_project_experiments.py`（新增）、`tests/test_learning_ownership.py`（新增）。
- **Approach:**
  1. Integrator 在每个 Repository 的独立 integration Checkout 中取得串行锁，验证 Artifact hash、producer Attempt、fencing token、base SHA、依赖版本和允许写入范围。
  2. 先做 Patch dry-run 和路径检查，再应用 Patch；冲突、过时 base 或 scope violation 生成结构化 IntegrationResult，不自动改写 Worker 结果。
  3. Verification Pipeline 从 TaskContract 执行声明的构建、测试、审查和完成前验证；命令必须来自 Project Capsule 或受控白名单。
  4. Compound Engineering Run 模板将 plan、work、code review、verification 和 compound 作为显式依赖节点；P0/P1 未清零时阻止完成。
  5. 验证和集成完成后才把 WorkItem 标为 succeeded 并解除下游依赖；Attempt completed 本身不具有该语义。
  6. 本地 Commit 只在验证通过且 ApprovalGrant 精确匹配 TaskContract revision、base SHA、integration tree hash、验证证据和规范化 Commit 参数时由 Integrator 创建；没有 Grant 时保留已验证 integration Checkout 并进入 awaiting approval。
  7. CrossProjectResult 关联每个 Project 的 Repository ID、base/integrated SHA、构建条件、运行环境、指标和原始 Artifact。
  8. 经验沉淀先生成 LearningProposal Artifact，标记 Workspace 或 Project owner；只有批准后的专用 WorkItem 才能写入相应知识位置。
  9. Remote Test Runner 只作为 Verification Pipeline 的可选白名单后端，不参与 Codex Worker 生命周期；现有 `remote_runner.py` 不为此修改。
- **Execution note:** 使用两个独立临时 Repository 和一个双 Project Monorepo 做真实 Git 集成测试；验证命令使用无外部依赖的确定性脚本。
- **Patterns to follow:** `docs/remote-runner-protocol.md` 的 Commit SHA 与命令白名单；Compound Engineering 的 review/verification/compound 门禁。
- **Test scenarios:**
  - 合法 Patch 在 base SHA 匹配且路径在范围内时应用到 integration Checkout，用户工作树保持不变。
  - Patch hash、producer、base SHA 或依赖 Artifact 任一不匹配时拒绝集成，并保留可定位原因。
  - 同一 Repository 的两个结果串行集成并在第二个结果过时时报告冲突；不同 Repository 的结果可以并行集成。
  - 有依赖且 write scope 重叠的后继 WorkItem 只在前驱集成后创建新执行输入，并以 integrated SHA 作为 base；无依赖重叠任务在冻结阶段已拒绝。
  - Monorepo Worker 修改兄弟 Project 或未授权共享文件时，在应用前被拒绝。
  - Verification 中构建或测试失败时 Run 不完成，失败日志成为 Artifact，后续重试引用明确输入版本。
  - Code Review 仍有 P0/P1 时 completion gate 失败；清零并完成验证后才可进入可交付状态。
  - **Covers AE8.** 验证通过但没有 Commit Grant 时进入 awaiting approval；重启后不自动 Commit。
  - 有效且未消费的 Commit Grant 只允许匹配 principal、Repository、Run、TaskContract revision、integration tree、验证证据和参数摘要的一次 Commit。
  - **Covers AE1.** 两个独立临时 Repository 生成统一性能结果，报告包含双方版本、环境、指标和原始 Artifact。
  - **Covers AE2.** Monorepo 两个 Project 的结果在单一 Repository 集成序列中检查共享文件冲突。
  - LearningProposal 指向 Project 时不能写入 Workspace 或全局位置；跨项目知识默认归 Workspace 并等待批准。
- **Verification:** Patch 集成、验证门禁、Commit 授权、跨项目报告和经验归属测试通过；没有远程 Git 副作用。

### U8. 暴露 daemon、CLI、MCP 与 Codex Plugin 并闭合端到端流程

- **Goal:** 提供可迁移部署入口，让 Codex 新会话、CLI 和测试客户端都能操作同一持久控制面，并验证单机完整闭环。
- **Requirements:** R1-R32；F1-F5；AE1-AE9；KTD4, KTD9-KTD11, KTD13。
- **Dependencies:** U1-U7。
- **Files:** `src/agent_dev_platform/interfaces/__init__.py`（新增）、`src/agent_dev_platform/interfaces/daemon.py`（新增）、`src/agent_dev_platform/interfaces/cli.py`（新增）、`src/agent_dev_platform/interfaces/mcp_bridge.py`（新增）、`src/agent_dev_platform/control_service.py`（修改）、`src/agent_dev_platform/http_server.py`（修改）、`src/agent_dev_platform/config.py`（修改）、`src/agent_dev_platform/__init__.py`（修改）、`pyproject.toml`（修改）、`.codex-plugin/plugin.json`（新增）、`.mcp.json`（新增）、`skills/control-plane/SKILL.md`（新增）、`README.md`（修改）、`docs/architecture.md`（修改）、`docs/workspace-model.md`（新增）、`docs/control-plane-protocol.md`（新增）、`docs/plugin-installation.md`（新增）、`tests/test_config.py`（修改）、`tests/test_control_service.py`（修改）、`tests/test_http_server.py`（修改）、`tests/test_daemon_api.py`（新增）、`tests/test_cli.py`（新增）、`tests/test_mcp_bridge.py`（新增）、`tests/test_plugin_bundle.py`（新增）、`tests/test_control_plane_end_to_end.py`（新增）。
- **Approach:**
  1. daemon 在用户级数据目录初始化数据库、Artifact Store、token 和 endpoint discovery 文件；取得独占锁和新 instance epoch 后才原子发布 endpoint，只监听 loopback 并提供非敏感健康与版本信息。
  2. 扩展 `ControlService` 为新旧流程的共同应用边界；新 `/v1` HTTP 端点只映射原子领域命令和查询，业务授权留在 service/Coordinator，legacy 路由保持 characterization 行为。
  3. 新 HTTP 路由冻结错误顺序与稳定 error code：先识别路由，已知受保护路由先认证，再解析 JSON/字段，最后映射领域 validation、revision 和 state conflict。
  4. CLI 提供 daemon lifecycle、Workspace discover/register/rebind、Capsule refresh、Run create/freeze/start/status/pause/resume/cancel/retry、Run/DAG/blocker/event/Artifact/Handoff 查询和 ApprovalRequest/Grant；Grant issuance 需要可信本地确认路径。
  5. stdio MCP bridge 读取 endpoint discovery 与 token，按 Action and Context Parity 暴露 Operator 原子工具；它不能管理 daemon、生成 Grant、缓存 Run 状态或执行 Git/Worker 进程。
  6. Plugin manifest 打包控制 Skill 与 bundled MCP 配置；Skill 负责引导用户确认范围和授权，不复制控制面状态或项目知识。
  7. 安装、升级和卸载只影响 Plugin 文件；用户数据目录和 Project 内容保持独立。
  8. 复用真实 `ThreadingHTTPServer` 边界测试模式，覆盖认证、路由/解析/领域错误优先级、重放、daemon shutdown 和资源 cleanup。
  9. 端到端测试使用 fake Provider、真实 SQLite/HTTP、临时 Git Repository 和新的 MCP 会话，证明关闭原会话与 daemon 重启后的恢复。
  10. 文档说明独立仓库、Monorepo、unborn/dirty 门禁、数据所有权、迁移、Plugin 部署、故障恢复和远程扩展边界。
- **Execution note:** 先通过 Python 模块入口和静态 Plugin bundle 测试，再做可选本地 Codex Plugin 安装 smoke；不要发布 Marketplace 或执行远程操作。
- **Patterns to follow:** `src/agent_dev_platform/http_server.py` 的 framework-neutral service 注入；`docs/solutions/design-patterns/threading-http-server-characterization-tests.md` 的真实 socket 和 cleanup 模式；OpenAI Plugin/MCP 官方打包边界。
- **Test scenarios:**
  - daemon 首次启动创建权限受限的 token 与 endpoint 文件；两个进程竞争时只有一个获得 epoch/锁，陈旧 PID、锁和 endpoint 可按进程身份安全替换。
  - 未携带、错误或过期本地 token 的请求被拒绝；健康端点只返回非敏感版本和状态信息。
  - HTTP 与 MCP 对相同领域命令返回相同结构化结果和错误 code，写操作都要求 revision 与幂等键，MCP bridge 无法绕过 ApprovalGrant。
  - CLI 与 MCP 对 Capsule refresh、Run freeze/start/pause/resume/cancel/retry 以及 DAG/blocker/event 查询保持动作与结果对等。
  - legacy 未知 POST malformed JSON 保留现有解析错误；新 `/v1` 未知路由不解析 body，已知受保护路由先认证，再区分 JSON、字段、领域和状态冲突。
  - CLI 与 MCP 均能发现两个独立 Repository、注册 Workspace、创建 Run 并查询相同 Run revision。
  - Plugin manifest、`.mcp.json` 和 Skill 结构通过静态校验，安装后的 console entry point 可解析 bundled MCP 命令并连接 daemon。
  - Plugin 目录被复制、升级或删除后，数据库、Artifact 和 Project 文件仍存在且可由 CLI 访问。
  - **Covers AE4.** 关闭 MCP/Codex 会话并重启 daemon 后，新会话恢复 Run，已成功 WorkItem 不重复执行。
  - **Covers AE5.** Workspace 导出、目录移动、导入和 rebind 后，Run 历史可解释且旧绝对路径不泄漏。
  - **Covers AE6-AE9.** 规则冲突、InstructionManifest 漂移、unborn、脏基线和缺少 Commit Grant 都在接口层呈现结构化 blocker，不被转成通用 500。
  - **Covers AE1.** 两个临时 Repository 使用 fake Provider 完成并行 WorkItem、集成验证和统一比较报告。
  - **Covers AE2.** 双 Project Monorepo 在 Repository 级集成锁下完成无冲突路径，并对共享文件冲突给出可恢复结果。
  - daemon HTTP 测试在 setup 或断言失败时仍关闭线程、socket、数据库连接和临时目录。
- **Verification:** CLI、HTTP、MCP、Plugin bundle 和端到端测试通过；安装/卸载边界不碰用户状态；文档足以让新机器完成本地部署和 rebind。

---

## Verification Contract

| Gate | Command / Evidence | Applies to | Pass condition |
|---|---|---|---|
| Codex capability parser | `PYTHONPATH=src python3 -m unittest tests.test_codex_capabilities -v` | U9 | fake/schema 场景覆盖支持、缺失能力、协议错误和进程回收，不要求 CI 安装 Codex |
| Mandatory execution preflight | `PYTHONPATH=src python3 -m agent_dev_platform.execution.providers.codex_capabilities --check` | U9 | 执行机器上的 Codex 稳定 schema、stdio、sandbox 配置、instructionSources、interrupt 和终态能力满足 KTD6；失败则停止 U1-U8 |
| Domain and Store | `PYTHONPATH=src python3 -m unittest tests.test_control_plane_models tests.test_control_plane_ports tests.test_control_plane_store -v` | U1, U2 | 分层状态、ports、migration、legacy 映射、事务、CAS、fencing、幂等与重启场景全部通过 |
| Workspace and Context | `PYTHONPATH=src python3 -m unittest tests.test_workspace_discovery tests.test_workspace_registry tests.test_context_compiler tests.test_workspace_portability -v` | U3 | 独立仓库、Monorepo、只读索引、冲突、最小上下文和迁移场景通过 |
| Git and Artifacts | `PYTHONPATH=src python3 -m unittest tests.test_git_repository_inspector tests.test_checkout_manager tests.test_artifact_store -v` | U4 | unborn/dirty 门禁、隔离 Checkout、路径安全、hash 与 cleanup 通过 |
| Scheduler and Recovery | `PYTHONPATH=src python3 -m unittest tests.test_scheduler tests.test_coordinator tests.test_approvals tests.test_run_recovery -v` | U5 | DAG、重叠范围、分层完成状态、并发、Lease/fencing、重试、暂停/取消、恢复和摘要授权通过 |
| Worker Providers | `PYTHONPATH=src python3 -m unittest tests.test_worker_provider_contract tests.test_fake_worker_provider tests.test_codex_app_server_provider -v` | U6 | fake Provider 与 App Server transport 合约通过，不启动真实模型 |
| Integration and Learning | `PYTHONPATH=src python3 -m unittest tests.test_integrator tests.test_verification_pipeline tests.test_cross_project_experiments tests.test_learning_ownership -v` | U7 | Patch、验证、Commit 门禁、跨项目结果和知识归属通过 |
| Interfaces and Plugin | `PYTHONPATH=src python3 -m unittest tests.test_config tests.test_control_service tests.test_http_server tests.test_daemon_api tests.test_cli tests.test_mcp_bridge tests.test_plugin_bundle -v` | U8 | legacy 兼容、`/v1` 错误优先级、token auth、动作矩阵、Plugin 安装入口、daemon single-writer 与 cleanup 通过 |
| Closed-loop scenarios | `PYTHONPATH=src python3 -m unittest tests.test_control_plane_end_to_end -v` | U3-U8 | 独立 Repository、Monorepo、恢复、比较报告和 blocker 场景闭环通过 |
| Legacy regression | `PYTHONPATH=src python3 -m unittest discover -s tests -v` | U9, U1-U8 | 全部新旧标准库测试通过，现有 task/test/HTTP/remote runner 行为不回归 |
| Syntax and packaging | `python3 -m compileall -q src tests` and `python3 -m json.tool .codex-plugin/plugin.json` | U9, U1-U8 | Python 可编译，Plugin manifest 是有效 JSON，entry point 与 `.mcp.json` 命令目标存在 |
| Optional Codex compatibility | `AGENT_DEV_RUN_CODEX_SMOKE=1 PYTHONPATH=src python3 -m unittest tests.test_codex_compat_smoke -v` | U6, U8 | 在显式启用时记录版本/能力并完成临时仓库 smoke；默认测试可跳过 |
| Scope and remote safety | Diff review and audit events | U9, U1-U8 | 无未授权 Commit；不执行 Push、PR、远程 Issue 或 Merge；无 token、旧绝对路径或未授权文件进入导出和 Artifact |

验证环境不得依赖云端控制面、真实 QML/Tauri 工程、真实远程 Runner、Feishu 凭据或模型网络访问。
端到端场景使用临时 Git Repository 和 fake Provider 模拟相同项目拓扑与结果契约。

---

## Definition of Done

- U9 与 U1-U8 的目标、测试场景和 Verification Contract 全部满足，且每个功能单元都有对应测试文件。
- Product Contract 的 R1-R32、F1-F5 和 AE1-AE9 在实施单元、测试或明确后续边界中可追踪。
- Workspace 能同时引用独立 Repository 和 Monorepo Project，移动后通过 rebind 保持稳定身份。
- Context Bundle、InstructionManifest、Patch Artifact 和 Handoff 均不可变、有来源、有 revision/hash，并且不依赖原聊天会话。
- Scheduler 能限制并发、拒绝无依赖重叠写范围、处理 Lease/fencing/重试/暂停/取消，并在 daemon 重启后幂等恢复。
- Attempt output accepted 与 WorkItem integrated/verified/succeeded 状态分离，下游依赖不会因 Worker 自述完成而提前解锁。
- Codex U9 preflight 通过；Provider 只使用探测到的稳定 App Server 接口，Worker 保持 `approvalPolicy=never`、受限读写根、净化环境和默认禁网。
- unborn 与脏工作树可以发现和规划，但不能绕过 Git 基线门禁启动写入。
- Integrator 在每个 Repository 的独立 Checkout 串行应用结果，并在 Commit 前验证 Patch、范围、依赖、测试、审查和摘要绑定 ApprovalGrant。
- QML/Tauri 等跨项目实验可生成关联双方代码版本、环境、指标和原始 Artifact 的统一结果。
- daemon 单写者锁、instance epoch 和 fencing 能拒绝旧进程的迟到副作用；Plugin、CLI 和 HTTP 操作同一权威状态。
- Operator MCP、CLI 与 Worker capability 符合 Action and Context Parity；Worker 不能管理 daemon、生成 Grant 或访问其他 WorkItem。
- Plugin 升级或移除不删除用户数据和项目知识。
- 既有 `DevelopmentTask`、SQLite entity、HTTP、远程 Test Runner 和 Feishu Stub 测试保持通过。
- README、架构、Workspace 模型、控制协议和 Plugin 安装文档与实际入口一致。
- 没有自动远程副作用，没有泄漏 token 或机器绝对路径，没有遗留 daemon、Worker、socket、临时 worktree、临时数据库或孤立 Artifact。
- 所有未采用的实验实现、调试输出和死代码从最终 Diff 移除；计划范围外的重构不混入交付。

---
title: HTTP API 错误映射测试 - Plan
type: test
date: 2026-08-10
topic: test-http-error-mapping
artifact_contract: ce-unified-plan/v1
artifact_readiness: implementation-ready
product_contract_source: ce-brainstorm
execution: code
---

# HTTP API 错误映射测试 - Plan

## Goal Capsule

- **Objective:** 为标准库 HTTP 控制服务补充真实本地边界测试，锁定现有成功响应、错误状态码和 JSON 错误响应。
- **Product authority:** Product Contract 定义本次行为范围；本计划只增加测试，不修改 `src/agent_dev_platform/http_server.py` 的生产行为或 API 契约。
- **Execution profile:** L1、标准库优先、无外部服务、无新增依赖；按 U1 → U2 顺序执行。
- **Stop conditions:** 如果现有行为与 R1-R4 冲突，或测试需要修改生产代码才能通过，暂停并报告，不扩大范围。
- **Tail ownership:** 本次执行不自动提交；完成测试、审查和经验沉淀后先展示 Diff 与证据，等待用户确认是否提交。

---

## Product Contract

### Summary

为本地 HTTP 控制服务增加可重复的错误映射测试，覆盖未知路径、缺少字段、无效 JSON 和不存在资源，同时保留健康检查成功路径。

### Problem Frame

项目当前已有业务服务测试，但没有直接通过本地 HTTP 边界验证 `ControlRequestHandler` 的状态码、错误 JSON 和资源不存在行为。缺少这层测试会让路由或异常映射回归只能在手工 Smoke Test 中发现。

### Key Decisions

- 只覆盖标准库 HTTP 适配器（session-settled: user-directed — chosen over covering both standard-library and FastAPI adapters: 首轮试运行保持 L1 小范围）。Governs R1, R2, R3。
- 测试真实本地 HTTP 边界（session-settled: user-approved — chosen over 直接调用 handler 方法: 能同时验证请求解析、状态码和 JSON 响应）。Governs R4。

### Requirements

#### 错误映射覆盖

- R1. 未知 GET 和携带可解析 JSON 的 POST 路径必须返回 HTTP 404，并返回 JSON 对象而不是 HTML 或空响应。
- R2. 缺少必填字段、已知 POST 路径上的无效 JSON 和不存在任务的请求必须返回 HTTP 400，并保留现有错误消息形状。

#### 成功路径与边界

- R3. `/health` 必须继续返回 HTTP 200 和现有健康状态 JSON。
- R4. 测试必须通过真实本地 HTTP 请求验证状态码、`Content-Type`、响应体可解析性和关键错误字段。

### Key Flows

- F1. 健康检查成功路径
  - **Trigger:** 客户端向 `/health` 发送 GET 请求。
  - **Steps:** HTTP 服务处理请求并返回 JSON。
  - **Outcome:** 客户端收到 200 和 `status: ok`。
  - **Covers:** R3, R4
- F2. 错误请求映射路径
  - **Trigger:** 客户端发送未知路由、缺字段、无效 JSON 或不存在任务请求。
  - **Steps:** HTTP 服务解析请求、捕获业务异常并生成 JSON 错误响应。
  - **Outcome:** 客户端收到既定 400/404 状态码和可解析错误对象。
  - **Covers:** R1, R2, R4

### Acceptance Examples

- AE1. **Given:** 服务已启动且请求路径不存在；**When:** 客户端发送 GET 或携带可解析 JSON 的 POST；**Then:** 响应为 404、JSON `Content-Type` 且 body 可解析。
- AE2. **Given:** 服务已启动；**When:** 客户端向已知路由提交缺字段请求或无效 JSON，或查询不存在任务；**Then:** 响应为 400 且 body 包含现有错误信息。
- AE3. **Given:** 服务已启动；**When:** 客户端发送 GET `/health`；**Then:** 响应为 200 且 body 包含 `status: ok` 和 `component: control-service`。

### Scope Boundaries

- 不修改生产代码、错误码、响应结构或路由集合。
- 不覆盖 FastAPI 适配器、SQLite schema、远程 Runner、认证签名或 Feishu 集成。
- 不安装 FastAPI 或其他可选依赖；使用项目当前可运行的标准库测试环境。

### Deferred to Follow-Up Work

- 为 FastAPI 适配器建立同等 HTTP 边界契约测试。
- 扩展查询参数、并发请求、认证和远程回调的 HTTP 覆盖。

### Dependencies / Assumptions

- 标准库 HTTP 服务可以绑定本地临时端口并由测试客户端访问。
- 现有 `ControlService.in_memory` 和 `scripts/remote` 可作为测试夹具，不需要外部服务。
- 基线 `PYTHONPATH=src python3 -m unittest discover -s tests -v` 在试运行前已通过 16 个测试。

### Outstanding Questions

- 先前关于标准库 HTTP 客户端和临时服务器生命周期的规划问题已由 KTD1-KTD3 解决；没有阻塞实现的问题。POST 请求先解析 JSON 的优先级已通过 R1、R2 和 KTD3 明确。

### Product Contract Preservation

restructured, no scope change: R1/R2 and AE1/AE2 clarified around POST JSON parse precedence.

---

## Planning Contract

### Key Technical Decisions

- KTD1. **沿用 unittest 并新增独立 HTTP 测试文件**（session-settled: user-approved — chosen over pytest or extending an unrelated test file: 保持现有测试约定且不引入额外依赖）。实现单元集中在 `tests/test_http_server.py`。
- KTD2. **通过临时端口启动真实 ThreadingHTTPServer**（session-settled: user-approved — chosen over 直接调用 Handler 方法: 覆盖请求解析、路由分派、状态码和响应头）。使用 `create_server` 的现有工厂，不改服务实现。
- KTD3. **用有效 JSON 隔离未知 POST 的路由断言**（session-settled: user-approved — chosen over 同时发送无效 JSON: 当前 `do_POST` 会先解析 body，再判断路径；有效 body 才能单独证明未知路由返回 404）。

### High-Level Technical Design

测试只观察现有服务边界，服务生命周期由测试拥有：

```mermaid
sequenceDiagram
    participant T as HTTP test
    participant S as ThreadingHTTPServer
    participant H as ControlRequestHandler
    participant C as ControlService
    T->>S: bind 127.0.0.1 on port 0
    T->>S: send real HTTP request
    S->>H: dispatch GET or POST
    H->>C: call existing service operation
    C-->>H: result or KeyError/ValueError
    H-->>T: JSON status, headers, and body
    T->>S: shutdown, join, and close
```

### Assumptions

- 每个测试实例独立创建内存服务和监听 socket，避免请求之间共享业务状态。
- HTTP 客户端使用 Python 标准库 `urllib.request`；错误状态通过 `urllib.error.HTTPError` 读取 body 后统一断言。
- 未知 POST 测试发送 `{}`；无效 JSON 单独发送 malformed bytes，以保持 R1 与 R2 的边界清晰。

### Sequencing

1. U1 建立可重复的服务夹具、临时端口和响应读取辅助。
2. U2 使用该夹具覆盖成功流和错误映射流，并完成 R1-R4 的验收追踪。

### Risks & Dependencies

- **服务泄漏风险:** 后台线程或监听 socket 未关闭会造成后续测试端口占用；U1 的 teardown 必须在异常路径也执行 `shutdown`、线程等待和 `server_close`。
- **解析顺序风险:** `do_POST` 在路由判断前读取 JSON；U2 不把“未知路径 + malformed JSON”误判为 R1 的 404 缺陷。
- **运行时依赖:** 测试只依赖 Python 3.12+ 标准库和仓库现有 `src` 布局，不安装或导入 FastAPI。

### Research Inputs

- `src/agent_dev_platform/http_server.py`：`create_server` 支持注入服务、绑定临时端口；`send_json` 固定 JSON media type；`do_GET`/`do_POST` 映射现有 200/400/404 行为。
- `src/agent_dev_platform/control_service.py` 与 `src/agent_dev_platform/store.py`：`ControlService.in_memory` 和线程安全的 `InMemoryStore` 可作为无外部依赖夹具。
- `tests/test_sqlite_store.py`：现有测试使用 `unittest`、临时资源和显式线程场景，作为生命周期断言的风格参考。
- `README.md` 与 `pyproject.toml`：项目验证命令为 `PYTHONPATH=src python3 -m unittest discover -s tests -v`，Python 要求为 `>=3.12`。
- `docs/solutions/` 当前为空，没有可继承的历史经验或冲突约束。

---

## Implementation Units

### U1. 建立真实 HTTP 测试夹具与请求辅助

- **Goal:** 提供可复用且可清理的本地 HTTP 服务生命周期，让后续测试只关注请求与响应契约。
- **Requirements:** R4；支持 F1、F2 和 AE1-AE3 的真实边界验证。
- **Dependencies:** 无。
- **Files:** `tests/test_http_server.py`（新增）。
- **Approach:**
  1. 在 `setUp` 中创建 `ControlService.in_memory("scripts/remote")`，通过 `create_server` 绑定 `127.0.0.1` 和端口 0。
  2. 在 daemon 线程中运行 `serve_forever`，从 `server.server_address` 获取实际端口。
  3. 使用标准库 `urllib.request.Request` 发送请求；捕获 `HTTPError`，读取错误 body，并统一返回状态码、`Content-Type` 和解析后的 JSON。
  4. 在 `tearDown` 的 `finally` 路径关闭服务、等待线程并释放 socket。
- **Patterns to follow:** `unittest.TestCase` 和 `test_*` 命名；复用 `ControlService.in_memory`、`create_server` 与仓库的 `PYTHONPATH=src` 布局。
- **Test scenarios:** Test expectation: none -- this unit supplies test-only scaffolding; U2 exercises every helper path.
- **Verification:** U2 的请求可以连接临时端口；测试结束后线程退出且 socket 关闭，不留下外部进程或临时文件。

### U2. 覆盖健康检查与 HTTP 错误映射

- **Goal:** 通过真实 HTTP 请求锁定现有成功和错误响应，不改变生产行为。
- **Requirements:** R1, R2, R3, R4；F1, F2；AE1, AE2, AE3。
- **Dependencies:** U1。
- **Files:** `tests/test_http_server.py`（新增）。
- **Approach:**
  1. 验证 GET `/health` 返回 200，`Content-Type` 为 `application/json; charset=utf-8`，body 可解析且包含 `status: ok`、`component: control-service`。
  2. 验证未知 GET 路径和携带有效 `{}` body 的未知 POST 路径都返回 404、JSON body 和 `error: not found`。
  3. 验证 POST `/projects` 携带 `{}` 返回 400，错误字段包含 `missing field` 和 `project_id`。
  4. 验证已知路由 POST `/projects` 携带 malformed JSON 返回 400，body 仍是可解析 JSON 且包含非空 `error` 字段。
  5. 验证 GET `/tasks/missing` 返回 400，错误字段包含 `task not found` 和任务标识。
- **Execution note:** 先建立失败的边界断言，再运行完整测试集确认 characterization coverage 不改变现有行为。
- **Patterns to follow:** `tests/test_control_service.py` 的内存服务风格；响应断言同时检查状态码、media type、JSON 可解析性和关键字段。
- **Test scenarios:**
  - **Covers AE3.** GET `/health` 返回 200，并保留健康 JSON 的两个关键字段。
  - **Covers AE1.** GET 未知路径返回 404、`application/json; charset=utf-8` 和 `{"error": "not found"}`。
  - **Covers AE1.** POST 未知路径以有效 `{}` 作为 body 返回 404 JSON；不把 malformed body 与路由断言混在一起。
  - **Covers AE2.** POST `/projects` 缺少必填字段返回 400，错误字段指向缺少的 `project_id`。
  - **Covers AE2.** 已知路由 POST `/projects` malformed JSON 返回 400，错误 body 可解析且包含非空 `error`。
  - **Covers AE2.** GET `/tasks/missing` 返回 400，错误字段保留 `task not found` 和资源标识。
  - 每个场景都验证响应 body 可由 JSON 解析，并验证 `Content-Type` 为 JSON media type。
- **Verification:** 新增 HTTP 测试全部通过；既有 16 个测试仍通过；`src/agent_dev_platform/http_server.py` 无生产改动。

---

## Verification Contract

| Gate | Command / Evidence | Applies to | Pass condition |
|---|---|---|---|
| Focused HTTP tests | `PYTHONPATH=src python3 -m unittest discover -s tests -p 'test_http_server.py' -v` | U1, U2 | 所有 HTTP 边界场景通过，服务线程和 socket 正常清理 |
| Full standard-library suite | `PYTHONPATH=src python3 -m unittest discover -s tests -v` | U1, U2 | 全部测试通过，包含基线 16 个测试 |
| Scope guard | Review Diff | U1, U2 | 仅新增测试文件及必要测试资源，不修改生产 HTTP 行为或依赖 |
| Response contract | Test evidence | U2 | 每个场景均验证状态码、JSON media type、可解析 body 和关键字段 |

不需要 FastAPI、SQLite 外部实例、远程 Runner、Feishu 或网络服务。

---

## Definition of Done

- U1 的 HTTP 测试夹具可在每个测试实例中启动并可靠关闭临时服务器。
- U2 覆盖 R1-R4、F1-F2 和 AE1-AE3，且所有断言通过真实本地 HTTP 请求完成。
- 重点测试和完整标准库测试套件均通过。
- `src/agent_dev_platform/http_server.py` 的生产代码、路由、状态码和响应结构未被修改。
- 未引入新的运行时或测试依赖，未留下后台线程、监听 socket、临时数据库或调试代码。
- Diff 中没有未采用的实验实现或其他范围外清理。

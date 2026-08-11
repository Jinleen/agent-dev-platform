---
title: ThreadingHTTPServer 真实边界特征测试模式
date: 2026-08-10
category: design-patterns
module: agent_dev_platform.http_server
problem_type: design_pattern
component: testing_framework
severity: low
applies_when:
  - "通过真实本地 socket 测试 Python 标准库 ThreadingHTTPServer"
  - "同时验证 JSON 状态码、Content-Type 和错误响应"
  - "从 unittest setUp 在后台线程运行 serve_forever"
  - "需要在 setUp 或断言失败时防止 socket 和线程泄漏"
  - "需要隔离路由错误与请求体解析错误"
resolution_type: test_fix
related_components:
  - development_workflow
tags:
  - python
  - threading-http-server
  - http-characterization-tests
  - urllib-request
  - http-error
  - unittest
  - test-cleanup
  - socket-lifecycle
---

# ThreadingHTTPServer 真实边界特征测试模式

## Context

标准库 `ThreadingHTTPServer` 的 characterization tests 应通过真实本地 socket 观察既有 HTTP 契约，而不是直接调用 handler 方法。当前工厂把注入的 `ControlService` 绑定到请求处理器并返回真实服务器（`src/agent_dev_platform/http_server.py:72`、`src/agent_dev_platform/http_server.py:77`）；测试使用无外部数据库的内存服务（`src/agent_dev_platform/control_service.py:21`），绑定 `127.0.0.1:0`，再从 `server_address` 读取操作系统分配的端口（`tests/test_http_server.py:15`、`tests/test_http_server.py:24`）。这样可以同时刻画路由、请求体解析、状态码、响应头和 JSON body。

测试覆盖健康检查、未知 GET、未知 POST、缺少字段、malformed JSON 和不存在任务六个场景（`tests/test_http_server.py:69`、`tests/test_http_server.py:76`、`tests/test_http_server.py:82`、`tests/test_http_server.py:88`、`tests/test_http_server.py:95`、`tests/test_http_server.py:101`）。本次验证结果为聚焦测试 6/6、完整测试 22/22，且 `python3 -m py_compile` 通过。按本次实现记录，只新增测试文件，未修改生产代码。

## Guidance

1. **使用回环地址和端口 `0` 创建每测试独立的真实服务器。** 固定端口会引入并行测试冲突和残留进程占用；端口 `0` 让操作系统选择可用端口。测试应在后台线程运行 `serve_forever`，并用实际绑定端口构造 URL（`tests/test_http_server.py:15`、`tests/test_http_server.py:21`、`tests/test_http_server.py:24`）。

2. **资源一取得就用 `addCleanup` 注册清理，不把安全性押在 `tearDown` 上。** `unittest` 在 `setUp` 失败时不会调用 `tearDown`，但会执行已注册的 cleanup。先注册 `server_close`，线程启动后再注册包含 `shutdown` 和 `join` 的 cleanup（`tests/test_http_server.py:20`、`tests/test_http_server.py:23`）。由于 cleanup 按 LIFO 执行，实际顺序是先 `shutdown` 并等待线程退出，再 `server_close` 释放监听 socket；线程仍存活时测试会明确失败（`tests/test_http_server.py:27`、`tests/test_http_server.py:30`）。

3. **把成功响应和 `HTTPError` 统一为同一种可读响应。** 默认 opener 会把未被其他 handler 处理的非 2xx 响应，包括本测试的 400 和 404，抛成 `HTTPError`；重定向等状态可能由专用 handler 处理。`HTTPError` 仍提供状态码、headers 和 body，因此捕获后可以继续走同一读取路径，并用 `closing` 保证响应关闭（`tests/test_http_server.py:46`、`tests/test_http_server.py:51`）。随后统一读取状态码和 `Content-Type`、解析 UTF-8 JSON，并断言顶层为对象（`tests/test_http_server.py:52`、`tests/test_http_server.py:56`）。

4. **按处理器的真实执行优先级隔离测试变量。** 当前 `do_POST` 在任何路由判断之前调用 `read_json`（`src/agent_dev_platform/http_server.py:29`、`src/agent_dev_platform/http_server.py:32`），只有解析成功后才可能走到未知路由的 404（`src/agent_dev_platform/http_server.py:46`）；JSON 解码失败则被映射成 400（`src/agent_dev_platform/http_server.py:49`、`src/agent_dev_platform/http_server.py:55`）。因此未知 POST 必须发送有效 JSON，例如 `{}`；malformed JSON 必须发送到已知 POST 路由，分别证明“路由不存在”和“请求体不可解析”。

5. **断言错误来源，而不只断言 `error` 非空。** 缺少项目字段来自 `payload["project_id"]` 的 `KeyError`（`src/agent_dev_platform/control_service.py:50`、`src/agent_dev_platform/control_service.py:52`），handler 将其格式化为 `missing field`（`src/agent_dev_platform/http_server.py:47`）；malformed JSON 来自 `json.loads`（`src/agent_dev_platform/http_server.py:55`）；不存在任务则由 store 抛出带任务标识的 `KeyError`（`src/agent_dev_platform/store.py:38`、`src/agent_dev_platform/store.py:43`），再由 GET handler 映射为 400 JSON（`src/agent_dev_platform/http_server.py:22`、`src/agent_dev_platform/http_server.py:26`）。测试应分别检查 `missing field` 与字段名、JSON 解析错误特征、`task not found` 与资源标识（`tests/test_http_server.py:91`、`tests/test_http_server.py:98`、`tests/test_http_server.py:104`）。

6. **每个场景都验证完整边界契约。** `send_json` 固定写出 JSON media type、字节长度和 body（`src/agent_dev_platform/http_server.py:60`、`src/agent_dev_platform/http_server.py:63`）。测试辅助先证明 body 可解析，场景断言再统一验证状态码和精确 `Content-Type`（`tests/test_http_server.py:56`、`tests/test_http_server.py:60`、`tests/test_http_server.py:67`），最后检查能区分该场景的业务字段。

## Why This Matters

直接调用 service 会跳过整个 HTTP 层；直接调用 handler 至少会跳过真实 socket、线缆级请求解析以及 `urllib` 的错误响应语义。两者都不能单独证明完整边界契约。

错误路径尤其容易“假绿”：未知 POST 若携带 malformed JSON，测试观察到的是解析阶段的 400，而不是路由阶段的 404；malformed JSON 若只断言 `error` 非空，即使请求意外变成 `{}`，缺字段产生的 400 也可能让测试继续通过。只有隔离解析优先级并区分错误文本来源，测试才真正锁定目标行为。

生命周期同样属于测试正确性。服务器在 `setUp` 中已经取得 socket 或启动线程后，后续初始化仍可能失败；只依赖 `tearDown` 会遗留资源并造成测试间干扰。若夹具使用固定端口或非 daemon 线程，还可能表现为端口冲突或进程无法退出。紧邻资源获取注册 `addCleanup`，可以让部分完成的 fixture 也按逆序释放。

## When to Apply

- 为 `HTTPServer`、`ThreadingHTTPServer` 或其他本地监听式适配器补 characterization tests 时。
- 需要同时验证请求解析、路由、异常映射、状态码、响应头和 JSON body，而单元级直接调用不足以覆盖边界时。
- 客户端库把非成功 HTTP 状态表示为异常，但异常对象仍可读取响应内容时。
- handler 在路由匹配前执行认证、解码或校验，多个错误阶段可能产生相同状态码时。
- `setUp` 会逐步获取 socket、线程、临时目录或数据库连接，任一步失败都需要回收已取得资源时。

## Examples

最小服务器夹具应体现“端口 `0` + 立即注册 cleanup + LIFO 顺序”：

```python
def setUp(self):
    self.server = create_server(service, "127.0.0.1", 0)
    self.addCleanup(self.server.server_close)  # 后执行：释放 socket

    self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
    self.thread.start()
    self.addCleanup(self.shutdown_server)      # 先执行：shutdown + join

    host, port = self.server.server_address
    self.base_url = f"http://{host}:{port}"
```

成功和错误响应应共享读取逻辑：

```python
try:
    response = urlopen(request, timeout=5)
except HTTPError as exc:
    response = exc

with closing(response):
    status = response.getcode()
    content_type = response.headers.get("Content-Type", "")
    payload = json.loads(response.read().decode("utf-8"))
```

解析优先级要用两个独立请求证明，不能把变量混在同一个用例中：

```python
# 有效 JSON 让请求越过 read_json，单独验证未知路由的 404。
status, _, payload = request("POST", "/unknown", b"{}")
assert status == 404
assert payload["error"] == "not found"

# 已知路由排除路由歧义，具体错误片段证明 400 来自 JSON 解码。
status, _, payload = request("POST", "/projects", b"{invalid")
assert status == 400
assert "Expecting property name" in payload["error"]
```

同理，缺字段用例应同时断言 `missing field` 和 `project_id`，不存在资源用例应同时断言 `task not found` 和请求中的任务标识。不要把这些断言退化为 `assert payload["error"]`。

## Related

- [HTTP API 错误映射测试计划](../../plans/2026-08-10-001-test-http-error-mapping-plan.md)

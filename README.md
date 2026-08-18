# Agent Dev Platform

Local agent control plane for planning, coding, and reviewing software work while delegating tests to a remote execution machine.

The first milestone implements a safe MVP:

- Agents run locally.
- Remote machines run only whitelisted commands.
- Test jobs are bound to Git commit SHAs.
- Results return as structured JSON/JUnit/log artifact references.
- Feishu integration is represented by an adapter interface and in-memory stub.

## Local Verification

The core modules are standard-library only so they can be verified before external dependencies are installed:

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## Codex Plugin 与本地 daemon

```bash
PYTHONPATH=src python3 -m agent_dev_platform.interfaces.cli daemon-start
PYTHONPATH=src python3 -m agent_dev_platform.interfaces.cli health
```

Plugin 目录只提供入口；持久 SQLite、Artifact、token 和 endpoint 默认位于 `~/.agent-dev-platform/`，项目知识仍由 Workspace/Project 原目录拥有。详见 [docs/plugin-installation.md](docs/plugin-installation.md)、[docs/workspace-model.md](docs/workspace-model.md) 和 [docs/control-plane-protocol.md](docs/control-plane-protocol.md)。

FastAPI, LangGraph, OpenAI Agents SDK, and Feishu SDK are declared as runtime dependencies for the full integration phase.

## Run The Local Control Service

The standard-library HTTP control service can run before FastAPI dependencies are installed:

```bash
AGENT_DEV_HTTP_PORT=18080 PYTHONPATH=src python3 -m agent_dev_platform.http_server
```

Smoke test:

```bash
(
umask 077
HEADER_FILE=$(mktemp)
trap 'rm -f "$HEADER_FILE"' EXIT
printf 'Authorization: Bearer %s\n' "$(cat ~/.agent-dev-platform/token)" > "$HEADER_FILE"
curl -sS http://127.0.0.1:18080/v1/health --header "@$HEADER_FILE"
curl -sS -X POST http://127.0.0.1:18080/projects \
  --header "@$HEADER_FILE" \
  -H 'Content-Type: application/json' \
  -d '{"project_id":"project_demo","name":"Demo","repo_url":"git@example.com:team/demo.git"}'
)
```

使用 daemon 时优先通过 `agent-dev health` 等已认证 CLI 调用；上面的 header
临时文件仅用于直接调试 HTTP，避免把 bearer token 展开到 `curl` 的进程参数。

Runtime settings:

- `AGENT_DEV_DB_PATH`: SQLite state path, default `~/.agent-dev-platform/state.sqlite`.
- `AGENT_DEV_SCRIPTS_DIR`: remote runner script directory, default `scripts/remote`.
- `AGENT_DEV_HTTP_HOST`: HTTP bind host, default `127.0.0.1`.
- `AGENT_DEV_HTTP_PORT`: HTTP bind port, default `8080`.
- `AGENT_DEV_CAPABILITY_REPORT_PATH`: Codex capability diagnostics path, default `~/.agent-dev-platform/codex-capabilities.json`.
- `AGENT_DEV_CODEX_TRANSPORT_TIMEOUT_SECONDS`: Codex App Server request timeout, default `120` seconds.
- `AGENT_DEV_CODEX_MAX_LINE_BYTES` / `AGENT_DEV_CODEX_MAX_BUFFER_BYTES`: JSONL safety limits, default `1 MiB` / `2 MiB`.

## MVP Flow

```text
Feishu request
-> local task creation
-> deterministic planning stub
-> test job creation
-> remote runner command validation
-> test callback
-> result analysis
-> Feishu status card
```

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

FastAPI, LangGraph, OpenAI Agents SDK, and Feishu SDK are declared as runtime dependencies for the full integration phase.

## Run The Local Control Service

The standard-library HTTP control service can run before FastAPI dependencies are installed:

```bash
AGENT_DEV_HTTP_PORT=18080 PYTHONPATH=src python3 -m agent_dev_platform.http_server
```

Smoke test:

```bash
curl -sS http://127.0.0.1:18080/health
curl -sS -X POST http://127.0.0.1:18080/projects \
  -H 'Content-Type: application/json' \
  -d '{"project_id":"project_demo","name":"Demo","repo_url":"git@example.com:team/demo.git"}'
```

Runtime settings:

- `AGENT_DEV_DB_PATH`: SQLite state path, default `agent-dev-platform.sqlite`.
- `AGENT_DEV_SCRIPTS_DIR`: remote runner script directory, default `scripts/remote`.
- `AGENT_DEV_HTTP_HOST`: HTTP bind host, default `127.0.0.1`.
- `AGENT_DEV_HTTP_PORT`: HTTP bind port, default `8080`.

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

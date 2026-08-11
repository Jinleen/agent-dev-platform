# Architecture

## Boundary

Agents run on the local control plane. Remote test machines are execution targets only and do not host model runtimes, agent loops, or broad command execution.

## Components

- `control-api`: HTTP interface for task creation, task inspection, test job creation, and test callbacks.
- `orchestrator`: Owns the task state machine for the MVP.
- `agents`: Planner, tester, coder, and reviewer implementations. The MVP ships deterministic stubs.
- `remote_runner`: Validates remote test jobs and maps approved command IDs to scripts.
- `integrations.feishu`: Adapter interface for outbound Feishu cards.
- `store`: In-memory persistence for the MVP, replaceable with PostgreSQL.
- `sqlite_store`: SQLite persistence used by the local control service before PostgreSQL is introduced.
- `control_service`: Framework-neutral business API reused by HTTP, FastAPI, CLI, and Feishu adapters.
- `http_server`: Standard-library HTTP server for local smoke tests without installing external dependencies.

## MVP State Flow

```text
task.created
-> plan.created
-> test_job.created
-> test_job.running
-> test_result.received
-> task.passed | task.failed
```

## Next Phase

- Replace deterministic agent stubs with OpenAI Agents SDK implementations.
- Move workflow transitions into LangGraph with durable checkpoints.
- Replace `SQLiteStore` with PostgreSQL repositories for team or production deployment.
- Add Redis-backed queue workers.
- Add Feishu Channel SDK verification and interactive card callbacks.
- Add runner callback signatures and artifact storage.

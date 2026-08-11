# Agent Dev Platform MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the first runnable skeleton for a local agent control plane that delegates tests to a remote execution machine.

**Architecture:** The MVP keeps all agent and orchestration logic local, models remote machines as command-whitelisted runners, and records task/test state in an in-memory store that can later be replaced by PostgreSQL. External Feishu, LangGraph, and OpenAI integrations are represented by adapters and dependency declarations, while core behavior remains testable without network access.

**Tech Stack:** Python 3.12+, standard-library domain core, FastAPI adapter, future LangGraph/OpenAI Agents SDK integration, remote shell scripts, unittest.

---

### Task 1: Project Scaffold

**Files:**
- Create: `pyproject.toml`
- Create: `README.md`
- Create: `docs/architecture.md`
- Create: `docs/remote-runner-protocol.md`

- [x] **Step 1: Create package layout**

Create `src/agent_dev_platform`, `tests`, `scripts/remote`, and docs directories.

- [x] **Step 2: Declare dependencies**

Declare FastAPI, Uvicorn, Pydantic, LangGraph, OpenAI Agents SDK, and Feishu SDK as runtime dependencies. Keep core tests standard-library only.

### Task 2: Domain Core

**Files:**
- Create: `src/agent_dev_platform/models.py`
- Test: `tests/test_models.py`

- [x] **Step 1: Define task, job, result, and card schemas**

Use dataclasses and enums for portable validation.

- [x] **Step 2: Test model serialization and validation**

Run: `python3 -m unittest tests.test_models -v`

### Task 3: Local Store and Orchestrator

**Files:**
- Create: `src/agent_dev_platform/store.py`
- Create: `src/agent_dev_platform/orchestrator.py`
- Create: `src/agent_dev_platform/agents/stubs.py`
- Test: `tests/test_orchestrator.py`

- [x] **Step 1: Implement in-memory persistence**

The store owns task, job, result, and audit records.

- [x] **Step 2: Implement deterministic MVP orchestration**

The orchestrator creates tasks, creates remote test jobs, accepts callbacks, and renders Feishu cards.

### Task 4: Remote Runner Protocol

**Files:**
- Create: `src/agent_dev_platform/remote_runner.py`
- Create: `scripts/remote/run_unit_tests.sh`
- Create: `scripts/remote/run_integration_tests.sh`
- Create: `scripts/remote/run_e2e_tests.sh`
- Test: `tests/test_remote_runner.py`

- [x] **Step 1: Enforce command whitelist**

Reject unknown command IDs and malformed jobs.

- [x] **Step 2: Generate script invocations**

Return deterministic `/bin/bash <script> <payload>` invocations for approved jobs.

### Task 5: API and Feishu Adapter Stubs

**Files:**
- Create: `src/agent_dev_platform/api.py`
- Create: `src/agent_dev_platform/integrations/feishu.py`

- [x] **Step 1: Implement FastAPI app factory**

Expose `POST /tasks`, `GET /tasks/{task_id}`, `POST /test-jobs`, and `POST /test-jobs/{job_id}/callback`.

- [x] **Step 2: Implement in-memory Feishu client**

Record outbound cards for tests and later replacement with Feishu Channel SDK.

### Task 6: Verification

**Files:**
- Test: `tests/test_models.py`
- Test: `tests/test_remote_runner.py`
- Test: `tests/test_orchestrator.py`

- [x] **Step 1: Run tests**

Run: `python3 -m unittest discover -s tests -v`

- [x] **Step 2: Record gaps**

Document that real Feishu credentials, model execution, persistent DB, and CI runner callback signing are next-phase work.

---
title: Safe Codex daemon recovery and Git SQLite reconciliation
date: 2026-08-13
category: integration-issues
module: local-agent-control-plane
problem_type: integration_issue
component: development_workflow
symptoms:
  - "A Codex App Server process can disappear while its durable turn is still unresolved."
  - "Git can contain a commit while SQLite still records an awaiting approval integration."
  - "Concurrent Artifact writers can race on the same content digest."
root_cause: logic_error
resolution_type: code_fix
severity: high
related_components:
  - tooling
  - testing_framework
tags:
  - codex
  - daemon-recovery
  - git-sqlite
  - artifact-store
---

# Safe Codex daemon recovery and Git SQLite reconciliation

## Problem

Provider execution, Git, and SQLite do not share one transaction boundary. A daemon restart must preserve safety without replaying an uncertain turn or losing a durable commit.

## Symptoms

- The old App Server PID is gone after a crash, so a PID-only recovery gate can block a valid `thread/resume`.
- A resumed thread can report a terminal turn in nested history instead of a top-level turn response.
- An `inProgress` historical turn has no proof of completion after the old process is killed.
- A second Artifact writer can otherwise delete the first writer's published file after a metadata conflict.

## What Didn't Work

- Requiring the old PID and Linux start-time to remain alive before calling `thread/resume` confuses a dead process with a reused process. The former is expected during crash recovery; the latter must remain blocked.
- Waiting for a new `turn/completed` notification after a restart is unsafe when the historical turn is still `inProgress`; the old process may never emit it.
- Publishing a temporary Artifact with `os.replace()` and deleting the target on any later failure allows a losing writer to remove the winner's file.

## Solution

The Coordinator now distinguishes an alive PID with a mismatched start-time from a PID that no longer exists. A dead PID may proceed to provider resume, but the attempt must still have the older daemon fencing token, a running Attempt, and an unexpired matching Lease (`src/agent_dev_platform/control_plane/coordinator.py`).

The Codex provider reads nested `thread.turns` during resume. It selects the persisted turn by ID, blocks when that ID is absent, maps terminal history to one idempotent result, and marks an unresolved historical `inProgress` turn as structured `blocked` instead of waiting or replaying it (`src/agent_dev_platform/execution/providers/codex_app_server.py`). Frozen instruction sources are compared as an exact normalized collection and their per-source SHA-256 is checked against the checkout; extra, malformed or drifted sources are rejected.

Artifact publication uses an atomic create-if-absent hard link and a complete-digest `flock`. A losing writer reuses the existing digest file. Publication is durable-first: metadata failures retain the verified content file, while explicit `reclaim_unreferenced()` only removes a hash-verified file after a successful metadata query proves that no Artifact references it; missing query support or query errors are treated as protected (`src/agent_dev_platform/workspace/artifacts.py`).

Git and SQLite reconciliation remains conservative. On daemon startup, only an exact integration tree whose `HEAD^` equals the contract base, plus an active matching commit grant and passed evidence, is finalized. Missing grants remain blocked, same-tree/different-parent and unexpected HEAD become conflict, and all branches emit `integration.reconciliation` events (`src/agent_dev_platform/execution/integrator.py`). Grant consumption and IntegrationResult finalization share one SQLite transaction. HTTP daemon stop waits for exception-safe server, service, endpoint, and lock cleanup before returning `stopped`; STARTING state prevents a concurrent stop from releasing the lock early (`src/agent_dev_platform/interfaces/daemon.py`, `src/agent_dev_platform/http_server.py`).

Before a commit, the IntegrationResult now stores the exact grant ID and request fields (principal, resource, parameters, and scope). Reconciliation requires that full binding; legacy unbound rows are blocked when more than one otherwise matching grant exists. Provider callbacks first check the active durable fencing token, and provider-created Artifacts as well as already-published Artifact metadata registration use that token. HTTP request threads are tracked; a five-second drain threshold writes an audit event, then cleanup continues waiting before daemon resources and the process lock are released.

Endpoint discovery persists Linux PID start-time and refuses legacy or unverifiable endpoint files. After a successful provider resume, the coordinator safely reaps the old Codex process only when PID, start-time, and private process-group identity all match; Lease adoption and provider identity update are committed atomically. Artifact output acceptance holds each digest lock until its enclosing SQLite transaction commits, preventing GC from deleting content whose metadata is not yet visible.
IntegrationResult transitions now require the active daemon fencing token, and reconciliation holds the repository lock while checking Git, verification evidence and the grant before consuming both durable records. `capsule_refresh` is treated as an idempotent write action at the protocol boundary.

## Why This Works

Fencing and Lease checks prevent an old daemon from writing after takeover. Allowing only a dead PID to proceed preserves the process-identity defense against PID reuse while making normal crash recovery possible. Historical turn inspection avoids duplicate execution and records uncertainty explicitly. Content-addressed publication is safe because the digest path is created once and every reader revalidates the hash. Reconciliation never infers authorization from Git state alone.

## Prevention

- Test both a live-but-reused PID and a dead old PID in provider recovery.
- Test nested terminal history and nested `inProgress` history separately.
- Reject any instruction source not present in the frozen manifest.
- Reject any instruction source whose checkout SHA-256 differs from the frozen manifest.
- Treat a missing persisted turn ID as blocked; never fall back to a newer historical turn.
- Run concurrent same-digest Artifact publication tests, including one failed metadata writer racing a successful writer.
- Run explicit Artifact GC tests for metadata failure, post-commit exceptions, tampered files, registered files and stores without a query API.
- Keep all Artifact metadata registration paths under the same digest lock before enabling automatic GC.
- Require the active daemon fencing token for both Artifact publication and registration when the store is daemon-bound.
- Exercise daemon stop followed immediately by restart.
- Exercise a real in-flight loopback request during stop and prove the daemon lock remains held until the handler exits.
- Keep real Codex process-kill smoke opt-in and record the exact CLI/schema version.
- Keep SQLite power-loss testing as a deployment-level exercise; application-level finalize/CAS failures must remain automated.

## Related Issues

- [U8 audit matrix](../../audit-matrix-u8.md)
- [U8 review follow-ups](../../residual-review-findings/u8-review-followups.md)
- [Recovery and CAS invariants](../control-plane/u8-recovery-and-cas-invariants.md)

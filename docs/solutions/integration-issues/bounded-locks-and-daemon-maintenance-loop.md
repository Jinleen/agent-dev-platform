---
title: Bounded file locks and continuous daemon maintenance
date: 2026-08-13
category: integration-issues
module: local-agent-control-plane
problem_type: reliability
component: daemon-and-storage
resolution_type: code_fix
severity: moderate
---

# Bounded file locks and continuous daemon maintenance

## Context

The control plane uses cross-process locks for Repository integration and
content-addressed Artifact publication. Provider recovery also needs work after
startup because leases and App Server executions remain live while the daemon
serves requests.

## Symptoms

- A process that holds a Repository or digest lock can make integration,
  publication, or GC wait forever.
- A daemon can resume a Provider at startup but never renew its lease or ask it
  for a terminal result unless another caller happens to reconcile it.

## What Didn't Work

- Blocking `flock(LOCK_EX)` has no usable failure boundary for a long-running
  local service.
- Startup-only recovery treats a successful resume as the end of lifecycle
  management.

## Solution

- Use `LOCK_NB` with monotonic-deadline polling. Map lock exhaustion to a
  structured timeout while preserving cross-process mutual exclusion.
- Give Git Inspector timeout its own exception so Integrator reports
  `git_timeout` consistently across validation and patch operations.
- Add `Coordinator.maintenance_tick()` for lease expiry, renewal, Provider
  reconciliation, and isolation of per-attempt failures.
- Start one daemon-owned maintenance thread after endpoint publication. Stop it
  before closing the service or releasing the daemon lock. Use a bounded stop
  wait; if an external Provider exceeds it, record a timeout and defer cleanup
  until the thread exits instead of blocking the caller forever.

## Why It Worked

No storage or lifecycle path depends on an unbounded caller wait. A resumed Provider
continues under the current fencing token, and a broken Provider or checkout
cannot stop maintenance for other records.

## Prevention

- Every new cross-process lock must use an explicit timeout and structured error.
- Every durable external execution needs both startup recovery and a runtime
  maintenance driver.
- Daemon shutdown must bound the caller-facing wait for external maintenance,
  but must not close SQLite or release the daemon lock underneath a live tick;
  defer final cleanup and keep ownership until the tick exits.
- Keep maintenance operations idempotent and fence every durable write.

## Verification

- `tests/test_file_locks.py` covers lock timeout and Artifact mapping.
- `tests/test_integrator.py` covers Inspector timeout and Repository lock timeout.
- `tests/test_daemon_api.py::test_maintenance_loop_drives_coordinator_and_integrator`
  proves endpoint publication starts both maintenance paths.
- `tests/test_daemon_api.py::test_stop_defers_cleanup_when_maintenance_tick_exceeds_timeout`
  proves shutdown returns a pending result while ownership remains fenced, then
  releases resources after the tick exits.

---
title: Bounded daemon cleanup and per-record reconciliation isolation
date: 2026-08-13
category: integration-issues
module: local-agent-control-plane
problem_type: reliability
component: daemon
symptoms:
  - "A partial HTTP request can keep daemon shutdown waiting forever."
  - "Git integration subprocesses can block on hooks or damaged repository state."
  - "Provider stop failures can leave durable execution identity or in-memory handles stale."
  - "One damaged integration can prevent daemon endpoint publication during startup."
resolution_type: code_fix
severity: high
related_components:
  - http_server
  - integrator
  - coordinator
  - daemon
tags:
  - timeout
  - cleanup
  - reconciliation
  - reliability
---

# Bounded daemon cleanup and reconciliation isolation

## Context

The local control plane owns a daemon lock while HTTP handlers, Git subprocesses and Provider transports may be active. Shutdown and startup recovery must preserve single-writer safety without allowing one untrusted or damaged operation to hold the control plane forever.

## Symptoms

- A client sends fewer bytes than its declared `Content-Length`; `rfile.read()` waits and daemon stop cannot finish its request drain.
- A Git hook, repository lock or broken checkout causes `git apply`, `git commit` or `git rev-parse` to outlive daemon shutdown expectations.
- `provider.stop()` raises after a terminal Attempt/WorkItem transition, so cleanup code after the call is skipped.
- Startup reconciliation fails before endpoint publication, making local repair impossible.

## What Didn't Work

- Waiting for request drain with no socket read deadline turns a bounded shutdown policy into an unbounded one.
- Adding timeouts to only the obvious `git commit` call leaves `rev-parse`, restore and reconciliation paths able to block.
- Treating provider stop as infallible and placing durable identity updates after it loses local ownership evidence when external cleanup fails.
- Wrapping the entire startup reconciliation in one try/except either aborts startup or loses which record caused the failure.

## Solution

- Set a finite request socket read timeout and map timeout to structured `invalid_request`; tracked request cleanup then releases the daemon drain condition.
- Route every Integrator Git subprocess through one helper with a 30-second timeout. Convert timeout to `git_timeout`; restoration remains best effort and cannot mask the primary error.
- Route all Provider stop paths through a `try/finally` helper. Stop failures emit `provider.stop_failed`; durable terminal identity update and in-memory handle removal always run, and already-persisted success is never rolled back.
- The Codex provider itself also removes its `_runs` entry in `finally` around `transport.close()`, so a transport cleanup exception cannot leave a stale provider-local execution that blocks later recovery.
- Reconcile one `IntegrationResult` at a time. Lock, Checkout and Git failures become a record-scoped blocked event; daemon startup continues to endpoint publication unless fencing or SQLite itself is unavailable.

## Why It Worked

The daemon lock is no longer held by an operation with an unbounded wait: network input and Git execution have explicit deadlines, while request drain still waits for actual handler exit before releasing the lock. Cleanup is durable-first, so local state records what happened even when an external Provider refuses to stop. Per-record reconciliation preserves the remaining control-plane surface for repair without adopting uncertain Git state.

## Prevention

- Every new socket body read and external subprocess must use an explicit timeout and a structured error mapping.
- Every Provider start/reconcile/recover/close path must use the common stop helper and test stop failure independently.
- Provider adapters must test their own close failure independently; coordinator cleanup cannot remove adapter-local run state.
- Startup recovery loops must isolate each durable record and write an auditable outcome before continuing.
- Keep the distinction between same-user authorization and OS-level process isolation explicit in deployment documentation.

## Verification

`PYTHONPATH=src python3 -m unittest tests.test_http_server tests.test_integrator tests.test_coordinator tests.test_daemon_api tests.test_codex_app_server_provider -v` passed 54 tests.

Full repository verification and Codex compatibility checks are recorded in the final U3/U8/U9 handoff.

---
name: agent-dev-control-plane
description: Operate the local Agent Dev Platform daemon for multi-project discovery, durable runs, verification and handoffs.
---

# Agent Dev Control Plane

Use the bundled `agent-dev-mcp` bridge for operator commands. It speaks the
standard MCP JSON-RPC lifecycle (`initialize`, `tools/list`, `tools/call`) and
retains a legacy line-protocol compatibility path for older local scripts.
The daemon owns
durable state outside the Plugin directory, so reinstalling or removing this
Plugin does not remove projects, SQLite state or Artifact content.

In a new session, first call `workspace_list`, `project_list`, `run_list`, and
`context_list` to discover persisted control-plane state. Use the returned
stable IDs with `workspace_export`, `run_items`, and `context_get`; do not ask
the operator to repeat IDs that the daemon already stores. `project_list` can
filter by `repository_id`, and `run_list` can filter by `workspace_id`.

Before starting a write Run, confirm the target Workspace, Repository/Project,
base revision, allowed write scope, verification commands and Commit approval
boundary. Workers share structured Context, TaskContract, Artifact and Handoff
records instead of chat history.

Workspace portability is available through `workspace_export` and
`workspace_import`; imported repositories remain pathless until explicit
rebind paths are supplied. Start a worker through `worker_start` only with a
persisted ContextBundle ID/revision and confirmed source repository path. The
daemon loads the canonical bundle, validates its contract, capsule, manifest,
and artifact provenance, then claims a Lease and provisions an isolated
Checkout before invoking the Provider. Never submit caller-authored Context
sources, trust labels, manifests, or artifacts to `worker_start`.

After verification passes, inspect the persisted `awaiting_approval`
IntegrationResult and create an exact `approval_request`. The bridge cannot
start or stop the daemon or issue grants; use the local interactive CLI for
that explicit operator decision. Once the Grant exists, the bridge may call
`integration_commit` with only the IntegrationResult identity/revision, Grant
ID and approved message. It still cannot push, open PRs, or merge.

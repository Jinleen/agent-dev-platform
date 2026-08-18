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

Before starting a write Run, confirm the target Workspace, Repository/Project,
base revision, allowed write scope, verification commands and Commit approval
boundary. Workers share structured Context, TaskContract, Artifact and Handoff
records instead of chat history.

Workspace portability is available through `workspace-export` and
`workspace-import`; imported repositories remain pathless until explicit
rebind paths are supplied. Start a worker through `worker-start` only with a
persisted ContextBundle ID/revision and confirmed source repository path. The
daemon loads the canonical bundle, validates its contract, capsule, manifest,
and artifact provenance, then claims a Lease and provisions an isolated
Checkout before invoking the Provider. Never submit caller-authored Context
sources, trust labels, manifests, or artifacts to `worker-start`.

The bridge cannot start or stop the daemon, issue grants, push, open PRs, or
merge. Use the local CLI for daemon lifecycle and explicit operator approval.

"""Versioned, machine-readable contracts for public control-plane actions."""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from .limits import (
    MAX_ACCEPTANCE_CRITERIA,
    MAX_CONTRACT_DEPENDENCIES,
    MAX_CONTRACT_WRITE_SCOPES,
    MAX_ITEM_DEPENDENCIES,
    MAX_RUN_CONTRACTS,
    MAX_RUN_ITEMS,
)


def _object_schema(
    properties: Mapping[str, Mapping[str, Any]],
    *,
    required: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {**properties},
        "required": list(required),
        "additionalProperties": False,
    }


STRING = {"type": "string", "minLength": 1}
INTEGER = {"type": "integer"}
OBJECT = {"type": "object"}
NUMBER = {"type": "number"}
CURSOR = {
    "page_size": {"type": "integer", "minimum": 1, "maximum": 200},
    "cursor": STRING,
}
COMMAND = {"command_id": STRING}

STRING_ARRAY = {"type": "array", "items": STRING}
TASK_CONTRACT = _object_schema(
    {
        "repository_id": STRING,
        "project_id": STRING,
        "base_revision": STRING,
        "base_source": STRING,
        "dependencies": {**STRING_ARRAY, "maxItems": MAX_CONTRACT_DEPENDENCIES},
        "allowed_write_scopes": {"type": "array", "items": STRING, "minItems": 1, "maxItems": MAX_CONTRACT_WRITE_SCOPES},
        "acceptance_criteria": {"type": "array", "items": STRING, "minItems": 1, "maxItems": MAX_ACCEPTANCE_CRITERIA},
        "output_contract": {"type": ["object", "string"]},
        "contract_id": STRING,
        "title": {"type": "string"},
    },
    required=(
        "repository_id", "project_id", "allowed_write_scopes",
        "acceptance_criteria", "output_contract",
    ),
)
WORK_ITEM = _object_schema(
    {
        "title": STRING,
        "task_contract_id": STRING,
        "work_item_id": STRING,
        "dependencies": {**STRING_ARRAY, "maxItems": MAX_ITEM_DEPENDENCIES},
        "work_type": STRING,
    },
    required=("title", "task_contract_id"),
)
ARTIFACT_REF = _object_schema(
    {"artifact_id": STRING, "hash": STRING},
    required=("artifact_id", "hash"),
)

PORTABLE_WORKSPACE = _object_schema(
    {"workspace_id": STRING, "name": STRING, "revision": INTEGER},
    required=("workspace_id", "name"),
)
PORTABLE_REPOSITORY = _object_schema(
    {
        "repository_id": STRING, "name": STRING, "locator": STRING,
        "default_branch": STRING, "base_sha": {"type": ["string", "null"]},
        "fingerprint": {"type": ["string", "null"]}, "revision": INTEGER,
    },
    required=("repository_id", "name", "locator"),
)
PORTABLE_PROJECT = _object_schema(
    {
        "project_id": STRING, "repository_id": STRING, "name": STRING,
        "relative_root": {"type": "string"}, "revision": INTEGER,
    },
    required=("project_id", "repository_id", "name", "relative_root"),
)
PORTABLE_BINDING = _object_schema(
    {
        "binding_id": STRING, "workspace_id": STRING, "project_id": STRING,
        "repository_id": STRING,
        "repository_fingerprint": {"type": ["string", "null"]},
        "revision": INTEGER,
    },
    required=("binding_id", "workspace_id", "project_id", "repository_id"),
)
PORTABLE_PACKAGE = _object_schema(
    {
        "schema_version": INTEGER,
        "workspace": PORTABLE_WORKSPACE,
        "repositories": {"type": "array", "items": PORTABLE_REPOSITORY},
        "projects": {"type": "array", "items": PORTABLE_PROJECT},
        "bindings": {"type": "array", "items": PORTABLE_BINDING},
    },
    required=("schema_version", "workspace", "repositories", "projects", "bindings"),
)

EXPERIMENT_PROVENANCE = _object_schema(
    {
        "build_command": STRING, "toolchain": STRING,
        "dependency_lock_digest": STRING, "runtime_version": STRING,
        "os": STRING, "kernel": STRING, "cpu": STRING, "gpu": STRING,
        "benchmark_parameters": {"type": "object", "minProperties": 1},
        "warmup_iterations": {"type": "integer", "minimum": 0},
        "repetitions": {"type": "integer", "minimum": 1},
        "raw_measurement_artifact_id": STRING,
        "normalized_report_artifact_id": STRING,
        "provenance_digest": STRING,
    },
    required=(
        "build_command", "toolchain", "dependency_lock_digest", "runtime_version",
        "os", "kernel", "cpu", "gpu", "benchmark_parameters",
        "warmup_iterations", "repetitions", "raw_measurement_artifact_id",
        "normalized_report_artifact_id",
    ),
)
EXPERIMENT_METRIC = _object_schema(
    {
        "project_id": STRING, "repository_id": STRING, "integrated_sha": STRING,
        "metrics": {"type": "object", "additionalProperties": NUMBER, "minProperties": 1},
        "artifact_ids": STRING_ARRAY, "provenance": EXPERIMENT_PROVENANCE,
    },
    required=("project_id", "repository_id", "integrated_sha", "metrics", "provenance"),
)


def _contract(
    description: str,
    properties: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    required: Iterable[str] = (),
    preconditions: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "description": description,
        "input_schema": _object_schema(
            {**COMMAND, **(properties or {})}, required=required
        ),
        "state_preconditions": list(preconditions),
    }


ACTION_CONTRACT_VERSION = "control-plane-actions/v1"

READ_ACTION_NAMES = frozenset({
    "health", "capabilities", "events", "run_status", "workspace_discover",
    "workspace_export", "workspace_list", "project_list", "run_list",
    "context_list", "context_get", "run_items", "artifacts", "handoffs",
    "dag", "blockers", "resource_audit", "experiment_environment",
})

ACTION_CONTRACTS: dict[str, dict[str, Any]] = {
    "health": _contract("Read daemon health.", COMMAND),
    "capabilities": _contract("Read versioned action contracts and limits."),
    "events": _contract("List durable audit events.", {**CURSOR, **COMMAND}),
    "run_status": _contract("Read one Run snapshot.", {"run_id": STRING}, required=("run_id",)),
    "workspace_discover": _contract("Discover repositories and projects without registering them.", {"root": STRING}, required=("root",)),
    "workspace_export": _contract("Export a portable Workspace package.", {"workspace_id": STRING}, required=("workspace_id",)),
    "workspace_list": _contract("List persisted Workspaces.", CURSOR),
    "project_list": _contract("List persisted Projects, optionally by Repository.", {"repository_id": STRING, **CURSOR}),
    "run_list": _contract("List persisted Runs, optionally by Workspace.", {"workspace_id": STRING, **CURSOR}),
    "context_list": _contract("List persisted canonical ContextBundles.", CURSOR),
    "context_get": _contract("Read one canonical ContextBundle.", {"run_id": STRING, "work_item_id": STRING, "context_bundle_id": STRING, "context_bundle_revision": INTEGER}, required=("run_id", "work_item_id", "context_bundle_id", "context_bundle_revision")),
    "run_items": _contract("List WorkItems in a Run.", {"run_id": STRING, **CURSOR}, required=("run_id",)),
    "artifacts": _contract("List persisted Artifact metadata.", CURSOR),
    "handoffs": _contract("List Handoffs, optionally scoped to an Attempt.", {"attempt_id": STRING, **CURSOR}),
    "dag": _contract("Read a paginated Run DAG.", {"run_id": STRING, **CURSOR}, required=("run_id",)),
    "blockers": _contract("Read blocked or retryable Run nodes.", {"run_id": STRING, **CURSOR}, required=("run_id",)),
    "resource_audit": _contract("Audit durable local resources and cleanup state."),
    "experiment_environment": _contract("Collect a fixed allowlisted toolchain environment.", {"toolchain": {"type": "string", "enum": ["python", "node", "cargo", "cmake", "qmake", "gcc", "g++", "rustc"]}, "dependency_lock_digest": STRING}),
    "workspace_register": _contract("Register discovered repositories and projects.", {"root": STRING, "workspace_id": STRING, "workspace_revision": INTEGER, "name": STRING, **COMMAND}, required=("root",)),
    "workspace_rebind": _contract("Rebind a portable ProjectBinding to a local repository.", {"binding_id": STRING, "repository_path": STRING, "revision": INTEGER, **COMMAND}, required=("binding_id", "repository_path", "revision")),
    "workspace_import": _contract("Import and optionally rebind a portable Workspace package.", {"package": PORTABLE_PACKAGE, "repository_paths": {"type": "object", "additionalProperties": STRING}, "workspace_knowledge_root": STRING, **COMMAND}, required=("package",)),
    "capsule_refresh": _contract("Refresh a ProjectCapsule from the persisted Repository identity.", {"root": STRING, "project_id": STRING, **COMMAND}, required=("root", "project_id")),
    "run_create": _contract("Create a Run with frozen TaskContracts and WorkItems.", {"workspace_id": STRING, "title": STRING, "run_id": STRING, "contracts": {"type": "array", "items": TASK_CONTRACT, "maxItems": MAX_RUN_CONTRACTS}, "items": {"type": "array", "items": WORK_ITEM, "maxItems": MAX_RUN_ITEMS}, **COMMAND}, required=("workspace_id", "title", "contracts", "items")),
    "run_freeze": _contract("Freeze a ready Run revision.", {"run_id": STRING, "revision": INTEGER, **COMMAND}, required=("run_id", "revision"), preconditions=("Run revision must match",)),
    "run_start": _contract("Start a ready Run.", {"run_id": STRING, "revision": INTEGER, **COMMAND}, required=("run_id", "revision"), preconditions=("Run status is ready",)),
    "run_pause": _contract("Pause a running Run.", {"run_id": STRING, "revision": INTEGER, **COMMAND}, required=("run_id", "revision"), preconditions=("Run status is running",)),
    "run_resume": _contract("Resume a paused Run.", {"run_id": STRING, "revision": INTEGER, **COMMAND}, required=("run_id", "revision"), preconditions=("Run status is paused",)),
    "run_cancel": _contract("Cancel a non-terminal Run.", {"run_id": STRING, "revision": INTEGER, **COMMAND}, required=("run_id", "revision")),
    "run_stage_complete": _contract("Complete the next declared Compound Engineering stage.", {"run_id": STRING, "revision": INTEGER, "stage": STRING, **COMMAND}, required=("run_id", "revision", "stage")),
    "work_item_retry": _contract("Retry a retryable WorkItem.", {"work_item_id": STRING, "revision": INTEGER, **COMMAND}, required=("work_item_id", "revision"), preconditions=("WorkItem status is retryable",)),
    "approval_request": _contract("Create a protected-action ApprovalRequest.", {"principal": STRING, "approval_action": STRING, "resource": STRING, "task_contract_revision": INTEGER, "repository_id": STRING, "base_sha": STRING, "patch_hash": STRING, "integration_tree_hash": STRING, "verification_evidence_digest": STRING, "parameters": OBJECT, "scope": {"type": "array", "items": STRING}, **COMMAND}, required=("principal", "approval_action", "resource", "task_contract_revision", "repository_id", "base_sha", "verification_evidence_digest")),
    "context_compile": _contract("Compile a canonical server-owned ContextBundle.", {"run_id": STRING, "work_item_id": STRING, "capsule_id": STRING, "capsule_revision": STRING, "artifact_refs": {"type": "array", "items": ARTIFACT_REF, "maxItems": 64}, **COMMAND}, required=("run_id", "work_item_id", "capsule_id", "capsule_revision")),
    "worker_start": _contract("Start a Provider from a persisted ContextBundle and controlled Checkout.", {"run_id": STRING, "work_item_id": STRING, "source_path": STRING, "provider": STRING, "context_bundle_id": STRING, "context_bundle_revision": INTEGER, **COMMAND}, required=("run_id", "work_item_id", "source_path", "context_bundle_id", "context_bundle_revision"), preconditions=("Run status is running", "WorkItem status is ready", "ContextBundle is canonical")),
    "integration_apply": _contract("Apply one accepted Patch Artifact in its controlled Checkout.", {"work_item_id": STRING, "attempt_id": STRING, "artifact_id": STRING, "artifact_hash": STRING, "checkout_id": STRING, "checkout_revision": INTEGER, **COMMAND}, required=("work_item_id", "attempt_id", "artifact_id", "artifact_hash", "checkout_id", "checkout_revision"), preconditions=("Attempt output is accepted", "WorkItem awaits verification")),
    "verification_run": _contract("Run allowlisted verification for an applied IntegrationResult.", {"work_item_id": STRING, "integration_result_id": STRING, "command_ids": {"type": "array", "items": STRING, "minItems": 1}, "completion_checks": {"type": "array", "items": STRING, "minItems": 1}, "review_artifact_id": STRING, "review_artifact_hash": STRING, "timeout_seconds": {"type": "integer", "minimum": 1}, **COMMAND}, required=("work_item_id", "integration_result_id", "command_ids", "completion_checks", "review_artifact_id", "review_artifact_hash"), preconditions=("IntegrationResult status is applied", "WorkItem awaits verification", "Review Artifact is accepted and bound to the integration tree")),
    "integration_commit": _contract("Commit a verified IntegrationResult using one exact persisted ApprovalGrant.", {"integration_result_id": STRING, "integration_revision": INTEGER, "grant_id": STRING, "message": STRING, **COMMAND}, required=("integration_result_id", "integration_revision", "grant_id", "message"), preconditions=("IntegrationResult awaits approval", "ApprovalGrant exactly binds repository, tree, evidence, message, and scope")),
    "experiment_record": _contract("Persist a cross-project experiment result.", {"name": STRING, "environment": {"type": "object", "additionalProperties": {"type": "string"}}, "projects": {"type": "array", "items": EXPERIMENT_METRIC, "minItems": 2}, **COMMAND}, required=("name", "projects")),
    "learning_create": _contract("Create a LearningProposal for a registered owner.", {"title": STRING, "content": STRING, "owner_scope": {"type": "string", "enum": ["workspace", "project"]}, "owner_id": STRING, "source_ids": {"type": "array", "items": STRING, "minItems": 1}, "target_path": STRING, **COMMAND}, required=("title", "content", "owner_scope", "owner_id", "source_ids")),
    "learning_approve": _contract("Bind a LearningProposal to a dedicated owner-matched WorkItem.", {"proposal_id": STRING, "work_item_id": STRING, **COMMAND}, required=("proposal_id", "work_item_id")),
    "learning_materialize": _contract("Materialize an approved LearningProposal under its owner knowledge root.", {"proposal_id": STRING, "target_scope": {"type": "string", "enum": ["workspace", "project"]}, "work_item_id": STRING, **COMMAND}, required=("proposal_id", "target_scope", "work_item_id")),
}

for _action_name, _action_contract in ACTION_CONTRACTS.items():
    if _action_name in READ_ACTION_NAMES:
        continue
    _required_fields = _action_contract["input_schema"]["required"]
    if "command_id" not in _required_fields:
        _required_fields.append("command_id")


def validate_action_input(action: str, payload: Mapping[str, Any]) -> None:
    """Validate the public payload against the same schema we advertise."""

    if action == "experiment_environment" and "command" in payload:
        raise ValueError(
            "free-form command is not supported; use a toolchain identifier"
        )
    schema = ACTION_CONTRACTS[action]["input_schema"]
    _validate_schema(schema, {key: value for key, value in payload.items() if key != "action"}, path="payload")


def _validate_schema(schema: Mapping[str, Any], value: Any, *, path: str) -> None:
    expected = schema.get("type")
    accepted = tuple(expected) if isinstance(expected, list) else (expected,)
    if expected is not None and not any(_matches_type(kind, value) for kind in accepted):
        names = " or ".join(str(kind) for kind in accepted)
        raise ValueError(f"{path} must be {names}")
    if isinstance(value, Mapping):
        properties = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for name, item in value.items():
            child = properties.get(name)
            if child is None:
                if additional is False:
                    if name == "context_bundle":
                        raise ValueError(
                            "context_bundle content is not accepted; use its persisted identity"
                        )
                    if name in {
                        "status", "revision", "created_at", "updated_at", "run_id",
                        "global_policies", "workspace_contract",
                        "repository_constraints", "task_contract", "instruction_manifest",
                    }:
                        raise ValueError(
                            f"server-owned field is not accepted: {path}.{name}"
                        )
                    raise ValueError(f"{path}.{name} is an additional property")
                if isinstance(additional, Mapping):
                    _validate_schema(additional, item, path=f"{path}.{name}")
            else:
                _validate_schema(child, item, path=f"{path}.{name}")
        required = tuple(schema.get("required", ()))
        for name in required:
            if name not in value:
                raise ValueError(f"{path}.{name} is required")
        if len(value) < int(schema.get("minProperties", 0)):
            raise ValueError(f"{path} has too few properties")
    if isinstance(value, (list, tuple)):
        if len(value) < int(schema.get("minItems", 0)):
            raise ValueError(f"{path} has too few items")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise ValueError(
                f"{path} accepts at most {int(schema['maxItems'])} entries"
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                _validate_schema(item_schema, item, path=f"{path}[{index}]")
    if isinstance(value, str) and len(value) < int(schema.get("minLength", 0)):
        raise ValueError(f"{path} is too short")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path} is below the minimum")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path} exceeds the maximum")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} is not an allowed value")


def _matches_type(kind: Any, value: Any) -> bool:
    return {
        "object": lambda: isinstance(value, Mapping),
        "array": lambda: isinstance(value, (list, tuple)),
        "string": lambda: isinstance(value, str),
        "integer": lambda: isinstance(value, int) and not isinstance(value, bool),
        "number": lambda: isinstance(value, (int, float)) and not isinstance(value, bool),
        "boolean": lambda: isinstance(value, bool),
        "null": lambda: value is None,
    }.get(kind, lambda: False)()


__all__ = ["ACTION_CONTRACTS", "ACTION_CONTRACT_VERSION", "validate_action_input"]

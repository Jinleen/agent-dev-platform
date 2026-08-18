"""Snapshot metadata and JSON codecs for the SQLite control-plane store."""

from __future__ import annotations

import json
import types
from collections.abc import Mapping
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import StrEnum
from functools import cache
from typing import Any, TypeVar, Union, get_args, get_origin, get_type_hints

from .models import (
    ApprovalGrant,
    ApprovalRequest,
    Artifact,
    Attempt,
    Checkout,
    ContextBundle,
    CrossProjectExperiment,
    Event,
    Handoff,
    InstructionManifest,
    IntegrationResult,
    LearningProposal,
    Lease,
    Project,
    ProjectBinding,
    ProjectCapsuleSnapshot,
    ProviderExecutionIdentity,
    Repository,
    Run,
    Snapshot,
    TaskContract,
    WorkItem,
    Workspace,
)


SnapshotT = TypeVar("SnapshotT", bound=Snapshot)


@dataclass(frozen=True)
class EntitySpec:
    table: str
    id_attribute: str


ENTITY_SPECS: dict[type[Snapshot], EntitySpec] = {
    Workspace: EntitySpec("workspaces", "workspace_id"),
    Repository: EntitySpec("repositories", "repository_id"),
    Project: EntitySpec("projects", "project_id"),
    ProjectBinding: EntitySpec("project_bindings", "binding_id"),
    ProjectCapsuleSnapshot: EntitySpec("project_capsules", "capsule_id"),
    ProviderExecutionIdentity: EntitySpec("provider_execution_identities", "execution_identity_id"),
    Checkout: EntitySpec("checkouts", "checkout_id"),
    Run: EntitySpec("runs", "run_id"),
    TaskContract: EntitySpec("task_contracts", "contract_id"),
    WorkItem: EntitySpec("work_items", "work_item_id"),
    InstructionManifest: EntitySpec("instruction_manifests", "manifest_id"),
    ContextBundle: EntitySpec("context_bundles", "bundle_id"),
    Attempt: EntitySpec("attempts", "attempt_id"),
    Lease: EntitySpec("leases", "lease_id"),
    Artifact: EntitySpec("artifacts", "artifact_id"),
    Handoff: EntitySpec("handoffs", "handoff_id"),
    IntegrationResult: EntitySpec("integration_results", "integration_result_id"),
    CrossProjectExperiment: EntitySpec("experiments", "experiment_id"),
    LearningProposal: EntitySpec("learning_proposals", "proposal_id"),
    ApprovalRequest: EntitySpec("approval_requests", "request_id"),
    ApprovalGrant: EntitySpec("approval_grants", "grant_id"),
}
TYPE_BY_NAME: dict[str, type[Snapshot]] = {
    entity_type.__name__: entity_type for entity_type in ENTITY_SPECS
}
TYPE_BY_NAME[Event.__name__] = Event

# Model-facing filter names map to normalized SQLite projection columns.  Keep
# this beside projection_values so writes and indexed reads share one schema
# vocabulary even when a model field has a different storage name.
FILTER_COLUMNS_BY_TYPE: dict[type[Snapshot], dict[str, str]] = {
    Checkout: {
        "repository_id": "repository_id",
        "project_id": "project_id",
        "work_item_id": "work_item_id",
        "status": "status",
    },
    Project: {"repository_id": "repository_id"},
    ProjectBinding: {
        "workspace_id": "workspace_id",
        "project_id": "project_id",
        "repository_id": "repository_id",
        "status": "status",
    },
    Run: {"workspace_id": "workspace_id", "status": "status"},
    TaskContract: {"repository_id": "repository_id", "project_id": "project_id"},
    WorkItem: {"run_id": "run_id", "task_contract_id": "task_contract_id", "status": "status"},
    Attempt: {"work_item_id": "work_item_id", "status": "status"},
    Lease: {
        "work_item_id": "work_item_id",
        "attempt_id": "attempt_id",
        "holder": "holder",
        "status": "status",
    },
    Handoff: {"attempt_id": "attempt_id", "status": "status"},
    ApprovalRequest: {"repository_id": "repository_id", "status": "status"},
    ApprovalGrant: {
        "request_id": "request_id",
        "repository_id": "repository_id",
        "status": "status",
    },
    Artifact: {"hash": "content_hash", "content_hash": "content_hash"},
    IntegrationResult: {"repository_id": "repository_id", "status": "status"},
    ProjectCapsuleSnapshot: {
        "project_id": "project_id",
        "repository_id": "repository_id",
        "revision": "revision",
        "digest": "capsule_digest",
    },
    ProviderExecutionIdentity: {
        "attempt_id": "attempt_id",
        "provider_name": "provider_name",
        "provider_state": "provider_state",
    },
}


def snapshot_json(snapshot: Snapshot) -> str:
    return json.dumps(snapshot.to_dict(), sort_keys=True, separators=(",", ":"))


def snapshot_from_json(entity_type: type[SnapshotT], raw_payload: str) -> SnapshotT:
    payload = json.loads(raw_payload)
    return decode_dataclass(entity_type, payload)


def decode_dataclass(entity_type: type[SnapshotT], payload: Mapping[str, Any]) -> SnapshotT:
    hints = type_hints(entity_type)
    kwargs = {
        item.name: decode_value(payload[item.name], hints.get(item.name, item.type))
        for item in fields(entity_type)
        if item.name in payload
    }
    return entity_type(**kwargs)


@cache
def type_hints(entity_type: type[Snapshot]) -> dict[str, Any]:
    return get_type_hints(entity_type)


def decode_value(value: Any, annotation: Any) -> Any:
    if annotation is Any:
        return value
    if value is None:
        return None
    origin = get_origin(annotation)
    arguments = get_args(annotation)
    if origin in (types.UnionType, Union):
        for candidate in arguments:
            if candidate is type(None):
                continue
            if candidate is datetime:
                return datetime.fromisoformat(value)
            if is_dataclass(candidate) and isinstance(value, Mapping):
                return decode_dataclass(candidate, value)
            if isinstance(candidate, type) and issubclass(candidate, StrEnum):
                try:
                    return candidate(value)
                except ValueError:
                    continue
            if candidate in (str, int, float, bool) and isinstance(value, candidate):
                return value
        return value
    if annotation is datetime:
        return datetime.fromisoformat(value)
    if isinstance(annotation, type) and issubclass(annotation, StrEnum):
        return annotation(value)
    if is_dataclass(annotation):
        return decode_dataclass(annotation, value)
    if origin is tuple:
        item_type = arguments[0] if arguments else Any
        return tuple(decode_value(item, item_type) for item in value)
    if origin in (dict, Mapping):
        value_type = arguments[1] if len(arguments) > 1 else Any
        return {str(key): decode_value(item, value_type) for key, item in value.items()}
    if origin is list:
        item_type = arguments[0] if arguments else Any
        return [decode_value(item, item_type) for item in value]
    return value


def portable_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        portable: dict[str, Any] = {}
        for key, item in value.items():
            normalized = str(key).lower()
            compact = normalized.replace("-", "_").replace(" ", "_")
            if any(
                marker in compact
                for marker in (
                    "token",
                    "password",
                    "passwd",
                    "secret",
                    "credential",
                    "api_key",
                    "apikey",
                    "authorization",
                    "private_key",
                    "access_key",
                )
            ) or compact in {"absolute_path", "db_path"}:
                continue
            if compact in {"parameters", "metadata", "payload"} and isinstance(item, Mapping):
                portable[str(key)] = {"redacted": True}
                continue
            portable[str(key)] = portable_value(item)
        return portable
    if isinstance(value, list):
        return [portable_value(item) for item in value]
    if isinstance(value, str):
        is_windows_path = len(value) >= 3 and value[1] == ":" and value[2] in {"/", "\\"}
        if value.startswith(("/", "file://", "~/", "\\\\")) or is_windows_path:
            return None
    return value


def projection_values(snapshot: Snapshot, *, fencing_token: int | None) -> dict[str, Any]:
    spec = ENTITY_SPECS[type(snapshot)]
    values: dict[str, Any] = {
        "entity_id": getattr(snapshot, spec.id_attribute),
        "revision": getattr(snapshot, "revision", 0),
        "payload_json": snapshot_json(snapshot),
    }
    if isinstance(snapshot, Project):
        values["repository_id"] = snapshot.repository_id
    elif isinstance(snapshot, ProjectCapsuleSnapshot):
        values.update(
            project_id=snapshot.project_id,
            repository_id=snapshot.repository_id,
            capsule_digest=snapshot.digest,
        )
    elif isinstance(snapshot, ProviderExecutionIdentity):
        values.update(
            attempt_id=snapshot.attempt_id,
            provider_name=snapshot.provider_name,
            daemon_epoch=snapshot.daemon_epoch,
            fencing_token=snapshot.fencing_token,
            provider_state=snapshot.provider_state,
        )
    elif isinstance(snapshot, ProjectBinding):
        values.update(
            workspace_id=snapshot.workspace_id,
            project_id=snapshot.project_id,
            repository_id=snapshot.repository_id,
            absolute_path=snapshot.absolute_path,
            status="bound",
        )
    elif isinstance(snapshot, Checkout):
        values.update(
            repository_id=snapshot.repository_id,
            project_id=snapshot.project_id,
            work_item_id=snapshot.work_item_id,
            status=snapshot.status.value,
        )
    elif isinstance(snapshot, Run):
        values.update(workspace_id=snapshot.workspace_id, status=snapshot.status.value)
    elif isinstance(snapshot, TaskContract):
        values.update(repository_id=snapshot.repository_id, project_id=snapshot.project_id)
    elif isinstance(snapshot, WorkItem):
        values.update(
            run_id=snapshot.run_id,
            task_contract_id=snapshot.task_contract_id,
            status=snapshot.status.value,
        )
    elif isinstance(snapshot, Attempt):
        values.update(work_item_id=snapshot.work_item_id, status=snapshot.status.value)
        if fencing_token is not None:
            values["fencing_token"] = fencing_token
    elif isinstance(snapshot, Lease):
        if fencing_token is None:
            raise TypeError("lease lifecycle operations require a fencing token")
        values.update(
            work_item_id=snapshot.work_item_id,
            attempt_id=snapshot.attempt_id,
            context_bundle_id=snapshot.context_bundle_id,
            holder=snapshot.holder,
            status=snapshot.status.value,
            expires_at=snapshot.expires_at.isoformat(),
            fencing_token=fencing_token,
        )
    elif isinstance(snapshot, Artifact):
        values["content_hash"] = snapshot.hash
    elif isinstance(snapshot, Handoff):
        values.update(attempt_id=snapshot.attempt_id, status=snapshot.status.value)
    elif isinstance(snapshot, IntegrationResult):
        values.update(repository_id=snapshot.repository_id, status=snapshot.status.value)
    elif isinstance(snapshot, LearningProposal):
        values.update(owner_scope=snapshot.owner_scope, owner_id=snapshot.owner_id)
    elif isinstance(snapshot, ApprovalRequest):
        values.update(repository_id=snapshot.repository_id, status="pending")
    elif isinstance(snapshot, ApprovalGrant):
        values.update(
            request_id=snapshot.request_id,
            repository_id=snapshot.repository_id,
            status=snapshot.status.value,
        )
        if fencing_token is not None:
            values["fencing_token"] = fencing_token
    return values

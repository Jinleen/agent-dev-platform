"""Immutable snapshots and state contracts for the local control plane.

This module intentionally depends only on the Python standard library.  It is
the vocabulary shared by persistence, scheduling and worker adapters; provider
and SQLite details belong outside this package.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import PurePosixPath
import re
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4
import math


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    if not prefix or not prefix.replace("_", "").isalnum():
        raise ValueError("id prefix must be non-empty and alphanumeric")
    return f"{prefix}_{uuid4().hex[:16]}"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc)


def _required(value: Any, name: str) -> None:
    if value is None or (isinstance(value, str) and not value.strip()):
        raise ValueError(f"{name} is required")


def _tuple(values: Iterable[Any] | None, name: str) -> tuple[Any, ...]:
    if values is None:
        raise ValueError(f"{name} is required")
    return tuple(values)


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze(value[k]) for k in sorted(value, key=str)})
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(_freeze(v) for v in value)
    return value


def _serialize(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return {item.name: _serialize(getattr(value, item.name)) for item in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _serialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_serialize(item) for item in value]
    return value


class Snapshot:
    def to_dict(self) -> dict[str, Any]:
        return _serialize(self)


def _params(value: Mapping[str, Any] | None) -> Mapping[str, Any]:
    if value is None:
        raise ValueError("parameters are required")
    if any(not isinstance(key, str) or not key.strip() for key in value):
        raise ValueError("parameter names must be non-empty strings")
    return _freeze(value)


def _normalize_relative(value: str, *, field_name: str, allow_root: bool = False) -> str:
    _required(value, field_name)
    raw = str(value).replace("\\", "/")
    if raw.startswith("/"):
        raise ValueError(f"{field_name} must be repository-relative")
    path = PurePosixPath(raw)
    parts = path.parts
    if parts and ":" in parts[0]:
        raise ValueError(f"{field_name} must be repository-relative")
    if not parts or parts == (".",):
        if allow_root:
            return "."
        raise ValueError(f"{field_name} must not be empty")
    normalized_parts: list[str] = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not normalized_parts:
                raise ValueError(f"{field_name} cannot escape repository")
            normalized_parts.pop()
            continue
        normalized_parts.append(part)
    normalized = "/".join(normalized_parts)
    if not normalized:
        if allow_root:
            return "."
        raise ValueError(f"{field_name} must not be empty")
    return normalized


def _scope_overlaps(left: str, right: str) -> bool:
    if left == "." or right == "." or left == right:
        return True
    return left.startswith(right + "/") or right.startswith(left + "/")


def _normalize_scopes(
    values: Iterable[str], *, field_name: str = "allowed_write_scope"
) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError("allowed_write_scopes must be a non-empty list")
    values = tuple(values)
    if not values:
        raise ValueError("allowed_write_scopes must be a non-empty list")
    normalized = sorted(
        {_normalize_relative(value, field_name=field_name, allow_root=True) for value in values},
        key=lambda value: (value != ".", value.count("/"), value),
    )
    result: list[str] = []
    for candidate in normalized:
        if any(parent == "." or candidate == parent or candidate.startswith(parent + "/") for parent in result):
            continue
        result.append(candidate)
    return tuple(result)


def _scope_contains(parent: str, scope: str) -> bool:
    return parent == "." or scope == parent or scope.startswith(parent + "/")


def sanitize_repository_locator(value: str) -> str:
    """Return a portable locator without credentials or machine-local state."""

    raw = value.strip()
    lowered = raw.lower()
    if not raw or raw.startswith(("/", "~/", "\\\\")) or lowered.startswith("file:"):
        return ""
    if len(raw) >= 3 and raw[1] == ":" and raw[2] in {"/", "\\"}:
        return ""
    if "://" not in raw:
        if re.match(r"^[^\s/:]+::", raw):
            return ""
        match = re.fullmatch(
            r"(?:(?P<username>[^@:/\\\s]+)@)?"
            r"(?P<host>\[[^\]]+\]|[^@:/\\\s]+):(?P<path>.+)",
            raw,
        )
        if match is None:
            return ""
        path = match.group("path").split("?", 1)[0].split("#", 1)[0]
        if not path:
            return ""
        username = match.group("username")
        host = match.group("host")
        authority = f"{username}@{host}" if username else host
        return f"{authority}:{path}"
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https", "ssh", "git"}:
        return ""
    host = parsed.hostname or ""
    if not host:
        return ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port:
        host = f"{host}:{port}"
    username = parsed.username if parsed.scheme == "ssh" else None
    netloc = f"{username}@{host}" if username else host
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


class RunStatus(StrEnum):
    CREATED = "created"
    PLANNING = "planning"
    READY = "ready"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    PAUSED = "paused"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELED = "canceled"


class WorkItemStatus(StrEnum):
    PENDING = "pending"
    READY = "ready"
    BLOCKED = "blocked"
    LEASED = "leased"
    RUNNING = "running"
    AWAITING_VERIFICATION = "awaiting_verification"
    AWAITING_APPROVAL = "awaiting_approval"
    READY_FOR_INTEGRATION = "ready_for_integration"
    INTEGRATING = "integrating"
    VERIFIED = "verified"
    SUCCEEDED = "succeeded"
    RETRYABLE = "retryable"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELED = "canceled"


class AttemptStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    OUTPUT_ACCEPTED = "output_accepted"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELED = "canceled"


class CheckoutStatus(StrEnum):
    REQUESTED = "requested"
    PROVISIONING = "provisioning"
    READY = "ready"
    ACTIVE = "active"
    RELEASED = "released"
    CLEANED = "cleaned"
    FAILED = "failed"
    CANCELED = "canceled"


class LeaseStatus(StrEnum):
    ACTIVE = "active"
    EXPIRED = "expired"
    RELEASED = "released"


class HandoffStatus(StrEnum):
    RECEIVED = "received"
    READY_FOR_INTEGRATION = "ready_for_integration"
    REJECTED = "rejected"


class IntegrationStatus(StrEnum):
    APPLIED = "applied"
    REJECTED = "rejected"
    CONFLICT = "conflict"
    AWAITING_APPROVAL = "awaiting_approval"
    COMMITTED = "committed"


class ApprovalGrantStatus(StrEnum):
    ACTIVE = "active"
    CONSUMED = "consumed"
    EXPIRED = "expired"
    REVOKED = "revoked"


class TrustLevel(StrEnum):
    TRUSTED = "trusted"
    UNTRUSTED = "untrusted"
    UNKNOWN = "unknown"


_RUN_TRANSITIONS: dict[RunStatus, set[RunStatus]] = {
    RunStatus.CREATED: {RunStatus.PLANNING, RunStatus.READY, RunStatus.CANCEL_REQUESTED, RunStatus.CANCELED},
    RunStatus.PLANNING: {RunStatus.READY, RunStatus.FAILED, RunStatus.CANCEL_REQUESTED},
    RunStatus.READY: {RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL, RunStatus.CANCEL_REQUESTED},
    RunStatus.RUNNING: {RunStatus.PAUSED, RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCEL_REQUESTED},
    RunStatus.AWAITING_APPROVAL: {RunStatus.READY, RunStatus.RUNNING, RunStatus.CANCEL_REQUESTED, RunStatus.CANCELED},
    RunStatus.PAUSED: {RunStatus.READY, RunStatus.RUNNING, RunStatus.FAILED, RunStatus.CANCEL_REQUESTED},
    RunStatus.CANCEL_REQUESTED: {RunStatus.CANCELED},
    RunStatus.SUCCEEDED: set(),
    RunStatus.FAILED: set(),
    RunStatus.CANCELED: set(),
}

_WORK_ITEM_TRANSITIONS: dict[WorkItemStatus, set[WorkItemStatus]] = {
    WorkItemStatus.PENDING: {WorkItemStatus.READY, WorkItemStatus.BLOCKED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.READY: {WorkItemStatus.LEASED, WorkItemStatus.BLOCKED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.BLOCKED: {WorkItemStatus.READY, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.LEASED: {WorkItemStatus.RUNNING, WorkItemStatus.RETRYABLE, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.RUNNING: {WorkItemStatus.AWAITING_VERIFICATION, WorkItemStatus.RETRYABLE, WorkItemStatus.FAILED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.AWAITING_VERIFICATION: {WorkItemStatus.READY_FOR_INTEGRATION, WorkItemStatus.AWAITING_APPROVAL, WorkItemStatus.RETRYABLE, WorkItemStatus.FAILED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.READY_FOR_INTEGRATION: {WorkItemStatus.INTEGRATING, WorkItemStatus.RETRYABLE, WorkItemStatus.FAILED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.INTEGRATING: {WorkItemStatus.VERIFIED, WorkItemStatus.RETRYABLE, WorkItemStatus.FAILED, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.VERIFIED: {WorkItemStatus.SUCCEEDED, WorkItemStatus.RETRYABLE, WorkItemStatus.FAILED},
    WorkItemStatus.AWAITING_APPROVAL: {WorkItemStatus.SUCCEEDED, WorkItemStatus.RETRYABLE, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.SUCCEEDED: set(),
    WorkItemStatus.RETRYABLE: {WorkItemStatus.READY, WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED},
    WorkItemStatus.FAILED: set(),
    WorkItemStatus.CANCEL_REQUESTED: {WorkItemStatus.CANCELED},
    WorkItemStatus.CANCELED: set(),
}

_ATTEMPT_TRANSITIONS: dict[AttemptStatus, set[AttemptStatus]] = {
    AttemptStatus.PENDING: {AttemptStatus.RUNNING, AttemptStatus.FAILED, AttemptStatus.TIMED_OUT, AttemptStatus.CANCEL_REQUESTED, AttemptStatus.CANCELED},
    AttemptStatus.RUNNING: {AttemptStatus.OUTPUT_ACCEPTED, AttemptStatus.FAILED, AttemptStatus.TIMED_OUT, AttemptStatus.CANCEL_REQUESTED, AttemptStatus.CANCELED},
    AttemptStatus.OUTPUT_ACCEPTED: set(),
    AttemptStatus.FAILED: set(),
    AttemptStatus.TIMED_OUT: set(),
    AttemptStatus.CANCEL_REQUESTED: {AttemptStatus.CANCELED},
    AttemptStatus.CANCELED: set(),
}

_CHECKOUT_TRANSITIONS: dict[CheckoutStatus, set[CheckoutStatus]] = {
    CheckoutStatus.REQUESTED: {CheckoutStatus.PROVISIONING, CheckoutStatus.CANCELED},
    CheckoutStatus.PROVISIONING: {CheckoutStatus.READY, CheckoutStatus.FAILED, CheckoutStatus.CANCELED},
    CheckoutStatus.READY: {CheckoutStatus.ACTIVE, CheckoutStatus.RELEASED, CheckoutStatus.FAILED},
    CheckoutStatus.ACTIVE: {CheckoutStatus.RELEASED, CheckoutStatus.FAILED, CheckoutStatus.CANCELED},
    CheckoutStatus.RELEASED: {CheckoutStatus.CLEANED},
    CheckoutStatus.CLEANED: set(),
    CheckoutStatus.FAILED: set(),
    CheckoutStatus.CANCELED: set(),
}


@dataclass(frozen=True)
class Workspace(Snapshot):
    name: str
    workspace_id: str = field(default_factory=lambda: new_id("workspace"))
    repositories: tuple[Repository, ...] = ()
    projects: tuple[Project, ...] = ()
    bindings: tuple[ProjectBinding, ...] = ()
    knowledge_root: str | None = None
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.name, "name")
        _required(self.workspace_id, "workspace_id")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "repositories", tuple(self.repositories))
        object.__setattr__(self, "projects", tuple(self.projects))
        object.__setattr__(self, "bindings", tuple(self.bindings))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        self.validate()

    def validate(self) -> None:
        repositories = {repository.repository_id: repository for repository in self.repositories}
        projects = {project.project_id: project for project in self.projects}
        if len(repositories) != len(self.repositories):
            raise ValueError("workspace contains duplicate repository ids")
        if len(projects) != len(self.projects):
            raise ValueError("workspace contains duplicate project ids")
        for project in self.projects:
            if project.repository_id not in repositories:
                raise ValueError("project references an unknown repository")
        for binding in self.bindings:
            project = projects.get(binding.project_id)
            if binding.workspace_id != self.workspace_id or project is None:
                raise ValueError("binding references an unknown workspace or project")
            if binding.repository_id != project.repository_id:
                raise ValueError("binding repository does not match project")

    def bind(self, repository: Repository, project: Project, binding: ProjectBinding) -> Workspace:
        if binding.workspace_id != self.workspace_id:
            raise ValueError("binding belongs to a different workspace")
        if binding.repository_id != repository.repository_id or binding.project_id != project.project_id:
            raise ValueError("binding relationship does not match entities")
        if project.repository_id != repository.repository_id:
            raise ValueError("project belongs to a different repository")
        repositories = tuple(r for r in self.repositories if r.repository_id != repository.repository_id) + (repository,)
        projects = tuple(p for p in self.projects if p.project_id != project.project_id) + (project,)
        bindings = tuple(b for b in self.bindings if b.project_id != binding.project_id) + (binding,)
        return replace(self, repositories=repositories, projects=projects, bindings=bindings, revision=self.revision + 1)


@dataclass(frozen=True)
class Repository(Snapshot):
    name: str
    locator: str
    repository_id: str = field(default_factory=lambda: new_id("repo"))
    default_branch: str = "main"
    base_sha: str | None = None
    fingerprint: str | None = None
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    @property
    def repo_id(self) -> str:
        return self.repository_id

    def __post_init__(self) -> None:
        _required(self.name, "name")
        _required(self.locator, "locator")
        _required(self.repository_id, "repository_id")
        _required(self.default_branch, "default_branch")
        locator = sanitize_repository_locator(self.locator)
        if not locator:
            raise ValueError("locator must be portable and credential-safe")
        object.__setattr__(self, "locator", locator)
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if self.fingerprint is not None:
            _required(self.fingerprint, "fingerprint")
        object.__setattr__(self, "created_at", _utc(self.created_at))


@dataclass(frozen=True)
class Project(Snapshot):
    repository_id: str
    name: str
    relative_root: str
    project_id: str = field(default_factory=lambda: new_id("project"))
    revision: int = 0
    knowledge_root: str | None = None

    def __post_init__(self) -> None:
        _required(self.repository_id, "repository_id")
        _required(self.name, "name")
        _required(self.project_id, "project_id")
        object.__setattr__(self, "relative_root", _normalize_relative(self.relative_root, field_name="relative_root", allow_root=True))
        if self.revision < 0:
            raise ValueError("revision must be non-negative")


@dataclass(frozen=True)
class ProjectBinding(Snapshot):
    workspace_id: str
    project_id: str
    repository_id: str
    absolute_path: str
    repository_fingerprint: str | None = None
    binding_id: str = field(default_factory=lambda: new_id("binding"))
    revision: int = 0
    bound_at: datetime = field(default_factory=utc_now)

    @property
    def path(self) -> str:
        return self.absolute_path

    def __post_init__(self) -> None:
        for name, value in (("workspace_id", self.workspace_id), ("project_id", self.project_id), ("repository_id", self.repository_id), ("binding_id", self.binding_id)):
            _required(value, name)
        _required(self.absolute_path, "absolute_path")
        if not self.absolute_path.startswith("/"):
            raise ValueError("absolute_path must be absolute")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if self.repository_fingerprint is not None:
            _required(self.repository_fingerprint, "repository_fingerprint")
        object.__setattr__(self, "bound_at", _utc(self.bound_at))

    def rebind(self, absolute_path: str, *, at: datetime | None = None) -> ProjectBinding:
        return replace(self, absolute_path=absolute_path, revision=self.revision + 1,
                       bound_at=_utc(at or utc_now()))


@dataclass(frozen=True)
class Checkout(Snapshot):
    repository_id: str
    absolute_path: str
    base_sha: str
    project_id: str | None = None
    work_item_id: str | None = None
    checkout_id: str = field(default_factory=lambda: new_id("checkout"))
    status: CheckoutStatus = CheckoutStatus.REQUESTED
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.repository_id, "repository_id")
        _required(self.absolute_path, "absolute_path")
        _required(self.base_sha, "base_sha")
        if not self.absolute_path.startswith("/"):
            raise ValueError("absolute_path must be absolute")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def transition(self, status: CheckoutStatus, *, at: datetime | None = None) -> Checkout:
        if status not in _CHECKOUT_TRANSITIONS[self.status]:
            raise ValueError(f"illegal checkout transition: {self.status} -> {status}")
        return replace(self, status=status, revision=self.revision + 1, updated_at=_utc(at or utc_now()))

    with_status = transition
    transition_to = transition

    @property
    def is_terminal(self) -> bool:
        return self.status in {CheckoutStatus.CLEANED, CheckoutStatus.FAILED, CheckoutStatus.CANCELED}


@dataclass(frozen=True)
class Run(Snapshot):
    workspace_id: str
    title: str
    run_id: str = field(default_factory=lambda: new_id("run"))
    status: RunStatus = RunStatus.CREATED
    revision: int = 0
    workflow_stages: tuple[str, ...] = ("plan", "work", "review", "verification", "compound")
    completed_stages: tuple[str, ...] = ()
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.workspace_id, "workspace_id")
        _required(self.title, "title")
        _required(self.run_id, "run_id")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        stages = tuple(dict.fromkeys(self.workflow_stages))
        if not stages or any(not isinstance(stage, str) or not stage.strip() for stage in stages):
            raise ValueError("workflow_stages must be non-empty")
        completed = tuple(dict.fromkeys(self.completed_stages))
        if any(stage not in stages for stage in completed):
            raise ValueError("completed workflow stage is not declared")
        object.__setattr__(self, "workflow_stages", stages)
        object.__setattr__(self, "completed_stages", completed)
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def transition(self, status: RunStatus, *, at: datetime | None = None) -> Run:
        if status not in _RUN_TRANSITIONS[self.status]:
            raise ValueError(f"illegal run transition: {self.status} -> {status}")
        return replace(self, status=status, revision=self.revision + 1, updated_at=_utc(at or utc_now()))

    with_status = transition
    transition_to = transition

    @property
    def is_terminal(self) -> bool:
        return self.status in {RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELED}

    def complete_stage(self, stage: str) -> Run:
        if stage not in self.workflow_stages:
            raise ValueError(f"unknown workflow stage: {stage}")
        if stage in self.completed_stages:
            return self
        expected = self.workflow_stages[len(self.completed_stages)]
        if stage != expected:
            raise ValueError(f"workflow stage {stage} is blocked by {expected}")
        return replace(self, completed_stages=self.completed_stages + (stage,), revision=self.revision + 1, updated_at=utc_now())

    @property
    def completion_ready(self) -> bool:
        return self.completed_stages == self.workflow_stages


@dataclass(frozen=True)
class WorkItem(Snapshot):
    title: str
    task_contract_id: str
    work_item_id: str = field(default_factory=lambda: new_id("work"))
    status: WorkItemStatus = WorkItemStatus.PENDING
    revision: int = 0
    run_id: str | None = None
    dependencies: tuple[str, ...] = ()
    work_type: str = "implementation"
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.title, "title")
        _required(self.task_contract_id, "task_contract_id")
        _required(self.work_item_id, "work_item_id")
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        if any(not isinstance(dep, str) or not dep for dep in self.dependencies):
            raise ValueError("dependencies must contain non-empty ids")
        if not isinstance(self.work_type, str) or not self.work_type.strip():
            raise ValueError("work_type must be a non-empty string")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def transition(self, status: WorkItemStatus, *, at: datetime | None = None) -> WorkItem:
        if status not in _WORK_ITEM_TRANSITIONS[self.status]:
            raise ValueError(f"illegal work item transition: {self.status} -> {status}")
        return replace(self, status=status, revision=self.revision + 1, updated_at=_utc(at or utc_now()))

    with_status = transition
    transition_to = transition

    @property
    def is_terminal(self) -> bool:
        return self.status in {WorkItemStatus.SUCCEEDED, WorkItemStatus.FAILED, WorkItemStatus.CANCELED}

    @property
    def releases_dependencies(self) -> bool:
        return self.status == WorkItemStatus.SUCCEEDED


@dataclass(frozen=True)
class IntegrationResult(Snapshot):
    integration_result_id: str
    repository_id: str
    tree_hash: str
    base_sha: str | None = None
    source_contract_id: str | None = None
    checkout_id: str | None = None
    source_attempt_id: str | None = None
    changed_paths: tuple[str, ...] = ()
    status: IntegrationStatus = IntegrationStatus.APPLIED
    reason_code: str | None = None
    verification_evidence_digest: str | None = None
    commit_sha: str | None = None
    commit_message: str | None = None
    # A commit authorization is bound before Git is mutated.  Keeping the
    # complete request snapshot here lets crash reconciliation select one
    # exact grant instead of guessing from repository/tree digests.
    approval_grant_id: str | None = None
    approval_principal: str | None = None
    approval_resource: str | None = None
    approval_parameters: Mapping[str, Any] | None = None
    approval_scope: tuple[str, ...] = ()
    revision: int = 0

    def __post_init__(self) -> None:
        for name, value in (("integration_result_id", self.integration_result_id), ("repository_id", self.repository_id), ("tree_hash", self.tree_hash)):
            _required(value, name)
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "changed_paths", tuple(self.changed_paths))
        object.__setattr__(self, "status", IntegrationStatus(self.status))
        if self.approval_grant_id is None:
            if any(value is not None for value in (self.approval_principal, self.approval_resource, self.approval_parameters)) or self.approval_scope:
                raise ValueError("approval binding is incomplete")
        else:
            for name, value in (("approval_principal", self.approval_principal), ("approval_resource", self.approval_resource), ("approval_parameters", self.approval_parameters)):
                _required(value, name)
            if not self.approval_scope:
                raise ValueError("approval_scope is required with approval binding")
            object.__setattr__(self, "approval_parameters", _freeze(self.approval_parameters))
            object.__setattr__(self, "approval_scope", tuple(self.approval_scope))

    @property
    def dependency_id(self) -> str:
        return self.source_contract_id or self.integration_result_id


@dataclass(frozen=True)
class ExperimentMetric(Snapshot):
    project_id: str
    repository_id: str
    integrated_sha: str
    metrics: Mapping[str, float]
    artifact_ids: tuple[str, ...] = ()
    provenance: "ExperimentProvenance | None" = None

    def __post_init__(self) -> None:
        _required(self.project_id, "project_id")
        _required(self.repository_id, "repository_id")
        _required(self.integrated_sha, "integrated_sha")
        if not self.metrics:
            raise ValueError("metrics must not be empty")
        for name, value in self.metrics.items():
            if not isinstance(name, str) or not name.strip():
                raise ValueError("metric names must be non-empty strings")
            if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
                raise ValueError("metric values must be finite numbers")
        object.__setattr__(self, "metrics", _freeze(self.metrics))
        object.__setattr__(self, "artifact_ids", tuple(self.artifact_ids))
        if self.provenance is not None and not isinstance(self.provenance, ExperimentProvenance):
            raise ValueError("provenance must be ExperimentProvenance")


@dataclass(frozen=True)
class ExperimentProvenance(Snapshot):
    build_command: str
    toolchain: str
    dependency_lock_digest: str
    runtime_version: str
    os: str
    kernel: str
    cpu: str
    gpu: str
    benchmark_parameters: Mapping[str, Any]
    warmup_iterations: int
    repetitions: int
    raw_measurement_artifact_id: str
    normalized_report_artifact_id: str
    provenance_digest: str = ""

    def __post_init__(self) -> None:
        values = (self.build_command, self.toolchain, self.dependency_lock_digest, self.runtime_version, self.os, self.kernel, self.cpu, self.gpu, self.raw_measurement_artifact_id, self.normalized_report_artifact_id)
        if any(not isinstance(value, str) or not value.strip() for value in values):
            raise ValueError("experiment provenance string fields are required")
        if self.warmup_iterations < 0 or self.repetitions <= 0:
            raise ValueError("experiment warmup/repetitions are invalid")
        if not isinstance(self.benchmark_parameters, Mapping) or not self.benchmark_parameters:
            raise ValueError("benchmark_parameters are required")
        object.__setattr__(self, "benchmark_parameters", _freeze(self.benchmark_parameters))
        if not self.provenance_digest:
            import hashlib, json
            digest = hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
            object.__setattr__(self, "provenance_digest", digest)


@dataclass(frozen=True)
class CrossProjectExperiment(Snapshot):
    name: str
    environment: Mapping[str, str]
    projects: tuple[ExperimentMetric, ...]
    experiment_id: str = field(default_factory=lambda: new_id("experiment"))
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.name, "name")
        if len(self.projects) < 2:
            raise ValueError("experiment requires at least two projects")
        projects = tuple(self.projects)
        if len({item.project_id for item in projects}) != len(projects):
            raise ValueError("experiment project ids must be unique")
        metric_names = {tuple(sorted(item.metrics)) for item in projects}
        if len(metric_names) != 1:
            raise ValueError("experiment projects must expose the same metric names")
        provenances = {item.provenance.provenance_digest for item in projects if item.provenance is not None}
        if any(item.provenance is None for item in projects):
            raise ValueError("every experiment metric requires complete provenance")
        if len(provenances) != 1:
            raise ValueError("experiment metrics must use the same provenance contract")
        if any(not isinstance(key, str) or not isinstance(value, str) or not key.strip() or not value.strip() for key, value in self.environment.items()):
            raise ValueError("experiment environment must contain non-empty strings")
        object.__setattr__(self, "projects", projects)
        object.__setattr__(self, "environment", _freeze(self.environment))
        object.__setattr__(self, "created_at", _utc(self.created_at))

    @property
    def metric_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.projects[0].metrics))


@dataclass(frozen=True)
class LearningProposal(Snapshot):
    title: str
    content: str
    owner_scope: str
    owner_id: str
    source_ids: tuple[str, ...]
    target_path: str | None = None
    proposal_id: str = field(default_factory=lambda: new_id("learning"))
    approved_work_item_id: str | None = None
    materialized: bool = False
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name, value in (("title", self.title), ("content", self.content), ("owner_scope", self.owner_scope), ("owner_id", self.owner_id)):
            _required(value, name)
        if self.owner_scope not in {"workspace", "project"}:
            raise ValueError("owner_scope must be workspace or project")
        if not self.source_ids:
            raise ValueError("learning proposal requires source ids")
        object.__setattr__(self, "source_ids", tuple(self.source_ids))
        if self.target_path is not None:
            normalized = _normalize_relative(self.target_path, field_name="target_path", allow_root=False)
            object.__setattr__(self, "target_path", normalized)
        object.__setattr__(self, "created_at", _utc(self.created_at))


IntegrationResultBaseSource = IntegrationResult


@dataclass(frozen=True)
class TaskContract(Snapshot):
    repository_id: str
    project_id: str
    base_revision: str | None = None
    dependencies: tuple[str, ...] | None = None
    allowed_write_scopes: tuple[str, ...] | None = None
    acceptance_criteria: tuple[str, ...] | None = None
    output_contract: Mapping[str, Any] | str | None = None
    base_source: str | IntegrationResult | None = None
    contract_id: str = field(default_factory=lambda: new_id("contract"))
    revision: int = 1
    title: str = ""
    created_at: datetime = field(default_factory=utc_now)

    @staticmethod
    def normalize_write_scopes(values: Iterable[str]) -> tuple[str, ...]:
        return _normalize_scopes(values)

    @staticmethod
    def scope_contains(parent: str, scope: str) -> bool:
        return _scope_contains(parent, scope)

    def __post_init__(self) -> None:
        _required(self.repository_id, "repository_id")
        _required(self.project_id, "project_id")
        _required(self.contract_id, "contract_id")
        if self.revision <= 0:
            raise ValueError("revision must be positive")
        object.__setattr__(self, "dependencies", tuple(dict.fromkeys(_tuple(self.dependencies, "dependencies"))))
        if any(not isinstance(dep, str) or not dep.strip() for dep in self.dependencies):
            raise ValueError("dependencies must contain non-empty ids")
        scopes = _tuple(self.allowed_write_scopes, "allowed_write_scopes")
        if not scopes:
            raise ValueError("allowed_write_scopes must not be empty")
        normalized = self.normalize_write_scopes(scopes)
        object.__setattr__(self, "allowed_write_scopes", normalized)
        criteria = _tuple(self.acceptance_criteria, "acceptance_criteria")
        if not criteria or any(not isinstance(c, str) or not c.strip() for c in criteria):
            raise ValueError("acceptance_criteria must not be empty")
        object.__setattr__(self, "acceptance_criteria", tuple(criteria))
        if self.output_contract is None or self.output_contract == {} or (
            isinstance(self.output_contract, str) and not self.output_contract.strip()
        ):
            raise ValueError("output_contract is required")
        if isinstance(self.output_contract, Mapping):
            object.__setattr__(self, "output_contract", _freeze(self.output_contract))
        if self.base_revision is None and self.base_source is None:
            raise ValueError("base_revision or base_source is required")
        if self.base_revision is not None and self.base_source is not None:
            raise ValueError("base_revision and base_source are mutually exclusive")
        if self.base_revision is not None and not str(self.base_revision).strip():
            raise ValueError("base_revision must not be empty")
        if self.dependencies and self.base_source is None:
            raise ValueError("dependent contract must reference an IntegrationResult base_source")
        if isinstance(self.base_source, IntegrationResult) and self.base_source.repository_id != self.repository_id:
            raise ValueError("base_source belongs to a different repository")
        if isinstance(self.base_source, str) and (
            not self.base_source.startswith("integration:") or not self.base_source.removeprefix("integration:").strip()
        ):
            raise ValueError("base_source must identify an IntegrationResult")
        if self.dependencies and isinstance(self.base_source, str):
            source_dependency = self.base_source.removeprefix("integration:")
            if source_dependency not in self.dependencies:
                raise ValueError("base_source must reference an explicit dependency")
        if self.dependencies and isinstance(self.base_source, IntegrationResult):
            if self.base_source.dependency_id not in self.dependencies:
                raise ValueError("base_source must reference an explicit dependency")
        object.__setattr__(self, "created_at", _utc(self.created_at))

    @property
    def normalized_write_scopes(self) -> tuple[str, ...]:
        return self.allowed_write_scopes

    @classmethod
    def validate_compatible(cls, *contracts: TaskContract | Sequence[TaskContract]) -> None:
        if len(contracts) == 1 and not isinstance(contracts[0], TaskContract):
            contracts = tuple(contracts[0])  # type: ignore[assignment]
        items = tuple(contracts)  # type: ignore[arg-type]
        for index, left in enumerate(items):
            for right in items[index + 1 :]:
                if left.repository_id != right.repository_id:
                    continue
                left_depends_on_right = (
                    right.contract_id in (left.dependencies or ())
                    and left._base_source_dependency_id() == right.contract_id
                )
                right_depends_on_left = (
                    left.contract_id in (right.dependencies or ())
                    and right._base_source_dependency_id() == left.contract_id
                )
                if left_depends_on_right or right_depends_on_left:
                    continue
                if any(_scope_overlaps(a, b) for a in left.allowed_write_scopes for b in right.allowed_write_scopes):
                    raise ValueError("overlapping write scopes require an explicit dependency")

    validate_non_overlapping = validate_compatible

    def _base_source_dependency_id(self) -> str | None:
        if isinstance(self.base_source, IntegrationResult):
            return self.base_source.dependency_id
        if isinstance(self.base_source, str):
            return self.base_source.removeprefix("integration:")
        return None


@dataclass(frozen=True)
class ContextSource(Snapshot):
    source_id: str
    revision: str
    hash: str
    trust: TrustLevel | str
    scope: str = "project"
    content: Mapping[str, Any] | str | tuple[Any, ...] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name, value in (("source_id", self.source_id), ("revision", self.revision), ("hash", self.hash), ("trust", self.trust), ("scope", self.scope)):
            _required(value, name)
        try:
            trust = TrustLevel(self.trust)
        except ValueError as exc:
            raise ValueError("trust must be a supported TrustLevel") from exc
        object.__setattr__(self, "trust", trust)
        object.__setattr__(self, "content", _freeze(self.content))


@dataclass(frozen=True)
class InstructionManifest(Snapshot):
    entries: tuple[str, ...]
    manifest_id: str = field(default_factory=lambda: new_id("manifest"))
    revision: str = "1"
    manifest_hash: str = ""
    source_hashes: Mapping[str, str] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.manifest_id, "manifest_id")
        _required(self.revision, "revision")
        if not self.manifest_hash:
            raise ValueError("manifest_hash is required")
        entries = tuple(self.entries)
        if not entries or any(not isinstance(entry, str) or not entry.strip() for entry in entries):
            raise ValueError("manifest entries must be non-empty")
        object.__setattr__(self, "entries", entries)
        source_hashes = dict(self.source_hashes)
        if any(
            not isinstance(path, str)
            or not path.strip()
            or not isinstance(digest, str)
            or not digest.strip()
            for path, digest in source_hashes.items()
        ):
            raise ValueError("instruction source hashes must map non-empty paths to non-empty hashes")
        if any(path not in entries for path in source_hashes):
            raise ValueError("instruction source hashes must reference manifest entries")
        object.__setattr__(self, "source_hashes", _freeze(source_hashes))
        object.__setattr__(self, "created_at", _utc(self.created_at))


@dataclass(frozen=True)
class Artifact(Snapshot):
    kind: str
    hash: str
    uri: str
    artifact_id: str = field(default_factory=lambda: new_id("artifact"))
    size_bytes: int | None = None
    media_type: str | None = None
    producer_attempt_id: str | None = None
    base_sha: str | None = None
    immutable: bool = True
    metadata: Mapping[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.kind, "kind")
        _required(self.hash, "hash")
        _required(self.uri, "uri")
        _required(self.artifact_id, "artifact_id")
        if self.size_bytes is not None and self.size_bytes < 0:
            raise ValueError("size_bytes must be non-negative")
        if self.uri.startswith("/") or self.uri.startswith("file://"):
            raise ValueError("artifact uri must not contain a machine absolute path")
        if not self.immutable:
            raise ValueError("control-plane artifacts must be immutable")
        object.__setattr__(self, "metadata", _freeze(self.metadata))
        object.__setattr__(self, "created_at", _utc(self.created_at))

    @property
    def digest(self) -> str:
        return self.hash

    @property
    def content_hash(self) -> str:
        return self.hash


@dataclass(frozen=True)
class ContextBundle(Snapshot):
    sources: tuple[ContextSource, ...] = ()
    instruction_manifest: InstructionManifest | None = None
    input_artifacts: tuple[Artifact, ...] = ()
    bundle_id: str = field(default_factory=lambda: new_id("bundle"))
    revision: int = 1
    capsule_project_id: str | None = None
    capsule_revision: str | None = None
    capsule_digest: str | None = None
    task_contract_id: str | None = None
    task_contract_revision: int | None = None
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "sources", tuple(self.sources))
        object.__setattr__(self, "input_artifacts", tuple(self.input_artifacts))
        if self.revision <= 0:
            raise ValueError("revision must be positive")
        capsule_values = (self.capsule_project_id, self.capsule_revision, self.capsule_digest)
        if any(value is not None for value in capsule_values) and not all(value for value in capsule_values):
            raise ValueError("context bundle capsule reference must be complete")
        if self.task_contract_id is None and self.task_contract_revision is not None:
            raise ValueError("context bundle task contract reference must be complete")
        if self.task_contract_id is not None:
            _required(self.task_contract_id, "task_contract_id")
            if self.task_contract_revision is None or self.task_contract_revision <= 0:
                raise ValueError("context bundle task contract revision must be positive")
        object.__setattr__(self, "created_at", _utc(self.created_at))

    def validate(self) -> None:
        if not self.sources:
            raise ValueError("context bundle requires sources")
        if any(not source.revision or not source.hash or not source.trust for source in self.sources):
            raise ValueError("every context source requires revision, hash and trust")
        if self.instruction_manifest is None:
            raise ValueError("context bundle requires instruction_manifest")
        if any(not artifact.hash for artifact in self.input_artifacts):
            raise ValueError("input artifacts require hash")


@dataclass(frozen=True)
class ProjectCapsuleSnapshot(Snapshot):
    """Durable source-aware Project Capsule projection."""

    project_id: str
    repository_id: str
    revision: str
    digest: str
    payload: Mapping[str, Any]
    capsule_id: str = field(default_factory=lambda: new_id("capsule"))
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name, value in (("project_id", self.project_id), ("repository_id", self.repository_id), ("revision", self.revision), ("digest", self.digest), ("capsule_id", self.capsule_id)):
            _required(value, name)
        if not isinstance(self.payload, Mapping) or not self.payload:
            raise ValueError("project capsule payload is required")
        object.__setattr__(self, "payload", _freeze(self.payload))
        object.__setattr__(self, "created_at", _utc(self.created_at))


@dataclass(frozen=True)
class Attempt(Snapshot):
    work_item_id: str
    attempt_id: str = field(default_factory=lambda: new_id("attempt"))
    status: AttemptStatus = AttemptStatus.PENDING
    revision: int = 0
    output_artifacts: tuple[Artifact, ...] = ()
    termination_reason: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.work_item_id, "work_item_id")
        _required(self.attempt_id, "attempt_id")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "output_artifacts", tuple(self.output_artifacts))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def transition(self, status: AttemptStatus, *, at: datetime | None = None, artifacts: Sequence[Artifact] | None = None) -> Attempt:
        if status not in _ATTEMPT_TRANSITIONS[self.status]:
            raise ValueError(f"illegal attempt transition: {self.status} -> {status}")
        return replace(self, status=status, revision=self.revision + 1,
                       output_artifacts=tuple(artifacts) if artifacts is not None else self.output_artifacts,
                       updated_at=_utc(at or utc_now()))

    with_status = transition
    transition_to = transition

    @property
    def is_terminal(self) -> bool:
        return self.status in {
            AttemptStatus.OUTPUT_ACCEPTED,
            AttemptStatus.FAILED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.CANCELED,
        }

    @property
    def output_accepted(self) -> bool:
        return self.status == AttemptStatus.OUTPUT_ACCEPTED


@dataclass(frozen=True)
class ProviderExecutionIdentity(Snapshot):
    """Durable opaque identity for one provider execution.

    Provider-specific handles stay outside the domain state machine, but the
    coordinator must retain enough identity to make a restart decision without
    relying on the previous Python process' memory.  ``metadata`` is opaque and
    may contain provider-owned values; the explicit fields cover the process
    and Codex thread/turn identity needed for safe reconciliation.
    """

    attempt_id: str
    provider_name: str
    opaque_id: str
    daemon_epoch: str
    fencing_token: int
    pid: int | None = None
    pid_start_time: str | None = None
    thread_id: str | None = None
    turn_id: str | None = None
    provider_state: str = "running"
    metadata: Mapping[str, Any] = field(default_factory=dict)
    execution_identity_id: str = field(default_factory=lambda: new_id("execution"))
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name, value in (
            ("attempt_id", self.attempt_id),
            ("provider_name", self.provider_name),
            ("opaque_id", self.opaque_id),
            ("daemon_epoch", self.daemon_epoch),
            ("execution_identity_id", self.execution_identity_id),
            ("provider_state", self.provider_state),
        ):
            _required(value, name)
        if self.fencing_token <= 0:
            raise ValueError("fencing_token must be positive")
        if self.pid is not None and self.pid <= 0:
            raise ValueError("pid must be positive when provided")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "metadata", _freeze(self.metadata))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        object.__setattr__(self, "updated_at", _utc(self.updated_at))

    def update_state(self, state: str, *, daemon_epoch: str | None = None,
                     fencing_token: int | None = None,
                     at: datetime | None = None) -> "ProviderExecutionIdentity":
        _required(state, "provider_state")
        token = self.fencing_token if fencing_token is None else fencing_token
        if token <= 0:
            raise ValueError("fencing_token must be positive")
        return replace(
            self,
            provider_state=state,
            daemon_epoch=self.daemon_epoch if daemon_epoch is None else daemon_epoch,
            fencing_token=token,
            revision=self.revision + 1,
            updated_at=_utc(at or utc_now()),
        )


@dataclass(frozen=True)
class Lease(Snapshot):
    work_item_id: str
    attempt_id: str
    holder: str
    expires_at: datetime
    context_bundle: ContextBundle | None = None
    context_bundle_id: str | None = None
    lease_id: str = field(default_factory=lambda: new_id("lease"))
    status: LeaseStatus = LeaseStatus.ACTIVE
    revision: int = 0
    acquired_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name, value in (("work_item_id", self.work_item_id), ("attempt_id", self.attempt_id), ("holder", self.holder), ("lease_id", self.lease_id)):
            _required(value, name)
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if self.context_bundle is not None:
            if self.context_bundle_id is not None and self.context_bundle_id != self.context_bundle.bundle_id:
                raise ValueError("context_bundle_id does not match context_bundle")
            object.__setattr__(self, "context_bundle_id", self.context_bundle.bundle_id)
            self.context_bundle.validate()
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        object.__setattr__(self, "acquired_at", _utc(self.acquired_at))
        if self.expires_at <= self.acquired_at and self.status == LeaseStatus.ACTIVE:
            raise ValueError("active lease expiry must follow acquisition")

    def validate(self, *, now: datetime | None = None) -> None:
        if self.context_bundle is None:
            raise ValueError("lease requires a materialized context_bundle")
        self.context_bundle.validate()
        if self.expires_at <= _utc(now or utc_now()) and self.status == LeaseStatus.ACTIVE:
            raise ValueError("lease is expired")

    def renew(self, expires_at: datetime) -> Lease:
        if self.status != LeaseStatus.ACTIVE:
            raise ValueError("only active lease can be renewed")
        expiry = _utc(expires_at)
        if expiry <= self.expires_at:
            raise ValueError("renewal must extend expiry")
        return replace(self, expires_at=expiry, revision=self.revision + 1)

    def release(self) -> Lease:
        if self.status != LeaseStatus.ACTIVE:
            raise ValueError("only active lease can be released")
        return replace(self, status=LeaseStatus.RELEASED, revision=self.revision + 1)

    def expire(self, *, at: datetime | None = None) -> Lease:
        if self.status != LeaseStatus.ACTIVE:
            raise ValueError("only active lease can expire")
        when = _utc(at or utc_now())
        if when < self.expires_at:
            raise ValueError("lease has not expired")
        return replace(self, status=LeaseStatus.EXPIRED, revision=self.revision + 1)


@dataclass(frozen=True)
class Decision(Snapshot):
    kind: str
    outcome: str
    rationale: str = ""
    decision_id: str = field(default_factory=lambda: new_id("decision"))

    def __post_init__(self) -> None:
        _required(self.kind, "kind")
        _required(self.outcome, "outcome")


@dataclass(frozen=True)
class Handoff(Snapshot):
    attempt_id: str
    base_sha: str = ""
    verification_summary: str = ""
    artifacts: tuple[Artifact, ...] = ()
    decisions: tuple[Decision, ...] = ()
    risks: tuple[str, ...] = ()
    incomplete_items: tuple[str, ...] = ()
    handoff_id: str = field(default_factory=lambda: new_id("handoff"))
    status: HandoffStatus = HandoffStatus.RECEIVED
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.attempt_id, "attempt_id")
        _required(self.handoff_id, "handoff_id")
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "decisions", tuple(self.decisions))
        object.__setattr__(self, "risks", tuple(self.risks))
        object.__setattr__(self, "incomplete_items", tuple(self.incomplete_items))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if self.status == HandoffStatus.READY_FOR_INTEGRATION:
            self.validate()

    @property
    def is_integrable(self) -> bool:
        return bool(self.attempt_id and self.base_sha and self.verification_summary and self.artifacts and all(a.hash for a in self.artifacts)) and self.status == HandoffStatus.READY_FOR_INTEGRATION

    def validate(self) -> None:
        if not self.attempt_id or not self.base_sha or not self.verification_summary:
            raise ValueError("handoff requires attempt, base_sha and verification_summary")
        if not self.artifacts or any(not artifact.hash for artifact in self.artifacts):
            raise ValueError("handoff requires immutable artifact references")
        if any(not isinstance(decision, Decision) for decision in self.decisions):
            raise ValueError("handoff decisions must be Decision snapshots")
        if any(not isinstance(item, str) or not item.strip() for item in self.risks + self.incomplete_items):
            raise ValueError("risks and incomplete_items must be structured text")

    def transition(self, status: HandoffStatus) -> Handoff:
        if status == HandoffStatus.READY_FOR_INTEGRATION:
            self.validate()
        if self.status != HandoffStatus.RECEIVED:
            raise ValueError("handoff is immutable after terminal decision")
        return replace(self, status=status, revision=self.revision + 1)

    transition_to = transition


@dataclass(frozen=True)
class ApprovalRequest(Snapshot):
    principal: str
    action: str
    resource: str
    task_contract_revision: int
    repository_id: str
    base_sha: str
    patch_hash: str | None = None
    integration_tree_hash: str | None = None
    verification_evidence_digest: str = ""
    parameters: Mapping[str, Any] | None = None
    scope: tuple[str, ...] | None = None
    expires_at: datetime = field(default_factory=lambda: utc_now() + timedelta(minutes=15))
    request_id: str = field(default_factory=lambda: new_id("approval"))
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        for name, value in (("principal", self.principal), ("action", self.action), ("resource", self.resource), ("repository_id", self.repository_id), ("base_sha", self.base_sha), ("verification_evidence_digest", self.verification_evidence_digest), ("request_id", self.request_id)):
            _required(value, name)
        if self.task_contract_revision <= 0:
            raise ValueError("task_contract_revision must be positive")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if bool(self.patch_hash) == bool(self.integration_tree_hash):
            raise ValueError("exactly one patch_hash or integration_tree_hash is required")
        object.__setattr__(self, "parameters", _params(self.parameters))
        scopes = _tuple(self.scope, "scope")
        if not scopes:
            raise ValueError("scope must not be empty")
        object.__setattr__(self, "scope", _normalize_scopes(scopes, field_name="scope"))
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        if self.expires_at <= self.created_at:
            raise ValueError("approval request expiry must follow creation")

    @property
    def digest(self) -> str:
        return self.patch_hash or self.integration_tree_hash or ""


@dataclass(frozen=True)
class ApprovalGrant(Snapshot):
    request_id: str
    principal: str
    action: str
    resource: str
    task_contract_revision: int
    repository_id: str
    base_sha: str
    patch_hash: str | None
    integration_tree_hash: str | None
    verification_evidence_digest: str
    parameters: Mapping[str, Any]
    scope: tuple[str, ...]
    expires_at: datetime
    grant_id: str = field(default_factory=lambda: new_id("grant"))
    status: ApprovalGrantStatus = ApprovalGrantStatus.ACTIVE
    revision: int = 0
    consumed_at: datetime | None = None
    created_at: datetime = field(default_factory=utc_now)

    @classmethod
    def from_request(cls, request: ApprovalRequest, *, grant_id: str | None = None) -> ApprovalGrant:
        return cls(request_id=request.request_id, principal=request.principal, action=request.action,
                   resource=request.resource, task_contract_revision=request.task_contract_revision,
                   repository_id=request.repository_id, base_sha=request.base_sha, patch_hash=request.patch_hash,
                   integration_tree_hash=request.integration_tree_hash,
                   verification_evidence_digest=request.verification_evidence_digest,
                   parameters=request.parameters, scope=request.scope, expires_at=request.expires_at,
                   grant_id=grant_id or new_id("grant"))

    def __post_init__(self) -> None:
        for name, value in (("request_id", self.request_id), ("principal", self.principal), ("action", self.action), ("resource", self.resource), ("repository_id", self.repository_id), ("base_sha", self.base_sha), ("verification_evidence_digest", self.verification_evidence_digest), ("grant_id", self.grant_id)):
            _required(value, name)
        if self.task_contract_revision <= 0:
            raise ValueError("task_contract_revision must be positive")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        if bool(self.patch_hash) == bool(self.integration_tree_hash):
            raise ValueError("exactly one patch_hash or integration_tree_hash is required")
        object.__setattr__(self, "parameters", _params(self.parameters))
        scopes = _tuple(self.scope, "scope")
        if not scopes:
            raise ValueError("scope must not be empty")
        object.__setattr__(self, "scope", _normalize_scopes(scopes, field_name="scope"))
        object.__setattr__(self, "expires_at", _utc(self.expires_at))
        object.__setattr__(self, "created_at", _utc(self.created_at))
        if self.consumed_at is not None:
            object.__setattr__(self, "consumed_at", _utc(self.consumed_at))
        if self.expires_at <= self.created_at:
            raise ValueError("approval grant expiry must follow creation")
        if self.status == ApprovalGrantStatus.CONSUMED and self.consumed_at is None:
            raise ValueError("consumed approval grant requires consumed_at")
        if self.status != ApprovalGrantStatus.CONSUMED and self.consumed_at is not None:
            raise ValueError("only consumed approval grant may have consumed_at")

    @property
    def digest(self) -> str:
        return self.patch_hash or self.integration_tree_hash or ""

    def validate_against(self, request: ApprovalRequest) -> None:
        exact_fields = (
            "request_id",
            "principal",
            "action",
            "resource",
            "task_contract_revision",
            "repository_id",
            "base_sha",
            "patch_hash",
            "integration_tree_hash",
            "verification_evidence_digest",
            "parameters",
            "scope",
        )
        if any(getattr(self, name) != getattr(request, name) for name in exact_fields):
            raise ValueError("approval grant expands or changes the request")
        if self.expires_at > request.expires_at:
            raise ValueError("approval grant cannot outlive the request")

    def authorize(self, *, action: str, resource: str, digest: str, parameters: Mapping[str, Any], scope: Sequence[str], principal: str, task_contract_revision: int, repository_id: str, base_sha: str, verification_evidence_digest: str, now: datetime | None = None) -> bool:
        if self.status != ApprovalGrantStatus.ACTIVE:
            return False
        if self.expires_at <= _utc(now or utc_now()):
            return False
        if action != self.action or resource != self.resource or digest != self.digest:
            return False
        if principal != self.principal:
            return False
        if task_contract_revision != self.task_contract_revision:
            return False
        if repository_id != self.repository_id:
            return False
        if base_sha != self.base_sha:
            return False
        if verification_evidence_digest != self.verification_evidence_digest:
            return False
        if _params(parameters) != self.parameters:
            return False
        requested_scope = _normalize_scopes(scope, field_name="scope")
        if not requested_scope:
            return False
        return all(any(_scope_overlaps(granted, requested) and (granted == requested or granted == "." or requested.startswith(granted + "/")) for granted in self.scope) for requested in requested_scope)

    def consume(self, *, at: datetime | None = None) -> ApprovalGrant:
        if self.status != ApprovalGrantStatus.ACTIVE:
            raise ValueError("approval grant is not active")
        when = _utc(at or utc_now())
        if self.expires_at <= when:
            raise ValueError("approval grant is expired")
        return replace(self, status=ApprovalGrantStatus.CONSUMED, consumed_at=when, revision=self.revision + 1)

    def transition(self, status: ApprovalGrantStatus, *, at: datetime | None = None) -> ApprovalGrant:
        if self.status != ApprovalGrantStatus.ACTIVE:
            raise ValueError("approval grant is terminal")
        if status == ApprovalGrantStatus.CONSUMED:
            return self.consume(at=at)
        if status not in {ApprovalGrantStatus.EXPIRED, ApprovalGrantStatus.REVOKED}:
            raise ValueError(f"illegal approval grant transition: {self.status} -> {status}")
        if status == ApprovalGrantStatus.EXPIRED and _utc(at or utc_now()) < self.expires_at:
            raise ValueError("approval grant has not expired")
        return replace(self, status=status, revision=self.revision + 1)

    with_status = transition
    transition_to = transition

    @property
    def is_terminal(self) -> bool:
        return self.status != ApprovalGrantStatus.ACTIVE


@dataclass(frozen=True)
class Event(Snapshot):
    kind: str
    entity_id: str
    payload: Mapping[str, Any]
    event_id: str = field(default_factory=lambda: new_id("event"))
    revision: int = 0
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        _required(self.kind, "kind")
        _required(self.entity_id, "entity_id")
        if self.revision < 0:
            raise ValueError("revision must be non-negative")
        object.__setattr__(self, "payload", _freeze(self.payload))
        object.__setattr__(self, "created_at", _utc(self.created_at))


__all__ = [
    "ApprovalGrant",
    "ApprovalGrantStatus",
    "ApprovalRequest",
    "Artifact",
    "Attempt",
    "AttemptStatus",
    "ProviderExecutionIdentity",
    "Checkout",
    "CheckoutStatus",
    "ContextBundle",
    "ContextSource",
    "ProjectCapsuleSnapshot",
    "Decision",
    "Event",
    "Handoff",
    "HandoffStatus",
    "IntegrationStatus",
    "InstructionManifest",
    "IntegrationResult",
    "IntegrationResultBaseSource",
    "ExperimentMetric",
    "CrossProjectExperiment",
    "ExperimentProvenance",
    "LearningProposal",
    "Lease",
    "LeaseStatus",
    "Project",
    "ProjectBinding",
    "Repository",
    "Run",
    "RunStatus",
    "Snapshot",
    "TaskContract",
    "TrustLevel",
    "WorkItem",
    "WorkItemStatus",
    "Workspace",
    "new_id",
    "utc_now",
]

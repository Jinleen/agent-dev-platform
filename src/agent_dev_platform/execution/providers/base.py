"""Stable provider-side contracts independent of any worker implementation."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping, Protocol, Sequence
import os

from agent_dev_platform.control_plane.models import Artifact, ContextBundle, Handoff, InstructionManifest, utc_now


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(_freeze(item) for item in value)
    return value


class ProviderEventType(StrEnum):
    STARTED = "started"
    OUTPUT_ACCEPTED = "output_accepted"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class ProviderResultStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    INTERRUPTED = "interrupted"
    BLOCKED = "blocked"


class ProviderStartPhase(StrEnum):
    """Externally observable phase in which provider startup stopped."""

    REQUEST_VALIDATION = "request_validation"
    OWNERSHIP = "ownership"
    CAPABILITY = "capability"
    TRANSPORT = "transport"
    INITIALIZE = "initialize"
    THREAD_START = "thread/start"
    TURN_START = "turn/start"
    TRANSPORT_CLOSE = "transport_close"


class ProviderStartDisposition(StrEnum):
    """Whether retrying a failed start can duplicate external work."""

    NO_WORKER_SIDE_EFFECT = "no_worker_side_effect"
    CLEANED_UP = "cleaned_up"
    EXTERNAL_STATE_UNKNOWN = "external_state_unknown"

    @property
    def safe_to_retry(self) -> bool:
        return self is not ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN


class ProviderStartError(RuntimeError):
    """Typed startup failure carrying retry and cleanup ownership semantics."""

    def __init__(
        self,
        message: str,
        *,
        phase: ProviderStartPhase,
        disposition: ProviderStartDisposition,
        cleanup_handle: ProviderHandle | None = None,
        cleanup_phase: ProviderStartPhase | None = None,
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.disposition = disposition
        self.cleanup_handle = cleanup_handle
        self.cleanup_phase = cleanup_phase


@dataclass(frozen=True)
class ProviderCapabilities:
    provider_name: str
    methods: tuple[str, ...] = ()
    supports_resume: bool = False
    supports_output_schema: bool = False
    supports_instruction_sources: bool = False
    supports_interrupt: bool = True

    def __post_init__(self) -> None:
        if not self.provider_name.strip():
            raise ValueError("provider_name is required")
        object.__setattr__(self, "methods", tuple(self.methods))


@dataclass(frozen=True)
class WorkerSandbox:
    checkout_root: str
    read_roots: tuple[str, ...]
    writable_roots: tuple[str, ...]
    approval_policy: str = "never"
    network_access: bool = False
    environment: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.checkout_root or not self.read_roots:
            raise ValueError("checkout_root and read_roots are required")
        if self.approval_policy != "never":
            raise ValueError("worker approval policy must be never")
        if self.network_access:
            raise ValueError("worker network access must be disabled")
        if any(not root for root in self.writable_roots):
            raise ValueError("writable roots must be non-empty")
        if any(any(secret in key.lower() for secret in ("token", "password", "secret", "api_key")) for key in self.environment):
            raise ValueError("worker environment cannot contain secret-like keys")
        object.__setattr__(self, "read_roots", tuple(self.read_roots))
        object.__setattr__(self, "writable_roots", tuple(self.writable_roots))
        object.__setattr__(self, "environment", MappingProxyType(dict(self.environment)))

    def contains_checkout_path(self, value: str) -> bool:
        """Return whether *value* is the checkout itself or a child path.

        A textual prefix check would incorrectly accept siblings such as
        ``/tmp/checkout-escape``.  Paths are normalized lexically here; the
        checkout manager remains responsible for resolving symlinks before a
        real worker is started.
        """

        checkout = os.path.realpath(os.path.abspath(os.path.normpath(self.checkout_root)))
        candidate = os.path.realpath(os.path.abspath(os.path.normpath(value)))
        try:
            return os.path.commonpath((checkout, candidate)) == checkout
        except ValueError:
            return False


@dataclass(frozen=True)
class WorkerRequest:
    attempt_id: str
    work_item_id: str
    base_sha: str
    context_bundle: ContextBundle
    output_schema: Mapping[str, Any]
    sandbox: WorkerSandbox
    instruction_manifest: InstructionManifest
    fencing_token: int

    def __post_init__(self) -> None:
        for name in ("attempt_id", "work_item_id", "base_sha"):
            if not getattr(self, name).strip():
                raise ValueError(f"{name} is required")
        if self.fencing_token <= 0:
            raise ValueError("fencing_token must be positive")
        self.context_bundle.validate()
        if self.context_bundle.instruction_manifest != self.instruction_manifest:
            raise ValueError("instruction manifest does not match context bundle")
        object.__setattr__(self, "output_schema", _freeze(self.output_schema))

    def validate(self) -> None:
        self.context_bundle.validate()
        if self.sandbox.checkout_root not in self.sandbox.read_roots:
            raise ValueError("checkout root must be a worker read root")
        if any(not self.sandbox.contains_checkout_path(root) for root in self.sandbox.read_roots):
            raise ValueError("read roots must remain inside checkout root")
        if any(not self.sandbox.contains_checkout_path(root) for root in self.sandbox.writable_roots):
            raise ValueError("writable roots must remain inside checkout root")


@dataclass(frozen=True)
class ProviderEvent:
    attempt_id: str
    event_type: ProviderEventType
    payload: Mapping[str, Any] = field(default_factory=dict)
    created_at: Any = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _freeze(self.payload))


@dataclass(frozen=True)
class ProviderHandle:
    attempt_id: str
    provider_name: str
    opaque_id: str
    fencing_token: int
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze(self.metadata))


@dataclass(frozen=True)
class ProviderResult:
    status: ProviderResultStatus
    attempt_id: str
    artifacts: tuple[Artifact, ...] = ()
    handoff: Handoff | None = None
    termination_reason: str | None = None
    events: tuple[ProviderEvent, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "events", tuple(self.events))
        if self.status is ProviderResultStatus.COMPLETED and self.handoff is None:
            raise ValueError("completed provider result requires a handoff")


class WorkerProvider(Protocol):
    def capabilities(self) -> ProviderCapabilities: ...
    def start(self, request: WorkerRequest) -> ProviderHandle: ...
    def events(self, handle: ProviderHandle) -> tuple[ProviderEvent, ...]: ...
    def reconcile(self, handle: ProviderHandle) -> ProviderResult: ...
    def resume(self, request: WorkerRequest, handle: ProviderHandle | None = None) -> ProviderHandle: ...
    def interrupt(self, handle: ProviderHandle) -> None: ...
    def stop(self, handle: ProviderHandle) -> None: ...


__all__ = [
    "ProviderCapabilities", "ProviderEvent", "ProviderEventType", "ProviderHandle",
    "ProviderResult", "ProviderResultStatus", "ProviderStartDisposition",
    "ProviderStartError", "ProviderStartPhase", "WorkerProvider", "WorkerRequest",
    "WorkerSandbox",
]

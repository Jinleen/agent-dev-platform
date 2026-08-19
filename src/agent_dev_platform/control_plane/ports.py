"""Inward-facing capability protocols.

Only standard-library protocols live here.  Adapters in workspace, execution
or interface packages implement these contracts without being imported by the
domain layer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .models import Artifact as ArtifactSnapshot
from .models import Checkout


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        ...


@runtime_checkable
class WorkerControl(Protocol):
    def start(self, **kwargs: Any) -> str:
        ...

    def interrupt(self, attempt_id: str) -> None:
        ...

    def stop(self, attempt_id: str) -> None:
        ...


@runtime_checkable
class ProcessIdentity(Protocol):
    @property
    def pid(self) -> int:
        ...

    def is_alive(self) -> bool:
        ...


@runtime_checkable
class Git(Protocol):
    def current_sha(self, path: str) -> str:
        ...

    def create_checkout(self, checkout: Checkout) -> None:
        ...

    def remove_checkout(self, checkout: Checkout) -> None:
        ...


@runtime_checkable
class Artifact(Protocol):
    def put(self, artifact: ArtifactSnapshot, content: bytes) -> ArtifactSnapshot:
        ...

    def get(self, artifact: ArtifactSnapshot) -> bytes:
        ...


@runtime_checkable
class ProtectedAction(Protocol):
    def authorize(self, *, action: str, resource: str, digest: str,
                  parameters: Mapping[str, Any], scope: Sequence[str],
                  principal: str, task_contract_revision: int,
                  repository_id: str, base_sha: str,
                  verification_evidence_digest: str) -> bool:
        ...


__all__ = [
    "Artifact",
    "Clock",
    "Git",
    "ProcessIdentity",
    "ProtectedAction",
    "WorkerControl",
]

"""Persistence-neutral control-plane store contract.

The protocol deliberately describes transactions, CAS, idempotency, events
and leases without mentioning SQLite or any concrete database API.
"""

from __future__ import annotations

from typing import Any, Callable, ContextManager, Mapping, Protocol, Sequence, TypeVar, runtime_checkable

from .models import Event, Lease

SnapshotT = TypeVar("SnapshotT")


class Transaction(Protocol):
    def commit(self) -> None:
        ...

    def rollback(self) -> None:
        ...


@runtime_checkable
class ControlPlaneStore(Protocol):
    def transaction(self) -> ContextManager[Transaction]:
        ...

    def get(self, entity_type: type[SnapshotT], entity_id: str) -> SnapshotT | None:
        ...

    def query(self, entity_type: type[SnapshotT], *, filters: Mapping[str, Any] | None = None) -> Sequence[SnapshotT]:
        ...

    def compare_and_set(self, entity_type: type[SnapshotT], entity_id: str,
                        expected_revision: int, snapshot: SnapshotT) -> bool:
        ...

    def execute_idempotent(self, command_id: str, payload_digest: str,
                           operation: Callable[[], SnapshotT]) -> SnapshotT:
        ...

    def append_event(self, event: Event) -> Event:
        ...

    def acquire_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int | None = None,
        fencing_token: int,
    ) -> Lease | None:
        ...

    def renew_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease | None:
        ...

    def release_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease | None:
        ...


__all__ = ["ControlPlaneStore", "Transaction"]

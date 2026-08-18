"""SQLite adapter for the durable local control-plane store."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from enum import StrEnum
from pathlib import Path
from threading import RLock, local
from typing import Any, TypeVar

from ._sqlite_admin import SQLiteAdminMixin
from ._sqlite_codec import (
    ENTITY_SPECS as _ENTITY_SPECS,
    FILTER_COLUMNS_BY_TYPE as _FILTER_COLUMNS_BY_TYPE,
    TYPE_BY_NAME as _TYPE_BY_NAME,
    EntitySpec as _EntitySpec,
    portable_value as _portable_value,
    projection_values as _projection_values,
    snapshot_from_json as _snapshot_from_json,
    snapshot_json as _snapshot_json,
)
from ._sqlite_errors import (
    FencingConflict,
    IdempotencyConflict,
    IdempotentCommandInProgress,
    LeaseConflict,
    SnapshotConflict,
    StoreBusy,
)
from ._sqlite_idempotency import SQLiteIdempotencyMixin
from .migrations import CURRENT_SCHEMA_VERSION, configure_connection
from .models import (
    ApprovalGrant,
    ApprovalRequest,
    Artifact,
    Attempt,
    Checkout,
    Event,
    Handoff,
    IntegrationResult,
    Lease,
    LeaseStatus,
    Project,
    ProjectCapsuleSnapshot,
    ProviderExecutionIdentity,
    ProjectBinding,
    Run,
    Snapshot,
    TaskContract,
    WorkItem,
    Workspace,
    utc_now,
)


SnapshotT = TypeVar("SnapshotT", bound=Snapshot)


class _TransactionHandle:
    def __init__(self, commit: Callable[[], Any], rollback: Callable[[], Any]) -> None:
        self._commit = commit
        self._rollback = rollback
        self.completed = False

    def commit(self) -> None:
        if not self.completed:
            self._commit()
            self.completed = True

    def rollback(self) -> None:
        if not self.completed:
            self._rollback()
            self.completed = True


class SQLiteControlPlaneStore(SQLiteAdminMixin, SQLiteIdempotencyMixin):
    """Normalized projections plus append-only events in one SQLite database."""

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        self.db_path = db_path
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._connection: sqlite3.Connection | None = None
        self._lock = RLock()
        self._transaction_state = local()

    @contextmanager
    def transaction(self) -> Iterator[_TransactionHandle]:
        """Open an immediate transaction; nested callers use a savepoint."""

        with self._lock:
            connection = self._connect()
            depth = int(getattr(self._transaction_state, "depth", 0))
            savepoint = f"control_plane_nested_{depth}" if depth else None
            handle: _TransactionHandle | None = None
            try:
                if savepoint is None:
                    connection.execute("BEGIN IMMEDIATE")
                    handle = _TransactionHandle(connection.commit, connection.rollback)
                else:
                    connection.execute(f"SAVEPOINT {savepoint}")
                    handle = _TransactionHandle(
                        lambda: connection.execute(f"RELEASE SAVEPOINT {savepoint}"),
                        lambda: self._rollback_savepoint(connection, savepoint),
                    )
                self._transaction_state.depth = depth + 1
                yield handle
                if not handle.completed:
                    handle.commit()
            except sqlite3.OperationalError as exc:
                if handle is not None and not handle.completed:
                    handle.rollback()
                self._raise_operational(exc)
            except BaseException:
                if handle is not None and not handle.completed:
                    handle.rollback()
                raise
            finally:
                self._transaction_state.depth = depth

    def save(self, snapshot: SnapshotT) -> SnapshotT:
        self._require_supported(snapshot)
        self._reject_generic_lease(snapshot)
        try:
            with self._write_scope():
                self._insert_snapshot(snapshot)
        except sqlite3.IntegrityError as exc:
            spec = _ENTITY_SPECS[type(snapshot)]
            if f"{spec.table}.entity_id" not in str(exc):
                raise
            entity_id = getattr(snapshot, spec.id_attribute)
            raise SnapshotConflict(
                f"{type(snapshot).__name__} already exists: {entity_id}"
            ) from exc
        return snapshot

    def get(self, entity_type: type[SnapshotT], entity_id: str) -> SnapshotT:
        spec = self._spec_for(entity_type)
        with self._lock:
            row = self._connect().execute(
                f"SELECT payload_json FROM {spec.table} WHERE entity_id = ?",
                (entity_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"{entity_type.__name__} not found: {entity_id}")
        return _snapshot_from_json(entity_type, str(row["payload_json"]))

    def query(
        self,
        entity_type: type[SnapshotT],
        *,
        filters: Mapping[str, Any] | None = None,
    ) -> list[SnapshotT]:
        spec = self._spec_for(entity_type)
        filters = dict(filters or {})
        # Use normalized projection columns for the high-frequency scheduler
        # queries.  Unknown snapshot fields retain the old Python fallback.
        filter_columns = _FILTER_COLUMNS_BY_TYPE.get(entity_type, {})
        sql_filters = [
            (filter_columns[key], value)
            for key, value in filters.items()
            if key in filter_columns
        ]
        python_filters = {key: value for key, value in filters.items() if key not in filter_columns}
        with self._lock:
            query = f"SELECT payload_json FROM {spec.table}"
            parameters: list[Any] = []
            if sql_filters:
                clauses = []
                for column, value in sql_filters:
                    if value is None:
                        clauses.append(f"{column} IS NULL")
                    else:
                        clauses.append(f"{column} = ?")
                        parameters.append(value.value if isinstance(value, StrEnum) else value)
                query += " WHERE " + " AND ".join(clauses)
            query += " ORDER BY entity_id"
            rows = self._connect().execute(query, tuple(parameters)).fetchall()
        snapshots = [
            _snapshot_from_json(entity_type, str(row["payload_json"])) for row in rows
        ]
        if python_filters:
            snapshots = [
                snapshot
                for snapshot in snapshots
                if all(getattr(snapshot, key, object()) == value for key, value in python_filters.items())
            ]
        return snapshots

    def query_page(
        self,
        entity_type: type[SnapshotT],
        *,
        page_size: int,
        after_entity_id: str | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> list[SnapshotT]:
        """Fetch one bounded entity page without materializing the table."""
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        spec = self._spec_for(entity_type)
        filters = dict(filters or {})
        filter_columns = _FILTER_COLUMNS_BY_TYPE.get(entity_type, {})
        if any(key not in filter_columns for key in filters):
            raise ValueError("query_page only supports indexed filters for this entity")
        clauses: list[str] = []
        parameters: list[Any] = []
        if after_entity_id is not None:
            clauses.append("entity_id > ?")
            parameters.append(after_entity_id)
        for key, value in filters.items():
            column = filter_columns[key]
            if value is None:
                clauses.append(f"{column} IS NULL")
            elif isinstance(value, (tuple, list, set, frozenset)):
                values = tuple(
                    item.value if isinstance(item, StrEnum) else item
                    for item in value
                )
                if not values:
                    return []
                clauses.append(
                    f"{column} IN ({','.join('?' for _ in values)})"
                )
                parameters.extend(values)
            else:
                clauses.append(f"{column} = ?")
                parameters.append(value.value if isinstance(value, StrEnum) else value)
        query = f"SELECT payload_json FROM {spec.table}"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY entity_id LIMIT ?"
        parameters.append(page_size + 1)
        with self._lock:
            rows = self._connect().execute(query, tuple(parameters)).fetchall()
        return [_snapshot_from_json(entity_type, str(row["payload_json"])) for row in rows]

    def get_many(
        self, entity_type: type[SnapshotT], entity_ids: Iterable[str]
    ) -> list[SnapshotT]:
        """Load a bounded caller-selected set in batches, without table scans."""

        spec = self._spec_for(entity_type)
        identifiers = tuple(dict.fromkeys(str(item) for item in entity_ids))
        snapshots: list[SnapshotT] = []
        with self._lock:
            connection = self._connect()
            for offset in range(0, len(identifiers), 500):
                batch = identifiers[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    f"SELECT payload_json FROM {spec.table} "
                    f"WHERE entity_id IN ({placeholders})",
                    batch,
                ).fetchall()
                snapshots.extend(
                    _snapshot_from_json(entity_type, str(row["payload_json"]))
                    for row in rows
                )
        return snapshots

    def events_page(self, *, page_size: int, after_event_id: str | None = None) -> list[Event]:
        """Fetch a bounded event page in append order."""
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        with self._lock:
            if after_event_id is None:
                rows = self._connect().execute(
                    "SELECT payload_json FROM events ORDER BY sequence LIMIT ?",
                    (page_size + 1,),
                ).fetchall()
            else:
                rows = self._connect().execute(
                    "SELECT payload_json FROM events WHERE sequence > "
                    "(SELECT sequence FROM events WHERE event_id = ?) "
                    "ORDER BY sequence LIMIT ?",
                    (after_event_id, page_size + 1),
                ).fetchall()
                if not rows and self._connect().execute(
                    "SELECT 1 FROM events WHERE event_id = ?", (after_event_id,)
                ).fetchone() is None:
                    raise KeyError(f"event not found: {after_event_id}")
        return [_snapshot_from_json(Event, str(row["payload_json"])) for row in rows]

    def compare_and_set(
        self,
        entity_type: type[SnapshotT],
        entity_id: str,
        expected_revision: int,
        snapshot: SnapshotT,
    ) -> bool:
        if type(snapshot) is not entity_type:
            raise TypeError("snapshot type does not match entity_type")
        if entity_type is IntegrationResult:
            # Integration state crosses the Git/SQLite crash boundary and may
            # only be changed by the currently active daemon generation.
            # Keep this guard here as a final backstop for callers that do not
            # use the higher-level Integrator methods.
            raise FencingConflict("IntegrationResult CAS requires a fenced write")
        self._reject_generic_lease(snapshot)
        spec = self._spec_for(entity_type)
        if getattr(snapshot, spec.id_attribute) != entity_id:
            raise ValueError("snapshot id does not match entity_id")
        with self._write_scope():
            return self._update_snapshot(
                snapshot,
                expected_revision=expected_revision,
                fencing_token=None,
            )

    def append_event(self, event: Event) -> Event:
        with self._write_scope():
            self._connect().execute(
                """
                INSERT INTO events
                    (event_id, entity_id, revision, kind, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.entity_id,
                    event.revision,
                    event.kind,
                    _snapshot_json(event),
                ),
            )
        return event

    def append_event_fenced(self, event: Event, *, fencing_token: int) -> Event:
        """Append an event only while the caller's daemon generation is active."""
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            self._connect().execute(
                "INSERT INTO events (event_id, entity_id, revision, kind, payload_json) VALUES (?, ?, ?, ?, ?)",
                (event.event_id, event.entity_id, event.revision, event.kind, _snapshot_json(event)),
            )
        return event

    def events(self) -> list[Event]:
        with self._lock:
            rows = self._connect().execute(
                "SELECT payload_json FROM events ORDER BY sequence"
            ).fetchall()
        return [_snapshot_from_json(Event, str(row["payload_json"])) for row in rows]

    def activate_daemon(self, instance_id: str, epoch: str) -> int:
        if not instance_id or not epoch:
            raise ValueError("instance_id and epoch are required")
        with self.transaction():
            connection = self._connect()
            existing = connection.execute(
                "SELECT fencing_token, active FROM daemon_instances "
                "WHERE instance_id = ? AND epoch = ?",
                (instance_id, epoch),
            ).fetchone()
            if existing is not None:
                if int(existing["active"]) == 1:
                    return int(existing["fencing_token"])
                raise FencingConflict("daemon generation has already been superseded")
            connection.execute("UPDATE daemon_instances SET active = 0 WHERE active = 1")
            token = int(
                connection.execute(
                    "SELECT COALESCE(MAX(fencing_token), 0) + 1 FROM daemon_instances"
                ).fetchone()[0]
            )
            connection.execute(
                """
                INSERT INTO daemon_instances
                    (instance_id, epoch, fencing_token, active, created_at)
                VALUES (?, ?, ?, 1, ?)
                """,
                (instance_id, epoch, token, utc_now().isoformat()),
            )
            return token

    def acquire_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int | None = None,
        fencing_token: int,
    ) -> Lease:
        lease.validate()
        try:
            with self.transaction():
                self._assert_fencing_token(fencing_token)
                active = self._connect().execute(
                    "SELECT revision FROM leases WHERE work_item_id = ? AND status = ?",
                    (lease.work_item_id, LeaseStatus.ACTIVE.value),
                ).fetchone()
                if active is not None:
                    raise LeaseConflict(f"work item already has an active lease: {lease.work_item_id}")
                if expected_revision is not None and lease.revision != expected_revision:
                    raise LeaseConflict("lease revision does not match expected revision")
                self._insert_snapshot(lease, fencing_token=fencing_token)
        except sqlite3.IntegrityError as exc:
            raise LeaseConflict(f"lease could not be acquired: {lease.work_item_id}") from exc
        return lease

    def active_lease(self, work_item_id: str) -> Lease | None:
        with self._lock:
            row = self._connect().execute(
                "SELECT payload_json FROM leases "
                "WHERE work_item_id = ? AND status = ?",
                (work_item_id, LeaseStatus.ACTIVE.value),
            ).fetchone()
        if row is None:
            return None
        return _snapshot_from_json(Lease, str(row["payload_json"]))

    def renew_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease:
        if lease.status is not LeaseStatus.ACTIVE:
            raise LeaseConflict("only an active lease can be renewed")
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            updated = self._update_snapshot(
                lease,
                expected_revision=expected_revision,
                fencing_token=fencing_token,
                extra_where="status = ? AND fencing_token = ?",
                extra_parameters=(LeaseStatus.ACTIVE.value, fencing_token),
            )
            if not updated:
                raise LeaseConflict("lease heartbeat lost its revision or ownership")
        return lease

    def release_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease:
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            updated = self._update_snapshot(
                lease,
                expected_revision=expected_revision,
                fencing_token=fencing_token,
                extra_where="fencing_token = ?",
                extra_parameters=(fencing_token,),
            )
            if not updated:
                raise LeaseConflict("lease release lost its revision or ownership")
        return lease

    def adopt_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease:
        """Transfer an active lease to the current daemon generation.

        A resumed provider keeps the same Attempt/Lease identity, but all
        subsequent lifecycle writes must carry the new fencing token.  This
        explicit operation changes only the lease revision and ownership
        projection; it never extends an expired lease or changes its holder.
        """
        if lease.status is not LeaseStatus.ACTIVE:
            raise LeaseConflict("only an active lease can be adopted")
        adopted = replace(lease, revision=lease.revision + 1)
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            updated = self._update_snapshot(
                adopted,
                expected_revision=expected_revision,
                fencing_token=fencing_token,
                extra_where="status = ?",
                extra_parameters=(LeaseStatus.ACTIVE.value,),
            )
            if not updated:
                raise LeaseConflict("lease adoption lost its revision or active state")
        return adopted

    def adopt_lease_and_update_provider_identity(
        self,
        lease: Lease,
        identity: ProviderExecutionIdentity,
        *,
        expected_lease_revision: int,
        expected_identity_revision: int,
        fencing_token: int,
    ) -> tuple[Lease, ProviderExecutionIdentity]:
        """Atomically adopt a lease and persist its resumed provider identity."""
        if lease.status is not LeaseStatus.ACTIVE:
            raise LeaseConflict("only an active lease can be adopted")
        if identity.revision != expected_identity_revision + 1:
            raise ValueError("provider identity revision must advance exactly once")
        adopted = replace(lease, revision=lease.revision + 1)
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            if not self._update_snapshot(
                adopted,
                expected_revision=expected_lease_revision,
                fencing_token=fencing_token,
                extra_where="status = ?",
                extra_parameters=(LeaseStatus.ACTIVE.value,),
            ):
                raise LeaseConflict("lease adoption lost its revision or active state")
            if not self._update_snapshot(
                identity,
                expected_revision=expected_identity_revision,
                fencing_token=fencing_token,
            ):
                raise FencingConflict("provider identity changed during lease adoption")
        return adopted, identity

    def expire_lease(
        self,
        lease: Lease,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Lease:
        """Expire a lease during recovery, fencing the previous daemon owner."""
        if lease.status is not LeaseStatus.EXPIRED:
            raise LeaseConflict("lease must be expired before persistence")
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            updated = self._update_snapshot(
                lease,
                expected_revision=expected_revision,
                fencing_token=fencing_token,
            )
            if not updated:
                raise LeaseConflict("lease expiry lost its revision")
        return lease

    def save_fenced(
        self,
        snapshot: SnapshotT,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> SnapshotT:
        self._require_supported(snapshot)
        self._reject_generic_lease(snapshot)
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            if not self._update_snapshot(
                snapshot,
                expected_revision=expected_revision,
                fencing_token=fencing_token,
            ):
                raise FencingConflict("fenced write lost its expected revision")
        return snapshot

    def save_new_fenced(
        self,
        snapshot: SnapshotT,
        *,
        fencing_token: int,
    ) -> SnapshotT:
        """Insert a new snapshot only while this daemon generation is active."""
        self._require_supported(snapshot)
        self._reject_generic_lease(snapshot)
        try:
            with self.transaction():
                self._assert_fencing_token(fencing_token)
                self._insert_snapshot(snapshot, fencing_token=fencing_token)
        except sqlite3.IntegrityError as exc:
            spec = _ENTITY_SPECS[type(snapshot)]
            if f"{spec.table}.entity_id" not in str(exc):
                raise
            entity_id = getattr(snapshot, spec.id_attribute)
            raise SnapshotConflict(
                f"{type(snapshot).__name__} already exists: {entity_id}"
            ) from exc
        return snapshot

    def consume_approval(
        self,
        grant: ApprovalGrant,
        *,
        fencing_token: int,
    ) -> ApprovalGrant:
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            row = self._connect().execute(
                "SELECT payload_json FROM approval_grants WHERE entity_id = ?",
                (grant.grant_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"ApprovalGrant not found: {grant.grant_id}")
            current = _snapshot_from_json(ApprovalGrant, str(row["payload_json"]))
            if current.revision != grant.revision:
                raise FencingConflict("approval grant revision changed")
            consumed = current.consume()
            if not self._update_snapshot(
                consumed,
                expected_revision=current.revision,
                fencing_token=fencing_token,
            ):
                raise FencingConflict("approval grant was consumed concurrently")
            return consumed

    def consume_approval_and_update_integration(
        self,
        grant: ApprovalGrant,
        integration: IntegrationResult,
        *,
        expected_integration_revision: int,
        fencing_token: int,
    ) -> tuple[ApprovalGrant, IntegrationResult]:
        """Atomically consume a commit grant and persist its integration result.

        Git itself remains outside SQLite, but this closes the durable half of
        the commit protocol: a retry can safely reconcile a committed Git tree
        with either both snapshots or neither snapshot.
        """
        with self.transaction():
            self._assert_fencing_token(fencing_token)
            grant_row = self._connect().execute(
                "SELECT payload_json FROM approval_grants WHERE entity_id = ?",
                (grant.grant_id,),
            ).fetchone()
            if grant_row is None:
                raise KeyError(f"ApprovalGrant not found: {grant.grant_id}")
            current_grant = _snapshot_from_json(ApprovalGrant, str(grant_row["payload_json"]))
            if current_grant.revision != grant.revision:
                raise FencingConflict("approval grant revision changed")
            consumed = current_grant.consume()
            if not self._update_snapshot(consumed, expected_revision=current_grant.revision, fencing_token=fencing_token):
                raise FencingConflict("approval grant was consumed concurrently")
            if not self._update_snapshot(
                integration,
                expected_revision=expected_integration_revision,
                fencing_token=fencing_token,
            ):
                raise FencingConflict("integration result changed concurrently")
            return consumed, integration

    def legacy_binding(self, project_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._connect().execute(
                """
                SELECT status, payload_json FROM project_bindings
                WHERE project_id = ? ORDER BY entity_id LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            if row is None:
                row = self._connect().execute(
                    """
                    SELECT status, payload_json FROM legacy_project_bindings
                    WHERE project_id = ? ORDER BY entity_id LIMIT 1
                    """,
                    (project_id,),
                ).fetchone()
        if row is None:
            raise KeyError(f"legacy binding not found: {project_id}")
        payload = json.loads(str(row["payload_json"]))
        payload["status"] = str(row["status"])
        return payload

    def resolve_legacy_binding(
        self,
        project_id: str,
        workspace_id: str,
        absolute_path: str,
    ) -> ProjectBinding:
        with self.transaction():
            self.get(Workspace, workspace_id)
            typed_row = self._connect().execute(
                """
                SELECT entity_id, revision, repository_id FROM project_bindings
                WHERE project_id = ? ORDER BY entity_id LIMIT 1
                """,
                (project_id,),
            ).fetchone()
            row = typed_row
            if typed_row is None:
                row = self._connect().execute(
                    """
                    SELECT entity_id, revision, repository_id FROM legacy_project_bindings
                    WHERE project_id = ? ORDER BY entity_id LIMIT 1
                    """,
                    (project_id,),
                ).fetchone()
            if row is None:
                raise KeyError(f"legacy binding not found: {project_id}")
            binding = ProjectBinding(
                workspace_id=workspace_id,
                project_id=project_id,
                repository_id=str(row["repository_id"]),
                absolute_path=absolute_path,
                binding_id=str(row["entity_id"]),
                revision=int(row["revision"]) + 1,
            )
            if typed_row is None:
                self._insert_snapshot(binding)
            elif not self._update_snapshot(
                binding,
                expected_revision=int(typed_row["revision"]),
                fencing_token=None,
            ):
                raise SnapshotConflict(f"legacy binding changed concurrently: {project_id}")
            self._connect().execute(
                "UPDATE legacy_project_bindings SET status = 'bound' WHERE project_id = ?",
                (project_id,),
            )
            return binding

    def iter_export_records(self) -> Iterator[dict[str, Any]]:
        """Yield portable projections without daemon credentials or machine paths."""

        with self._export_reader() as connection:
            for entity_type, spec in _ENTITY_SPECS.items():
                rows = connection.execute(
                    f"SELECT entity_id, revision, payload_json FROM {spec.table} ORDER BY entity_id"
                )
                for row in rows:
                    yield {
                        "schema_version": CURRENT_SCHEMA_VERSION,
                        "record_kind": "snapshot",
                        "entity_type": entity_type.__name__,
                        "entity_id": str(row["entity_id"]),
                        "revision": row["revision"],
                        "payload": _portable_value(json.loads(str(row["payload_json"]))),
                    }
            rows = connection.execute(
                "SELECT sequence, payload_json FROM events ORDER BY sequence"
            )
            for row in rows:
                yield {
                    "schema_version": CURRENT_SCHEMA_VERSION,
                    "record_kind": "event",
                    "sequence": int(row["sequence"]),
                    "payload": _portable_value(json.loads(str(row["payload_json"]))),
                }

    @contextmanager
    def _write_scope(self) -> Iterator[None]:
        if int(getattr(self._transaction_state, "depth", 0)):
            yield
            return
        with self.transaction():
            yield

    def _insert_snapshot(
        self,
        snapshot: Snapshot,
        *,
        fencing_token: int | None = None,
    ) -> None:
        values = _projection_values(snapshot, fencing_token=fencing_token)
        columns = tuple(values)
        placeholders = ", ".join("?" for _ in columns)
        self._connect().execute(
            f"INSERT INTO {_ENTITY_SPECS[type(snapshot)].table} ({', '.join(columns)}) "
            f"VALUES ({placeholders})",
            tuple(values[column] for column in columns),
        )

    def _update_snapshot(
        self,
        snapshot: Snapshot,
        *,
        expected_revision: int,
        fencing_token: int | None,
        extra_where: str | None = None,
        extra_parameters: tuple[Any, ...] = (),
    ) -> bool:
        if expected_revision < 0:
            raise ValueError("expected_revision must be non-negative")
        actual_revision = getattr(snapshot, "revision", None)
        if actual_revision != expected_revision + 1:
            raise ValueError(
                "snapshot revision must equal expected_revision + 1"
            )
        values = _projection_values(snapshot, fencing_token=fencing_token)
        entity_id = values.pop("entity_id")
        assignments = ", ".join(f"{column} = ?" for column in values)
        where = "entity_id = ? AND revision = ?"
        if extra_where:
            where += f" AND {extra_where}"
        cursor = self._connect().execute(
            f"UPDATE {_ENTITY_SPECS[type(snapshot)].table} SET {assignments} WHERE {where}",
            tuple(values.values()) + (entity_id, expected_revision) + extra_parameters,
        )
        return cursor.rowcount == 1

    def _assert_fencing_token(self, fencing_token: int | None) -> None:
        row = self._connect().execute(
            "SELECT fencing_token FROM daemon_instances WHERE active = 1"
        ).fetchone()
        if row is None or fencing_token is None or int(row["fencing_token"]) != fencing_token:
            raise FencingConflict("daemon fencing token is stale or inactive")

    def _restore_result(self, result_type: str, result_json: str) -> Snapshot:
        entity_type = _TYPE_BY_NAME.get(result_type)
        if entity_type is None:
            raise RuntimeError(f"unknown stored idempotent result type: {result_type}")
        return _snapshot_from_json(entity_type, result_json)

    def _require_supported(self, snapshot: Snapshot, *, allow_event: bool = False) -> None:
        supported = type(snapshot) in _ENTITY_SPECS or (allow_event and isinstance(snapshot, Event))
        if not supported:
            raise TypeError(f"unsupported control-plane snapshot: {type(snapshot).__name__}")

    @staticmethod
    def _reject_generic_lease(snapshot: Snapshot) -> None:
        if isinstance(snapshot, Lease):
            raise TypeError(
                "lease lifecycle must use acquire_lease, renew_lease, or release_lease"
            )

    def _spec_for(self, entity_type: type[SnapshotT]) -> _EntitySpec:
        try:
            return _ENTITY_SPECS[entity_type]
        except KeyError as exc:
            raise TypeError(f"unsupported control-plane entity type: {entity_type!r}") from exc

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            connection = sqlite3.connect(
                self.db_path,
                check_same_thread=False,
                isolation_level=None,
                timeout=self.busy_timeout_ms / 1_000,
            )
            try:
                connection.row_factory = sqlite3.Row
                configure_connection(connection, busy_timeout_ms=self.busy_timeout_ms)
            except sqlite3.OperationalError as exc:
                connection.close()
                self._raise_operational(exc)
            except BaseException:
                connection.close()
                raise
            self._connection = connection
        return self._connection

    @contextmanager
    def _export_reader(self) -> Iterator[sqlite3.Connection]:
        if str(self.db_path) == ":memory:":
            with self._lock:
                yield self._connect()
            return
        connection = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            isolation_level=None,
            timeout=self.busy_timeout_ms / 1_000,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            if connection.in_transaction:
                connection.rollback()
            connection.close()

    @staticmethod
    def _rollback_savepoint(connection: sqlite3.Connection, savepoint: str) -> None:
        connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        connection.execute(f"RELEASE SAVEPOINT {savepoint}")

    @staticmethod
    def _raise_operational(exc: sqlite3.OperationalError) -> None:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise StoreBusy(str(exc)) from exc
        raise exc


__all__ = [
    "FencingConflict",
    "IdempotentCommandInProgress",
    "IdempotencyConflict",
    "LeaseConflict",
    "SnapshotConflict",
    "SQLiteControlPlaneStore",
    "StoreBusy",
]

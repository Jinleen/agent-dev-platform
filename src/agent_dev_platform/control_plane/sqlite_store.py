"""SQLite adapter for the durable local control-plane store."""

from __future__ import annotations

import json
import sqlite3
import types
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass
from datetime import datetime
from enum import StrEnum
from functools import cache
from pathlib import Path
from threading import RLock, local
from typing import Any, TypeVar, Union, cast, get_args, get_origin, get_type_hints

from .migrations import CURRENT_SCHEMA_VERSION, apply_migrations, configure_connection
from .models import (
    ApprovalGrant,
    ApprovalRequest,
    Artifact,
    Attempt,
    Checkout,
    ContextBundle,
    Event,
    Handoff,
    InstructionManifest,
    Lease,
    LeaseStatus,
    Project,
    ProjectBinding,
    Repository,
    Run,
    Snapshot,
    TaskContract,
    WorkItem,
    Workspace,
    utc_now,
)


SnapshotT = TypeVar("SnapshotT", bound=Snapshot)


class StoreBusy(RuntimeError):
    """SQLite could not acquire its lock within the configured timeout."""


class IdempotencyConflict(RuntimeError):
    """An idempotency key was reused with a different payload."""


class LeaseConflict(RuntimeError):
    """A lease claim or heartbeat lost a concurrency race."""


class FencingConflict(RuntimeError):
    """A write came from a daemon instance that is no longer authoritative."""


class SnapshotConflict(RuntimeError):
    """A snapshot create collided with an existing stable identity."""


@dataclass(frozen=True)
class _EntitySpec:
    table: str
    id_attribute: str


_ENTITY_SPECS: dict[type[Snapshot], _EntitySpec] = {
    Workspace: _EntitySpec("workspaces", "workspace_id"),
    Repository: _EntitySpec("repositories", "repository_id"),
    Project: _EntitySpec("projects", "project_id"),
    ProjectBinding: _EntitySpec("project_bindings", "binding_id"),
    Checkout: _EntitySpec("checkouts", "checkout_id"),
    Run: _EntitySpec("runs", "run_id"),
    TaskContract: _EntitySpec("task_contracts", "contract_id"),
    WorkItem: _EntitySpec("work_items", "work_item_id"),
    InstructionManifest: _EntitySpec("instruction_manifests", "manifest_id"),
    ContextBundle: _EntitySpec("context_bundles", "bundle_id"),
    Attempt: _EntitySpec("attempts", "attempt_id"),
    Lease: _EntitySpec("leases", "lease_id"),
    Artifact: _EntitySpec("artifacts", "artifact_id"),
    Handoff: _EntitySpec("handoffs", "handoff_id"),
    ApprovalRequest: _EntitySpec("approval_requests", "request_id"),
    ApprovalGrant: _EntitySpec("approval_grants", "grant_id"),
}
_TYPE_BY_NAME: dict[str, type[Snapshot]] = {
    entity_type.__name__: entity_type for entity_type in _ENTITY_SPECS
}
_TYPE_BY_NAME[Event.__name__] = Event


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


class SQLiteControlPlaneStore:
    """Normalized projections plus append-only events in one SQLite database."""

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 5_000) -> None:
        self.db_path = db_path
        self.busy_timeout_ms = max(1, int(busy_timeout_ms))
        self._connection: sqlite3.Connection | None = None
        self._lock = RLock()
        self._transaction_state = local()

    def initialize(self) -> None:
        with self._lock:
            connection = self._connect()
            try:
                apply_migrations(connection)
                connection.commit()
            except sqlite3.OperationalError as exc:
                if connection.in_transaction:
                    connection.rollback()
                self._raise_operational(exc)

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def schema_diagnostics(self) -> dict[str, Any]:
        with self._lock:
            connection = self._connect()
            tables = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
                )
            ]
            indexes = [
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' ORDER BY name"
                )
            ]
            version_row = connection.execute(
                "SELECT COALESCE(MAX(version), 0), COUNT(*) FROM schema_migrations"
            ).fetchone()
            return {
                "schema_version": int(version_row[0]),
                "migration_count": int(version_row[1]),
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "tables": tables,
                "indexes": indexes,
                "journal_mode": str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "foreign_keys": int(connection.execute("PRAGMA foreign_keys").fetchone()[0]),
                "busy_timeout": int(connection.execute("PRAGMA busy_timeout").fetchone()[0]),
            }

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
        with self._lock:
            rows = self._connect().execute(
                f"SELECT payload_json FROM {spec.table} ORDER BY entity_id"
            ).fetchall()
        snapshots = [
            _snapshot_from_json(entity_type, str(row["payload_json"])) for row in rows
        ]
        if filters:
            snapshots = [
                snapshot
                for snapshot in snapshots
                if all(getattr(snapshot, key, object()) == value for key, value in filters.items())
            ]
        return snapshots

    def compare_and_set(
        self,
        entity_type: type[SnapshotT],
        entity_id: str,
        expected_revision: int,
        snapshot: SnapshotT,
    ) -> bool:
        if type(snapshot) is not entity_type:
            raise TypeError("snapshot type does not match entity_type")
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

    def execute_idempotent(
        self,
        command_id: str,
        payload_digest: str,
        operation: Callable[[], SnapshotT],
    ) -> SnapshotT:
        if not command_id or not payload_digest:
            raise ValueError("command_id and payload_digest are required")
        with self.transaction():
            row = self._connect().execute(
                "SELECT payload_digest, result_type, result_json "
                "FROM idempotent_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is not None:
                if str(row["payload_digest"]) != payload_digest:
                    raise IdempotencyConflict(
                        f"idempotency key has a different payload: {command_id}"
                    )
                return cast(
                    SnapshotT,
                    self._restore_result(str(row["result_type"]), str(row["result_json"])),
                )

            result = operation()
            if not isinstance(result, Snapshot):
                raise TypeError("idempotent operation must return a Snapshot")
            self._require_supported(result, allow_event=True)
            self._connect().execute(
                """
                INSERT INTO idempotent_commands
                    (command_id, payload_digest, result_type, result_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    command_id,
                    payload_digest,
                    type(result).__name__,
                    _snapshot_json(result),
                    utc_now().isoformat(),
                ),
            )
            return result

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
        values = self._projection_values(snapshot, fencing_token=fencing_token)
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
        values = self._projection_values(snapshot, fencing_token=fencing_token)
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

    def _projection_values(
        self,
        snapshot: Snapshot,
        *,
        fencing_token: int | None,
    ) -> dict[str, Any]:
        spec = _ENTITY_SPECS[type(snapshot)]
        values: dict[str, Any] = {
            "entity_id": getattr(snapshot, spec.id_attribute),
            "revision": getattr(snapshot, "revision", 0),
            "payload_json": _snapshot_json(snapshot),
        }
        if isinstance(snapshot, Project):
            values["repository_id"] = snapshot.repository_id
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
            values.update(
                work_item_id=snapshot.work_item_id,
                status=snapshot.status.value,
            )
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


def _snapshot_json(snapshot: Snapshot) -> str:
    return json.dumps(snapshot.to_dict(), sort_keys=True, separators=(",", ":"))


def _snapshot_from_json(entity_type: type[SnapshotT], raw_payload: str) -> SnapshotT:
    payload = json.loads(raw_payload)
    return _decode_dataclass(entity_type, payload)


def _decode_dataclass(entity_type: type[SnapshotT], payload: Mapping[str, Any]) -> SnapshotT:
    hints = _type_hints(entity_type)
    kwargs = {
        item.name: _decode_value(payload[item.name], hints.get(item.name, item.type))
        for item in fields(entity_type)
        if item.name in payload
    }
    return entity_type(**kwargs)


@cache
def _type_hints(entity_type: type[Snapshot]) -> dict[str, Any]:
    return get_type_hints(entity_type)


def _decode_value(value: Any, annotation: Any) -> Any:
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
                return _decode_dataclass(candidate, value)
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
        return _decode_dataclass(annotation, value)
    if origin is tuple:
        item_type = arguments[0] if arguments else Any
        return tuple(_decode_value(item, item_type) for item in value)
    if origin in (dict, Mapping):
        value_type = arguments[1] if len(arguments) > 1 else Any
        return {str(key): _decode_value(item, value_type) for key, item in value.items()}
    if origin is list:
        item_type = arguments[0] if arguments else Any
        return [_decode_value(item, item_type) for item in value]
    return value


def _portable_value(value: Any) -> Any:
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
            portable[str(key)] = _portable_value(item)
        return portable
    if isinstance(value, list):
        return [_portable_value(item) for item in value]
    if isinstance(value, str):
        is_windows_path = len(value) >= 3 and value[1] == ":" and value[2] in {"/", "\\"}
        if value.startswith(("/", "file://", "~/", "\\\\")) or is_windows_path:
            return None
    return value


__all__ = [
    "FencingConflict",
    "IdempotencyConflict",
    "LeaseConflict",
    "SnapshotConflict",
    "SQLiteControlPlaneStore",
    "StoreBusy",
]

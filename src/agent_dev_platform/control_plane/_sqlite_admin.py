"""Lifecycle, diagnostics, checkpoint, and backup operations for SQLite."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from .migrations import CURRENT_SCHEMA_VERSION, apply_migrations


class SQLiteAdminMixin:
    """Administrative operations mixed into the public store facade."""

    def initialize(self) -> None:
        with self._lock:
            connection = self._connect()
            try:
                apply_migrations(connection)
                result = connection.execute("PRAGMA integrity_check").fetchone()
                if result is None or str(result[0]).lower() != "ok":
                    raise sqlite3.DatabaseError(
                        f"SQLite integrity_check failed: {result[0] if result else 'no result'}"
                    )
                connection.commit()
            except sqlite3.DatabaseError as exc:
                if connection.in_transaction:
                    connection.rollback()
                if isinstance(exc, sqlite3.OperationalError):
                    self._raise_operational(exc)
                raise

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
            quarantine_rows = connection.execute(
                """
                SELECT quarantine_reason, COUNT(*)
                FROM integration_result_quarantine
                GROUP BY quarantine_reason
                ORDER BY quarantine_reason
                """
            ).fetchall()
            quarantine_count = sum(int(row[1]) for row in quarantine_rows)
            migration_quarantine = {}
            if quarantine_count:
                migration_quarantine["integration_results"] = {
                    "count": quarantine_count,
                    "reason_counts": {str(row[0]): int(row[1]) for row in quarantine_rows},
                    "sample_entity_ids": [
                        str(row[0])
                        for row in connection.execute(
                            "SELECT entity_id FROM integration_result_quarantine "
                            "ORDER BY entity_id LIMIT 10"
                        )
                    ],
                }
            projection_gaps: dict[str, dict[str, Any]] = {}
            if "checkouts" in tables and "work_item_id" in {
                str(row[1]) for row in connection.execute("PRAGMA table_info(checkouts)")
            }:
                checkout_gap_where = """
                    NOT json_valid(payload_json)
                    OR (
                        work_item_id IS NULL
                        AND json_type(payload_json, '$.work_item_id') = 'text'
                    )
                """
                checkout_gap_count = int(connection.execute(
                    f"SELECT COUNT(*) FROM checkouts WHERE {checkout_gap_where}"
                ).fetchone()[0])
                if checkout_gap_count:
                    checkout_gap_rows = connection.execute(
                        f"SELECT entity_id FROM checkouts WHERE {checkout_gap_where} "
                        "ORDER BY entity_id LIMIT 10"
                    ).fetchall()
                    projection_gaps["checkouts"] = {
                        "count": checkout_gap_count,
                        "sample_entity_ids": [str(row[0]) for row in checkout_gap_rows],
                    }
            if "project_capsules" in tables and "capsule_digest" in {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(project_capsules)")
            }:
                capsule_gap_count = int(connection.execute(
                    "SELECT COUNT(*) FROM project_capsules WHERE capsule_digest IS NULL"
                ).fetchone()[0])
                if capsule_gap_count:
                    capsule_gap_rows = connection.execute(
                        "SELECT entity_id FROM project_capsules "
                        "WHERE capsule_digest IS NULL ORDER BY entity_id LIMIT 10"
                    ).fetchall()
                    projection_gaps["project_capsules"] = {
                        "count": capsule_gap_count,
                        "sample_entity_ids": [str(row[0]) for row in capsule_gap_rows],
                    }
            return {
                "schema_version": int(version_row[0]),
                "migration_count": int(version_row[1]),
                "current_schema_version": CURRENT_SCHEMA_VERSION,
                "tables": tables,
                "indexes": indexes,
                "journal_mode": str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "foreign_keys": int(connection.execute("PRAGMA foreign_keys").fetchone()[0]),
                "busy_timeout": int(connection.execute("PRAGMA busy_timeout").fetchone()[0]),
                "synchronous": int(connection.execute("PRAGMA synchronous").fetchone()[0]),
                "integrity_check": str(connection.execute("PRAGMA integrity_check").fetchone()[0]).lower(),
                "wal_checkpoint": tuple(connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone() or ()),
                "migration_quarantine": migration_quarantine,
                "projection_gaps": projection_gaps,
            }

    def integrity_check(self, *, quick: bool = False) -> dict[str, Any]:
        """Return a structured, read-only SQLite integrity diagnostic."""
        with self._lock:
            connection = self._connect()
            pragma = "quick_check" if quick else "integrity_check"
            row = connection.execute(f"PRAGMA {pragma}").fetchone()
            value = str(row[0]).lower() if row else "no result"
            return {"ok": value == "ok", "check": pragma, "result": value}

    def checkpoint(self, *, mode: str = "PASSIVE") -> tuple[Any, ...]:
        """Flush/inspect WAL frames without closing the live store."""
        if mode.upper() not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError("unsupported SQLite checkpoint mode")
        with self._lock:
            row = self._connect().execute(f"PRAGMA wal_checkpoint({mode.upper()})").fetchone()
            return tuple(row or ())

    def backup_to(self, destination: str | Path) -> dict[str, Any]:
        """Create a consistent SQLite backup and validate the backup pages."""
        target = Path(destination).expanduser().resolve(strict=False)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}-{id(self)}")
        try:
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            with self._lock:
                source = self._connect()
                backup = sqlite3.connect(str(temporary))
                try:
                    source.backup(backup)
                    backup.commit()
                    row = backup.execute("PRAGMA integrity_check").fetchone()
                    if row is None or str(row[0]).lower() != "ok":
                        raise sqlite3.DatabaseError("backup integrity_check failed")
                finally:
                    backup.close()
                temporary_fd = os.open(temporary, os.O_RDONLY)
                try:
                    os.fsync(temporary_fd)
                finally:
                    os.close(temporary_fd)
            os.replace(temporary, target)
            target.chmod(0o600)
            target_fd = os.open(target, os.O_RDONLY)
            try:
                os.fsync(target_fd)
            finally:
                os.close(target_fd)
            directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
            return {
                "path": str(target),
                "integrity_check": "ok",
                "size_bytes": target.stat().st_size,
            }
        finally:
            temporary.unlink(missing_ok=True)

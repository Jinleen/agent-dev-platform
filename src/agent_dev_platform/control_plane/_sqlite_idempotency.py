"""Idempotent command execution for the SQLite control-plane store."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any, TypeVar, cast

from ._sqlite_codec import snapshot_json
from ._sqlite_errors import IdempotencyConflict, IdempotentCommandInProgress
from .models import Snapshot, utc_now


SnapshotT = TypeVar("SnapshotT", bound=Snapshot)


class SQLiteIdempotencyMixin:
    """Snapshot and JSON idempotency operations mixed into the store facade."""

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
                    snapshot_json(result),
                    utc_now().isoformat(),
                ),
            )
            return result

    def execute_idempotent_value(
        self,
        command_id: str,
        payload_digest: str,
        operation: Callable[[], Any],
    ) -> Any:
        """Persist and replay a JSON-compatible command result."""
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
                if str(row["result_type"]) != "JsonValue":
                    return self._restore_result(str(row["result_type"]), str(row["result_json"]))
                return json.loads(str(row["result_json"]))
            result = operation()
            encoded = json.dumps(
                result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            self._connect().execute(
                "INSERT INTO idempotent_commands "
                "(command_id, payload_digest, result_type, result_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (command_id, payload_digest, "JsonValue", encoded, utc_now().isoformat()),
            )
            return result

    def execute_staged_idempotent_value(
        self,
        command_id: str,
        payload_digest: str,
        intent: Mapping[str, Any],
        operation: Callable[[], Any],
    ) -> Any:
        """Reserve a command, run external work unlocked, then publish its result."""
        if not command_id or not payload_digest:
            raise ValueError("command_id and payload_digest are required")
        encoded_intent = json.dumps(
            dict(intent), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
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
                if str(row["result_type"]) == "PendingJsonValue":
                    raise IdempotentCommandInProgress(
                        command_id, json.loads(str(row["result_json"]))
                    )
                if str(row["result_type"]) != "JsonValue":
                    return self._restore_result(
                        str(row["result_type"]), str(row["result_json"])
                    )
                return json.loads(str(row["result_json"]))
            self._connect().execute(
                "INSERT INTO idempotent_commands "
                "(command_id, payload_digest, result_type, result_json, created_at) "
                "VALUES (?, ?, 'PendingJsonValue', ?, ?)",
                (command_id, payload_digest, encoded_intent, utc_now().isoformat()),
            )

        result = operation()
        return self.complete_staged_idempotent_value(command_id, payload_digest, result)

    def complete_staged_idempotent_value(
        self, command_id: str, payload_digest: str, result: Any
    ) -> Any:
        """CAS a staged command to a completed JSON result, or replay the winner."""
        encoded_result = json.dumps(
            result, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        with self.transaction():
            row = self._connect().execute(
                "SELECT payload_digest, result_type, result_json "
                "FROM idempotent_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None or str(row["payload_digest"]) != payload_digest:
                raise IdempotencyConflict(
                    f"idempotent command changed before completion: {command_id}"
                )
            if str(row["result_type"]) == "JsonValue":
                return json.loads(str(row["result_json"]))
            if str(row["result_type"]) != "PendingJsonValue":
                raise IdempotencyConflict(
                    f"idempotent command has an incompatible result: {command_id}"
                )
            self._connect().execute(
                "UPDATE idempotent_commands SET result_type = 'JsonValue', result_json = ? "
                "WHERE command_id = ? AND payload_digest = ? "
                "AND result_type = 'PendingJsonValue'",
                (encoded_result, command_id, payload_digest),
            )
        return result

    def fail_staged_idempotent_value(
        self, command_id: str, payload_digest: str
    ) -> None:
        """Atomically release a confirmed failure so the same key can retry safely."""
        with self.transaction():
            row = self._connect().execute(
                "SELECT payload_digest, result_type FROM idempotent_commands "
                "WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None or str(row["payload_digest"]) != payload_digest:
                raise IdempotencyConflict(
                    f"idempotent command changed before failure: {command_id}"
                )
            if str(row["result_type"]) != "PendingJsonValue":
                return
            self._connect().execute(
                "DELETE FROM idempotent_commands WHERE command_id = ? "
                "AND payload_digest = ? AND result_type = 'PendingJsonValue'",
                (command_id, payload_digest),
            )

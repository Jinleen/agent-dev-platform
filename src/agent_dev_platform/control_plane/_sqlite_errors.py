"""Public error types shared by SQLite control-plane store components."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class StoreBusy(RuntimeError):
    """SQLite could not acquire its lock within the configured timeout."""


class IdempotencyConflict(RuntimeError):
    """An idempotency key was reused with a different payload."""


class IdempotentCommandInProgress(RuntimeError):
    """A staged command was reserved but has not published a result."""

    def __init__(self, command_id: str, intent: Mapping[str, Any]) -> None:
        super().__init__(f"idempotent command is still in progress: {command_id}")
        self.command_id = command_id
        self.intent = dict(intent)


class LeaseConflict(RuntimeError):
    """A lease claim or heartbeat lost a concurrency race."""


class FencingConflict(RuntimeError):
    """A write came from a daemon instance that is no longer authoritative."""


class SnapshotConflict(RuntimeError):
    """A snapshot create collided with an existing stable identity."""

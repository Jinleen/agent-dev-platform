import unittest
from datetime import datetime, timezone
from typing import Any

from agent_dev_platform.control_plane.models import Artifact, Event
from agent_dev_platform.control_plane.ports import (
    Artifact as ArtifactPort,
    Clock,
    Git,
    ProcessIdentity,
    ProtectedAction,
    WorkerControl,
)
from agent_dev_platform.control_plane.store import ControlPlaneStore


class FakeClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FakeWorker:
    def start(self, **kwargs: Any) -> str:
        return "attempt_1"

    def interrupt(self, attempt_id: str) -> None:
        return None

    def stop(self, attempt_id: str) -> None:
        return None


class FakeProcess:
    pid = 1

    def is_alive(self) -> bool:
        return True


class FakeGit:
    def current_sha(self, path: str) -> str:
        return "sha"

    def create_checkout(self, checkout: Any) -> None:
        return None

    def remove_checkout(self, checkout: Any) -> None:
        return None


class FakeArtifact:
    def put(self, artifact: Artifact, content: bytes) -> Artifact:
        return artifact

    def get(self, artifact: Artifact) -> bytes:
        return b""


class FakeProtectedAction:
    def authorize(self, **kwargs: Any) -> bool:
        return True


class FakeStore:
    def transaction(self) -> Any:
        return self

    def __enter__(self) -> "FakeStore":
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def commit(self) -> None:
        return None

    def rollback(self) -> None:
        return None

    def get(self, entity_type: type[Any], entity_id: str) -> Any:
        return None

    def query(self, entity_type: type[Any], *, filters: Any = None) -> list[Any]:
        return []

    def compare_and_set(self, entity_type: type[Any], entity_id: str, expected_revision: int, snapshot: Any) -> bool:
        return True

    def execute_idempotent(self, command_id: str, payload_digest: str, operation: Any) -> Any:
        return operation()

    def append_event(self, event: Event) -> Event:
        return event

    def acquire_lease(
        self,
        lease: Any,
        *,
        expected_revision: int | None = None,
        fencing_token: int,
    ) -> Any:
        return lease

    def renew_lease(
        self,
        lease: Any,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Any:
        return lease

    def release_lease(
        self,
        lease: Any,
        *,
        expected_revision: int,
        fencing_token: int,
    ) -> Any:
        return lease


class ControlPlanePortTests(unittest.TestCase):
    def test_fake_adapters_satisfy_runtime_protocols(self) -> None:
        self.assertIsInstance(FakeClock(), Clock)
        self.assertIsInstance(FakeWorker(), WorkerControl)
        self.assertIsInstance(FakeProcess(), ProcessIdentity)
        self.assertIsInstance(FakeGit(), Git)
        self.assertIsInstance(FakeArtifact(), ArtifactPort)
        self.assertIsInstance(FakeProtectedAction(), ProtectedAction)
        self.assertIsInstance(FakeStore(), ControlPlaneStore)

    def test_control_plane_ports_do_not_import_outer_implementation_modules(self) -> None:
        import agent_dev_platform.control_plane as control_plane

        names = set(control_plane.__dict__)
        self.assertFalse(any(name in names for name in ("workspace", "execution", "interfaces", "sqlite")))


if __name__ == "__main__":
    unittest.main()

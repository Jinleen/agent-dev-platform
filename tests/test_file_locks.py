import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.workspace.artifacts import ArtifactLockTimeout, ArtifactStore
from agent_dev_platform.workspace.locks import FileLockTimeout, bounded_flock


class FileLockTests(unittest.TestCase):
    def test_bounded_flock_times_out_instead_of_waiting_forever(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lock"
            first = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            second = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with bounded_flock(first, timeout_seconds=1, resource=str(path)):
                    with self.assertRaises(FileLockTimeout):
                        with bounded_flock(second, timeout_seconds=0.05, resource=str(path), poll_seconds=0.005):
                            pass
            finally:
                os.close(first)
                os.close(second)

    def test_artifact_digest_lock_maps_timeout_to_structured_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = ArtifactStore(root / "artifacts", object(), lock_timeout_seconds=0.05)
            digest = hashlib.sha256(b"content").hexdigest()
            lock_path = root / "artifacts" / "locks" / digest
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            first = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                with bounded_flock(first, timeout_seconds=1, resource=str(lock_path)):
                    with self.assertRaises(ArtifactLockTimeout):
                        with store.digest_lock(digest):
                            pass
            finally:
                os.close(first)


if __name__ == "__main__":
    unittest.main()

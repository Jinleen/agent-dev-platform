import hashlib
import threading
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.control_plane.models import Artifact
from agent_dev_platform.control_plane.sqlite_store import FencingConflict, SQLiteControlPlaneStore
from agent_dev_platform.workspace.artifacts import ArtifactIntegrityError, ArtifactStore


class ArtifactStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        root = Path(self.temp_dir.name)
        self.store = SQLiteControlPlaneStore(root / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.artifacts = ArtifactStore(root / "artifacts", self.store)

    def test_content_addressed_artifacts_are_immutable_and_traceable(self) -> None:
        content = b"patch bytes\x00\xff"
        first = self.artifacts.put_bytes(
            kind="patch",
            content=content,
            media_type="application/octet-stream",
            producer_attempt_id="attempt_1",
            base_sha="base_1",
        )
        second = self.artifacts.put_bytes(
            kind="patch",
            content=content,
            media_type="application/octet-stream",
            producer_attempt_id="attempt_2",
            base_sha="base_1",
        )

        self.assertNotEqual(first.artifact_id, second.artifact_id)
        self.assertEqual(first.hash, hashlib.sha256(content).hexdigest())
        self.assertEqual(self.artifacts.get(first), content)
        self.assertEqual(first.producer_attempt_id, "attempt_1")
        self.assertEqual(
            {item.producer_attempt_id for item in self.store.query(Artifact)},
            {"attempt_1", "attempt_2"},
        )

        path = self.artifacts.path_for(first)
        path.write_bytes(b"tampered")
        with self.assertRaises(ArtifactIntegrityError):
            self.artifacts.get(first)

    def test_store_failure_keeps_unregistered_content_for_explicit_gc(self) -> None:
        class FailingStore:
            def save(self, snapshot):
                raise RuntimeError("injected store failure")

            def query(self, entity_type, *, filters=None):
                return []

        failing = ArtifactStore(Path(self.temp_dir.name) / "failed", FailingStore())
        with self.assertRaisesRegex(RuntimeError, "injected"):
            failing.put_bytes(kind="report", content=b"report")
        digest = hashlib.sha256(b"report").hexdigest()
        published = Path(self.temp_dir.name) / "failed" / "sha256" / digest
        self.assertEqual(published.read_bytes(), b"report")
        self.assertEqual(failing.reclaim_unreferenced(), 1)
        self.assertFalse(published.exists())

    def test_gc_is_conservative_without_metadata_query_api(self) -> None:
        class SaveOnlyStore:
            def save(self, snapshot):
                return snapshot

        root = Path(self.temp_dir.name) / "no-query"
        artifacts = ArtifactStore(root, SaveOnlyStore())
        content = b"unknown-metadata-state"
        digest = hashlib.sha256(content).hexdigest()
        published = root / "sha256" / digest
        published.parent.mkdir(parents=True, exist_ok=True)
        published.write_bytes(content)

        self.assertEqual(artifacts.reclaim_unreferenced(), 0)
        self.assertTrue(published.exists())

    def test_metadata_failure_cannot_delete_concurrent_success(self) -> None:
        content = b"shared-after-metadata-failure"
        failing_save_entered = threading.Event()
        release_failing_save = threading.Event()
        successful_save_entered = threading.Event()
        successful_save_finished = threading.Event()

        class FailingStore:
            def __init__(self, store):
                self.store = store

            def query(self, entity_type, *, filters=None):
                return self.store.query(entity_type, filters=filters)

            def save(self, snapshot):
                failing_save_entered.set()
                if not release_failing_save.wait(timeout=5):
                    raise AssertionError("test did not release failing writer")
                raise RuntimeError("injected metadata failure")

        class SuccessfulStore:
            def save(self, snapshot):
                successful_save_entered.set()
                result = self.store.save(snapshot)
                successful_save_finished.set()
                return result

            def __init__(self, store):
                self.store = store

        root = Path(self.temp_dir.name) / "shared-failure"
        failing = ArtifactStore(root, FailingStore(self.store))
        successful = ArtifactStore(root, SuccessfulStore(self.store))
        errors = []

        def publish_failing() -> None:
            try:
                failing.put_bytes(kind="report", content=content, producer_attempt_id="loser")
            except Exception as exc:
                errors.append(exc)

        failing_thread = threading.Thread(target=publish_failing)
        failing_thread.start()
        self.assertTrue(failing_save_entered.wait(timeout=5))
        winner_result = []

        def publish_successful() -> None:
            winner_result.append(successful.put_bytes(kind="report", content=content, producer_attempt_id="winner"))

        successful_thread = threading.Thread(target=publish_successful)
        successful_thread.start()
        # With the per-digest lock, the successful writer waits until the
        # failing writer has released the lock. Without it, it can register
        # metadata before the failing cleanup and expose the old race.
        successful_save_entered.wait(timeout=0.2)
        release_failing_save.set()
        failing_thread.join(timeout=5)
        successful_thread.join(timeout=5)
        self.assertFalse(failing_thread.is_alive())
        self.assertFalse(successful_thread.is_alive())
        self.assertEqual([str(error) for error in errors], ["injected metadata failure"])
        self.assertEqual(len(winner_result), 1)
        self.assertEqual(successful.get(winner_result[0]), content)

    def test_metadata_exception_after_commit_keeps_registered_content(self) -> None:
        content = b"metadata-committed-before-error"

        class CommitThenRaiseStore:
            def __init__(self, store):
                self.store = store

            def save(self, snapshot):
                result = self.store.save(snapshot)
                raise RuntimeError("injected post-commit error")

            def query(self, entity_type, *, filters=None):
                return self.store.query(entity_type, filters=filters)

        failing = ArtifactStore(
            Path(self.temp_dir.name) / "post-commit",
            CommitThenRaiseStore(self.store),
        )
        with self.assertRaisesRegex(RuntimeError, "post-commit"):
            failing.put_bytes(kind="report", content=content, producer_attempt_id="committed")
        digest = hashlib.sha256(content).hexdigest()
        published = Path(self.temp_dir.name) / "post-commit" / "sha256" / digest
        self.assertEqual(published.read_bytes(), content)

    def test_gc_skips_tampered_and_registered_content(self) -> None:
        registered = self.artifacts.put_bytes(kind="report", content=b"registered")
        orphan_content = b"orphan"
        orphan_digest = hashlib.sha256(orphan_content).hexdigest()
        orphan = Path(self.temp_dir.name) / "artifacts" / "sha256" / orphan_digest
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(orphan_content)
        tampered_digest = hashlib.sha256(b"expected").hexdigest()
        tampered = orphan.parent / tampered_digest
        tampered.write_bytes(b"tampered")

        self.assertEqual(self.artifacts.reclaim_unreferenced(max_items=1), 1)
        self.assertFalse(orphan.exists())
        self.assertTrue(self.artifacts.path_for(registered).exists())
        self.assertTrue(tampered.exists())

    def test_artifact_metadata_survives_store_restart(self) -> None:
        content = b"restart-safe"
        artifact = self.artifacts.put_bytes(
            kind="report", content=content, producer_attempt_id="attempt_restart"
        )
        db_path = self.store.db_path
        root = self.artifacts.root
        self.store.close()
        reopened = SQLiteControlPlaneStore(db_path)
        reopened.initialize()
        self.addCleanup(reopened.close)
        restored = reopened.get(Artifact, artifact.artifact_id)
        self.assertEqual(restored, artifact)
        self.assertEqual(ArtifactStore(root, reopened).get(restored), content)

    def test_existing_hash_reuses_file_but_keeps_distinct_metadata(self) -> None:
        content = b"same-content"
        first = self.artifacts.put_bytes(kind="patch", content=content, producer_attempt_id="a1")
        path = self.artifacts.path_for(first)
        mtime = path.stat().st_mtime_ns
        second = self.artifacts.put_bytes(kind="patch", content=content, producer_attempt_id="a2")
        self.assertEqual(path, self.artifacts.path_for(second))
        self.assertEqual(path.stat().st_mtime_ns, mtime)
        self.assertEqual(second.producer_attempt_id, "a2")

    def test_rejects_hash_mismatch_when_putting_predeclared_artifact(self) -> None:
        artifact = Artifact(kind="patch", hash="wrong", uri="artifact://sha256/wrong")
        with self.assertRaises(ArtifactIntegrityError):
            self.artifacts.put(artifact, b"actual")

    def test_concurrent_same_digest_publish_keeps_shared_file(self) -> None:
        content = b"concurrent-content"

        class CoordinatedStore:
            def __init__(self, store):
                self.store = store
                self.calls = 0
                self.lock = threading.Lock()

            def save(self, snapshot):
                with self.lock:
                    self.calls += 1
                return self.store.save(snapshot)

        shared = CoordinatedStore(self.store)
        first = ArtifactStore(Path(self.temp_dir.name) / "concurrent", shared)
        second = ArtifactStore(Path(self.temp_dir.name) / "concurrent", shared)
        results = []
        errors = []

        def publish(client, attempt):
            try:
                results.append(client.put_bytes(kind="patch", content=content, producer_attempt_id=attempt))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=publish, args=(first, "a1")), threading.Thread(target=publish, args=(second, "a2"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(first.get(results[0]), content)
        self.assertEqual(second.get(results[1]), content)

    def test_register_uses_same_integrity_contract_as_publication(self) -> None:
        content = b"already published"
        artifact = Artifact(
            kind="patch", hash=hashlib.sha256(content).hexdigest(),
            uri=f"artifact://sha256/{hashlib.sha256(content).hexdigest()}",
            size_bytes=len(content), producer_attempt_id="attempt-register",
        )
        path = self.artifacts.path_for(artifact)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.assertEqual(self.artifacts.register(artifact), artifact)
        self.assertEqual(self.store.get(Artifact, artifact.artifact_id), artifact)
        path.write_bytes(b"tampered")
        with self.assertRaises(ArtifactIntegrityError):
            self.artifacts.register(Artifact(
                kind="patch", hash=artifact.hash, uri=artifact.uri,
                size_bytes=artifact.size_bytes, producer_attempt_id="attempt-2",
            ))

    def test_register_uses_durable_fencing_when_store_is_bound_to_daemon(self) -> None:
        token = self.store.activate_daemon("daemon", "epoch")
        artifacts = ArtifactStore(Path(self.temp_dir.name) / "fenced-register", self.store, fencing_token=token)
        content = b"fenced registration"
        digest = hashlib.sha256(content).hexdigest()
        artifact = Artifact(
            kind="patch", hash=digest, uri=f"artifact://sha256/{digest}",
            size_bytes=len(content), producer_attempt_id="attempt-fenced",
        )
        path = artifacts.path_for(artifact)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

        new_token = self.store.activate_daemon("new-daemon", "new-epoch")
        with self.assertRaises(FencingConflict):
            artifacts.register(artifact, fencing_token=token)
        self.assertEqual(self.store.query(Artifact), [])
        artifacts.fencing_token = new_token
        self.assertEqual(artifacts.register(artifact), artifact)


if __name__ == "__main__":
    unittest.main()

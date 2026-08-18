import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.plugin import validate_plugin_bundle
from agent_dev_platform.workspace.artifacts import ArtifactStore
from agent_dev_platform.workspace.audit import audit_resources
from agent_dev_platform.workspace.fs_guard import probe_filesystem
from agent_dev_platform.execution.experiments import (
    ExperimentValidationError,
    collect_benchmark_environment,
    environment_artifact_payload,
)


class RiskGovernanceTests(unittest.TestCase):
    def test_sqlite_integrity_backup_and_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            self.assertEqual(store.integrity_check(), {"ok": True, "check": "integrity_check", "result": "ok"})
            self.assertEqual(store.schema_diagnostics()["synchronous"], 2)  # FULL
            backup = store.backup_to(root / "backup.sqlite")
            self.assertEqual(backup["integrity_check"], "ok")
            self.assertTrue((root / "backup.sqlite").is_file())

    def test_sqlite_backup_remains_private_under_permissive_umask_and_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            target = root / "backup.sqlite"
            target.write_bytes(b"old")
            target.chmod(0o644)
            previous_umask = os.umask(0)
            try:
                store.backup_to(target)
            finally:
                os.umask(previous_umask)

            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)

    def test_sqlite_backup_fsyncs_file_and_directory_after_atomic_replace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            events: list[tuple[str, str]] = []
            real_fsync = os.fsync
            real_replace = os.replace

            def tracked_fsync(descriptor: int) -> None:
                events.append(("fsync", os.readlink(f"/proc/self/fd/{descriptor}")))
                real_fsync(descriptor)

            def tracked_replace(source: str | bytes | os.PathLike[str] | os.PathLike[bytes], destination: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> None:
                events.append(("replace", str(destination)))
                real_replace(source, destination)

            with (
                patch("agent_dev_platform.control_plane._sqlite_admin.os.fsync", side_effect=tracked_fsync),
                patch("agent_dev_platform.control_plane._sqlite_admin.os.replace", side_effect=tracked_replace),
            ):
                store.backup_to(root / "backup.sqlite")

            self.assertEqual([event[0] for event in events], ["fsync", "replace", "fsync", "fsync"])
            self.assertIn(".backup.sqlite.tmp-", events[0][1])
            self.assertEqual(events[1][1], str(root / "backup.sqlite"))
            self.assertEqual(events[2][1], str(root / "backup.sqlite"))
            self.assertEqual(events[3][1], str(root))

    def test_artifact_audit_reports_verified_orphan_without_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            artifacts = ArtifactStore(root / "artifacts", store)
            content = b"orphan"
            digest = hashlib.sha256(content).hexdigest()
            target = root / "artifacts" / "sha256" / digest
            target.parent.mkdir(parents=True)
            target.write_bytes(content)
            result = audit_resources(store=store, artifact_store=artifacts, checkout_root=root / "checkouts")
            self.assertEqual(result["counts"]["orphan_artifacts"], 1)
            self.assertTrue(target.exists())

    def test_plugin_and_benchmark_helpers_are_portable(self) -> None:
        result = validate_plugin_bundle(Path(__file__).parents[1])
        self.assertEqual(result["name"], "agent-dev-platform")
        environment = collect_benchmark_environment(dependency_lock_digest="abc")
        self.assertEqual(environment["dependency_lock_digest"], "abc")
        self.assertEqual(environment_artifact_payload(environment)[0:1], b"{")

    def test_benchmark_toolchain_uses_fixed_argv_and_rejects_code_execution(self) -> None:
        completed = subprocess.CompletedProcess(
            [sys.executable, "--version"], 0, "Python 3.14.0\n", ""
        )
        with patch(
            "agent_dev_platform.execution.experiments.subprocess.run",
            return_value=completed,
        ) as run:
            environment = collect_benchmark_environment(toolchain="python")

        self.assertEqual(environment["toolchain"], "Python 3.14.0")
        self.assertEqual(run.call_args.args[0], (sys.executable, "--version"))
        self.assertNotIn("shell", run.call_args.kwargs)
        for unsafe in ("python -c", "node -e", "/usr/bin/python"):
            with self.subTest(unsafe=unsafe):
                with self.assertRaisesRegex(
                    ExperimentValidationError, "unsupported benchmark toolchain"
                ):
                    collect_benchmark_environment(toolchain=unsafe)

    def test_filesystem_probe_reports_local_mount(self) -> None:
        probe = probe_filesystem(Path(__file__).parents[1])
        self.assertTrue(probe.local)
        self.assertTrue(probe.filesystem_type)


if __name__ == "__main__":
    unittest.main()

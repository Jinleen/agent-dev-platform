import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform import deployment
from agent_dev_platform.plugin import PluginBundleError, validate_plugin_bundle
from agent_dev_platform.deployment import (
    DeploymentError,
    InstallRecord,
    SCHEMA_VERSION,
    _DeploymentLock,
    _run as run_deploy_command,
    install as deploy_install,
)
from agent_dev_platform.config import Settings
from agent_dev_platform.control_plane.models import (
    Artifact, Attempt, AttemptStatus, Handoff, HandoffStatus,
    IntegrationResult, Project, ProjectBinding, Repository, Run, RunStatus,
    TaskContract, WorkItem, WorkItemStatus, Workspace,
)
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.approvals import ApprovalService
from agent_dev_platform.interfaces.daemon import Daemon
from agent_dev_platform.workspace.git import GitRepositoryInspector


from tests.deployment_test_support import DeploymentTestSupport

class DeploymentCoreTests(DeploymentTestSupport, unittest.TestCase):
    def test_install_rejects_world_writable_and_symlink_roots(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            writable = root / "writable"
            writable.mkdir(mode=0o777)
            writable.chmod(0o777)
            with self.assertRaisesRegex(DeploymentError, "group/world writable"):
                deploy_install(source, {**env, "AGENT_DEV_INSTALL_ROOT": str(writable)})

            target = root / "target"
            target.mkdir(mode=0o700)
            linked = root / "linked"
            linked.symlink_to(target, target_is_directory=True)
            with self.assertRaisesRegex(DeploymentError, "symlink"):
                deploy_install(source, {**env, "AGENT_DEV_INSTALL_ROOT": str(linked)})

            marker_root = root / "marker-root"
            marker_root.mkdir(mode=0o700)
            marker_target = root / "marker-target"
            marker_target.write_text("{}\n", encoding="utf-8")
            marker_target.chmod(0o600)
            (marker_root / ".agent-dev-platform-install").symlink_to(marker_target)
            with self.assertRaisesRegex(DeploymentError, "symlink"):
                deploy_install(
                    source, {**env, "AGENT_DEV_INSTALL_ROOT": str(marker_root)}
                )

    def test_deployment_command_timeout_is_bounded(self) -> None:
        with self.assertRaisesRegex(DeploymentError, "timed out"):
            run_deploy_command(
                (sys.executable, "-c", "import time; time.sleep(1)"),
                env=os.environ,
                timeout=0.01,
            )

    def test_deployment_command_nonzero_exit_is_confirmed_failure(self) -> None:
        with self.assertRaisesRegex(
            deployment.CommandFailed, r"Deployment command failed \(7\)"
        ):
            run_deploy_command(
                (sys.executable, "-c", "raise SystemExit(7)"),
                env=os.environ,
                timeout=1,
            )

    def test_deployment_lock_is_keyed_by_install_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp) / "install"
            install_root.mkdir(mode=0o700)
            with _DeploymentLock(install_root):
                with self.assertRaisesRegex(DeploymentError, "already running"):
                    with _DeploymentLock(install_root):
                        self.fail("the second lock must not be acquired")

    def test_install_loads_previous_record_while_holding_deployment_lock(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_root = root / "install"
            install_root.mkdir(mode=0o700)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
            }

            def assert_locked(_install_root: Path) -> None:
                with self.assertRaisesRegex(DeploymentError, "already running"):
                    with _DeploymentLock(install_root):
                        self.fail("install record must be loaded under the deployment lock")
                raise DeploymentError("stop after lock assertion")

            with patch.object(
                deployment, "_load_previous", side_effect=assert_locked
            ), self.assertRaisesRegex(DeploymentError, "stop after lock assertion"):
                deployment.install(source, env)

    def test_uninstall_loads_record_while_holding_deployment_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_root = root / "install"
            install_root.mkdir(mode=0o700)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
            }

            def assert_locked(_install_root: Path) -> None:
                with self.assertRaisesRegex(DeploymentError, "already running"):
                    with _DeploymentLock(install_root):
                        self.fail("uninstall record must be loaded under the lock")
                raise DeploymentError("stop after lock assertion")

            with patch.object(
                deployment, "_load_previous", side_effect=assert_locked
            ), self.assertRaisesRegex(DeploymentError, "stop after lock assertion"):
                deployment.uninstall(env)

    def test_load_previous_accepts_legacy_previous_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp)
            runtime = install_root / "runtimes" / "runtime-current"
            runtime.mkdir(parents=True)
            (install_root / "runtimes").chmod(0o700)
            runtime.chmod(0o700)
            record = InstallRecord(
                schema_version=SCHEMA_VERSION,
                installation_id="legacy-upgrade",
                version="0.1.0",
                install_root=str(install_root),
                data_dir=str(install_root / "data"),
                db_path=str(install_root / "data" / "state.sqlite"),
                endpoint_path=str(install_root / "data" / "endpoint.json"),
                codex_home=str(install_root / "codex-home"),
                runtime_path=str(runtime),
                previous_runtime_path=str(install_root / "venv"),
            )
            marker = install_root / ".agent-dev-platform-install"
            marker.write_text(json.dumps(record.__dict__) + "\n", encoding="utf-8")
            marker.chmod(0o600)

            loaded = deployment._load_previous(install_root)

            self.assertEqual(loaded, record)

    def test_reconcile_endpoint_removes_only_confirmed_stale_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint_path = Path(tmp) / "endpoint.json"
            endpoint_path.write_text(json.dumps({
                "host": "127.0.0.1",
                "port": 8080,
                "token_path": str(Path(tmp) / "token"),
                "instance_id": "stale",
                "epoch": "epoch",
                "pid": 99999999,
                "pid_start_time": "1",
            }), encoding="utf-8")
            endpoint_path.chmod(0o600)

            self.assertIsNone(deployment._reconcile_endpoint(endpoint_path))
            self.assertFalse(endpoint_path.exists())

    def test_reconcile_endpoint_fails_closed_without_process_identity_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            endpoint_path = Path(tmp) / "endpoint.json"
            endpoint_path.write_text(json.dumps({
                "host": "127.0.0.1",
                "port": 8080,
                "token_path": str(Path(tmp) / "token"),
                "instance_id": "unknown",
                "epoch": "epoch",
                "pid": 42,
                "pid_start_time": "1",
            }), encoding="utf-8")
            endpoint_path.chmod(0o600)
            with patch.object(
                deployment.platform, "system", return_value="Darwin"
            ), patch(
                "agent_dev_platform.interfaces.daemon.DaemonEndpoint.from_path",
                side_effect=ValueError("process identity unavailable"),
            ), self.assertRaisesRegex(
                DeploymentError, "Cannot reconcile daemon process identity"
            ):
                deployment._reconcile_endpoint(endpoint_path)

            self.assertTrue(endpoint_path.exists())

    def test_custom_path_rejects_non_sticky_world_writable_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            writable = Path(tmp)
            writable.chmod(0o777)
            target = writable / "install"

            with self.assertRaisesRegex(DeploymentError, "writable ancestor"):
                deployment._path(str(target))

    def test_failed_health_stops_unvalidated_daemon_before_rollback(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(root / "install"),
                "AGENT_DEV_DATA_DIR": str(root / "data"),
                "CODEX_HOME": str(root / "codex-home"),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            commands: list[tuple[str, ...]] = []

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                commands.append(tuple(command))
                if command[-1] == "health":
                    raise DeploymentError("health failed")
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(False, "/old-marketplace")
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ) as add_registration, patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(
                deployment, "_reconcile_endpoint", return_value=object()
            ):
                with self.assertRaisesRegex(DeploymentError, "health failed"):
                    deployment.install(source, env)

            lifecycle = [command[-1] for command in commands if command[-1] in {
                "daemon-start", "health", "daemon-stop"
            }]
            self.assertEqual(lifecycle, ["daemon-start", "health", "daemon-stop"])
            self.assertEqual(
                add_registration.call_args_list[-1].args[0], "/old-marketplace"
            )
            self.assertFalse(
                add_registration.call_args_list[-1].kwargs["install_plugin"]
            )
            self.assertFalse((root / "install" / ".agent-dev-platform-install").exists())

    def test_daemon_start_response_loss_stops_candidate_before_rollback(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DATA_DIR": str(root / "data"),
                "CODEX_HOME": str(root / "codex-home"),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            lifecycle: list[str] = []

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] in {"daemon-start", "daemon-stop"}:
                    lifecycle.append(command[-1])
                if command[-1] == "daemon-start":
                    raise DeploymentError("daemon start response lost")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(False, None)
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(
                deployment, "_reconcile_endpoint", return_value=object()
            ):
                with self.assertRaisesRegex(
                    DeploymentError, "daemon start response lost"
                ):
                    deployment.install(source, env)

            self.assertEqual(lifecycle, ["daemon-start", "daemon-stop"])
            self.assertFalse((install_root / ".agent-dev-platform-install").exists())

    def test_uncertain_daemon_start_preserves_candidate_runtime(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DATA_DIR": str(root / "data"),
                "CODEX_HOME": str(root / "codex-home"),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] == "daemon-start":
                    raise DeploymentError("daemon start response lost")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(False, None)
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(
                deployment, "_reconcile_endpoint", return_value=None
            ):
                with self.assertRaisesRegex(
                    DeploymentError, "start outcome is uncertain"
                ):
                    deployment.install(source, env)

            record = InstallRecord.from_path(
                install_root / ".agent-dev-platform-install"
            )
            self.assertTrue(Path(record.runtime_path).is_dir())
            self.assertTrue(tuple(install_root.glob(".rollback-*")))

    def test_confirmed_daemon_start_failure_rolls_back_and_restarts_old_daemon(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            for directory in (
                install_root / "bin",
                install_root / "runtime-scripts",
                install_root / "venv",
            ):
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o700)
            install_root.chmod(0o700)
            wrapper = install_root / "bin" / "agent-dev"
            wrapper.write_text("old-wrapper\n", encoding="utf-8")
            wrapper.chmod(0o700)
            old_script = install_root / "runtime-scripts" / "run_unit_tests.sh"
            old_script.write_text("old-script\n", encoding="utf-8")
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            lifecycle: list[str] = []

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] in {"daemon-start", "daemon-stop"}:
                    lifecycle.append(command[-1])
                if command[-1] == "daemon-start" and lifecycle.count("daemon-start") == 1:
                    raise deployment.CommandFailed("candidate daemon exited 1")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(True, "/old-marketplace")
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(
                deployment, "_reconcile_endpoint", side_effect=(object(), None)
            ):
                with self.assertRaisesRegex(DeploymentError, "candidate daemon exited 1"):
                    deployment.install(source, env)

            self.assertEqual(
                lifecycle,
                ["daemon-stop", "daemon-start", "daemon-start"],
            )
            self.assertEqual(wrapper.read_text(encoding="utf-8"), "old-wrapper\n")
            self.assertEqual(old_script.read_text(encoding="utf-8"), "old-script\n")
            restored = InstallRecord.from_path(install_root / deployment.MARKER_NAME)
            self.assertEqual(Path(restored.runtime_path), install_root / "venv")

    def test_mid_swap_failure_restores_old_files_and_restarts_daemon(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            bin_dir = install_root / "bin"
            scripts_dir = install_root / "runtime-scripts"
            old_runtime = install_root / "venv"
            for directory in (bin_dir, scripts_dir, old_runtime):
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o700)
            install_root.chmod(0o700)
            wrapper = bin_dir / "agent-dev"
            wrapper.write_text("old-wrapper\n", encoding="utf-8")
            wrapper.chmod(0o700)
            old_script = scripts_dir / "run_unit_tests.sh"
            old_script.write_text("old-script\n", encoding="utf-8")
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            (data_dir / "endpoint.json").write_text("{}\n", encoding="utf-8")
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            commands: list[tuple[str, ...]] = []
            original_replace = os.replace

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                commands.append(tuple(command))
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] == "daemon-stop":
                    raise DeploymentError("stop response lost after exit")
                return subprocess.CompletedProcess(command, 0, "", "")

            def fail_wrapper_move(source_path: str | os.PathLike[str], target_path: str | os.PathLike[str]) -> None:
                if Path(source_path) == wrapper:
                    raise OSError("injected wrapper swap failure")
                original_replace(source_path, target_path)

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment.os, "replace", side_effect=fail_wrapper_move
            ), patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(
                deployment,
                "_reconcile_endpoint",
                side_effect=(object(), None),
            ):
                with self.assertRaisesRegex(OSError, "wrapper swap failure"):
                    deployment.install(source, env)

            self.assertEqual(wrapper.read_text(encoding="utf-8"), "old-wrapper\n")
            self.assertEqual(old_script.read_text(encoding="utf-8"), "old-script\n")
            lifecycle = [command[-1] for command in commands if command[-1] in {
                "daemon-start", "daemon-stop"
            }]
            self.assertEqual(lifecycle, ["daemon-stop", "daemon-start"])

    def test_database_restore_failure_preserves_original_failure_and_recovery(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            bin_dir = install_root / "bin"
            scripts_dir = install_root / "runtime-scripts"
            old_runtime = install_root / "venv"
            for directory in (bin_dir, scripts_dir, old_runtime):
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o700)
            install_root.chmod(0o700)
            wrapper = bin_dir / "agent-dev"
            wrapper.write_text("old-wrapper\n", encoding="utf-8")
            wrapper.chmod(0o700)
            (scripts_dir / "run_unit_tests.sh").write_text(
                "old-script\n", encoding="utf-8"
            )
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            lifecycle: list[str] = []

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] in {"daemon-start", "daemon-stop", "health"}:
                    lifecycle.append(command[-1])
                if command[-1] == "health":
                    raise DeploymentError("candidate health failed")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(True, "/old-marketplace")
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment,
                "_backup_database",
                return_value=(root / "backup.sqlite", data_dir / "state.sqlite"),
            ), patch.object(
                deployment, "_restore_database", side_effect=OSError("disk full")
            ), patch.object(
                deployment, "_reconcile_endpoint", return_value=object()
            ):
                with self.assertRaises(DeploymentError) as raised:
                    deployment.install(source, env)

            message = str(raised.exception)
            self.assertIn("candidate health failed", message)
            self.assertIn("database restore failed: disk full", message)
            self.assertEqual(
                lifecycle,
                ["daemon-stop", "daemon-start", "health", "daemon-stop"],
            )
            self.assertEqual(wrapper.read_text(encoding="utf-8"), "old-wrapper\n")
            self.assertTrue(tuple(install_root.glob(".rollback-*")))

    def test_failed_health_restores_real_database_backup_before_old_restart(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            for directory in (
                install_root / "bin",
                install_root / "runtime-scripts",
                install_root / "venv",
            ):
                directory.mkdir(parents=True, exist_ok=True)
                directory.chmod(0o700)
            install_root.chmod(0o700)
            wrapper = install_root / "bin" / "agent-dev"
            wrapper.write_text("old-wrapper\n", encoding="utf-8")
            wrapper.chmod(0o700)
            (install_root / "runtime-scripts" / "run_unit_tests.sh").write_text(
                "old-script\n", encoding="utf-8"
            )
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            database = data_dir / "state.sqlite"
            with sqlite3.connect(database) as connection:
                connection.execute("CREATE TABLE sentinel(value TEXT NOT NULL)")
                connection.execute("INSERT INTO sentinel VALUES ('old')")
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            lifecycle: list[str] = []
            starts = 0

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal starts
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                if command[-1] in {"daemon-start", "daemon-stop", "health"}:
                    lifecycle.append(command[-1])
                if command[-1] == "daemon-start":
                    starts += 1
                    if starts == 1:
                        with sqlite3.connect(database) as connection:
                            connection.execute("UPDATE sentinel SET value = 'new'")
                if command[-1] == "health":
                    raise DeploymentError("candidate health failed")
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(True, "/old-marketplace")
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment, "_reconcile_endpoint", return_value=object()
            ):
                with self.assertRaisesRegex(
                    DeploymentError, "candidate health failed"
                ):
                    deployment.install(source, env)

            with sqlite3.connect(database) as connection:
                self.assertEqual(
                    connection.execute("SELECT value FROM sentinel").fetchone(),
                    ("old",),
                )
                self.assertEqual(
                    connection.execute("PRAGMA integrity_check").fetchone(),
                    ("ok",),
                )
            self.assertEqual(
                lifecycle,
                [
                    "daemon-stop",
                    "daemon-start",
                    "health",
                    "daemon-stop",
                    "daemon-start",
                ],
            )

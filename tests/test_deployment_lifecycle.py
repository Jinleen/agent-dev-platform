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

class DeploymentLifecycleTests(DeploymentTestSupport, unittest.TestCase):
    def test_local_deployment_scripts_preserve_the_data_directory_contract(self) -> None:
        root = Path(__file__).parents[1]
        install = (root / "scripts" / "install_local.sh").read_text(encoding="utf-8")
        uninstall = (root / "scripts" / "uninstall_local.sh").read_text(encoding="utf-8")

        self.assertIn("agent_dev_platform.deployment install", install)
        self.assertIn("agent_dev_platform.deployment uninstall", uninstall)
        self.assertNotRegex(uninstall, r'rm -rf[^\n]*"\$install_root(?:/bin)?"(?:\s|$)')
        self.assertNotIn('rm -rf -- "$data_dir"', uninstall)
        for script in ("install_local.sh", "uninstall_local.sh", "agent-dev-wrapper"):
            self.assertTrue((root / "scripts" / script).stat().st_mode & 0o111)

    def test_managed_wrapper_restores_custom_database_path(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp) / "install"
            runtime_bin = install_root / "runtimes" / "current" / "bin"
            runtime_bin.mkdir(parents=True)
            runtime = runtime_bin / "agent-dev"
            runtime.write_text(
                "#!/bin/sh\nprintf '%s' \"${AGENT_DEV_DB_PATH:-}\"\n",
                encoding="utf-8",
            )
            runtime.chmod(0o700)
            wrapper = install_root / "bin" / "agent-dev"
            wrapper.parent.mkdir()
            shutil.copy2(source / "scripts" / "agent-dev-wrapper", wrapper)
            wrapper.chmod(0o700)
            database = Path(tmp) / "custom" / "control.sqlite"
            (install_root / ".agent-dev-db-path").write_text(
                str(database) + "\n", encoding="utf-8"
            )
            (install_root / ".agent-dev-runtime-path").write_text(
                str(runtime_bin.parent) + "\n", encoding="utf-8"
            )

            completed = subprocess.run(
                [str(wrapper), "health"],
                text=True,
                capture_output=True,
                env={"HOME": tmp, "PATH": "/usr/bin:/bin"},
                timeout=5,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout, str(database))

    def test_mcp_python_override_still_restores_discovered_configuration(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_root = root / "install"
            install_root.mkdir()
            config_root = root / ".config" / "agent-dev-platform"
            config_root.mkdir(parents=True)
            (config_root / "install-root").write_text(
                str(install_root) + "\n", encoding="utf-8"
            )
            data_dir = root / "durable"
            endpoint = data_dir / "custom-endpoint.json"
            database = root / "database" / "custom.sqlite"
            for name, value in (
                (".agent-dev-data-dir", data_dir),
                (".agent-dev-endpoint-path", endpoint),
                (".agent-dev-db-path", database),
            ):
                (install_root / name).write_text(str(value) + "\n", encoding="utf-8")
            fake_python = root / "python"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = '-c' ]; then exit 0; fi\n"
                "printf '%s|%s|%s' \"${AGENT_DEV_DATA_DIR:-}\" "
                "\"${AGENT_DEV_ENDPOINT_PATH:-}\" \"${AGENT_DEV_DB_PATH:-}\"\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o700)

            completed = subprocess.run(
                [str(source / "plugin" / "scripts" / "launch_agent_dev_mcp")],
                text=True,
                capture_output=True,
                env={
                    "HOME": str(root),
                    "PATH": "/usr/bin:/bin",
                    "AGENT_DEV_PYTHON": str(fake_python),
                },
                timeout=5,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(
                completed.stdout, f"{data_dir}|{endpoint}|{database}"
            )

    def test_mcp_python_override_does_not_require_home(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            fake_python = Path(tmp) / "python"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = '-c' ]; then exit 0; fi\n"
                "printf override-started\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o700)

            completed = subprocess.run(
                [str(source / "plugin" / "scripts" / "launch_agent_dev_mcp")],
                text=True,
                capture_output=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "AGENT_DEV_PYTHON": str(fake_python),
                },
                timeout=5,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(completed.stdout, "override-started")

    def test_uninstall_preserves_unowned_files_in_a_shared_prefix(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp) / "shared-prefix"
            bin_dir = install_root / "bin"
            bin_dir.mkdir(parents=True)
            install_root.chmod(0o700)
            bin_dir.chmod(0o700)
            sentinel = bin_dir / "unrelated-tool"
            sentinel.write_text("keep\n", encoding="utf-8")
            (install_root / "venv").mkdir()
            (install_root / "runtime-scripts").mkdir()
            (install_root / "venv").chmod(0o700)
            (install_root / "runtime-scripts").chmod(0o700)
            codex_home = Path(tmp) / "codex-home"
            codex_home.mkdir()
            self._write_install_record(
                install_root, Path(tmp) / "state", codex_home
            )
            fake_bin = self._fake_codex(Path(tmp))

            completed = subprocess.run(
                [str(root / "scripts" / "uninstall_local.sh")],
                text=True,
                capture_output=True,
                env={
                    "PATH": f"{fake_bin}:/usr/bin:/bin",
                    "HOME": tmp,
                    "AGENT_DEV_BOOTSTRAP_PYTHON": sys.executable,
                    "AGENT_DEV_INSTALL_ROOT": str(install_root),
                    "AGENT_DEV_DATA_DIR": str(Path(tmp) / "state"),
                    "FAKE_CODEX_STATE": str(Path(tmp) / "codex-state"),
                },
                timeout=5,
            )

            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")
            self.assertFalse((install_root / "venv").exists())
            self.assertFalse((install_root / "runtime-scripts").exists())

    def test_uninstall_rejects_durable_paths_inside_managed_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(root / "install"),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }
            for field in ("data_dir", "db_path", "endpoint_path", "codex_home"):
                with self.subTest(field=field):
                    install_root = root / "install"
                    shutil.rmtree(install_root, ignore_errors=True)
                    managed = install_root / "runtimes"
                    managed.mkdir(parents=True, mode=0o700)
                    install_root.chmod(0o700)
                    managed.chmod(0o700)
                    sentinel = managed / "durable-sentinel"
                    sentinel.write_text("must survive\n", encoding="utf-8")
                    safe_data = root / f"safe-data-{field}"
                    safe_data.mkdir(mode=0o700, exist_ok=True)
                    safe_codex = root / f"safe-codex-{field}"
                    safe_codex.mkdir(mode=0o700, exist_ok=True)
                    values = {
                        "data_dir": str(safe_data),
                        "db_path": str(safe_data / "state.sqlite"),
                        "endpoint_path": str(safe_data / "endpoint.json"),
                        "codex_home": str(safe_codex),
                    }
                    values[field] = str(managed / f"custom-{field}")
                    record = InstallRecord(
                        schema_version=SCHEMA_VERSION,
                        installation_id="test-installation",
                        version="0.1.0",
                        install_root=str(install_root),
                        runtime_path=str(managed / "runtime-current"),
                        previous_runtime_path=None,
                        **values,
                    )
                    marker = install_root / deployment.MARKER_NAME
                    marker.write_text(json.dumps(record.__dict__) + "\n", encoding="utf-8")
                    marker.chmod(0o600)

                    with self.assertRaisesRegex(DeploymentError, "overlaps managed runtime"):
                        deployment.uninstall(env)

                    self.assertEqual(sentinel.read_text(encoding="utf-8"), "must survive\n")
                    self.assertTrue(marker.exists())

    def test_uninstall_pointer_failure_preserves_marker_for_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = self._fake_codex(root)
            install_root = root / "install"
            install_root.mkdir(mode=0o700)
            data_dir = root / "data"
            data_dir.mkdir(mode=0o700)
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            config_root = root / ".config" / "agent-dev-platform"
            config_root.mkdir(parents=True, mode=0o700)
            config_root.chmod(0o700)
            pointer = config_root / "install-root"
            pointer.write_text(str(install_root) + "\n", encoding="utf-8")
            pointer.chmod(0o644)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "1",
            }

            with patch.object(deployment, "_remove_registration"), self.assertRaisesRegex(
                DeploymentError, "permissions must be 0600"
            ):
                deployment.uninstall(env)

            marker = install_root / deployment.MARKER_NAME
            self.assertTrue(marker.exists())
            pointer.chmod(0o600)
            with patch.object(deployment, "_remove_registration"):
                deployment.uninstall(env)
            self.assertFalse(marker.exists())
            self.assertFalse(pointer.exists())

    def test_successful_install_ignores_temporary_cleanup_failure(self) -> None:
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
            original_rmtree = shutil.rmtree

            def run(command: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if len(command) >= 3 and command[1:3] == ("-m", "venv"):
                    (Path(command[-1]) / "bin").mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0, "", "")

            def cleanup(path: str | os.PathLike[str], *args: object, **kwargs: object) -> None:
                if Path(path).name.startswith(".build-source-"):
                    raise OSError("injected cleanup failure")
                original_rmtree(path, *args, **kwargs)

            with patch.object(deployment, "_run", side_effect=run), patch.object(
                deployment, "_codex_state", return_value=(False, None)
            ), patch.object(deployment, "_remove_registration"), patch.object(
                deployment, "_add_registration"
            ), patch.object(
                deployment, "_backup_database", return_value=None
            ), patch.object(deployment.shutil, "rmtree", side_effect=cleanup):
                deployment.install(source, env)

            self.assertTrue((install_root / deployment.MARKER_NAME).exists())

    def test_uninstall_without_codex_preserves_runtime_and_install_record(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp) / "install"
            (install_root / "venv").mkdir(parents=True)
            (install_root / "runtime-scripts").mkdir()
            codex_home = Path(tmp) / "codex-home"
            codex_home.mkdir()
            self._write_install_record(
                install_root, Path(tmp) / "state", codex_home
            )

            completed = subprocess.run(
                [str(root / "scripts" / "uninstall_local.sh")],
                text=True,
                capture_output=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": tmp,
                    "AGENT_DEV_BOOTSTRAP_PYTHON": sys.executable,
                    "AGENT_DEV_INSTALL_ROOT": str(install_root),
                },
                timeout=5,
            )

            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("Codex CLI is required", completed.stderr)
            self.assertTrue((install_root / "venv").is_dir())
            self.assertTrue((install_root / ".agent-dev-platform-install").is_file())

    def test_uninstall_reconciles_confirmed_stale_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            install_root = root / "install"
            (install_root / "venv").mkdir(parents=True)
            (install_root / "runtime-scripts").mkdir()
            install_root.chmod(0o700)
            (install_root / "venv").chmod(0o700)
            (install_root / "runtime-scripts").chmod(0o700)
            data_dir = root / "state"
            data_dir.mkdir(mode=0o700)
            codex_home = root / "codex-home"
            codex_home.mkdir(mode=0o700)
            self._write_install_record(install_root, data_dir, codex_home)
            endpoint = data_dir / "endpoint.json"
            endpoint.write_text(json.dumps({
                "host": "127.0.0.1",
                "port": 8080,
                "token_path": str(data_dir / "token"),
                "instance_id": "stale",
                "epoch": "epoch",
                "pid": 99999999,
                "pid_start_time": "1",
            }), encoding="utf-8")
            endpoint.chmod(0o600)
            fake_bin = self._fake_codex(root)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(root),
                "FAKE_CODEX_STATE": str(root / "codex-state"),
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
            }

            deployment.uninstall(env)

            self.assertFalse(endpoint.exists())
            self.assertFalse(
                (install_root / ".agent-dev-platform-install").exists()
            )
            self.assertTrue(data_dir.is_dir())

    def test_isolated_install_failure_rollback_uninstall_and_reinstall(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp)
            fake_bin = self._fake_codex(sandbox)
            install_root = sandbox / "managed-runtime"
            data_dir = sandbox / "durable-state"
            database_path = sandbox / "custom-database" / "control.sqlite"
            codex_home = sandbox / "codex-home"
            state = sandbox / "fake-codex-state"
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                "HOME": str(sandbox),
                "XDG_CONFIG_HOME": str(sandbox / "xdg-config"),
                "XDG_DATA_HOME": str(sandbox / "xdg-data"),
                "CODEX_HOME": str(codex_home),
                "FAKE_CODEX_STATE": str(state),
                "AGENT_DEV_BOOTSTRAP_PYTHON": sys.executable,
                "AGENT_DEV_INSTALL_ROOT": str(install_root),
                "AGENT_DEV_DATA_DIR": str(data_dir),
                "AGENT_DEV_DB_PATH": str(database_path),
                "AGENT_DEV_HTTP_PORT": "0",
                "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS": "60",
                "AGENT_DEV_MAINTENANCE_INTERVAL_SECONDS": "0.05",
            }

            def deploy(script: str, *, extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [str(root / "scripts" / script)],
                    text=True,
                    capture_output=True,
                    env={**env, **(extra or {})},
                    timeout=120,
                )

            installed = deploy("install_local.sh")
            self.assertEqual(
                installed.returncode, 0, installed.stdout + installed.stderr
            )
            marker = install_root / ".agent-dev-platform-install"
            record = InstallRecord.from_path(marker)
            self.assertEqual(record.data_dir, str(data_dir))
            self.assertEqual(record.db_path, str(database_path))
            installed_runtime = record.runtime_path
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
            self.assertTrue(database_path.is_file())
            self.assertFalse((data_dir / "state.sqlite").exists())
            self.assertFalse((root / "build").exists())
            self.assertFalse((root / "src" / "agent_dev_platform.egg-info").exists())

            launcher = subprocess.run(
                [str(root / "plugin" / "scripts" / "launch_agent_dev_mcp"), "--help"],
                text=True,
                capture_output=True,
                env={"PATH": "/usr/bin:/bin", "HOME": str(sandbox)},
                timeout=10,
            )
            self.assertEqual(launcher.returncode, 0, launcher.stderr)
            self.assertIn("usage: agent-dev-mcp", launcher.stdout)

            bridge = subprocess.Popen(
                [str(root / "plugin" / "scripts" / "launch_agent_dev_mcp")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env={"PATH": "/usr/bin:/bin", "HOME": str(sandbox)},
            )
            requests = tuple(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                }
                for request_id, method, params in (
                (1, "initialize", {}),
                (2, "tools/list", {}),
                (3, "tools/call", {"name": "health", "arguments": {}}),
                )
            )
            bridge_stdout, bridge_stderr = bridge.communicate(
                input="".join(json.dumps(request) + "\n" for request in requests),
                timeout=10,
            )
            self.assertEqual(bridge.returncode, 0, bridge_stderr)
            responses = tuple(
                json.loads(line) for line in bridge_stdout.splitlines()
            )
            self.assertEqual(
                tuple(response["id"] for response in responses), (1, 2, 3)
            )
            self.assertTrue(responses[1]["result"]["tools"])
            health_payload = json.loads(
                responses[2]["result"]["content"][0]["text"]
            )
            self.assertEqual(health_payload["status"], "ok")

            failed_upgrade = deploy(
                "install_local.sh", extra={"FAKE_CODEX_FAIL_ADD_ONCE": "1"}
            )
            self.assertNotEqual(failed_upgrade.returncode, 0)
            rolled_back_record = InstallRecord.from_path(marker)
            self.assertEqual(rolled_back_record.runtime_path, installed_runtime)
            self.assertTrue((state / "plugin").is_file())
            health = subprocess.run(
                [str(install_root / "bin" / "agent-dev"), "health"],
                text=True,
                capture_output=True,
                env={"PATH": "/usr/bin:/bin", "HOME": str(sandbox)},
                timeout=10,
            )
            self.assertEqual(health.returncode, 0, health.stderr)
            backups = tuple((data_dir / "backups").glob("pre-upgrade-*.sqlite"))
            self.assertEqual(backups, ())

            successful_upgrade = deploy("install_local.sh")
            self.assertEqual(
                successful_upgrade.returncode,
                0,
                successful_upgrade.stdout + successful_upgrade.stderr,
            )
            backups = tuple((data_dir / "backups").glob("pre-upgrade-*.sqlite"))
            self.assertGreaterEqual(len(backups), 1)
            self.assertTrue(all(path.stat().st_mode & 0o777 == 0o600 for path in backups))
            with sqlite3.connect(backups[-1]) as backup_connection:
                self.assertEqual(
                    backup_connection.execute("PRAGMA integrity_check").fetchone(),
                    ("ok",),
                )
                self.assertGreater(
                    backup_connection.execute(
                        "SELECT COUNT(*) FROM schema_migrations"
                    ).fetchone()[0],
                    0,
                )

            removed = deploy("uninstall_local.sh")
            self.assertEqual(removed.returncode, 0, removed.stderr)
            self.assertTrue(database_path.is_file())
            self.assertFalse(marker.exists())
            self.assertFalse((state / "plugin").exists())
            self.assertFalse((state / "marketplace").exists())

            reinstalled = deploy("install_local.sh")
            self.assertEqual(reinstalled.returncode, 0, reinstalled.stderr)
            removed_again = deploy("uninstall_local.sh")
            self.assertEqual(removed_again.returncode, 0, removed_again.stderr)
            self.assertTrue(database_path.is_file())
            self.assertFalse((state / "plugin").exists())
            self.assertFalse((state / "marketplace").exists())

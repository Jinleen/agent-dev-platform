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

class PluginBundleTests(DeploymentTestSupport, unittest.TestCase):
    def test_manifest_companion_and_skill_are_portable(self) -> None:
        root = Path(__file__).parents[1]
        manifest = json.loads((root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "agent-dev-platform")
        self.assertTrue((root / manifest["skills"] / "control-plane" / "SKILL.md").is_file())
        self.assertTrue((root / ".mcp.json").is_file())
        companion = json.loads((root / ".mcp.json").read_text(encoding="utf-8"))
        server = companion["mcpServers"]["agent-dev-platform"]
        self.assertEqual(server["command"], "./scripts/launch_agent_dev_mcp")
        self.assertEqual(server["cwd"], ".")
        self.assertGreaterEqual(
            set(server["env_vars"]),
            {"HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME"},
        )
        self.assertTrue((root / "scripts" / "launch_agent_dev_mcp").stat().st_mode & 0o111)
        self.assertNotIn("token", json.dumps(manifest).lower())

        for skill_path in (
            root / "skills" / "control-plane" / "SKILL.md",
            root / "plugin" / "skills" / "control-plane" / "SKILL.md",
        ):
            skill = skill_path.read_text(encoding="utf-8")
            self.assertNotIn("`workspace-export`", skill)
            self.assertNotIn("`workspace-import`", skill)
            self.assertNotIn("`worker-start`", skill)
            self.assertIn("`workspace_export`", skill)
            self.assertIn("`workspace_import`", skill)
            self.assertIn("`worker_start`", skill)

        marketplace = json.loads(
            (root / ".agents" / "plugins" / "marketplace.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(marketplace["name"], "agent-dev-platform")
        self.assertEqual(marketplace["plugins"], [{
            "name": "agent-dev-platform",
            "source": {"source": "local", "path": "./plugin"},
            "policy": {
                "installation": "AVAILABLE",
                "authentication": "ON_INSTALL",
            },
            "category": "Coding",
        }])

        packaged_root = root / "plugin"
        packaged_manifest = json.loads(
            (packaged_root / ".codex-plugin" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(packaged_manifest, manifest)
        self.assertEqual(
            (packaged_root / "skills" / "control-plane" / "SKILL.md").read_text(
                encoding="utf-8"
            ),
            (root / "skills" / "control-plane" / "SKILL.md").read_text(
                encoding="utf-8"
            ),
        )
        project_version = tomllib.loads(
            (root / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["version"]
        self.assertEqual(
            validate_plugin_bundle(packaged_root),
            {
                "name": "agent-dev-platform",
                "version": project_version,
                "skills": ["skills/control-plane/SKILL.md"],
                "mcp_servers": ["agent-dev-platform"],
            },
        )
        packaged_files = {
            str(path.relative_to(packaged_root))
            for path in packaged_root.rglob("*")
            if path.is_file()
        }
        self.assertEqual(packaged_files, {
            ".codex-plugin/plugin.json",
            ".mcp.json",
            "scripts/launch_agent_dev_mcp",
            "skills/control-plane/SKILL.md",
        })

    def test_local_control_plane_install_has_no_third_party_runtime_dependencies(self) -> None:
        root = Path(__file__).parents[1]
        project = tomllib.loads(
            (root / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]

        self.assertEqual(project["dependencies"], [])
        self.assertEqual(
            set(project["optional-dependencies"]["integrations"]),
            {
                "fastapi>=0.115",
                "uvicorn[standard]>=0.30",
                "pydantic>=2.8",
                "langgraph>=0.2",
                "openai-agents>=0.2",
                "lark-oapi>=1.4",
            },
        )

    def test_bundled_launcher_resolves_the_packaged_python_module(self) -> None:
        root = Path(__file__).parents[1]
        completed = subprocess.run(
            [str(root / "scripts" / "launch_agent_dev_mcp")],
            input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
            text=True,
            capture_output=True,
            env={
                "PATH": "/usr/bin:/bin",
                "AGENT_DEV_DATA_DIR": str(root / ".test-data-not-used"),
                "AGENT_DEV_ENDPOINT_PATH": str(root / ".missing-endpoint"),
            },
            timeout=5,
        )
        self.assertNotEqual(completed.returncode, 127)
        self.assertNotIn("No module named agent_dev_platform", completed.stderr)

    def test_packaged_launcher_uses_the_managed_python_install(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            install_root = Path(tmp) / "managed"
            python = install_root / "venv" / "bin" / "python"
            python.parent.mkdir(parents=True)
            python.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = -c ]; then exit 0; fi\n"
                "printf '%s\\n' 'usage: agent-dev-mcp'\n",
                encoding="utf-8",
            )
            python.chmod(0o700)
            completed = subprocess.run(
                [
                    str(root / "plugin" / "scripts" / "launch_agent_dev_mcp"),
                    "--help",
                ],
                text=True,
                capture_output=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "HOME": tmp,
                    "AGENT_DEV_INSTALL_ROOT": str(install_root),
                },
                timeout=5,
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage: agent-dev-mcp", completed.stdout)

    def test_installed_launcher_completes_real_mcp_lifecycle(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            installed = root / "installed-plugin"
            shutil.copytree(source / "plugin", installed)
            scripts = root / "verification-scripts"
            scripts.mkdir(mode=0o700)
            unit_script = scripts / "run_unit_tests.sh"
            unit_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            unit_script.chmod(0o700)
            repository_path = root / "repository"
            repository_path.mkdir()
            subprocess.run(
                ["git", "init", "-q", "-b", "main"],
                cwd=repository_path, check=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=repository_path, check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=repository_path, check=True,
            )
            (repository_path / "src").mkdir()
            (repository_path / "src" / "app.txt").write_text(
                "old\n", encoding="utf-8"
            )
            subprocess.run(["git", "add", "."], cwd=repository_path, check=True)
            subprocess.run(
                ["git", "commit", "-qm", "initial"],
                cwd=repository_path, check=True,
            )
            inspector = GitRepositoryInspector()
            repository_state = inspector.inspect(repository_path)
            data = root / "data"
            settings = Settings(
                db_path=str(data / "state.sqlite"),
                scripts_dir=str(scripts),
                http_host="127.0.0.1",
                http_port=0,
                data_dir=str(data),
                token_path=str(data / "token"),
                endpoint_path=str(data / "endpoint.json"),
                daemon_lock_path=str(data / "daemon.lock"),
                checkout_root=str(data / "checkouts"),
                artifact_root=str(data / "artifacts"),
            )
            daemon = Daemon(settings)
            daemon.start()
            self.addCleanup(daemon.stop)
            assert daemon.service is not None
            store = daemon.service.control_plane_store
            assert store is not None
            workspace = store.save(Workspace(
                name="workspace", workspace_id="workspace-plugin-lifecycle"
            ))
            repository = store.save(Repository(
                name="repository", locator="local:plugin-lifecycle",
                repository_id="repository-plugin-lifecycle",
                base_sha=repository_state.head_sha,
                fingerprint=repository_state.fingerprint,
            ))
            project = store.save(Project(
                repository_id=repository.repository_id, name="project",
                relative_root=".", project_id="project-plugin-lifecycle",
            ))
            store.save(ProjectBinding(
                workspace_id=workspace.workspace_id,
                project_id=project.project_id,
                repository_id=repository.repository_id,
                absolute_path=str(repository_path),
                repository_fingerprint=repository.fingerprint,
                binding_id="binding-plugin-lifecycle",
            ))
            run = store.save(Run(
                workspace_id=workspace.workspace_id, title="lifecycle",
                run_id="run-plugin-lifecycle", status=RunStatus.RUNNING,
            ))
            contract = store.save(TaskContract(
                repository_id=repository.repository_id,
                project_id=project.project_id,
                contract_id="contract-plugin-lifecycle",
                base_revision=repository_state.head_sha,
                dependencies=(), allowed_write_scopes=("src",),
                acceptance_criteria=("tests pass",),
                output_contract={"format": "patch"},
            ))
            item = store.save(WorkItem(
                work_item_id="work-plugin-lifecycle", title="implementation",
                task_contract_id=contract.contract_id, run_id=run.run_id,
                status=WorkItemStatus.AWAITING_VERIFICATION,
            ))
            checkout = daemon.service.checkout_manager.create(
                repository, source_path=repository_path,
                project_id=project.project_id, work_item_id=item.work_item_id,
                confirmed_base_sha=contract.base_revision,
            )
            artifact_store = daemon.service.artifact_store
            assert isinstance(artifact_store, ArtifactStore)
            patch_bytes = (
                b"diff --git a/src/app.txt b/src/app.txt\n"
                b"--- a/src/app.txt\n+++ b/src/app.txt\n"
                b"@@ -1 +1 @@\n-old\n+new\n"
            )
            patch_artifact = artifact_store.put_bytes(
                kind="patch", content=patch_bytes,
                producer_attempt_id="attempt-plugin-lifecycle",
                base_sha=contract.base_revision,
                fencing_token=daemon.service.fencing_token,
            )
            implementation_attempt = store.save(Attempt(
                work_item_id=item.work_item_id,
                attempt_id="attempt-plugin-lifecycle",
                status=AttemptStatus.OUTPUT_ACCEPTED,
                output_artifacts=(patch_artifact,),
            ))
            store.save(Handoff(
                attempt_id=implementation_attempt.attempt_id,
                base_sha=contract.base_revision or "",
                verification_summary="accepted",
                artifacts=(patch_artifact,),
            ).transition(HandoffStatus.READY_FOR_INTEGRATION))
            (Path(checkout.absolute_path) / "src" / "app.txt").write_text(
                "new\n", encoding="utf-8"
            )
            bridge = subprocess.Popen(
                [str(installed / "scripts" / "launch_agent_dev_mcp")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=installed,
                env={
                    **os.environ,
                    "AGENT_DEV_PYTHON": sys.executable,
                    "PYTHONPATH": str(source / "src"),
                    "AGENT_DEV_DATA_DIR": str(data),
                    "AGENT_DEV_ENDPOINT_PATH": settings.endpoint_path,
                },
            )

            def stop_bridge() -> None:
                if bridge.poll() is None:
                    if bridge.stdin is not None and not bridge.stdin.closed:
                        bridge.stdin.close()
                    bridge.terminate()
                    try:
                        bridge.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        bridge.kill()
                        bridge.wait(timeout=2)

            self.addCleanup(stop_bridge)
            assert bridge.stdin is not None and bridge.stdout is not None

            def rpc(message: dict[str, object]) -> dict[str, object]:
                bridge.stdin.write(json.dumps(message) + "\n")
                bridge.stdin.flush()
                return json.loads(bridge.stdout.readline())

            initialized = rpc({
                "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}
            })
            listed = rpc({
                "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}
            })
            health_response = rpc({
                "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                "params": {"name": "health", "arguments": {}},
            })
            integration_response = rpc({
                "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                "params": {
                    "name": "integration_apply",
                    "arguments": {
                        "work_item_id": item.work_item_id,
                        "attempt_id": implementation_attempt.attempt_id,
                        "artifact_id": patch_artifact.artifact_id,
                        "artifact_hash": patch_artifact.hash,
                        "checkout_id": checkout.checkout_id,
                        "checkout_revision": checkout.revision,
                    },
                },
            })
            integration_envelope = json.loads(
                integration_response["result"]["content"][0]["text"]
            )
            self.assertFalse(
                integration_response["result"]["isError"], integration_envelope
            )
            self.assertTrue(integration_envelope["ok"])
            integration = integration_envelope["result"]
            self.assertIn("integration_result_id", integration, integration)
            persisted_integration = store.get(
                IntegrationResult, integration["integration_result_id"]
            )
            review_contract = store.save(TaskContract(
                repository_id=repository.repository_id,
                project_id=project.project_id,
                contract_id="contract-plugin-review",
                base_revision=repository_state.head_sha,
                dependencies=(), allowed_write_scopes=(".",),
                acceptance_criteria=("review complete",),
                output_contract={"format": "review-report/v1"},
            ))
            review_item = store.save(WorkItem(
                work_item_id="work-plugin-review", title="review",
                task_contract_id=review_contract.contract_id, run_id=run.run_id,
                status=WorkItemStatus.AWAITING_VERIFICATION,
                work_type="review",
            ))
            review_artifact = artifact_store.put_bytes(
                kind="review-report",
                content=b'{"findings": [], "schema_version": "review-report/v1"}',
                producer_attempt_id="attempt-plugin-review",
                base_sha=contract.base_revision,
                metadata={
                    "run_id": run.run_id,
                    "work_item_id": item.work_item_id,
                    "integration_result_id": persisted_integration.integration_result_id,
                    "repository_id": persisted_integration.repository_id,
                    "tree_hash": persisted_integration.tree_hash,
                    "source_contract_id": contract.contract_id,
                    "source_attempt_id": implementation_attempt.attempt_id,
                    "contract_revision": contract.revision,
                    "base_sha": persisted_integration.base_sha,
                },
                fencing_token=daemon.service.fencing_token,
            )
            store.save(Attempt(
                work_item_id=review_item.work_item_id,
                attempt_id="attempt-plugin-review",
                status=AttemptStatus.OUTPUT_ACCEPTED,
                output_artifacts=(review_artifact,),
            ))
            verification_response = rpc({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {
                    "name": "verification_run",
                    "arguments": {
                        "work_item_id": item.work_item_id,
                        "integration_result_id": persisted_integration.integration_result_id,
                        "command_ids": ["run_unit_tests"],
                        "completion_checks": [
                            "checkout-present", "commands-passed", "handoff-bound"
                        ],
                        "review_artifact_id": review_artifact.artifact_id,
                        "review_artifact_hash": review_artifact.hash,
                    },
                },
            })
            verification_envelope = json.loads(
                verification_response["result"]["content"][0]["text"]
            )
            self.assertTrue(verification_envelope["ok"])
            verification = verification_envelope["result"]
            awaiting = verification["integration_result"]
            commit_message = "Apply verified plugin patch"
            approval_response = rpc({
                "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                "params": {
                    "name": "approval_request",
                    "arguments": {
                        "principal": "operator",
                        "approval_action": "commit",
                        "resource": f"repo:{repository.repository_id}",
                        "task_contract_revision": contract.revision,
                        "repository_id": repository.repository_id,
                        "base_sha": contract.base_revision,
                        "integration_tree_hash": awaiting["tree_hash"],
                        "verification_evidence_digest": verification["evidence"]["hash"],
                        "parameters": {"message": commit_message},
                        "scope": list(contract.allowed_write_scopes),
                    },
                },
            })
            approval_envelope = json.loads(
                approval_response["result"]["content"][0]["text"]
            )
            self.assertTrue(approval_envelope["ok"])
            grant = ApprovalService(
                store, trusted_operators={"operator"}
            ).issue_grant(
                approval_envelope["result"]["request_id"],
                approved_by="operator",
            )
            commit_response = rpc({
                "jsonrpc": "2.0", "id": 7, "method": "tools/call",
                "params": {
                    "name": "integration_commit",
                    "arguments": {
                        "integration_result_id": awaiting["integration_result_id"],
                        "integration_revision": awaiting["revision"],
                        "grant_id": grant.grant_id,
                        "message": commit_message,
                    },
                },
            })
            commit_envelope = json.loads(
                commit_response["result"]["content"][0]["text"]
            )
            self.assertTrue(commit_envelope["ok"], commit_envelope)
            committed = commit_envelope["result"]
            bridge.stdin.close()
            bridge.wait(timeout=10)
            stderr = bridge.stderr.read() if bridge.stderr is not None else ""
            if bridge.stdout is not None:
                bridge.stdout.close()
            if bridge.stderr is not None:
                bridge.stderr.close()
            source_content = (repository_path / "src" / "app.txt").read_text(
                encoding="utf-8"
            )
            checkout_content = (
                Path(checkout.absolute_path) / "src" / "app.txt"
            ).read_text(encoding="utf-8")
            daemon.stop()

        self.assertEqual(bridge.returncode, 0, stderr)
        self.assertEqual(stderr, "")
        self.assertEqual(initialized["id"], 1)
        tools = listed["result"]["tools"]
        self.assertTrue(any(tool["name"] == "integration_apply" for tool in tools))
        self.assertTrue(any(tool["name"] == "verification_run" for tool in tools))
        self.assertTrue(any(tool["name"] == "integration_commit" for tool in tools))
        health = json.loads(health_response["result"]["content"][0]["text"])
        self.assertEqual(health["status"], "ok")
        self.assertTrue(verification["passed"])
        self.assertEqual(verification["work_item"]["status"], "succeeded")
        self.assertEqual(committed["status"], "committed")
        self.assertTrue(committed["commit_sha"])
        self.assertEqual(source_content, "old\n")
        self.assertEqual(checkout_content, "new\n")

    def test_installed_launcher_without_bundled_sources_exits_66(self) -> None:
        source = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            launcher = root / "scripts" / "launch_agent_dev_mcp"
            shutil.copy2(source / "scripts" / "launch_agent_dev_mcp", launcher)
            completed = subprocess.run(
                [str(launcher)], capture_output=True, text=True, check=False,
            )

        self.assertEqual(completed.returncode, 66)
        self.assertIn("bundled Python sources", completed.stderr)

    def test_bundled_launcher_skips_unsupported_python_on_path(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir()
            marker = Path(tmp) / "unsupported-module-launch"
            fake_python = fake_bin / "python3"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = \"-c\" ]; then exit 1; fi\n"
                f"touch {marker}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o700)
            completed = subprocess.run(
                [str(root / "scripts" / "launch_agent_dev_mcp")],
                input='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n',
                text=True,
                capture_output=True,
                env={
                    "PATH": f"{fake_bin}:/usr/local/bin:/usr/bin:/bin",
                    "AGENT_DEV_DATA_DIR": tmp,
                    "AGENT_DEV_ENDPOINT_PATH": str(Path(tmp) / "missing-endpoint"),
                },
                timeout=5,
            )

        self.assertFalse(marker.exists())
        self.assertNotEqual(completed.returncode, 99)
        self.assertNotEqual(completed.returncode, 127)

    def test_bundled_launcher_rejects_explicit_unsupported_python(self) -> None:
        root = Path(__file__).parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            fake_python = Path(tmp) / "python3-old"
            marker = Path(tmp) / "unsupported-module-launch"
            fake_python.write_text(
                "#!/bin/sh\n"
                "if [ \"${1:-}\" = \"-c\" ]; then exit 1; fi\n"
                f"touch {marker}\n"
                "exit 99\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o700)
            completed = subprocess.run(
                [str(root / "scripts" / "launch_agent_dev_mcp")],
                text=True,
                capture_output=True,
                env={
                    **os.environ,
                    "AGENT_DEV_PYTHON": str(fake_python),
                },
                timeout=5,
            )

        self.assertEqual(completed.returncode, 127)
        self.assertFalse(marker.exists())
        self.assertIn("Python 3.12 or newer", completed.stderr)

    def test_bundle_requires_daemon_discovery_environment_forwarding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".codex-plugin").mkdir()
            (root / ".codex-plugin" / "plugin.json").write_text(
                json.dumps({"name": "agent-dev-platform", "version": "0.1.0", "skills": "./skills/"}),
                encoding="utf-8",
            )
            (root / "skills" / "control-plane").mkdir(parents=True)
            (root / "skills" / "control-plane" / "SKILL.md").write_text("# Control plane\n", encoding="utf-8")
            (root / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"agent-dev-platform": {"command": "agent-dev-mcp"}}}),
                encoding="utf-8",
            )

            with self.assertRaisesRegex(PluginBundleError, "daemon discovery environment"):
                validate_plugin_bundle(root)


if __name__ == "__main__":
    unittest.main()

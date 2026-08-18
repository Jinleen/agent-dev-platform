import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.models import Artifact, IntegrationResult, TaskContract
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.verification import (
    ReviewGate, VerificationPipeline, VerificationRequest,
)


class VerificationPipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir(mode=0o700)
        (self.scripts / "run_unit_tests.sh").write_text("#!/bin/sh\necho unit-ok\n", encoding="utf-8")
        (self.scripts / "run_integration_tests.sh").write_text("#!/bin/sh\necho integration-ok\nexit 1\n", encoding="utf-8")
        for path in self.scripts.iterdir():
            path.chmod(0o700)
        self.store = SQLiteControlPlaneStore(self.root / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.artifacts = ArtifactStore(self.root / "artifacts", self.store)
        self.pipeline = VerificationPipeline(self.scripts, self.artifacts)

    def _versioned_checkout(self) -> tuple[Path, IntegrationResult, TaskContract]:
        checkout = self.root / "checkout"
        checkout.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=checkout, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=checkout, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=checkout, check=True)
        (checkout / "app.txt").write_text("expected\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.txt"], cwd=checkout, check=True)
        subprocess.run(["git", "commit", "-qm", "base"], cwd=checkout, check=True)
        tree_hash = subprocess.run(
            ["git", "write-tree"], cwd=checkout, check=True,
            capture_output=True, text=True,
        ).stdout.strip()
        integration = IntegrationResult(
            integration_result_id="integration_tree", repository_id="repo_1",
            tree_hash=tree_hash, source_contract_id="contract_tree",
        )
        contract = TaskContract(
            repository_id="repo_1", project_id="project_1",
            contract_id="contract_tree", base_revision="base", dependencies=(),
            allowed_write_scopes=(".",), acceptance_criteria=("tests pass",),
            output_contract={"format": "patch"},
        )
        return checkout, integration, contract

    def test_success_records_evidence_artifact_and_clears_review_gate(self) -> None:
        checkout, integration, contract = self._versioned_checkout()
        result = self.pipeline.run(VerificationRequest(
            checkout_path=checkout, command_ids=("run_unit_tests",),
            review=ReviewGate(findings=()), completion_checks=("handoff-bound",),
            integration=integration,
            contract=contract,
        ))
        self.assertTrue(result.passed)
        self.assertEqual(result.evidence.kind, "verification-report")
        self.assertIn("unit-ok", json.loads(self.artifacts.get(result.evidence))["commands"][0]["stdout"])

    def test_failed_command_and_p1_review_block_completion(self) -> None:
        failed = self.pipeline.run(VerificationRequest(
            checkout_path=Path(self.tmp.name), command_ids=("run_integration_tests",),
            review=ReviewGate(findings=(("P1", "regression"),)), completion_checks=(),
        ))
        self.assertFalse(failed.passed)
        self.assertIn("command_failed", failed.blockers)
        self.assertIn("review_gate", failed.blockers)

    def test_command_output_is_drained_without_unbounded_communicate_buffer(self) -> None:
        script = self.scripts / "run_e2e_tests.sh"
        script.write_text(
            "#!/bin/sh\n"
            "python3 -c 'import sys; sys.stdout.write(\"x\" * 200000 + \"END\")'\n",
            encoding="utf-8",
        )
        script.chmod(0o700)

        with patch.object(
            subprocess.Popen,
            "communicate",
            side_effect=AssertionError("communicate buffers output without a bound"),
        ):
            result = self.pipeline.run(VerificationRequest(
                checkout_path=Path(self.tmp.name),
                command_ids=("run_e2e_tests",),
                completion_checks=("commands-passed",),
            ))

        command = json.loads(self.artifacts.get(result.evidence))["commands"][0]
        self.assertEqual(len(command["stdout"]), 20_000)
        self.assertTrue(command["stdout"].endswith("END"))

    def test_unknown_command_is_rejected_before_execution(self) -> None:
        with self.assertRaises(ValueError):
            self.pipeline.run(VerificationRequest(checkout_path=Path(self.tmp.name), command_ids=("rm_rf",)))

    def test_zero_command_verification_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "at least one command"):
            self.pipeline.run(VerificationRequest(
                checkout_path=Path(self.tmp.name), command_ids=(),
                completion_checks=("checkout-present",),
            ))

    def test_group_writable_script_directory_is_rejected(self) -> None:
        os.chmod(self.scripts, stat.S_IRWXU | stat.S_IWGRP)
        with self.assertRaisesRegex(ValueError, "scripts directory"):
            self.pipeline.run(VerificationRequest(
                checkout_path=Path(self.tmp.name), command_ids=("run_unit_tests",),
                completion_checks=("commands-passed",),
            ))

    def test_checkout_tree_drift_blocks_verification_before_commands(self) -> None:
        checkout, integration, contract = self._versioned_checkout()
        (checkout / "app.txt").write_text("drifted\n", encoding="utf-8")

        result = self.pipeline.run(VerificationRequest(
            checkout_path=checkout, command_ids=("run_unit_tests",),
            completion_checks=("commands-passed",), integration=integration,
            contract=contract,
        ))

        self.assertFalse(result.passed)
        self.assertIn("checkout_worktree_dirty", result.blockers)
        self.assertEqual(json.loads(self.artifacts.get(result.evidence))["commands"], [])

    def test_verification_script_tree_drift_blocks_passing_evidence(self) -> None:
        checkout, integration, contract = self._versioned_checkout()
        script = self.scripts / "run_e2e_tests.sh"
        script.write_text(
            '#!/bin/sh\nprintf "changed\\n" > "$1/app.txt"\n',
            encoding="utf-8",
        )
        script.chmod(0o700)

        result = self.pipeline.run(VerificationRequest(
            checkout_path=checkout, command_ids=("run_e2e_tests",),
            completion_checks=("commands-passed",), integration=integration,
            contract=contract,
        ))

        self.assertFalse(result.passed)
        self.assertIn("checkout_worktree_dirty", result.blockers)
        self.assertEqual(
            json.loads(self.artifacts.get(result.evidence))["commands"][0]["returncode"],
            0,
        )


if __name__ == "__main__":
    unittest.main()

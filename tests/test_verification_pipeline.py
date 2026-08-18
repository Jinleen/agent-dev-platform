import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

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
        root = Path(self.tmp.name)
        self.scripts = root / "scripts"
        self.scripts.mkdir(mode=0o700)
        (self.scripts / "run_unit_tests.sh").write_text("#!/bin/sh\necho unit-ok\n", encoding="utf-8")
        (self.scripts / "run_integration_tests.sh").write_text("#!/bin/sh\necho integration-ok\nexit 1\n", encoding="utf-8")
        for path in self.scripts.iterdir():
            path.chmod(0o700)
        self.store = SQLiteControlPlaneStore(root / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.artifacts = ArtifactStore(root / "artifacts", self.store)
        self.pipeline = VerificationPipeline(self.scripts, self.artifacts)

    def test_success_records_evidence_artifact_and_clears_review_gate(self) -> None:
        result = self.pipeline.run(VerificationRequest(
            checkout_path=Path(self.tmp.name), command_ids=("run_unit_tests",),
            review=ReviewGate(findings=()), completion_checks=("handoff-bound",),
            integration=IntegrationResult(
                integration_result_id="integration_1", repository_id="repo_1", tree_hash="tree",
                source_contract_id="contract_1",
            ),
            contract=TaskContract(
                repository_id="repo_1", project_id="project_1", contract_id="contract_1",
                base_revision="base", dependencies=(), allowed_write_scopes=(".",),
                acceptance_criteria=("tests pass",), output_contract={"format": "patch"},
            ),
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


if __name__ == "__main__":
    unittest.main()

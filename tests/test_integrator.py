import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.models import (
    ApprovalRequest, Artifact, Attempt, AttemptStatus, ContextBundle, ContextSource,
    Handoff, HandoffStatus, Project, Repository, Run, TaskContract, TrustLevel,
    WorkItem, WorkItemStatus, Workspace, IntegrationStatus,
    IntegrationResult,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.integrator import (
    CommitRequest, GitCommandTimeout, IntegrationFailure, IntegrationRequest, Integrator,
)
from agent_dev_platform.execution.approvals import ApprovalService, ApprovalDenied
from agent_dev_platform.workspace.git import CheckoutManager, GitOperationTimeout, GitRepositoryInspector
from agent_dev_platform.workspace.locks import bounded_flock


class IntegratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo_path = root / "repo"
        self.repo_path.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.repo_path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=self.repo_path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo_path, check=True)
        (self.repo_path / "src").mkdir()
        (self.repo_path / "src" / "app.txt").write_text("old\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo_path, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=self.repo_path, check=True)
        self.inspector = GitRepositoryInspector()
        state = self.inspector.inspect(self.repo_path)
        self.store = SQLiteControlPlaneStore(root / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.store.save(Workspace(name="ws", workspace_id="ws_1"))
        self.store.save(Repository(name="repo", locator="https://example.test/repo.git", repository_id="repo_1", fingerprint=state.fingerprint))
        self.store.save(Project(repository_id="repo_1", name="app", relative_root=".", project_id="project_1"))
        self.token = self.store.activate_daemon("daemon", "epoch")
        self.artifacts = ArtifactStore(root / "artifacts", self.store)
        self.checkouts = CheckoutManager(root / "checkouts", self.store, self.inspector)
        self.integrator = Integrator(self.store, self.inspector, self.checkouts, self.artifacts)
        self.approvals = ApprovalService(self.store, trusted_operators={"operator"})

    def _contract(self, *, base: str | None = None, scope=("src",)) -> TaskContract:
        return TaskContract(
            repository_id="repo_1", project_id="project_1", contract_id="contract_1",
            base_revision=base or self.inspector.current_sha(self.repo_path),
            dependencies=(), allowed_write_scopes=scope, acceptance_criteria=("tests pass",),
            output_contract={"format": "patch"},
        )

    def _patch_artifact(self, *, attempt="attempt_1", base=None, path="src/app.txt") -> Artifact:
        patch = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n".encode()
        return self.artifacts.put_bytes(kind="patch", content=patch, producer_attempt_id=attempt, base_sha=base or self.inspector.current_sha(self.repo_path))

    def _request(self, artifact: Artifact, contract: TaskContract) -> IntegrationRequest:
        try:
            self.store.save(contract)
        except Exception:
            pass
        if not self.store.query(WorkItem, filters={"work_item_id": "work_1"}):
            self.store.save(Run(workspace_id="ws_1", title="run", run_id="run_1"))
            self.store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id="run_1", status=WorkItemStatus.AWAITING_VERIFICATION))
            self.store.save(Attempt(work_item_id="work_1", attempt_id="attempt_1", status=AttemptStatus.OUTPUT_ACCEPTED, output_artifacts=(artifact,)))
            handoff = Handoff(attempt_id="attempt_1", base_sha=contract.base_revision or "", verification_summary="verified", artifacts=(artifact,))
            self.store.save(handoff.transition(HandoffStatus.READY_FOR_INTEGRATION))
        checkout = self.checkouts.create(
            self.store.get(Repository, "repo_1"), source_path=self.repo_path,
            project_id=contract.project_id, work_item_id="work_1",
            confirmed_base_sha=contract.base_revision,
        )
        return IntegrationRequest(
            repository_id="repo_1", contract=contract, attempt_id="attempt_1",
            artifact=artifact, checkout=checkout, source_path=self.repo_path,
            fencing_token=self.token,
        )

    def test_applies_patch_only_to_integration_checkout(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        result = self.integrator.integrate(self._request(artifact, contract))
        self.assertEqual(result.status, IntegrationStatus.APPLIED)
        self.assertEqual(self.store.query(Attempt, filters={"attempt_id": "attempt_1"})[0].output_artifacts, (artifact,))
        self.assertEqual((self.repo_path / "src" / "app.txt").read_text(), "old\n")
        checkout = Path(self.store.get(type(self._request(artifact, contract).checkout), result.checkout_id).absolute_path)
        self.assertEqual((checkout / "src" / "app.txt").read_text(), "new\n")
        self.assertEqual(result.changed_paths, ("src/app.txt",))

    def test_rejects_scope_and_provenance_mismatch(self) -> None:
        contract = self._contract(scope=("src",))
        artifact = self._patch_artifact(base=contract.base_revision, path="README.md")
        with self.assertRaises(IntegrationFailure) as ctx:
            self.integrator.integrate(self._request(artifact, contract))
        self.assertEqual(ctx.exception.code, "scope_violation")

        wrong = self._patch_artifact(attempt="other", base=contract.base_revision)
        with self.assertRaises(IntegrationFailure) as ctx:
            self.integrator.integrate(self._request(wrong, contract))
        self.assertEqual(ctx.exception.code, "producer_mismatch")

    def test_stale_base_and_conflict_are_structured(self) -> None:
        contract = self._contract(base="0" * 40)
        self.store.save(contract)
        self.store.save(Run(workspace_id="ws_1", title="run", run_id="run_1"))
        self.store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id="run_1", status=WorkItemStatus.AWAITING_VERIFICATION))
        self.store.save(Attempt(work_item_id="work_1", attempt_id="attempt_1", status=AttemptStatus.OUTPUT_ACCEPTED))
        actual_base = self.inspector.current_sha(self.repo_path)
        artifact = self._patch_artifact(base=actual_base)
        handoff = Handoff(
            attempt_id="attempt_1", base_sha=contract.base_revision or "",
            verification_summary="verified", artifacts=(artifact,),
        )
        self.store.save(handoff.transition(HandoffStatus.READY_FOR_INTEGRATION))
        checkout = self.checkouts.create(
            self.store.get(Repository, "repo_1"), source_path=self.repo_path,
            project_id=contract.project_id, work_item_id="work_1",
            confirmed_base_sha=actual_base,
        )
        request = IntegrationRequest(
            repository_id="repo_1", contract=contract, attempt_id="attempt_1",
            artifact=artifact, checkout=checkout, source_path=self.repo_path,
            fencing_token=self.token,
        )
        with self.assertRaises(IntegrationFailure) as ctx:
            self.integrator.integrate(request)
        self.assertEqual(ctx.exception.code, "base_mismatch")

    def test_git_timeout_is_reported_as_structured_integration_failure(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        request = self._request(artifact, contract)
        with patch.object(Integrator, "_apply_patch", side_effect=GitCommandTimeout(["git"])):
            with self.assertRaises(IntegrationFailure) as ctx:
                self.integrator.integrate(request)
        self.assertEqual(ctx.exception.code, "git_timeout")

    def test_dependency_base_ignores_failed_candidate_when_one_commit_is_valid(self) -> None:
        contract = TaskContract(
            repository_id="repo_1", project_id="project_1",
            contract_id="contract_downstream", base_source="integration:contract_upstream",
            dependencies=("contract_upstream",), allowed_write_scopes=("src",),
            acceptance_criteria=("pass",), output_contract={"format": "patch"},
        )
        self.store.save(IntegrationResult(
            integration_result_id="integration_0_failed",
            source_contract_id="contract_upstream", repository_id="repo_1",
            tree_hash="failed", status=IntegrationStatus.CONFLICT,
        ))
        self.store.save(IntegrationResult(
            integration_result_id="integration_1_committed",
            source_contract_id="contract_upstream", repository_id="repo_1",
            tree_hash="committed", commit_sha="sha-valid",
            status=IntegrationStatus.COMMITTED,
        ))
        self.assertEqual(self.integrator._resolve_base_sha(contract), "sha-valid")

    def test_dependency_base_rejects_multiple_committed_candidates(self) -> None:
        contract = TaskContract(
            repository_id="repo_1", project_id="project_1",
            contract_id="contract_ambiguous", base_source="integration:contract_upstream",
            dependencies=("contract_upstream",), allowed_write_scopes=("src",),
            acceptance_criteria=("pass",), output_contract={"format": "patch"},
        )
        for suffix in ("a", "b"):
            self.store.save(IntegrationResult(
                integration_result_id=f"integration_{suffix}",
                source_contract_id="contract_upstream", repository_id="repo_1",
                tree_hash=f"tree-{suffix}", commit_sha=f"sha-{suffix}",
                status=IntegrationStatus.COMMITTED,
            ))
        with self.assertRaises(IntegrationFailure) as raised:
            self.integrator._resolve_base_sha(contract)
        self.assertEqual(raised.exception.code, "base_ambiguous")

    def test_dependency_base_filters_same_dependency_id_by_repository(self) -> None:
        self.store.save(Repository(
            name="other", locator="https://example.test/other.git",
            repository_id="repo_2",
        ))
        contract = TaskContract(
            repository_id="repo_1", project_id="project_1",
            contract_id="contract_repository", base_source="integration:contract_upstream",
            dependencies=("contract_upstream",), allowed_write_scopes=("src",),
            acceptance_criteria=("pass",), output_contract={"format": "patch"},
        )
        self.store.save(IntegrationResult(
            integration_result_id="integration_0_other",
            source_contract_id="contract_upstream", repository_id="repo_2",
            tree_hash="other", commit_sha="sha-other",
            status=IntegrationStatus.COMMITTED,
        ))
        self.store.save(IntegrationResult(
            integration_result_id="integration_1_local",
            source_contract_id="contract_upstream", repository_id="repo_1",
            tree_hash="local", commit_sha="sha-local",
            status=IntegrationStatus.COMMITTED,
        ))
        self.assertEqual(self.integrator._resolve_base_sha(contract), "sha-local")

    def test_git_inspector_timeout_is_reported_as_git_timeout(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        request = self._request(artifact, contract)
        with patch.object(
            GitRepositoryInspector,
            "_run",
            side_effect=GitOperationTimeout("git operation timed out"),
        ):
            with self.assertRaises(IntegrationFailure) as ctx:
                self.integrator.integrate(request)
        self.assertEqual(ctx.exception.code, "git_timeout")

    def test_repository_lock_timeout_is_structured(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        request = self._request(artifact, contract)
        lock_path = self.checkouts._expected_path(request.checkout).parent / ".integration.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            short = Integrator(self.store, self.inspector, self.checkouts, self.artifacts, lock_timeout_seconds=0.05)
            with bounded_flock(descriptor, timeout_seconds=1, resource=str(lock_path)):
                with self.assertRaises(IntegrationFailure) as ctx:
                    short.integrate(request)
                self.assertEqual(ctx.exception.code, "repository_lock_timeout")
        finally:
            os.close(descriptor)

    def test_commit_requires_exact_one_time_grant_and_records_commit_sha(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        result = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        result = self.integrator.await_approval(result, verification_evidence=evidence, fencing_token=self.token)
        params = {"message": "Apply patch"}
        request = ApprovalRequest(
            principal="operator", action="commit", resource="repo:repo_1",
            task_contract_revision=contract.revision, repository_id="repo_1",
            base_sha=contract.base_revision or "", integration_tree_hash=result.tree_hash,
            verification_evidence_digest=evidence.hash, parameters=params, scope=("src",),
        )
        approval = self.approvals.create_request(request)
        grant = self.approvals.issue_grant(approval.request_id, approved_by="operator")
        committed = self.integrator.commit(CommitRequest(
                integration=result, contract=contract, principal="operator", grant_id=grant.grant_id,
                parameters=params, scope=("src",), verification_evidence_digest=evidence.hash,
            message="Apply patch", fencing_token=self.token,
        ), self.approvals)
        self.assertEqual(committed.status, IntegrationStatus.COMMITTED)
        self.assertTrue(committed.commit_sha)
        with self.assertRaises(IntegrationFailure):
            self.integrator.commit(CommitRequest(
                integration=committed, contract=contract, principal="operator", grant_id=grant.grant_id,
                parameters=params, scope=("src",), verification_evidence_digest=evidence.hash,
                message="Apply patch", fencing_token=self.token,
            ), self.approvals)

    def test_reconcile_commit_after_git_succeeded_before_sqlite_finalize(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        integration = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = self.integrator.await_approval(integration, verification_evidence=evidence, fencing_token=self.token)
        params = {"message": "Recover commit"}
        approval = self.approvals.create_request(ApprovalRequest(
            principal="operator", action="commit", resource="repo:repo_1",
            task_contract_revision=contract.revision, repository_id="repo_1",
            base_sha=contract.base_revision or "", integration_tree_hash=integration.tree_hash,
            verification_evidence_digest=evidence.hash, parameters=params, scope=("src",),
        ))
        grant = self.approvals.issue_grant(approval.request_id, approved_by="operator")
        checkout = self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Checkout"]).Checkout, integration.checkout_id)
        subprocess.run(["git", "-C", checkout.absolute_path, "commit", "-m", "Recover commit"], capture_output=True, text=True, check=True)
        outcome = self.integrator.reconcile_commits(fencing_token=self.token)
        self.assertEqual(outcome[0]["status"], "committed")
        recovered = self.store.get(IntegrationResult, integration.integration_result_id)
        self.assertEqual(recovered.status, IntegrationStatus.COMMITTED)
        self.assertTrue(recovered.commit_sha)
        self.assertEqual(self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["ApprovalGrant"]).ApprovalGrant, grant.grant_id).status.value, "consumed")

    def test_sqlite_finalize_failure_preserves_git_commit_for_reconciliation(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        integration = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = self.integrator.await_approval(integration, verification_evidence=evidence, fencing_token=self.token)
        params = {"message": "Injected finalize failure"}
        approval = self.approvals.create_request(ApprovalRequest(
            principal="operator", action="commit", resource="repo:repo_1",
            task_contract_revision=contract.revision, repository_id="repo_1",
            base_sha=contract.base_revision or "", integration_tree_hash=integration.tree_hash,
            verification_evidence_digest=evidence.hash, parameters=params, scope=("src",),
        ))
        grant = self.approvals.issue_grant(approval.request_id, approved_by="operator")
        original = self.store.consume_approval_and_update_integration
        failures = {"remaining": 1}

        def fail_once(*args, **kwargs):
            if failures["remaining"]:
                failures["remaining"] -= 1
                raise RuntimeError("injected sqlite finalize failure")
            return original(*args, **kwargs)

        self.store.consume_approval_and_update_integration = fail_once  # type: ignore[method-assign]
        with self.assertRaises(IntegrationFailure) as ctx:
            self.integrator.commit(CommitRequest(
                integration=integration, contract=contract, principal="operator", grant_id=grant.grant_id,
                parameters=params, scope=("src",), verification_evidence_digest=evidence.hash,
                message="Injected finalize failure", fencing_token=self.token,
            ), self.approvals)
        self.assertEqual(ctx.exception.code, "commit_finalize_failed")
        checkout = self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Checkout"]).Checkout, integration.checkout_id)
        self.assertNotEqual(self.inspector.current_sha(checkout.absolute_path), contract.base_revision)
        self.assertEqual(self.integrator._head_tree_hash(checkout.absolute_path), integration.tree_hash)
        self.assertTrue(any(event.kind == "integration.commit_finalize_failed" for event in self.store.events()))

        self.store.consume_approval_and_update_integration = original  # type: ignore[method-assign]
        recovered = self.integrator.reconcile_commits(fencing_token=self.token)
        self.assertEqual(recovered[0]["status"], "committed")
        self.assertEqual(self.store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.COMMITTED)
        self.assertEqual(self.integrator.reconcile_commits(fencing_token=self.token), ())

    def test_reconciliation_blocks_without_grant_and_records_event(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        integration = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = self.integrator.await_approval(integration, verification_evidence=evidence, fencing_token=self.token)
        checkout = self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Checkout"]).Checkout, integration.checkout_id)
        subprocess.run(["git", "-C", checkout.absolute_path, "commit", "-am", "Unapproved commit"], capture_output=True, text=True, check=True)
        outcome = self.integrator.reconcile_commits(fencing_token=self.token)
        self.assertEqual(outcome[0]["status"], "blocked")
        self.assertEqual(outcome[0]["reason"], "matching_grant_missing")
        self.assertTrue(any(event.kind == "integration.reconciliation" and event.payload.get("reason") == "matching_grant_missing" for event in self.store.events()))

    def test_reconciliation_blocks_when_multiple_unbound_grants_match(self) -> None:
        """Recovery must not guess between grants for an unbound legacy row."""
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        integration = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = self.integrator.await_approval(integration, verification_evidence=evidence, fencing_token=self.token)
        for principal, message in (("operator", "first"), ("operator-2", "second")):
            approval = self.approvals.create_request(ApprovalRequest(
                principal=principal, action="commit", resource="repo:repo_1",
                task_contract_revision=contract.revision, repository_id="repo_1",
                base_sha=contract.base_revision or "", integration_tree_hash=integration.tree_hash,
                verification_evidence_digest=evidence.hash, parameters={"message": message}, scope=("src",),
            ))
            self.approvals.issue_grant(approval.request_id, approved_by="operator")
        checkout = self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Checkout"]).Checkout, integration.checkout_id)
        subprocess.run(["git", "-C", checkout.absolute_path, "commit", "-m", "first"], capture_output=True, text=True, check=True)
        outcome = self.integrator.reconcile_commits(fencing_token=self.token)
        self.assertEqual(outcome[0]["status"], "blocked")
        self.assertEqual(outcome[0]["reason"], "matching_grant_missing")
        self.assertEqual(self.store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.AWAITING_APPROVAL)

    def test_reconciliation_rejects_same_tree_with_wrong_parent(self) -> None:
        contract = self._contract()
        artifact = self._patch_artifact(base=contract.base_revision)
        integration = self.integrator.integrate(self._request(artifact, contract))
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = self.integrator.await_approval(integration, verification_evidence=evidence, fencing_token=self.token)
        params = {"message": "Wrong parent"}
        approval = self.approvals.create_request(ApprovalRequest(
            principal="operator", action="commit", resource="repo:repo_1",
            task_contract_revision=contract.revision, repository_id="repo_1",
            base_sha=contract.base_revision or "", integration_tree_hash=integration.tree_hash,
            verification_evidence_digest=evidence.hash, parameters=params, scope=("src",),
        ))
        self.approvals.issue_grant(approval.request_id, approved_by="operator")
        checkout = self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Checkout"]).Checkout, integration.checkout_id)
        # Replace the expected base with a different parent, then recreate the
        # exact integration tree. A tree-only recovery check would incorrectly
        # finalize this commit.
        subprocess.run(["git", "-C", checkout.absolute_path, "reset", "--hard", contract.base_revision], check=True, capture_output=True)
        subprocess.run(["git", "-C", checkout.absolute_path, "commit", "--allow-empty", "-m", "alternate parent"], check=True, capture_output=True)
        subprocess.run(["git", "-C", checkout.absolute_path, "apply", "--index", "-"], input=self.artifacts.get(artifact), check=True, capture_output=True)
        subprocess.run(["git", "-C", checkout.absolute_path, "commit", "-m", "Wrong parent"], check=True, capture_output=True)
        outcome = self.integrator.reconcile_commits(fencing_token=self.token)
        self.assertEqual(outcome[0]["status"], "conflict")
        self.assertEqual(outcome[0]["reason"], "git_parent_mismatch")
        self.assertEqual(self.store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.CONFLICT)


if __name__ == "__main__":
    unittest.main()

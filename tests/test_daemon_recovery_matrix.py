import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_dev_platform.config import Settings
from agent_dev_platform.control_plane.models import (
    ApprovalGrant,
    ApprovalRequest,
    Artifact,
    Attempt,
    AttemptStatus,
    Handoff,
    HandoffStatus,
    IntegrationResult,
    IntegrationStatus,
    Project,
    Repository,
    Run,
    TaskContract,
    WorkItem,
    WorkItemStatus,
    Workspace,
    utc_now,
)
from agent_dev_platform.execution.approvals import ApprovalService
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.integrator import IntegrationRequest, Integrator
from agent_dev_platform.interfaces.daemon import Daemon
from agent_dev_platform.workspace.git import CheckoutManager, GitRepositoryInspector


class DaemonRecoveryMatrixTests(unittest.TestCase):
    def _settings(self, root: Path, repository: Path) -> Settings:
        data = root / "data"
        return Settings(
            db_path=str(root / "state.sqlite"),
            scripts_dir="scripts/remote",
            http_host="127.0.0.1",
            http_port=0,
            data_dir=str(data),
            token_path=str(data / "token"),
            endpoint_path=str(data / "endpoint.json"),
            daemon_lock_path=str(data / "daemon.lock"),
            checkout_root=str(root / "checkouts"),
            artifact_root=str(root / "artifacts"),
            workspace_root=str(repository),
        )

    def _repository(self, root: Path) -> Path:
        repository = root / "repo"
        repository.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repository, check=True)
        subprocess.run(["git", "config", "user.email", "recovery@example.com"], cwd=repository, check=True)
        subprocess.run(["git", "config", "user.name", "Recovery"], cwd=repository, check=True)
        (repository / "src").mkdir()
        (repository / "src" / "app.txt").write_text("old\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=repository, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
        return repository

    def _prepare_commit(self, daemon: Daemon, repository: Path) -> tuple[IntegrationResult, ApprovalGrant, Path]:
        store = daemon.service.control_plane_store  # type: ignore[union-attr]
        token = daemon.service.fencing_token  # type: ignore[union-attr]
        inspector = GitRepositoryInspector()
        state = inspector.inspect(repository)
        store.save(Workspace(name="ws", workspace_id="ws_1"))
        store.save(Repository(name="repo", locator="https://example.test/repo.git", repository_id="repo_1", fingerprint=state.fingerprint))
        store.save(Project(repository_id="repo_1", name="app", relative_root=".", project_id="project_1"))
        contract = TaskContract(
            repository_id="repo_1", project_id="project_1", contract_id="contract_1",
            base_revision=state.head_sha, dependencies=(), allowed_write_scopes=("src",),
            acceptance_criteria=("tests pass",), output_contract={"format": "patch"},
        )
        store.save(contract)
        store.save(Run(workspace_id="ws_1", title="recovery", run_id="run_1"))
        store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id="run_1", status=WorkItemStatus.AWAITING_VERIFICATION))
        patch = b"diff --git a/src/app.txt b/src/app.txt\n--- a/src/app.txt\n+++ b/src/app.txt\n@@ -1 +1 @@\n-old\n+new\n"
        artifacts = ArtifactStore(daemon.artifact_root, store)
        artifact = artifacts.put_bytes(kind="patch", content=patch, producer_attempt_id="attempt_1", base_sha=state.head_sha)
        store.save(Attempt(work_item_id="work_1", attempt_id="attempt_1", status=AttemptStatus.OUTPUT_ACCEPTED, output_artifacts=(artifact,)))
        handoff = Handoff(attempt_id="attempt_1", base_sha=state.head_sha or "", verification_summary="verified", artifacts=(artifact,))
        store.save(handoff.transition(HandoffStatus.READY_FOR_INTEGRATION))
        integrator = Integrator(store, inspector, CheckoutManager(daemon.checkout_root, store, inspector), artifacts)
        request = IntegrationRequest(
            repository_id="repo_1", contract=contract, attempt_id="attempt_1", artifact=artifact,
            checkout=integrator.checkouts.create(
                store.get(Repository, "repo_1"), source_path=repository, project_id="project_1",
                work_item_id="work_1", confirmed_base_sha=state.head_sha,
            ),
            source_path=repository, fencing_token=token,
        )
        integration = integrator.integrate(request)
        evidence = artifacts.put_bytes(
            kind="verification-report", content=b'{"blockers": [], "completion_checks": []}',
            metadata={"passed": True, "blockers": ()},
        )
        integration = integrator.await_approval(integration, verification_evidence=evidence, fencing_token=daemon.service.fencing_token or 0)
        approval_service = ApprovalService(store, trusted_operators={"operator"})
        approval = approval_service.create_request(ApprovalRequest(
            principal="operator", action="commit", resource="repo:repo_1",
            task_contract_revision=contract.revision, repository_id="repo_1", base_sha=state.head_sha or "",
            integration_tree_hash=integration.tree_hash, verification_evidence_digest=evidence.hash,
            parameters={"message": "Recovered commit"}, scope=("src",),
        ))
        grant = approval_service.issue_grant(approval.request_id, approved_by="operator")
        checkout = Path(request.checkout.absolute_path)
        return integration, grant, checkout

    def test_restart_reconciles_git_commit_then_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = self._repository(root)
            settings = self._settings(root, repository)
            first = Daemon(settings)
            first.start()
            integration, grant, checkout = self._prepare_commit(first, repository)
            subprocess.run(["git", "-C", str(checkout), "commit", "-m", "Recovered commit"], check=True, capture_output=True)
            first.stop()

            second = Daemon(settings)
            second.start()
            try:
                store = second.service.control_plane_store  # type: ignore[union-attr]
                recovered = store.get(IntegrationResult, integration.integration_result_id)
                self.assertEqual(recovered.status, IntegrationStatus.COMMITTED)
                self.assertEqual(store.get(ApprovalGrant, grant.grant_id).status.value, "consumed")
                self.assertTrue(any(event.kind == "integration.reconciliation" and event.payload.get("status") == "committed" for event in store.events()))
                # Terminal rows are not scanned again, so restart reconciliation
                # cannot consume a second grant or create a second event.
                event_count = len([event for event in store.events() if event.kind == "integration.reconciliation" and event.payload.get("status") == "committed"])
            finally:
                second.stop()
            third = Daemon(settings)
            third.start()
            try:
                store = third.service.control_plane_store  # type: ignore[union-attr]
                self.assertEqual(store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.COMMITTED)
                self.assertEqual(len([event for event in store.events() if event.kind == "integration.reconciliation" and event.payload.get("status") == "committed"]), event_count)
            finally:
                third.stop()

    def test_restart_blocks_git_commit_without_matching_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = self._repository(root)
            settings = self._settings(root, repository)
            daemon = Daemon(settings)
            daemon.start()
            integration, _grant, checkout = self._prepare_commit(daemon, repository)
            subprocess.run(["git", "-C", str(checkout), "commit", "-m", "Unapproved commit"], check=True, capture_output=True)
            # Delete the only grant before the daemon restart.  The Git commit
            # remains observable, but SQLite must refuse to adopt it.
            store = daemon.service.control_plane_store  # type: ignore[union-attr]
            grant = store.query(ApprovalGrant)[0]
            # Consuming the grant makes it unavailable for reconciliation
            # while leaving a durable audit row; this simulates a crash after
            # a competing finalize consumed authorization.
            store.consume_approval(grant, fencing_token=daemon.service.fencing_token)  # type: ignore[union-attr]
            daemon.stop()
            restarted = Daemon(settings)
            restarted.start()
            try:
                store = restarted.service.control_plane_store  # type: ignore[union-attr]
                self.assertEqual(store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.AWAITING_APPROVAL)
                self.assertTrue(any(event.kind == "integration.reconciliation" and event.payload.get("reason") == "matching_grant_missing" for event in store.events()))
            finally:
                restarted.stop()

    def test_restart_marks_unexpected_head_as_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = self._repository(root)
            settings = self._settings(root, repository)
            daemon = Daemon(settings)
            daemon.start()
            integration, _grant, checkout = self._prepare_commit(daemon, repository)
            (checkout / "src" / "app.txt").write_text("unexpected\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(checkout), "add", "src/app.txt"], check=True)
            subprocess.run(["git", "-C", str(checkout), "commit", "-m", "Unexpected commit"], check=True, capture_output=True)
            daemon.stop()
            restarted = Daemon(settings)
            restarted.start()
            try:
                store = restarted.service.control_plane_store  # type: ignore[union-attr]
                self.assertEqual(store.get(IntegrationResult, integration.integration_result_id).status, IntegrationStatus.CONFLICT)
                self.assertTrue(any(event.kind == "integration.reconciliation" and event.payload.get("status") == "conflict" for event in store.events()))
            finally:
                restarted.stop()


if __name__ == "__main__":
    unittest.main()

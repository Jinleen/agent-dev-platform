import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_dev_platform.control_plane.models import ApprovalGrantStatus, ApprovalRequest
from agent_dev_platform.control_plane.sqlite_store import FencingConflict, SQLiteControlPlaneStore
from agent_dev_platform.execution.approvals import ApprovalDenied, ApprovalService, UnsupportedAction


UTC = timezone.utc


class ApprovalServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = SQLiteControlPlaneStore(Path(self.temp_dir.name) / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.token = self.store.activate_daemon("daemon", "epoch_1")
        self.service = ApprovalService(self.store, trusted_operators={"alice"})

    def _request(self, *, action="commit") -> ApprovalRequest:
        return ApprovalRequest(principal="operator", action=action, resource="repo:repo_1", task_contract_revision=1, repository_id="repo_1", base_sha="base", integration_tree_hash="tree", verification_evidence_digest="evidence", parameters={"message": "feat"}, scope=("src",), expires_at=datetime.now(UTC) + timedelta(minutes=5))

    def test_only_trusted_operator_can_issue_and_grant_is_exactly_bound(self) -> None:
        request = self.service.create_request(self._request())
        with self.assertRaises(ApprovalDenied):
            self.service.issue_grant(request.request_id, approved_by="mallory")
        grant = self.service.issue_grant(request.request_id, approved_by="alice")
        self.assertTrue(self.service.authorize(grant.grant_id, action="commit", resource="repo:repo_1", digest="tree", parameters={"message": "feat"}, scope=("src",), principal="operator", task_contract_revision=1, repository_id="repo_1", base_sha="base", verification_evidence_digest="evidence"))
        consumed = self.service.consume_authorized(grant.grant_id, action="commit", resource="repo:repo_1", digest="tree", parameters={"message": "feat"}, scope=("src",), principal="operator", task_contract_revision=1, repository_id="repo_1", base_sha="base", verification_evidence_digest="evidence", fencing_token=self.token)
        self.assertEqual(consumed.status, ApprovalGrantStatus.CONSUMED)
        self.assertFalse(self.service.authorize(grant.grant_id, action="commit", resource="repo:repo_1", digest="tree", parameters={"message": "feat"}, scope=("src",), principal="operator", task_contract_revision=1, repository_id="repo_1", base_sha="base", verification_evidence_digest="evidence"))

    def test_push_pr_issue_and_merge_are_explicitly_unsupported(self) -> None:
        for action in ("push", "pr", "issue", "merge"):
            with self.subTest(action=action), self.assertRaises(UnsupportedAction):
                self.service.create_request(self._request(action=action))

    def test_mismatched_digest_or_scope_is_denied_without_consuming(self) -> None:
        request = self.service.create_request(self._request())
        grant = self.service.issue_grant(request.request_id, approved_by="alice")
        with self.assertRaises(ApprovalDenied):
            self.service.consume_authorized(grant.grant_id, action="commit", resource="repo:repo_1", digest="wrong", parameters={"message": "feat"}, scope=("src",), principal="operator", task_contract_revision=1, repository_id="repo_1", base_sha="base", verification_evidence_digest="evidence", fencing_token=self.token)
        self.assertEqual(self.store.get(type(grant), grant.grant_id).status, ApprovalGrantStatus.ACTIVE)

    def test_malformed_scope_is_denied_and_expired_request_cannot_grant(self) -> None:
        request = self.service.create_request(self._request())
        grant = self.service.issue_grant(request.request_id, approved_by="alice")
        self.assertFalse(self.service.authorize(
            grant.grant_id,
            action="commit", resource="repo:repo_1", digest="tree",
            parameters={"message": "feat"}, scope=("../outside",), principal="operator",
            task_contract_revision=1, repository_id="repo_1", base_sha="base",
            verification_evidence_digest="evidence",
        ))
        expired = self._request()
        expired = ApprovalRequest(
            principal=expired.principal, action=expired.action, resource=expired.resource,
            task_contract_revision=expired.task_contract_revision, repository_id=expired.repository_id,
            base_sha=expired.base_sha, integration_tree_hash=expired.integration_tree_hash,
            verification_evidence_digest=expired.verification_evidence_digest, parameters=expired.parameters,
            scope=expired.scope, created_at=datetime.now(UTC) - timedelta(minutes=5),
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
        stored = self.service.create_request(expired)
        with self.assertRaises(ApprovalDenied):
            self.service.issue_grant(stored.request_id, approved_by="alice")


if __name__ == "__main__":
    unittest.main()

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from agent_dev_platform.control_plane.models import (
    ApprovalGrant,
    ApprovalGrantStatus,
    ApprovalRequest,
    Artifact,
    Attempt,
    AttemptStatus,
    Checkout,
    CheckoutStatus,
    ContextBundle,
    ContextSource,
    Decision,
    Event,
    Handoff,
    HandoffStatus,
    InstructionManifest,
    Lease,
    LeaseStatus,
    Project,
    ProjectBinding,
    Repository,
    Run,
    RunStatus,
    TaskContract,
    TrustLevel,
    WorkItem,
    WorkItemStatus,
    Workspace,
)


UTC = timezone.utc


class ControlPlaneModelTests(unittest.TestCase):
    def test_workspace_tracks_independent_and_monorepo_projects_without_path_identity(self) -> None:
        workspace = Workspace(name="demo")
        repo_a = Repository(name="alpha", locator="git@example.com:team/alpha.git")
        repo_c = Repository(name="gamma", locator="git@example.com:team/gamma.git")
        repo_b = Repository(name="mono", locator="git@example.com:team/mono.git")
        project_a = Project(repository_id=repo_a.repository_id, name="alpha", relative_root=".")
        project_d = Project(repository_id=repo_c.repository_id, name="gamma", relative_root=".")
        project_b = Project(repository_id=repo_b.repository_id, name="frontend", relative_root="apps/frontend")
        project_c = Project(repository_id=repo_b.repository_id, name="backend", relative_root="services/backend")
        binding_a = ProjectBinding(workspace_id=workspace.workspace_id, project_id=project_a.project_id,
                                   repository_id=repo_a.repository_id, absolute_path="/work/alpha")
        binding_b = ProjectBinding(workspace_id=workspace.workspace_id, project_id=project_b.project_id,
                                   repository_id=repo_b.repository_id, absolute_path="/work/mono")
        binding_c = ProjectBinding(workspace_id=workspace.workspace_id, project_id=project_c.project_id,
                                   repository_id=repo_b.repository_id, absolute_path="/work/mono")
        binding_d = ProjectBinding(workspace_id=workspace.workspace_id, project_id=project_d.project_id,
                                   repository_id=repo_c.repository_id, absolute_path="/work/gamma")
        bound = (workspace.bind(repo_a, project_a, binding_a)
                 .bind(repo_c, project_d, binding_d)
                 .bind(repo_b, project_b, binding_b)
                 .bind(repo_b, project_c, binding_c))

        self.assertEqual(len(bound.repositories), 3)
        self.assertEqual(len(bound.projects), 4)
        self.assertEqual(project_b.repository_id, project_c.repository_id)
        moved = binding_b.rebind("/new/mono")
        self.assertEqual(moved.binding_id, binding_b.binding_id)
        self.assertEqual(moved.project_id, project_b.project_id)
        self.assertEqual(moved.repository_id, repo_b.repository_id)

    def test_repository_locator_is_sanitized_at_the_model_boundary(self) -> None:
        repository = Repository(
            name="safe",
            locator="https://user:password@example.test/org/app.git?token=hidden#fragment",
        )

        self.assertEqual(repository.locator, "https://example.test/org/app.git")
        for locator in (
            "file:///tmp/repository",
            "/tmp/repository",
            "ext::helper repo",
            "custom::helper repo",
        ):
            with self.subTest(locator=locator), self.assertRaisesRegex(
                ValueError, "portable and credential-safe"
            ):
                Repository(name="unsafe", locator=locator)

    def test_project_relative_root_rejects_empty_parent_escape_and_absolute(self) -> None:
        for value in ("", "..", "../outside", "/absolute", "apps/../../outside"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    Project(repository_id="repo_1", name="bad", relative_root=value)
        normalized = Project(repository_id="repo_1", name="normalized", relative_root="apps/../services/api")
        self.assertEqual(normalized.relative_root, "services/api")

    def test_work_item_transition_is_immutable_and_increments_revision(self) -> None:
        item = WorkItem(title="Implement feature", task_contract_id="contract_1")
        ready = item.transition(WorkItemStatus.READY)
        leased = ready.transition(WorkItemStatus.LEASED)
        running = leased.transition(WorkItemStatus.RUNNING)
        awaiting = running.transition(WorkItemStatus.AWAITING_VERIFICATION)
        integrable = awaiting.transition(WorkItemStatus.READY_FOR_INTEGRATION)
        integrating = integrable.transition(WorkItemStatus.INTEGRATING)
        verified = integrating.transition(WorkItemStatus.VERIFIED)
        succeeded = verified.transition(WorkItemStatus.SUCCEEDED)
        self.assertEqual(item.status, WorkItemStatus.PENDING)
        self.assertEqual(item.revision, 0)
        self.assertEqual((ready.revision, leased.revision, running.revision), (1, 2, 3))
        self.assertEqual(succeeded.revision, 8)
        self.assertTrue(succeeded.is_terminal)
        with self.assertRaises(ValueError):
            running.transition(WorkItemStatus.SUCCEEDED)
        with self.assertRaises(ValueError):
            succeeded.transition(WorkItemStatus.RUNNING)
        retryable = WorkItem(status=WorkItemStatus.RETRYABLE, title="retry", task_contract_id="contract_1")
        for skipped_gate in (WorkItemStatus.LEASED, WorkItemStatus.RUNNING):
            with self.subTest(skipped_gate=skipped_gate):
                with self.assertRaises(ValueError):
                    retryable.transition(skipped_gate)

    def test_attempt_output_acceptance_does_not_succeed_work_item(self) -> None:
        attempt = Attempt(work_item_id="work_1")
        running = attempt.transition(AttemptStatus.RUNNING)
        accepted = running.transition(AttemptStatus.OUTPUT_ACCEPTED)
        item = WorkItem(work_item_id="work_1", title="feature", task_contract_id="contract_1")
        self.assertEqual(accepted.status, AttemptStatus.OUTPUT_ACCEPTED)
        self.assertNotEqual(item.status, WorkItemStatus.SUCCEEDED)
        self.assertFalse(item.releases_dependencies)
        with self.assertRaises(ValueError):
            Attempt(work_item_id="work_1", status=AttemptStatus.FAILED).transition(AttemptStatus.RUNNING)

    def test_other_versioned_snapshots_have_terminal_transitions(self) -> None:
        run = Run(workspace_id="workspace_1", title="demo").transition(RunStatus.READY).transition(RunStatus.RUNNING)
        failed_run = run.transition(RunStatus.FAILED)
        self.assertTrue(failed_run.is_terminal)
        self.assertEqual(failed_run.revision, 3)
        with self.assertRaises(ValueError):
            failed_run.transition(RunStatus.RUNNING)

        checkout = Checkout(repository_id="repo_1", absolute_path="/work/checkout", base_sha="base")
        ready = checkout.transition(CheckoutStatus.PROVISIONING).transition(CheckoutStatus.READY)
        cleaned = ready.transition(CheckoutStatus.RELEASED).transition(CheckoutStatus.CLEANED)
        self.assertTrue(cleaned.is_terminal)
        self.assertEqual(checkout.revision, 0)
        with self.assertRaises(ValueError):
            cleaned.transition(CheckoutStatus.ACTIVE)

    def test_task_contract_requires_complete_base_and_output_contract(self) -> None:
        valid = {
            "repository_id": "repo_1",
            "project_id": "project_1",
            "base_revision": "sha",
            "dependencies": (),
            "allowed_write_scopes": ("src",),
            "acceptance_criteria": ("tests pass",),
            "output_contract": {"format": "patch"},
        }
        for field_name in ("base_revision", "dependencies", "allowed_write_scopes", "acceptance_criteria", "output_contract"):
            with self.subTest(field_name=field_name):
                invalid = dict(valid)
                invalid[field_name] = None
                with self.assertRaises(ValueError):
                    TaskContract(**invalid)
        with self.assertRaises(ValueError):
            TaskContract(**valid, base_source="integration:upstream")
        with self.assertRaises(ValueError):
            TaskContract(repository_id="repo_1", project_id="project_1", dependencies=(),
                         allowed_write_scopes=("src",), acceptance_criteria=("tests pass",), output_contract={})
        contract = TaskContract(repository_id="repo_1", project_id="project_1", base_revision="sha",
                                dependencies=(), allowed_write_scopes=("src",),
                                acceptance_criteria=("tests pass",), output_contract={"format": "patch"})
        self.assertEqual(contract.allowed_write_scopes, ("src",))
        self.assertEqual(contract.to_dict()["base_revision"], "sha")

        self.assertEqual(
            TaskContract.normalize_write_scopes(
                ("src/main.py", "src", "src", "docs\\guide")
            ),
            ("src", "docs/guide"),
        )
        for unsafe in (("../outside",), ("C:\\work",), ("/tmp",)):
            with self.subTest(unsafe=unsafe), self.assertRaises(ValueError):
                TaskContract.normalize_write_scopes(unsafe)

    def test_task_contract_rejects_overlapping_scopes_without_dependency(self) -> None:
        first = TaskContract(repository_id="repo_1", project_id="project_1", base_revision="sha",
                             dependencies=(), allowed_write_scopes=("src",),
                             acceptance_criteria=("a",), output_contract={"format": "patch"})
        second = TaskContract(repository_id="repo_1", project_id="project_1", base_revision="sha",
                              dependencies=(), allowed_write_scopes=("src/main.py",),
                              acceptance_criteria=("b",), output_contract={"format": "patch"})
        with self.assertRaises(ValueError):
            TaskContract.validate_compatible(first, second)

    def test_task_contract_dependency_requires_integration_result_base(self) -> None:
        with self.assertRaises(ValueError):
            TaskContract(repository_id="repo_1", project_id="project_1", base_revision="sha",
                         dependencies=("upstream",), allowed_write_scopes=("src",),
                         acceptance_criteria=("a",), output_contract={"format": "patch"})
        with self.assertRaises(ValueError):
            TaskContract(repository_id="repo_1", project_id="project_1", dependencies=("upstream",),
                         base_source="integration:other", allowed_write_scopes=("src",),
                         acceptance_criteria=("a",), output_contract={"format": "patch"})
        contract = TaskContract(repository_id="repo_1", project_id="project_1", dependencies=("upstream",),
                                base_source="integration:upstream", allowed_write_scopes=("src",),
                                acceptance_criteria=("a",), output_contract={"format": "patch"})
        self.assertEqual(contract.base_source, "integration:upstream")

        upstream = TaskContract(repository_id="repo_1", project_id="project_1", contract_id="upstream", base_revision="sha",
                                dependencies=(), allowed_write_scopes=("src",),
                                acceptance_criteria=("a",), output_contract={"format": "patch"})
        TaskContract.validate_compatible(upstream, contract)

        unrelated = TaskContract(repository_id="repo_1", project_id="project_1", dependencies=("other",),
                                  base_source="integration:other", allowed_write_scopes=("src",),
                                  acceptance_criteria=("a",), output_contract={"format": "patch"})
        with self.assertRaises(ValueError):
            TaskContract.validate_compatible(upstream, unrelated)

    def test_nested_contract_data_is_snapshot_immutable(self) -> None:
        output_contract = {"format": "patch", "options": ["binary"]}
        contract = TaskContract(repository_id="repo_1", project_id="project_1", base_revision="sha",
                                dependencies=(), allowed_write_scopes=("src",),
                                acceptance_criteria=("tests pass",), output_contract=output_contract)
        output_contract["options"].append("full-index")
        self.assertEqual(contract.to_dict()["output_contract"]["options"], ["binary"])
        with self.assertRaises(TypeError):
            contract.output_contract["format"] = "other"  # type: ignore[index]

    def test_context_bundle_and_lease_require_source_evidence(self) -> None:
        artifact = Artifact(kind="input", hash="abc123", uri="memory://input")
        manifest = InstructionManifest(entries=("AGENTS.md",), manifest_hash="mhash")
        source = ContextSource(source_id="repo", revision="r1", hash="shash", trust=TrustLevel.TRUSTED)
        bundle = ContextBundle(sources=(source,), instruction_manifest=manifest, input_artifacts=(artifact,))
        bundle.validate()
        lease = Lease(work_item_id="work_1", attempt_id="attempt_1", context_bundle=bundle,
                      holder="worker", expires_at=datetime.now(UTC) + timedelta(minutes=5))
        lease.validate()
        with self.assertRaises(ValueError):
            Lease(work_item_id="work_1", attempt_id="attempt_1", context_bundle=ContextBundle(),
                  holder="worker", expires_at=datetime.now(UTC) + timedelta(minutes=5)).validate()
        with self.assertRaises(ValueError):
            ContextSource(source_id="repo", revision="r1", hash="shash", trust="workspace")
        with self.assertRaises(ValueError):
            Artifact(kind="input", hash="", uri="memory://input")

    def test_handoff_cannot_become_integrable_without_evidence(self) -> None:
        artifact = Artifact(kind="patch", hash="patchhash", uri="memory://patch")
        handoff = Handoff(attempt_id="attempt_1", base_sha="base", verification_summary="pytest passed",
                          artifacts=(artifact,), decisions=(Decision(kind="scope", outcome="kept"),),
                          risks=("none",), incomplete_items=())
        ready = handoff.transition(HandoffStatus.READY_FOR_INTEGRATION)
        self.assertTrue(ready.is_integrable)
        with self.assertRaises(ValueError):
            Handoff(attempt_id="attempt_1", base_sha="base").transition(HandoffStatus.READY_FOR_INTEGRATION)

    def test_approval_grant_is_exact_and_one_time(self) -> None:
        expires = datetime.now(UTC) + timedelta(minutes=5)
        request = ApprovalRequest(principal="alice", action="integrate", resource="repo:repo_1",
                                  task_contract_revision=2, repository_id="repo_1", base_sha="base",
                                  patch_hash="patch", verification_evidence_digest="evidence",
                                  parameters={"mode": "fast"}, scope=("src",), expires_at=expires)
        grant = ApprovalGrant.from_request(request)
        with self.assertRaises(ValueError):
            replace(grant, action="push").validate_against(request)
        bound = {
            "principal": "alice",
            "task_contract_revision": 2,
            "repository_id": "repo_1",
            "base_sha": "base",
            "verification_evidence_digest": "evidence",
        }
        self.assertTrue(grant.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                        parameters={"mode": "fast"}, scope=("src",), **bound))
        self.assertFalse(grant.authorize(action="push", resource="repo:repo_1", digest="patch",
                                         parameters={"mode": "fast"}, scope=("src",), **bound))
        self.assertFalse(grant.authorize(action="integrate", resource="repo:repo_2", digest="patch",
                                         parameters={"mode": "fast"}, scope=("src",), **bound))
        self.assertFalse(grant.authorize(action="integrate", resource="repo:repo_1", digest="other",
                                         parameters={"mode": "fast"}, scope=("src",), **bound))
        wrong_principal = dict(bound, principal="mallory")
        self.assertFalse(grant.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                         parameters={"mode": "fast"}, scope=("src",), **wrong_principal))
        self.assertFalse(grant.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                         parameters={"mode": "fast", "force": True}, scope=("src",), **bound))
        self.assertFalse(grant.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                         parameters={"mode": "fast"}, scope=("src",),
                                         now=expires + timedelta(seconds=1), **bound))
        narrow_request = ApprovalRequest(principal="alice", action="integrate", resource="repo:repo_1",
                                         task_contract_revision=2, repository_id="repo_1", base_sha="base",
                                         patch_hash="patch", verification_evidence_digest="evidence",
                                         parameters={"mode": "fast"}, scope=("src/file.py",), expires_at=expires)
        narrow_grant = ApprovalGrant.from_request(narrow_request)
        self.assertFalse(narrow_grant.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                                parameters={"mode": "fast"}, scope=("src",), **bound))
        consumed = grant.consume()
        self.assertEqual(consumed.status, ApprovalGrantStatus.CONSUMED)
        self.assertEqual(consumed.revision, grant.revision + 1)
        self.assertFalse(consumed.authorize(action="integrate", resource="repo:repo_1", digest="patch",
                                            parameters={"mode": "fast"}, scope=("src",), **bound))

    def test_event_and_datetime_are_utc_aware(self) -> None:
        event = Event(kind="work_item.created", entity_id="work_1", payload={})
        self.assertIsNotNone(event.created_at.tzinfo)
        self.assertEqual(event.created_at.utcoffset(), timedelta(0))


if __name__ == "__main__":
    unittest.main()

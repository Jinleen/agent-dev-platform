import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_service import (
    CommandError,
    ControlService,
    RevisionConflict,
    StateConflict,
)
from agent_dev_platform.control_plane.migrations import CURRENT_SCHEMA_VERSION
from agent_dev_platform.control_plane.models import Project as ControlPlaneProject
from agent_dev_platform.control_plane.models import (
    Artifact, Attempt, AttemptStatus, Checkout, Handoff, HandoffStatus, IntegrationResult, IntegrationStatus, ProjectBinding,
    ProjectCapsuleSnapshot, Repository, Run, RunStatus, TaskContract, WorkItem,
    WorkItemStatus, Workspace,
)
from agent_dev_platform.control_plane.models import ContextBundle, ContextSource, InstructionManifest, TrustLevel
from agent_dev_platform.execution.providers.fake import FakeWorkerProvider
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.approvals import ApprovalService
from agent_dev_platform.execution.integrator import Integrator
from agent_dev_platform.execution.providers.codex_app_server import (
    CodexAppServerProvider,
    StaticCodexTransport,
)
from agent_dev_platform.models import Project
from agent_dev_platform.workspace.context import ContextCompiler, ProjectCapsule
from agent_dev_platform.workspace.git import CheckoutManager, GitRepositoryInspector
from agent_dev_platform.workspace.discovery import (
    DiscoveredProject,
    DiscoveredRepository,
    DiscoveryResult,
    WorkspaceDiscovery,
)


class ControlServiceTests(unittest.TestCase):
    def test_public_integration_and_verification_actions_close_worker_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository_path = root / "repository"
            repository_path.mkdir()
            subprocess.run(
                ["git", "init", "-q", "-b", "main"],
                cwd=repository_path,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=repository_path,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test"],
                cwd=repository_path,
                check=True,
            )
            (repository_path / "src").mkdir()
            (repository_path / "src" / "app.txt").write_text(
                "old\n", encoding="utf-8"
            )
            subprocess.run(["git", "add", "."], cwd=repository_path, check=True)
            subprocess.run(
                ["git", "commit", "-qm", "initial"],
                cwd=repository_path,
                check=True,
            )
            scripts = root / "scripts"
            scripts.mkdir(mode=0o700)
            verification_script = scripts / "run_unit_tests.sh"
            verification_script.write_text(
                "#!/bin/sh\nset -eu\ngrep -q '^new$' src/app.txt\n",
                encoding="utf-8",
            )
            verification_script.chmod(0o700)
            service = ControlService.sqlite(root / "state.sqlite", scripts)
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch-public-lifecycle")
            store = service.control_plane_store
            assert store is not None
            inspector = GitRepositoryInspector()
            repository_state = inspector.inspect(repository_path)
            workspace = store.save(Workspace(
                name="workspace", workspace_id="workspace-public-lifecycle"
            ))
            repository = store.save(Repository(
                name="repository", locator="local:repository",
                repository_id="repository-public-lifecycle",
                base_sha=repository_state.head_sha,
                fingerprint=repository_state.fingerprint,
            ))
            project = store.save(ControlPlaneProject(
                repository_id=repository.repository_id, name="project",
                relative_root=".", project_id="project-public-lifecycle",
            ))
            store.save(ProjectBinding(
                workspace_id=workspace.workspace_id,
                project_id=project.project_id,
                repository_id=repository.repository_id,
                absolute_path=str(repository_path),
                repository_fingerprint=repository.fingerprint,
                binding_id="binding-public-lifecycle",
            ))
            run = store.save(Run(
                workspace_id=workspace.workspace_id, title="lifecycle",
                run_id="run-public-lifecycle", status=RunStatus.RUNNING,
            ))
            contract = store.save(TaskContract(
                repository_id=repository.repository_id,
                project_id=project.project_id,
                contract_id="contract-public-lifecycle",
                base_revision=repository_state.head_sha,
                dependencies=(), allowed_write_scopes=("src",),
                acceptance_criteria=("tests pass",),
                output_contract={"format": "patch"},
            ))
            item = store.save(WorkItem(
                work_item_id="work-public-lifecycle", title="implement",
                task_contract_id=contract.contract_id, run_id=run.run_id,
                status=WorkItemStatus.AWAITING_VERIFICATION,
            ))
            artifact_store = ArtifactStore(root / "artifacts", store)
            service.artifact_store = artifact_store
            checkout_manager = CheckoutManager(
                root / "checkouts", store, inspector
            )
            service.checkout_manager = checkout_manager
            checkout = checkout_manager.create(
                repository, source_path=repository_path,
                project_id=project.project_id,
                work_item_id=item.work_item_id,
                confirmed_base_sha=contract.base_revision,
            )
            patch_bytes = (
                b"diff --git a/src/app.txt b/src/app.txt\n"
                b"--- a/src/app.txt\n+++ b/src/app.txt\n"
                b"@@ -1 +1 @@\n-old\n+new\n"
            )
            patch_artifact = artifact_store.put_bytes(
                kind="patch", content=patch_bytes,
                producer_attempt_id="attempt-public-lifecycle",
                base_sha=contract.base_revision,
                fencing_token=service.fencing_token,
            )
            attempt = store.save(Attempt(
                work_item_id=item.work_item_id,
                attempt_id="attempt-public-lifecycle",
                status=AttemptStatus.OUTPUT_ACCEPTED,
                output_artifacts=(patch_artifact,),
            ))
            store.save(Handoff(
                attempt_id=attempt.attempt_id,
                base_sha=contract.base_revision or "",
                verification_summary="worker output accepted",
                artifacts=(patch_artifact,),
            ).transition(HandoffStatus.READY_FOR_INTEGRATION))
            # Simulate a Worker checkout containing the same uncommitted edits.
            (Path(checkout.absolute_path) / "src" / "app.txt").write_text(
                "new\n", encoding="utf-8"
            )
            configured_integrator = Integrator(
                store, inspector, checkout_manager, artifact_store,
                lock_timeout_seconds=0.125,
            )
            service.integrator = configured_integrator
            original_integrate = configured_integrator.integrate

            def integrate_without_transaction(request):
                self.assertEqual(
                    int(getattr(store._transaction_state, "depth", 0)), 0
                )
                return original_integrate(request)

            with patch.object(
                configured_integrator,
                "integrate",
                side_effect=integrate_without_transaction,
            ) as integrate:
                integration = service.execute_command({
                    "action": "integration_apply",
                    "command_id": "integration-public-lifecycle",
                    "work_item_id": item.work_item_id,
                    "attempt_id": attempt.attempt_id,
                    "artifact_id": patch_artifact.artifact_id,
                    "artifact_hash": patch_artifact.hash,
                    "checkout_id": checkout.checkout_id,
                    "checkout_revision": checkout.revision,
                })
            integrate.assert_called_once()
            self.assertEqual(configured_integrator.lock_timeout_seconds, 0.125)
            with self.assertRaises(CommandError):
                service.execute_command({
                    "action": "verification_run",
                    "command_id": "verification-caller-owned-review",
                    "work_item_id": item.work_item_id,
                    "integration_result_id": integration["integration_result_id"],
                    "command_ids": ["run_unit_tests"],
                    "completion_checks": ["commands-passed"],
                    "review_findings": [{
                        "severity": "P1", "message": "caller-owned"
                    }],
                })
            review_contract = store.save(TaskContract(
                repository_id=repository.repository_id,
                project_id=project.project_id,
                contract_id="contract-public-review",
                base_revision=repository_state.head_sha,
                dependencies=(), allowed_write_scopes=(".",),
                acceptance_criteria=("review complete",),
                output_contract={"format": "review-report/v1"},
            ))
            review_item = store.save(WorkItem(
                work_item_id="work-public-review", title="review",
                task_contract_id=review_contract.contract_id, run_id=run.run_id,
                status=WorkItemStatus.AWAITING_VERIFICATION,
                work_type="review",
            ))
            persisted_integration = store.get(
                IntegrationResult, integration["integration_result_id"]
            )
            review_payload = {
                "schema_version": "review-report/v1",
                "findings": [],
            }
            review_artifact = artifact_store.put_bytes(
                kind="review-report",
                content=json.dumps(review_payload, sort_keys=True).encode("utf-8"),
                producer_attempt_id="attempt-public-review",
                base_sha=contract.base_revision,
                metadata={
                    "run_id": run.run_id,
                    "work_item_id": item.work_item_id,
                    "integration_result_id": persisted_integration.integration_result_id,
                    "repository_id": persisted_integration.repository_id,
                    "tree_hash": persisted_integration.tree_hash,
                    "source_contract_id": contract.contract_id,
                    "source_attempt_id": attempt.attempt_id,
                    "contract_revision": contract.revision,
                    "base_sha": persisted_integration.base_sha,
                },
                fencing_token=service.fencing_token,
            )
            store.save(Attempt(
                work_item_id=review_item.work_item_id,
                attempt_id="attempt-public-review",
                status=AttemptStatus.OUTPUT_ACCEPTED,
                output_artifacts=(review_artifact,),
            ))
            from agent_dev_platform.execution.verification import VerificationPipeline
            original_verify = VerificationPipeline.run

            def verify_without_transaction(pipeline, request):
                self.assertEqual(
                    int(getattr(store._transaction_state, "depth", 0)), 0
                )
                return original_verify(pipeline, request)

            with patch.object(
                VerificationPipeline, "run", autospec=True,
                side_effect=verify_without_transaction,
            ):
                verified = service.execute_command({
                    "action": "verification_run",
                    "command_id": "verification-public-lifecycle",
                    "work_item_id": item.work_item_id,
                    "integration_result_id": integration["integration_result_id"],
                    "command_ids": ["run_unit_tests"],
                    "completion_checks": [
                        "checkout-present", "commands-passed", "handoff-bound"
                    ],
                    "review_artifact_id": review_artifact.artifact_id,
                    "review_artifact_hash": review_artifact.hash,
                })

            self.assertTrue(verified["passed"])
            self.assertEqual(verified["work_item"]["status"], "succeeded")
            awaiting = store.get(
                IntegrationResult, integration["integration_result_id"]
            )
            self.assertEqual(awaiting.status, IntegrationStatus.AWAITING_APPROVAL)
            message = "Apply verified lifecycle patch"
            approval = service.execute_command({
                "action": "approval_request",
                "command_id": "approval-public-lifecycle",
                "principal": "operator",
                "approval_action": "commit",
                "resource": f"repo:{repository.repository_id}",
                "task_contract_revision": contract.revision,
                "repository_id": repository.repository_id,
                "base_sha": contract.base_revision,
                "integration_tree_hash": awaiting.tree_hash,
                "verification_evidence_digest": verified["evidence"]["hash"],
                "parameters": {"message": message},
                "scope": list(contract.allowed_write_scopes),
            })
            grant = ApprovalService(
                store, trusted_operators={"operator"}
            ).issue_grant(approval["request_id"], approved_by="operator")
            original_commit = configured_integrator.commit

            def commit_without_transaction(request, approvals):
                self.assertEqual(
                    int(getattr(store._transaction_state, "depth", 0)), 0
                )
                return original_commit(request, approvals)

            with patch.object(
                configured_integrator, "commit",
                side_effect=commit_without_transaction,
            ):
                committed = service.execute_command({
                    "action": "integration_commit",
                    "command_id": "commit-public-lifecycle",
                    "integration_result_id": awaiting.integration_result_id,
                    "integration_revision": awaiting.revision,
                    "grant_id": grant.grant_id,
                    "message": message,
                })
            self.assertEqual(committed["status"], "committed")
            self.assertTrue(committed["commit_sha"])
            self.assertEqual(
                (repository_path / "src" / "app.txt").read_text(encoding="utf-8"),
                "old\n",
            )
            self.assertEqual(
                (Path(checkout.absolute_path) / "src" / "app.txt").read_text(
                    encoding="utf-8"
                ),
                "new\n",
            )

    def test_capsule_refresh_selects_the_persisted_repository_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            service = ControlService.sqlite(root / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            store = service.control_plane_store
            assert store is not None
            store.save(Repository(
                name="first", locator="local:first", repository_id="repo-first",
                fingerprint="fingerprint-first",
            ))
            store.save(Repository(
                name="second", locator="local:second", repository_id="repo-second",
                fingerprint="fingerprint-second",
            ))
            store.save(ControlPlaneProject(
                repository_id="repo-second", name="second", relative_root=".",
                project_id="project-second",
            ))
            discovery = DiscoveryResult(
                root=str(root),
                repositories=(
                    DiscoveredRepository(
                        relative_path="first", absolute_path=str(first),
                        repository_fingerprint="fingerprint-first", head_sha="a" * 40,
                        default_branch="main",
                    ),
                    DiscoveredRepository(
                        relative_path="second", absolute_path=str(second),
                        repository_fingerprint="fingerprint-second", head_sha="b" * 40,
                        default_branch="main",
                    ),
                ),
                projects=(
                    DiscoveredProject(
                        repository_path="first", relative_path=".", name="first",
                        manifest_kind=None, manifest_path=None,
                    ),
                    DiscoveredProject(
                        repository_path="second", relative_path=".", name="second",
                        manifest_kind=None, manifest_path=None,
                    ),
                ),
                documents=(),
            )

            with patch.object(WorkspaceDiscovery, "discover", return_value=discovery):
                result = service.execute_command({
                    "action": "capsule_refresh", "command_id": "capsule-second",
                    "root": str(root), "project_id": "project-second",
                })

            self.assertEqual(result["capsule"]["repository_id"], "repo-second")
            self.assertEqual(result["portable"]["repository_path"], "second")

    def test_context_compile_and_get_materialize_server_owned_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch-context")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-context"))
            store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git",
                repository_id="repo-context", base_sha="base", fingerprint="fingerprint",
            ))
            store.save(ControlPlaneProject(
                repository_id="repo-context", name="project", relative_root=".",
                project_id="project-context",
            ))
            store.save(ProjectBinding(
                workspace_id="ws-context", project_id="project-context",
                repository_id="repo-context", absolute_path=str(Path(tmp).resolve()),
            ))
            created = service.execute_command({
                "action": "run_create", "command_id": "create-context",
                "workspace_id": "ws-context", "title": "context run",
                "contracts": [{
                    "repository_id": "repo-context", "project_id": "project-context",
                    "contract_id": "contract-context", "base_revision": "base",
                    "dependencies": [], "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                }],
                "items": [{
                    "title": "implement", "task_contract_id": "contract-context",
                    "work_item_id": "work-context",
                }],
            })
            capsule = ProjectCapsule(
                project_id="project-context", repository_id="repo-context",
                relative_root=".", repository_path=".", source_documents=(),
            )
            snapshot = store.save(ProjectCapsuleSnapshot(
                project_id=capsule.project_id, repository_id=capsule.repository_id,
                revision=capsule.revision, digest=capsule.digest,
                payload=capsule.to_portable(), capsule_id="capsule-context",
            ))

            compiled = service.execute_command({
                "action": "context_compile", "command_id": "compile-context",
                "run_id": created["run_id"], "work_item_id": "work-context",
                "capsule_id": snapshot.capsule_id, "capsule_revision": snapshot.revision,
            })
            reference = compiled["reference"]
            loaded = service.execute_command({
                "action": "context_get", "run_id": created["run_id"],
                "work_item_id": "work-context",
                "context_bundle_id": reference["bundle_id"],
                "context_bundle_revision": reference["revision"],
            })

            self.assertEqual(loaded["context_bundle"], compiled["context_bundle"])
            persisted = store.get(ContextBundle, reference["bundle_id"])
            self.assertEqual(persisted.task_contract_id, "contract-context")
            self.assertEqual(persisted.capsule_digest, snapshot.digest)
            self.assertEqual(
                [source.scope for source in persisted.sources],
                ["workspace", "repository", "project", "task"],
            )
            self.assertEqual(
                len(store.query(
                    ProjectCapsuleSnapshot,
                    filters={"project_id": "project-context"},
                )),
                1,
            )
            store.save(ProjectCapsuleSnapshot(
                project_id=capsule.project_id,
                repository_id=capsule.repository_id,
                revision=capsule.revision,
                digest=capsule.digest,
                payload=capsule.to_portable(),
                capsule_id="capsule-context-duplicate",
            ))
            with self.assertRaisesRegex(StateConflict, "capsule snapshot"):
                service.execute_command({
                    "action": "context_get", "run_id": created["run_id"],
                    "work_item_id": "work-context",
                    "context_bundle_id": reference["bundle_id"],
                    "context_bundle_revision": reference["revision"],
                })
            store.save(ProjectBinding(
                workspace_id="ws-context", project_id="project-context",
                repository_id="repo-context",
                absolute_path=str(Path(tmp).resolve()),
                binding_id="binding-context-duplicate",
            ))
            with self.assertRaisesRegex(StateConflict, "uniquely bound"):
                service.execute_command({
                    "action": "context_compile",
                    "command_id": "compile-ambiguous-binding",
                    "run_id": created["run_id"], "work_item_id": "work-context",
                    "capsule_id": snapshot.capsule_id,
                    "capsule_revision": snapshot.revision,
                })

    def test_context_compile_rejects_capsule_and_artifact_identity_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch-context-drift")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-context-drift"))
            store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git",
                repository_id="repo-context-drift", base_sha="base",
            ))
            store.save(ControlPlaneProject(
                repository_id="repo-context-drift", name="project", relative_root=".",
                project_id="project-context-drift",
            ))
            store.save(ProjectBinding(
                workspace_id="ws-context-drift", project_id="project-context-drift",
                repository_id="repo-context-drift", absolute_path=str(Path(tmp).resolve()),
            ))
            created = service.execute_command({
                "action": "run_create", "command_id": "create-context-drift",
                "workspace_id": "ws-context-drift", "title": "context drift",
                "contracts": [
                    {
                        "repository_id": "repo-context-drift",
                        "project_id": "project-context-drift",
                        "contract_id": "contract-context-input",
                        "base_revision": "base",
                        "dependencies": [],
                        "allowed_write_scopes": ["inputs"],
                        "acceptance_criteria": ["pass"],
                        "output_contract": {"format": "artifact"},
                    },
                    {
                        "repository_id": "repo-context-drift",
                        "project_id": "project-context-drift",
                        "contract_id": "contract-context-drift",
                        "base_source": "integration:contract-context-input",
                        "dependencies": ["contract-context-input"],
                        "allowed_write_scopes": ["src"],
                        "acceptance_criteria": ["pass"],
                        "output_contract": {"format": "patch"},
                    },
                ],
                "items": [
                    {
                        "title": "input",
                        "task_contract_id": "contract-context-input",
                        "work_item_id": "work-context-input",
                    },
                    {
                        "title": "implement",
                        "task_contract_id": "contract-context-drift",
                        "work_item_id": "work-context-drift",
                        "dependencies": ["work-context-input"],
                    },
                ],
            })
            capsule = ProjectCapsule(
                project_id="project-context-drift", repository_id="repo-context-drift",
                relative_root=".", repository_path=".", source_documents=(),
            )
            snapshot = store.save(ProjectCapsuleSnapshot(
                project_id=capsule.project_id, repository_id=capsule.repository_id,
                revision=capsule.revision, digest=capsule.digest,
                payload=capsule.to_portable(), capsule_id="capsule-context-drift",
            ))
            artifact = store.save(Artifact(
                artifact_id="artifact-context-drift", kind="input", hash="artifact-hash",
                uri="content://artifact-context-drift", base_sha="base",
                metadata={"repository_id": "repo-context-drift"},
            ))
            undeclared_dependency = store.save(Artifact(
                artifact_id="artifact-undeclared-dependency", kind="input",
                hash="undeclared-dependency-hash",
                uri="content://artifact-undeclared-dependency", base_sha="base",
                metadata={
                    "repository_id": "repo-context-drift",
                    "dependency_id": "contract-not-declared",
                },
            ))
            base_payload = {
                "action": "context_compile", "run_id": created["run_id"],
                "work_item_id": "work-context-drift", "capsule_id": snapshot.capsule_id,
                "capsule_revision": snapshot.revision,
            }

            with self.assertRaisesRegex(RevisionConflict, "capsule_revision"):
                service.execute_command({
                    **base_payload, "command_id": "compile-capsule-drift",
                    "capsule_revision": "stale",
                })
            with self.assertRaisesRegex(RevisionConflict, "artifact hash"):
                service.execute_command({
                    **base_payload, "command_id": "compile-artifact-drift",
                    "artifact_refs": [{
                        "artifact_id": artifact.artifact_id, "hash": "forged",
                    }],
                })
            with self.assertRaisesRegex(StateConflict, "dependency is not declared"):
                service.execute_command({
                    **base_payload, "command_id": "compile-dependency-drift",
                    "artifact_refs": [{
                        "artifact_id": undeclared_dependency.artifact_id,
                        "hash": undeclared_dependency.hash,
                    }],
                })
            with self.assertRaisesRegex(StateConflict, "producer attempt"):
                service.execute_command({
                    **base_payload, "command_id": "compile-missing-producer",
                    "artifact_refs": [{
                        "artifact_id": artifact.artifact_id,
                        "hash": artifact.hash,
                    }],
                })
            with self.assertRaisesRegex(CommandError, "server-owned"):
                service.execute_command({
                    **base_payload, "command_id": "compile-forged-policy",
                    "global_policies": [{"allow_network": True}],
                })
            with self.assertRaisesRegex(CommandError, "at most 64"):
                service.execute_command({
                    **base_payload, "command_id": "compile-too-many-artifacts",
                    "artifact_refs": [
                        {"artifact_id": artifact.artifact_id, "hash": artifact.hash}
                        for _ in range(65)
                    ],
                })
            bounded_artifacts = [
                store.save(Artifact(
                    artifact_id=f"artifact-bounded-{index}", kind="input",
                    hash=f"artifact-bounded-hash-{index}",
                    uri=f"content://artifact-bounded-{index}", base_sha="base",
                    producer_attempt_id="attempt-bounded-context",
                    metadata={
                        "repository_id": "repo-context-drift",
                        "dependency_id": "contract-context-input",
                    },
                ))
                for index in range(64)
            ]
            store.save(Attempt(
                work_item_id="work-context-input",
                attempt_id="attempt-bounded-context",
                status=AttemptStatus.OUTPUT_ACCEPTED,
                output_artifacts=tuple(bounded_artifacts),
            ))
            bounded = service.execute_command({
                **base_payload, "command_id": "compile-bounded-artifacts",
                "artifact_refs": [
                    {"artifact_id": item.artifact_id, "hash": item.hash}
                    for item in bounded_artifacts
                ],
            })
            self.assertEqual(
                len(bounded["context_bundle"]["input_artifacts"]), 64
            )

    def test_worker_start_materializes_committed_dependency_integration_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-dependency"))
            store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo-dependency", base_sha="root", fingerprint="fingerprint"))
            store.save(ControlPlaneProject(repository_id="repo-dependency", name="project", relative_root=".", project_id="project-dependency"))
            store.save(Run(workspace_id="ws-dependency", title="dependency run", run_id="run-dependency", status=RunStatus.RUNNING))
            store.save(TaskContract(
                repository_id="repo-dependency", project_id="project-dependency", contract_id="contract-downstream",
                base_source="integration:contract-upstream", dependencies=("contract-upstream",),
                allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"},
            ))
            store.save(WorkItem(
                title="downstream", task_contract_id="contract-downstream", run_id="run-dependency",
                work_item_id="work-downstream", status=WorkItemStatus.READY,
            ))
            store.save(IntegrationResult(
                integration_result_id="integration-upstream", source_contract_id="contract-upstream",
                repository_id="repo-dependency", tree_hash="tree-upstream", commit_sha="sha-upstream",
                status=IntegrationStatus.COMMITTED,
            ))
            context = ContextCompiler(store).compile(
                project_id="project-dependency", global_policies=({},),
                workspace_contract={}, repository_constraints={"allowed_write_scopes": ("src",)},
                capsule=ProjectCapsule(
                    project_id="project-dependency", repository_id="repo-dependency",
                    relative_root=".", repository_path=".", source_documents=(),
                ),
                task_contract=store.get(TaskContract, "contract-downstream"),
            )
            observed: dict[str, str] = {}

            class CheckoutStub:
                def create(self, repository, **kwargs):
                    observed["checkout_base"] = str(kwargs["confirmed_base_sha"])
                    return store.save(Checkout(
                        repository_id=repository.repository_id, absolute_path=str(Path(tmp) / "checkout-dependency"),
                        base_sha=str(kwargs["confirmed_base_sha"]), project_id=kwargs["project_id"], work_item_id=kwargs["work_item_id"],
                    ))

            class Provider(FakeWorkerProvider):
                def start(self, request):
                    observed["provider_base"] = request.base_sha
                    return super().start(request)

            service.checkout_manager = CheckoutStub()
            provider = Provider(scenarios={})
            service.provider_resolver = lambda name: provider
            result = service.execute_command({
                "action": "worker_start", "command_id": "start-dependent", "run_id": "run-dependency",
                "work_item_id": "work-downstream", "source_path": tmp,
                "context_bundle_id": context.bundle_id, "context_bundle_revision": context.revision,
            })
            self.assertEqual(observed, {"checkout_base": "sha-upstream", "provider_base": "sha-upstream"})
            self.assertEqual(result["provider"]["metadata"]["base_sha"], "sha-upstream")
            persisted_lease = store.active_lease("work-downstream")
            self.assertEqual(persisted_lease.context_bundle.input_artifacts[-1].hash, "sha-upstream")
    def test_creates_task_job_and_accepts_callback(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        service.register_project(
            Project(project_id="project_1", name="Example", repo_url="git@example.com:team/app.git")
        )

        task = service.create_task(
            {
                "project_id": "project_1",
                "title": "Add API",
                "description": "Add integration API",
                "requester_id": "user_1",
                "chat_id": "chat_1",
            }
        )
        job = service.create_test_job(
            {
                "task_id": task["task_id"],
                "branch": "agent/task-1",
                "commit_sha": "abc123",
            }
        )
        result = service.receive_test_callback(
            job["job_id"],
            {
                "status": "passed",
                "summary": "integration passed",
                "chat_id": "chat_1",
            },
        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(service.get_task(task["task_id"])["status"], "passed")

    def test_sqlite_service_exposes_control_plane_store_on_same_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            service = ControlService.sqlite(db_path, "scripts/remote")
            self.addCleanup(service.close)

            self.assertIsNotNone(service.control_plane_store)
            self.assertEqual(service.control_plane_store.db_path, db_path)
            self.assertEqual(service.control_plane_store.schema_diagnostics()["schema_version"], CURRENT_SCHEMA_VERSION)

    def test_command_id_is_replayed_without_repeating_the_domain_operation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            payload = {"action": "health", "command_id": "cmd-health-1"}
            first = service.execute_command(payload)
            second = service.execute_command(payload)
            self.assertEqual(first, second)
            with self.assertRaises(Exception):
                service.execute_command({"action": "events", "command_id": "cmd-health-1"})

    def test_capabilities_publish_closed_agent_action_contracts(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        capabilities = service.capabilities()

        self.assertEqual(
            capabilities["action_contract_version"],
            "control-plane-actions/v1",
        )
        for action in ("worker_start", "integration_apply", "verification_run"):
            contract = capabilities["actions"][action]
            self.assertFalse(contract["read_only"])
            self.assertTrue(contract["requires_command_id"])
            self.assertFalse(contract["input_schema"]["additionalProperties"])
            self.assertTrue(contract["input_schema"]["required"])
            self.assertTrue(contract["state_preconditions"])

    def test_mutating_run_command_requires_revision_and_replays_exactly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(__import__("agent_dev_platform.control_plane.models", fromlist=["Workspace"]).Workspace(name="ws", workspace_id="ws_1"))
            created = service.execute_command({
                "action": "run_create", "command_id": "create-1", "workspace_id": "ws_1", "title": "demo",
                "contracts": [], "items": [],
            })
            self.assertEqual(created["status"], "ready")
            started = service.execute_command({"action": "run_start", "command_id": "start-0", "run_id": created["run_id"], "revision": created["revision"]})
            paused_payload = {"action": "run_pause", "command_id": "pause-1", "run_id": created["run_id"], "revision": started["revision"]}
            paused = service.execute_command(paused_payload)
            self.assertEqual(paused["revision"], started["revision"] + 1)
            self.assertEqual(service.execute_command(paused_payload), paused)
            with self.assertRaises(Exception) as stale:
                service.execute_command({**paused_payload, "command_id": "pause-2", "revision": 999})
            self.assertIn("revision", str(stale.exception))
            with self.assertRaises(Exception) as invalid_state:
                service.execute_command({"action": "run_start", "command_id": "start-1", "run_id": created["run_id"], "revision": paused["revision"]})
            self.assertIn("status", str(invalid_state.exception))

    def test_read_commands_are_not_cached_by_command_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(__import__("agent_dev_platform.control_plane.models", fromlist=["Workspace"]).Workspace(name="ws", workspace_id="ws_1"))
            created = service.execute_command({"action": "run_create", "command_id": "create-read-1", "workspace_id": "ws_1", "title": "demo", "contracts": [], "items": []})
            first = service.execute_command({"action": "run_items", "run_id": created["run_id"], "command_id": "read-1"})
            service.execute_command({"action": "run_start", "command_id": "start-read-1", "run_id": created["run_id"], "revision": created["revision"]})
            service.control_plane_store.save(__import__("agent_dev_platform.control_plane.models", fromlist=["WorkItem"]).WorkItem(title="new", task_contract_id="contract-read", run_id=created["run_id"], work_item_id="work-read"))
            second = service.execute_command({"action": "run_items", "run_id": created["run_id"], "command_id": "read-1"})
            self.assertEqual(first["items"], [])
            self.assertEqual([item["work_item_id"] for item in second["items"]], ["work-read"])

    def test_collection_queries_support_stable_opaque_cursors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(__import__("agent_dev_platform.control_plane.models", fromlist=["Workspace"]).Workspace(name="ws", workspace_id="ws_1"))
            created = service.execute_command({"action": "run_create", "command_id": "create-page", "workspace_id": "ws_1", "title": "demo", "contracts": [], "items": []})
            for index in range(3):
                service.control_plane_store.save(__import__("agent_dev_platform.control_plane.models", fromlist=["WorkItem"]).WorkItem(title=f"item-{index}", task_contract_id=f"contract-{index}", run_id=created["run_id"], work_item_id=f"work-{index}"))
            with patch.object(
                service.control_plane_store,
                "query",
                side_effect=AssertionError("run_items must use a bounded query"),
            ):
                first = service.execute_command({"action": "run_items", "run_id": created["run_id"], "page_size": 2})
            self.assertEqual([item["work_item_id"] for item in first["items"]], ["work-0", "work-1"])
            self.assertTrue(first["next_cursor"])
            second = service.execute_command({"action": "run_items", "run_id": created["run_id"], "page_size": 2, "cursor": first["next_cursor"]})
            self.assertEqual([item["work_item_id"] for item in second["items"]], ["work-2"])
            with self.assertRaisesRegex(Exception, "invalid cursor"):
                service.execute_command({"action": "artifacts", "page_size": 2, "cursor": first["next_cursor"]})

            attempt = service.control_plane_store.save(Attempt(
                attempt_id="attempt-page", work_item_id="work-0"
            ))
            for index in range(3):
                service.control_plane_store.save(Handoff(
                    handoff_id=f"handoff-{index}", attempt_id=attempt.attempt_id
                ))
            with patch.object(
                service.control_plane_store,
                "query",
                side_effect=AssertionError("handoffs must use a bounded query"),
            ):
                handoff_first = service.execute_command({
                    "action": "handoffs", "attempt_id": attempt.attempt_id,
                    "page_size": 2,
                })
            self.assertEqual(
                [item["handoff_id"] for item in handoff_first["handoffs"]],
                ["handoff-0", "handoff-1"],
            )
            handoff_second = service.execute_command({
                "action": "handoffs", "attempt_id": attempt.attempt_id,
                "page_size": 2, "cursor": handoff_first["next_cursor"],
            })
            self.assertEqual(
                [item["handoff_id"] for item in handoff_second["handoffs"]],
                ["handoff-2"],
            )

    def test_capabilities_are_versioned_and_describe_cursor_contract(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)
        capabilities = service.execute_command({"action": "capabilities"})
        self.assertEqual(capabilities["schema_version"], "control-plane-capabilities/v1")
        self.assertTrue(capabilities["actions"]["run_items"]["supports_cursor"])
        self.assertFalse(capabilities["actions"]["run_create"]["read_only"])
        self.assertFalse(capabilities["actions"]["capsule_refresh"]["read_only"])
        self.assertTrue(capabilities["actions"]["capsule_refresh"]["requires_command_id"])
        self.assertFalse(capabilities["actions"]["context_compile"]["read_only"])
        self.assertTrue(capabilities["actions"]["context_compile"]["requires_command_id"])
        self.assertTrue(capabilities["actions"]["context_get"]["read_only"])
        self.assertEqual(capabilities["limits"]["context_artifact_refs_max"], 64)
        for name, contract in capabilities["actions"].items():
            if contract["requires_command_id"]:
                self.assertIn(
                    "command_id",
                    contract["input_schema"]["required"],
                    name,
                )

        capabilities["actions"]["health"]["input_schema"]["properties"][
            "caller_mutation"
        ] = {"type": "boolean"}
        fresh = service.execute_command({"action": "capabilities"})
        self.assertNotIn(
            "caller_mutation",
            fresh["actions"]["health"]["input_schema"]["properties"],
        )
        with self.assertRaises(CommandError):
            service.execute_command({"action": "health", "caller_mutation": True})

    def test_persisted_control_plane_state_is_discoverable_with_pagination(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)
        store = service.control_plane_store
        assert store is not None
        workspace = store.save(Workspace(
            name="discoverable", workspace_id="workspace-discoverable"
        ))
        repository = store.save(Repository(
            name="repo", locator="local:repo",
            repository_id="repository-discoverable",
        ))
        project = store.save(ControlPlaneProject(
            repository_id=repository.repository_id,
            name="project",
            relative_root=".",
            project_id="project-discoverable",
        ))
        run = store.save(Run(
            workspace_id=workspace.workspace_id,
            title="discoverable run",
            run_id="run-discoverable",
        ))
        bundle = store.save(ContextBundle(
            bundle_id="bundle-discoverable",
            sources=(ContextSource(
                source_id="source", revision="1", hash="hash",
                trust=TrustLevel.TRUSTED,
            ),),
            instruction_manifest=InstructionManifest(
                entries=("AGENTS.md",), manifest_hash="manifest",
            ),
            capsule_project_id=project.project_id,
            capsule_revision="1",
            capsule_digest="capsule",
            task_contract_id="contract-discoverable",
            task_contract_revision=1,
        ))

        workspaces = service.execute_command({
            "action": "workspace_list", "page_size": 1,
        })
        projects = service.execute_command({
            "action": "project_list", "repository_id": repository.repository_id,
            "page_size": 1,
        })
        runs = service.execute_command({
            "action": "run_list", "workspace_id": workspace.workspace_id,
            "page_size": 1,
        })
        contexts = service.execute_command({
            "action": "context_list", "page_size": 1,
        })

        self.assertEqual(workspaces["workspaces"][0]["workspace_id"], workspace.workspace_id)
        self.assertEqual(projects["projects"][0]["project_id"], project.project_id)
        self.assertEqual(runs["runs"][0]["run_id"], run.run_id)
        self.assertEqual(contexts["contexts"][0]["bundle_id"], bundle.bundle_id)

    def test_context_artifact_must_come_from_declared_dependency(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)
        store = service.control_plane_store
        assert store is not None
        store.save(Repository(
            name="current", locator="local:current",
            repository_id="repo-current",
        ))
        store.save(ControlPlaneProject(
            repository_id="repo-current",
            name="current",
            relative_root=".",
            project_id="project-current",
        ))
        store.save(Repository(
            name="foreign", locator="local:foreign",
            repository_id="repo-foreign",
        ))
        store.save(ControlPlaneProject(
            repository_id="repo-foreign",
            name="foreign",
            relative_root=".",
            project_id="project-foreign",
        ))
        current = store.save(TaskContract(
            repository_id="repo-current",
            project_id="project-current",
            contract_id="contract-current",
            base_revision="base-current",
            dependencies=(),
            allowed_write_scopes=("src",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
        ))
        producer_contract = store.save(TaskContract(
            repository_id="repo-foreign",
            project_id="project-foreign",
            contract_id="contract-foreign",
            base_revision="base-foreign",
            dependencies=(),
            allowed_write_scopes=("src",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
        ))
        producer_item = store.save(WorkItem(
            work_item_id="work-foreign",
            title="foreign",
            task_contract_id=producer_contract.contract_id,
        ))
        artifact = Artifact(
            artifact_id="artifact-foreign",
            kind="input",
            hash="foreign-hash",
            uri="content://foreign",
            producer_attempt_id="attempt-foreign",
        )
        store.save(Attempt(
            attempt_id="attempt-foreign",
            work_item_id=producer_item.work_item_id,
            status=AttemptStatus.OUTPUT_ACCEPTED,
            output_artifacts=(artifact,),
        ))

        with self.assertRaisesRegex(StateConflict, "not declared"):
            service._validate_artifact_provenance(
                artifact, current, run_id="run-unused"
            )

    def test_context_artifact_metadata_cannot_impersonate_another_dependency(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)
        store = service.control_plane_store
        assert store is not None
        store.save(Repository(
            name="repo", locator="local:repo", repository_id="repo-provenance"
        ))
        store.save(ControlPlaneProject(
            repository_id="repo-provenance", name="project", relative_root=".",
            project_id="project-provenance",
        ))
        for contract_id in ("contract-a", "contract-b"):
            store.save(TaskContract(
                repository_id="repo-provenance",
                project_id="project-provenance",
                contract_id=contract_id,
                base_revision="base",
                dependencies=(),
                allowed_write_scopes=(contract_id,),
                acceptance_criteria=("pass",),
                output_contract={"format": "artifact"},
            ))
        current = store.save(TaskContract(
            repository_id="repo-provenance",
            project_id="project-provenance",
            contract_id="contract-current-provenance",
            base_source="integration:contract-a",
            dependencies=("contract-a", "contract-b"),
            allowed_write_scopes=("src",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
        ))
        item = store.save(WorkItem(
            work_item_id="work-a-provenance",
            title="a",
            task_contract_id="contract-a",
        ))
        artifact = Artifact(
            artifact_id="artifact-impersonated",
            kind="input",
            hash="impersonated-hash",
            uri="content://impersonated",
            producer_attempt_id="attempt-a-provenance",
            metadata={"dependency_id": "contract-b"},
        )
        store.save(Attempt(
            attempt_id="attempt-a-provenance",
            work_item_id=item.work_item_id,
            status=AttemptStatus.OUTPUT_ACCEPTED,
            output_artifacts=(artifact,),
        ))

        with self.assertRaisesRegex(StateConflict, "does not match"):
            service._validate_artifact_provenance(
                artifact, current, run_id="run-unused"
            )

    def test_context_artifact_must_match_current_run_and_producer_base(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)
        store = service.control_plane_store
        assert store is not None
        workspace = store.save(Workspace(
            name="workspace", workspace_id="workspace-current-run"
        ))
        current_run = store.save(Run(
            workspace_id=workspace.workspace_id,
            title="current",
            run_id="run-current-provenance",
        ))
        old_run = store.save(Run(
            workspace_id=workspace.workspace_id,
            title="old",
            run_id="run-old-provenance",
        ))
        store.save(Repository(
            name="repo", locator="local:repo", repository_id="repo-current-run"
        ))
        store.save(ControlPlaneProject(
            repository_id="repo-current-run", name="project", relative_root=".",
            project_id="project-current-run",
        ))
        upstream = store.save(TaskContract(
            repository_id="repo-current-run",
            project_id="project-current-run",
            contract_id="contract-upstream-current-run",
            base_revision="base-current-run",
            dependencies=(),
            allowed_write_scopes=("src/upstream",),
            acceptance_criteria=("pass",),
            output_contract={"format": "artifact"},
        ))
        current = store.save(TaskContract(
            repository_id="repo-current-run",
            project_id="project-current-run",
            contract_id="contract-current-run",
            base_source=f"integration:{upstream.contract_id}",
            dependencies=(upstream.contract_id,),
            allowed_write_scopes=("src/current",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
        ))
        producer_item = store.save(WorkItem(
            work_item_id="work-old-provenance",
            title="old producer",
            task_contract_id=upstream.contract_id,
            run_id=old_run.run_id,
        ))
        artifact = Artifact(
            artifact_id="artifact-old-run",
            kind="input",
            hash="old-run-hash",
            uri="content://old-run",
            producer_attempt_id="attempt-old-run",
            base_sha=upstream.base_revision,
        )
        store.save(Attempt(
            attempt_id="attempt-old-run",
            work_item_id=producer_item.work_item_id,
            status=AttemptStatus.OUTPUT_ACCEPTED,
            output_artifacts=(artifact,),
        ))

        with self.assertRaisesRegex(StateConflict, "current run"):
            service._validate_artifact_provenance(
                artifact, current, run_id=current_run.run_id
            )

        current_item = store.save(WorkItem(
            work_item_id="work-current-provenance",
            title="current producer",
            task_contract_id=upstream.contract_id,
            run_id=current_run.run_id,
        ))
        unbound_artifact = Artifact(
            artifact_id="artifact-unbound-base",
            kind="input",
            hash="unbound-base-hash",
            uri="content://unbound-base",
            producer_attempt_id="attempt-unbound-base",
        )
        store.save(Attempt(
            attempt_id="attempt-unbound-base",
            work_item_id=current_item.work_item_id,
            status=AttemptStatus.OUTPUT_ACCEPTED,
            output_artifacts=(unbound_artifact,),
        ))

        with self.assertRaisesRegex(StateConflict, "artifact base"):
            service._validate_artifact_provenance(
                unbound_artifact, current, run_id=current_run.run_id
            )

    def test_capabilities_publish_closed_nested_action_contracts(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)

        actions = service.execute_command({"action": "capabilities"})["actions"]
        run_create = actions["run_create"]["input_schema"]
        contract = run_create["properties"]["contracts"]["items"]
        item = run_create["properties"]["items"]["items"]
        artifact_ref = actions["context_compile"]["input_schema"]["properties"]["artifact_refs"]["items"]
        portable = actions["workspace_import"]["input_schema"]["properties"]["package"]
        metric = actions["experiment_record"]["input_schema"]["properties"]["projects"]["items"]

        for schema in (contract, item, artifact_ref, portable, metric):
            self.assertEqual(schema["type"], "object")
            self.assertFalse(schema["additionalProperties"])
            self.assertTrue(schema["required"])
        self.assertEqual(
            metric["properties"]["provenance"]["additionalProperties"], False
        )

    def test_action_contracts_are_enforced_before_dispatch(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)

        with self.assertRaisesRegex(CommandError, r"unexpected.*additional property"):
            service.execute_command({"action": "health", "unexpected": True})
        with self.assertRaisesRegex(CommandError, r"contracts\[0\].*additional property"):
            service.execute_command({
                "action": "run_create",
                "command_id": "invalid-nested-contract",
                "workspace_id": "workspace",
                "title": "demo",
                "contracts": [{
                    "repository_id": "repository",
                    "project_id": "project",
                    "base_revision": "base",
                    "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"],
                    "output_contract": {"format": "patch"},
                    "caller_owned": True,
                }],
                "items": [],
            })
        with self.assertRaisesRegex(CommandError, r"revision.*integer"):
            service.execute_command({
                "action": "run_start",
                "command_id": "boolean-revision",
                "run_id": "run",
                "revision": True,
            })
        run_items_max = service.capabilities()["limits"]["run_items_max"]
        with self.assertRaisesRegex(CommandError, r"items.*at most"):
            service.execute_command({
                "action": "run_create",
                "command_id": "oversized-run",
                "workspace_id": "workspace",
                "title": "too large",
                "contracts": [],
                "items": [{}] * (run_items_max + 1),
            })

    def test_experiment_environment_rejects_free_form_commands(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        self.addCleanup(service.close)

        with self.assertRaisesRegex(CommandError, "toolchain"):
            service.execute_command({
                "action": "experiment_environment",
                "command": "python -c 'print(1)'",
            })

    def test_workspace_export_and_import_commands_are_available(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            source.mkdir()
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(Workspace(name="ws", workspace_id="ws"))
            exported = service.execute_command({"action": "workspace_export", "workspace_id": "ws"})
            self.assertEqual(exported["package"]["workspace"]["workspace_id"], "ws")
            imported = service.execute_command({"action": "workspace_import", "command_id": "import", "package": exported["package"]})
            self.assertTrue(imported["rebind_required"])
            with self.assertRaisesRegex(
                CommandError, "requires repository_paths"
            ):
                service.execute_command({
                    "action": "workspace_import",
                    "command_id": "import-root-without-paths",
                    "package": exported["package"],
                    "workspace_knowledge_root": tmp,
                })

    def test_worker_start_without_daemon_worker_configuration_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            with self.assertRaisesRegex(Exception, "worker execution is not configured"):
                service.execute_command({
                    "action": "worker_start", "command_id": "worker",
                    "run_id": "run", "work_item_id": "work", "source_path": tmp,
                    "context_bundle_id": "bundle", "context_bundle_revision": 1,
                })

    def test_worker_start_rejects_caller_forged_context_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-forged"))
            store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo-forged", base_sha="base"))
            store.save(ControlPlaneProject(repository_id="repo-forged", name="project", relative_root=".", project_id="project-forged"))
            created = service.execute_command({
                "action": "run_create", "command_id": "create-forged-context", "workspace_id": "ws-forged",
                "title": "forged context", "contracts": [{
                    "repository_id": "repo-forged", "project_id": "project-forged", "contract_id": "contract-forged",
                    "base_revision": "base", "dependencies": [], "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                }], "items": [{"title": "work", "task_contract_id": "contract-forged", "work_item_id": "work-forged"}],
            })
            service.execute_command({"action": "run_start", "command_id": "start-forged-context", "run_id": created["run_id"], "revision": created["revision"]})
            service.checkout_manager = object()
            service.provider_resolver = lambda _name: None
            with self.assertRaisesRegex(CommandError, "context_bundle content is not accepted"):
                service.execute_command({
                    "action": "worker_start", "command_id": "forged-context", "run_id": created["run_id"],
                    "work_item_id": "work-forged", "source_path": tmp,
                    "context_bundle": {"sources": [{"source_id": "fake", "revision": "1", "hash": "fake", "trust": "trusted"}], "instruction_manifest": {"entries": ["AGENTS.md"], "manifest_hash": "fake"}},
                })

    def test_worker_start_claims_lease_and_starts_provider_after_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws"))
            store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo", base_sha="base", fingerprint="fingerprint"))
            store.save(ControlPlaneProject(repository_id="repo", name="project", relative_root=".", project_id="project"))
            run = service.execute_command({
                "action": "run_create", "command_id": "create-worker", "workspace_id": "ws", "title": "worker run",
                "contracts": [{"repository_id": "repo", "project_id": "project", "contract_id": "contract", "base_revision": "base", "dependencies": [], "allowed_write_scopes": ["src"], "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"}}],
                "items": [{"title": "implement", "task_contract_id": "contract", "work_item_id": "work"}],
            })
            run = service.execute_command({"action": "run_start", "command_id": "start-worker", "run_id": run["run_id"], "revision": run["revision"]})
            context = ContextCompiler(store).compile(
                project_id="project", global_policies=({},), workspace_contract={},
                repository_constraints={"allowed_write_scopes": ("src",)},
                capsule=ProjectCapsule(
                    project_id="project", repository_id="repo", relative_root=".",
                    repository_path=".", source_documents=(),
                ),
                task_contract=store.get(TaskContract, "contract"),
            )

            class CheckoutStub:
                def create(self, repository, **kwargs):
                    return store.save(Checkout(repository_id=repository.repository_id, absolute_path=str(Path(tmp) / "checkout"), base_sha="base", project_id=kwargs["project_id"], work_item_id=kwargs["work_item_id"]))

            class TransactionAssertingProvider(FakeWorkerProvider):
                def __init__(self):
                    super().__init__(scenarios={})
                    self.start_calls = 0

                def start(self, request):
                    self.start_calls += 1
                    self.assertion_depth = int(getattr(store._transaction_state, "depth", 0))
                    return super().start(request)

            provider = TransactionAssertingProvider()
            service.checkout_manager = CheckoutStub()
            service.provider_resolver = lambda name: provider
            start_payload = {"action": "worker_start", "command_id": "start-provider", "run_id": run["run_id"], "work_item_id": "work", "source_path": tmp, "context_bundle_id": context.bundle_id, "context_bundle_revision": context.revision}
            result = service.execute_command(start_payload)
            self.assertEqual(result["attempt"]["status"], "running")
            self.assertEqual(result["lease"]["status"], "active")
            self.assertEqual(result["provider"]["provider_name"], "fake")
            self.assertEqual(provider.assertion_depth, 0)

            # Simulate a daemon failure after the provider identity was saved
            # but before the staged command result was finalized. The retry
            # must recover the registered handle instead of starting it again.
            with store.transaction():
                store._connect().execute(
                    "UPDATE idempotent_commands "
                    "SET result_type = 'PendingJsonValue', result_json = ? "
                    "WHERE command_id = ?",
                    (
                        json.dumps(
                            {
                                "action": "worker_start",
                                "run_id": run["run_id"],
                                "work_item_id": "work",
                                "provider": "codex-app-server",
                                "fencing_token": service.fencing_token,
                            },
                            sort_keys=True,
                        ),
                        "start-provider",
                    ),
                )
            registered = service.coordinator._provider_handles.pop(result["attempt"]["attempt_id"])
            with self.assertRaisesRegex(Exception, "provider reconciliation"):
                service.execute_command(start_payload)
            self.assertEqual(provider.start_calls, 1)
            service.coordinator._provider_handles[result["attempt"]["attempt_id"]] = registered
            recovered = service.execute_command(start_payload)
            self.assertEqual(recovered, result)
            self.assertEqual(service.execute_command(start_payload), result)
            self.assertEqual(provider.start_calls, 1)

    def test_worker_start_provider_failure_releases_command_for_safe_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-retry"))
            store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo-retry", base_sha="base"))
            store.save(ControlPlaneProject(repository_id="repo-retry", name="project", relative_root=".", project_id="project-retry"))
            created = service.execute_command({
                "action": "run_create", "command_id": "create-provider-failure", "workspace_id": "ws-retry", "title": "provider failure",
                "contracts": [{"repository_id": "repo-retry", "project_id": "project-retry", "contract_id": "contract-retry", "base_revision": "base", "dependencies": [], "allowed_write_scopes": ["src"], "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"}}],
                "items": [{"title": "work", "task_contract_id": "contract-retry", "work_item_id": "work-retry"}],
            })
            service.execute_command({"action": "run_start", "command_id": "start-provider-failure", "run_id": created["run_id"], "revision": created["revision"]})
            context = ContextCompiler(store).compile(
                project_id="project-retry", global_policies=({},), workspace_contract={},
                repository_constraints={"allowed_write_scopes": ("src",)},
                capsule=ProjectCapsule(project_id="project-retry", repository_id="repo-retry", relative_root=".", repository_path=".", source_documents=()),
                task_contract=store.get(TaskContract, "contract-retry"),
            )

            class CheckoutStub:
                def create(self, repository, **kwargs):
                    return store.save(Checkout(repository_id=repository.repository_id, absolute_path=str(Path(tmp) / "checkout-retry"), base_sha="base", project_id=kwargs["project_id"], work_item_id=kwargs["work_item_id"]))

            class FailingProvider(FakeWorkerProvider):
                def start(self, request):
                    error = RuntimeError("provider rejected start")
                    error.confirmed_failure = True
                    raise error

            service.checkout_manager = CheckoutStub()
            service.provider_resolver = lambda _name: FailingProvider(scenarios={})
            payload = {"action": "worker_start", "command_id": "retryable-start", "run_id": created["run_id"], "work_item_id": "work-retry", "source_path": tmp, "context_bundle_id": context.bundle_id, "context_bundle_revision": context.revision}
            with self.assertRaisesRegex(Exception, "provider rejected start"):
                service.execute_command(payload)
            with self.assertRaisesRegex(Exception, "provider rejected start"):
                service.execute_command(payload)

    def test_codex_start_failures_retry_same_command_id_at_every_start_phase(self) -> None:
        cases = (
            ("capability", None, False, "direct"),
            ("initialize", "initialize", False, "direct"),
            ("thread-start", "thread/start", False, "direct"),
            ("turn-start", "turn/start", False, "direct"),
            ("transport-close", "initialize", True, "direct"),
            ("transport-close-maintenance", "initialize", True, "maintenance"),
            ("transport-close-shutdown", "initialize", True, "shutdown"),
        )
        for label, failed_method, fail_first_close, recovery_mode in cases:
            with self.subTest(phase=label), tempfile.TemporaryDirectory() as tmp:
                service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
                self.addCleanup(service.close)
                service.activate_daemon("daemon", f"epoch-{label}")
                store = service.control_plane_store
                store.save(Workspace(name="ws", workspace_id=f"ws-{label}"))
                store.save(Repository(
                    name="repo", locator="git@example.com:team/repo.git",
                    repository_id=f"repo-{label}", base_sha="base",
                    fingerprint=f"fingerprint-{label}",
                ))
                store.save(ControlPlaneProject(
                    repository_id=f"repo-{label}", name="project", relative_root=".",
                    project_id=f"project-{label}",
                ))
                created = service.execute_command({
                    "action": "run_create", "command_id": f"create-{label}",
                    "workspace_id": f"ws-{label}", "title": "provider phase failure",
                    "contracts": [{
                        "repository_id": f"repo-{label}", "project_id": f"project-{label}",
                        "contract_id": f"contract-{label}", "base_revision": "base",
                        "dependencies": [], "allowed_write_scopes": ["src"],
                        "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                    }],
                    "items": [{
                        "title": "work", "task_contract_id": f"contract-{label}",
                        "work_item_id": f"work-{label}",
                    }],
                })
                service.execute_command({
                    "action": "run_start", "command_id": f"run-start-{label}",
                    "run_id": created["run_id"], "revision": created["revision"],
                })
                context = ContextCompiler(store).compile(
                    project_id=f"project-{label}", global_policies=({},), workspace_contract={},
                    repository_constraints={"allowed_write_scopes": ("src",)},
                    capsule=ProjectCapsule(
                        project_id=f"project-{label}", repository_id=f"repo-{label}",
                        relative_root=".", repository_path=".", source_documents=(),
                    ),
                    task_contract=store.get(TaskContract, f"contract-{label}"),
                )
                cleaned_checkouts = []

                class CheckoutStub:
                    def create(self, repository, **kwargs):
                        return store.save(Checkout(
                            repository_id=repository.repository_id,
                            absolute_path=str(Path(tmp) / f"checkout-{label}"),
                            base_sha="base", project_id=kwargs["project_id"],
                            work_item_id=kwargs["work_item_id"],
                        ))

                    def release(self, checkout):
                        return checkout

                    def cleanup(self, checkout, **_kwargs):
                        cleaned_checkouts.append(checkout.checkout_id)
                        return checkout

                successful = {
                    "initialize": {},
                    "thread/start": {
                        "threadId": "thread-1",
                        "instructionSources": [{"path": entry} for entry in context.instruction_manifest.entries],
                    },
                    "turn/start": {"turnId": "turn-1"},
                }

                class CloseOnceTransport(StaticCodexTransport):
                    def __init__(self, responses):
                        super().__init__(responses)
                        self.close_calls = 0

                    def close(self):
                        self.close_calls += 1
                        if self.close_calls == 1:
                            raise RuntimeError("transport close failed")

                transports = []
                if failed_method is not None:
                    failed_responses = {**successful, failed_method: {"error": f"{label} failed"}}
                    transports.append(
                        CloseOnceTransport(failed_responses)
                        if fail_first_close else StaticCodexTransport(failed_responses)
                    )
                transports.append(StaticCodexTransport(successful))
                transport_iter = iter(transports)
                capability_calls = 0

                def capabilities():
                    nonlocal capability_calls
                    capability_calls += 1
                    if label == "capability" and capability_calls == 1:
                        raise RuntimeError("capability failed")
                    return True

                provider = CodexAppServerProvider(
                    transport_factory=lambda _request: next(transport_iter),
                    capabilities=capabilities,
                )
                service.checkout_manager = CheckoutStub()
                service.provider_resolver = lambda _name: provider
                payload = {
                    "action": "worker_start", "command_id": f"same-start-{label}",
                    "run_id": created["run_id"], "work_item_id": f"work-{label}",
                    "source_path": tmp, "context_bundle_id": context.bundle_id,
                    "context_bundle_revision": context.revision,
                }

                with self.assertRaisesRegex(Exception, "failed"):
                    service.execute_command(payload)
                if recovery_mode == "maintenance":
                    outcomes = service.coordinator.maintenance_tick()
                    self.assertTrue(any(
                        outcome["reason"] == "start_cleanup_completed"
                        for outcome in outcomes
                    ))
                elif recovery_mode == "shutdown":
                    service.coordinator.close()
                result = service.execute_command(payload)
                self.assertEqual(result["attempt"]["status"], "running")
                self.assertEqual(result["provider"]["provider_name"], "codex-app-server")
                attempts = store.query(
                    Attempt,
                    filters={"work_item_id": f"work-{label}"},
                )
                self.assertEqual(len(attempts), 2)
                self.assertEqual(sum(attempt.status.value == "running" for attempt in attempts), 1)
                self.assertEqual(len(cleaned_checkouts), 1)

    def test_dag_and_blockers_queries_handle_work_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(Workspace(name="ws", workspace_id="ws_1"))
            service.control_plane_store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1",
            ))
            service.control_plane_store.save(ControlPlaneProject(
                repository_id="repo_1", name="project", relative_root=".", project_id="project_1",
            ))
            contract = TaskContract(
                repository_id="repo_1", project_id="project_1", contract_id="contract_1",
                base_revision="base", dependencies=(), allowed_write_scopes=("src",),
                acceptance_criteria=("pass",), output_contract={"format": "patch"},
            )
            service.control_plane_store.save(contract)
            run = service.execute_command({
                "action": "run_create", "command_id": "create-dag", "workspace_id": "ws_1",
                "title": "dag", "contracts": [], "items": [],
            })
            service.control_plane_store.save(WorkItem(
                title="work", task_contract_id=contract.contract_id,
                run_id=run["run_id"], work_item_id="work-dag",
            ))
            dag = service.execute_command({"action": "dag", "run_id": run["run_id"]})
            blockers = service.execute_command({"action": "blockers", "run_id": run["run_id"]})
            self.assertEqual(dag["dag"][0]["work_item_id"], "work-dag")
            self.assertEqual(blockers["blockers"][0]["status"], "pending")

    def test_dag_and_blockers_only_materialize_the_requested_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            store = service.control_plane_store
            store.save(Workspace(name="ws", workspace_id="ws-bounded-dag"))
            run = service.execute_command({
                "action": "run_create", "command_id": "create-bounded-dag",
                "workspace_id": "ws-bounded-dag", "title": "bounded dag",
                "contracts": [], "items": [],
            })
            for index in range(3):
                store.save(WorkItem(
                    title=f"work-{index}", task_contract_id=f"contract-{index}",
                    run_id=run["run_id"], work_item_id=f"bounded-{index}",
                    dependencies=("bounded-0",) if index == 1 else (),
                ))

            with patch.object(
                store, "query", side_effect=AssertionError("DAG must be SQL bounded")
            ):
                first = service.execute_command({
                    "action": "dag", "run_id": run["run_id"], "page_size": 1,
                })
                blockers = service.execute_command({
                    "action": "blockers", "run_id": run["run_id"], "page_size": 1,
                })

            self.assertEqual([node["work_item_id"] for node in first["dag"]], ["bounded-0"])
            self.assertIsNotNone(first["next_cursor"])
            self.assertEqual(len(blockers["blockers"]), 1)
            self.assertIsNotNone(blockers["next_cursor"])

    def test_run_create_rejects_client_owned_work_item_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(Workspace(name="ws", workspace_id="ws_1"))
            service.control_plane_store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1",
            ))
            service.control_plane_store.save(ControlPlaneProject(
                repository_id="repo_1", name="project", relative_root=".", project_id="project_1",
            ))
            payload = {
                "action": "run_create", "command_id": "create-forged-item",
                "workspace_id": "ws_1", "title": "demo",
                "contracts": [{
                    "repository_id": "repo_1", "project_id": "project_1",
                    "contract_id": "contract_1", "base_revision": "base",
                    "dependencies": [], "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                }],
                "items": [{
                    "work_item_id": "work_1", "title": "work",
                    "task_contract_id": "contract_1", "status": "succeeded", "revision": 9,
                }],
            }
            with self.assertRaisesRegex(ValueError, "server-owned"):
                service.execute_command(payload)

    def test_run_create_rejects_client_owned_contract_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            service = ControlService.sqlite(Path(tmp) / "state.sqlite", "scripts/remote")
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch")
            service.control_plane_store.save(Workspace(name="ws", workspace_id="ws_1"))
            service.control_plane_store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1",
            ))
            service.control_plane_store.save(ControlPlaneProject(
                repository_id="repo_1", name="project", relative_root=".", project_id="project_1",
            ))
            payload = {
                "action": "run_create", "command_id": "create-forged-contract",
                "workspace_id": "ws_1", "title": "demo",
                "contracts": [{
                    "repository_id": "repo_1", "project_id": "project_1",
                    "contract_id": "contract_1", "base_revision": "base", "revision": 99,
                    "dependencies": [], "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                }],
                "items": [{
                    "work_item_id": "work_1", "title": "work", "task_contract_id": "contract_1",
                }],
            }
            with self.assertRaisesRegex(ValueError, "server-owned"):
                service.execute_command(payload)


if __name__ == "__main__":
    unittest.main()

import json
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
    Artifact, Attempt, Checkout, Handoff, IntegrationResult, IntegrationStatus, ProjectBinding,
    ProjectCapsuleSnapshot, Repository, Run, RunStatus, TaskContract, WorkItem,
    WorkItemStatus, Workspace,
)
from agent_dev_platform.control_plane.models import ContextBundle, ContextSource, InstructionManifest, TrustLevel
from agent_dev_platform.execution.providers.fake import FakeWorkerProvider
from agent_dev_platform.execution.providers.codex_app_server import (
    CodexAppServerProvider,
    StaticCodexTransport,
)
from agent_dev_platform.models import Project
from agent_dev_platform.workspace.context import ContextCompiler, ProjectCapsule


class ControlServiceTests(unittest.TestCase):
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
                "contracts": [{
                    "repository_id": "repo-context-drift", "project_id": "project-context-drift",
                    "contract_id": "contract-context-drift", "base_revision": "base",
                    "dependencies": [], "allowed_write_scopes": ["src"],
                    "acceptance_criteria": ["pass"], "output_contract": {"format": "patch"},
                }],
                "items": [{
                    "title": "implement", "task_contract_id": "contract-context-drift",
                    "work_item_id": "work-context-drift",
                }],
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
                    metadata={"repository_id": "repo-context-drift"},
                ))
                for index in range(64)
            ]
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
                service.execute_command({"action": "worker_start", "command_id": "worker", "run_id": "run", "work_item_id": "work", "source_path": tmp, "context_bundle": {}})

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

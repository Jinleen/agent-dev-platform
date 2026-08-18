import tempfile
import unittest
from datetime import timedelta
from dataclasses import replace
from pathlib import Path

from agent_dev_platform.control_plane.coordinator import Coordinator
from agent_dev_platform.control_plane.models import (
    Attempt,
    ContextBundle,
    ContextSource,
    InstructionManifest,
    Project,
    Repository,
    Run,
    TaskContract,
    TrustLevel,
    WorkItem,
    WorkItemStatus,
    Workspace,
    ProviderExecutionIdentity,
    RunStatus,
)
from agent_dev_platform.control_plane.scheduler import Scheduler
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.providers.base import WorkerRequest, WorkerSandbox
from agent_dev_platform.execution.providers.codex_app_server import CodexAppServerProvider, StaticCodexTransport


class RunRecoveryTests(unittest.TestCase):
    def _provider_request(self, attempt_id: str, work_item_id: str, bundle: ContextBundle, token: int) -> WorkerRequest:
        return WorkerRequest(
            attempt_id=attempt_id,
            work_item_id=work_item_id,
            base_sha="base",
            context_bundle=bundle,
            instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object", "required": ["patch"]},
            sandbox=WorkerSandbox(
                checkout_root="/tmp/checkout",
                read_roots=("/tmp/checkout",),
                writable_roots=("/tmp/checkout/src",),
            ),
            fencing_token=token,
        )

    def test_codex_provider_resumes_across_daemon_epoch_and_reconciles_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = SQLiteControlPlaneStore(db_path)
            store.initialize()
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id=repository.repository_id, name="project", relative_root=".", project_id="project_1"))
            contract = TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"type": "object", "required": ["patch"]})
            run = Run(workspace_id=workspace.workspace_id, title="resume", run_id="run_1")
            item = WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id=run.run_id)
            bundle = store.save(ContextBundle(sources=(ContextSource(source_id="repo", revision="1", hash="h", trust=TrustLevel.TRUSTED),), instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="m"), bundle_id="bundle_1"))

            old_token = store.activate_daemon("daemon_1", "epoch_1")
            first = Coordinator(store, Scheduler(store), fencing_token=old_token, daemon_epoch="epoch_1")
            first.create_run(run, (contract,), (item,))
            first.start_run(run.run_id)
            lease = first.claim(run.run_id, {item.work_item_id: bundle}, holder="worker")[0]
            attempt = store.get(Attempt, lease.attempt_id)
            start_transport = StaticCodexTransport(responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
            })
            provider_one = CodexAppServerProvider(transport_factory=lambda _request: start_transport, capabilities=lambda: True)
            request = self._provider_request(attempt.attempt_id, item.work_item_id, bundle, old_token)
            first.start_attempt_with_provider(attempt.attempt_id, request, provider_one)

            # Simulate the old App Server process being killed while the
            # durable Codex identity remains.  Coordinator recovery must use
            # thread/turn history even though the old PID is no longer alive.
            persisted_identity = store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
            persisted_identity = replace(
                persisted_identity,
                pid=999999,
                pid_start_time="dead-process-start-time",
                revision=persisted_identity.revision + 1,
            )
            store.save_fenced(persisted_identity, expected_revision=persisted_identity.revision - 1, fencing_token=old_token)

            new_token = store.activate_daemon("daemon_2", "epoch_2")
            resume_transport = StaticCodexTransport(responses={
                "initialize": {},
                "thread/resume": {"threadId": "thread_1", "turnId": "turn_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/completed": {"status": "completed", "output": {"patch": "diff"}},
            })
            provider_two = CodexAppServerProvider(transport_factory=lambda _request: resume_transport, capabilities=lambda: True)
            second = Coordinator(store, Scheduler(store), fencing_token=new_token, daemon_epoch="epoch_2")
            live = second.recover_persisted_providers(lambda name: provider_two if name == "codex-app-server" else None)
            if not live:
                self.fail(str([event.to_dict() for event in store.events() if event.kind == "provider.resume_blocked"]))
            self.assertEqual(live, (attempt.attempt_id,))
            second.recover_run(run.run_id, force_stale=True, live_attempt_ids=live)
            self.assertEqual(store.get(Attempt, attempt.attempt_id).status.value, "running")
            identity = store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
            self.assertEqual(identity.daemon_epoch, "epoch_2")
            self.assertEqual(identity.fencing_token, new_token)
            self.assertEqual([method for method, _ in resume_transport.calls], ["initialize", "thread/resume"])

            resumed_identity = second._provider_handles[attempt.attempt_id][1]
            accepted = second.reconcile_provider_attempt(resumed_identity, provider_two)
            self.assertEqual(accepted.status.value, "output_accepted")
            self.assertEqual(store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0].provider_state, "completed")
            self.assertEqual(resume_transport.calls.count(("turn/completed", {"threadId": "thread_1", "turnId": "turn_1"})), 1)
            store.close()
    def test_provider_execution_identity_survives_store_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id=repository.repository_id, name="project", relative_root=".", project_id="project_1"))
            contract = store.save(TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"}))
            run = store.save(Run(workspace_id=workspace.workspace_id, title="identity", run_id="run_1"))
            item = store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id=run.run_id))
            attempt = store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_1"))
            token = store.activate_daemon("daemon_1", "epoch_1")
            identity = ProviderExecutionIdentity(
                attempt_id=attempt.attempt_id, provider_name="codex-app-server", opaque_id="attempt_1",
                daemon_epoch="epoch_1", fencing_token=token, pid=321,
                pid_start_time="123:456", thread_id="thread_1", turn_id="turn_1",
            )
            store.save(identity)
            store.close()
            reopened = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            reopened.initialize()
            loaded = reopened.get(ProviderExecutionIdentity, identity.execution_identity_id)
            self.assertEqual(loaded.thread_id, "thread_1")
            self.assertEqual(loaded.turn_id, "turn_1")
            self.assertEqual(loaded.fencing_token, token)
            reopened.close()
    def test_recovery_reclaims_non_live_attempt_without_duplicate_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = SQLiteControlPlaneStore(db_path)
            store.initialize()
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id=repository.repository_id, name="project", relative_root=".", project_id="project_1"))
            contract = store.save(TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"}))
            run = store.save(Run(workspace_id=workspace.workspace_id, title="recover", run_id="run_1"))
            item = store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id=run.run_id))
            bundle = store.save(ContextBundle(sources=(ContextSource(source_id="repo", revision="1", hash="h", trust=TrustLevel.TRUSTED),), instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="m"), bundle_id="bundle_1"))
            token = store.activate_daemon("daemon_1", "epoch_1")
            scheduler = Scheduler(store, lease_seconds=1)
            lease = scheduler.claim_ready(run.run_id, (item,), {item.work_item_id: bundle}, holder="worker", fencing_token=token)[0]
            store.close()

            reopened = SQLiteControlPlaneStore(db_path)
            reopened.initialize()
            new_token = reopened.activate_daemon("daemon_2", "epoch_2")
            coordinator = Coordinator(reopened, Scheduler(reopened, lease_seconds=1), fencing_token=new_token)
            coordinator.recover_run(run.run_id, live_attempt_ids=(), now=lease.expires_at + timedelta(seconds=2))
            self.assertEqual(reopened.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
            self.assertEqual(len(reopened.query(Attempt)), 1)
            reopened.close()

    def test_force_recovery_reclaims_persisted_active_lease_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = SQLiteControlPlaneStore(db_path)
            store.initialize()
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id=repository.repository_id, name="project", relative_root=".", project_id="project_1"))
            contract = store.save(TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"}))
            run = store.save(Run(workspace_id=workspace.workspace_id, title="recover", run_id="run_1"))
            item = store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id=run.run_id))
            bundle = store.save(ContextBundle(sources=(ContextSource(source_id="repo", revision="1", hash="h", trust=TrustLevel.TRUSTED),), instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="m"), bundle_id="bundle_1"))
            token = store.activate_daemon("daemon_1", "epoch_1")
            lease = Scheduler(store, lease_seconds=300).claim_ready(run.run_id, (item,), {item.work_item_id: bundle}, holder="worker", fencing_token=token)[0]
            store.close()
            reopened = SQLiteControlPlaneStore(db_path)
            reopened.initialize()
            new_token = reopened.activate_daemon("daemon_2", "epoch_2")
            coordinator = Coordinator(reopened, Scheduler(reopened, lease_seconds=300), fencing_token=new_token)
            coordinator.recover_run(run.run_id, force_stale=True)
            self.assertEqual(reopened.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
            self.assertEqual(reopened.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Lease"]).Lease, lease.lease_id).status.value, "expired")
            reopened.close()

    def test_force_recovery_supersedes_running_provider_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = SQLiteControlPlaneStore(db_path)
            store.initialize()
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id="repo_1", name="project", relative_root=".", project_id="project_1"))
            contract = store.save(TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"}))
            run = store.save(Run(workspace_id=workspace.workspace_id, title="recover", run_id="run_1"))
            item = store.save(WorkItem(work_item_id="work_1", title="work", task_contract_id=contract.contract_id, run_id=run.run_id))
            attempt = store.save(Attempt(work_item_id=item.work_item_id, attempt_id="attempt_1"))
            old_token = store.activate_daemon("daemon_1", "epoch_1")
            identity = ProviderExecutionIdentity(
                attempt_id=attempt.attempt_id, provider_name="codex-app-server", opaque_id="attempt_1",
                daemon_epoch="epoch_1", fencing_token=old_token, thread_id="thread_1", turn_id="turn_1",
            )
            store.save(identity)
            new_token = store.activate_daemon("daemon_2", "epoch_2")
            coordinator = Coordinator(store, Scheduler(store), fencing_token=new_token, daemon_epoch="epoch_2")
            coordinator.recover_run(run.run_id, force_stale=True)
            recovered = store.get(ProviderExecutionIdentity, identity.execution_identity_id)
            self.assertEqual(recovered.provider_state, "superseded")
            self.assertEqual(recovered.daemon_epoch, "epoch_2")
            store.close()

    def test_provider_resume_rejects_reused_or_unprovable_pid_identity(self) -> None:
        self.assertFalse(Coordinator._process_identity_matches(999999, "not-real"))

    def test_recovery_does_not_resume_canceled_run_provider(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            workspace = store.save(Workspace(name="workspace", workspace_id="workspace_1"))
            repository = store.save(Repository(
                name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1",
            ))
            store.save(Project(
                repository_id=repository.repository_id, name="project",
                relative_root=".", project_id="project_1",
            ))
            contract = TaskContract(
                repository_id="repo_1", project_id="project_1", contract_id="contract_1",
                base_revision="base", dependencies=(), allowed_write_scopes=("src",),
                acceptance_criteria=("pass",), output_contract={"type": "object"},
            )
            run = Run(workspace_id=workspace.workspace_id, title="cancel", run_id="run_1")
            item = WorkItem(
                work_item_id="work_1", title="work", task_contract_id=contract.contract_id,
                run_id=run.run_id,
            )
            bundle = ContextBundle(
                sources=(ContextSource(source_id="repo", revision="1", hash="h", trust=TrustLevel.TRUSTED),),
                instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="m"),
                bundle_id="bundle_1",
            )
            old_token = store.activate_daemon("daemon_1", "epoch_1")
            first = Coordinator(store, Scheduler(store), fencing_token=old_token, daemon_epoch="epoch_1")
            first.create_run(run, (contract,), (item,))
            first.start_run(run.run_id)
            lease = first.claim(run.run_id, {item.work_item_id: bundle}, holder="worker")[0]
            attempt = store.get(Attempt, lease.attempt_id)
            provider = CodexAppServerProvider(
                transport_factory=lambda _request: StaticCodexTransport(responses={
                    "initialize": {},
                    "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                    "turn/start": {"turnId": "turn_1"},
                }),
                capabilities=lambda: True,
            )
            first.start_attempt_with_provider(
                attempt.attempt_id,
                self._provider_request(attempt.attempt_id, item.work_item_id, bundle, old_token),
                provider,
            )
            first.cancel(run.run_id)
            self.assertEqual(store.get(Run, run.run_id).status, RunStatus.CANCEL_REQUESTED)

            new_token = store.activate_daemon("daemon_2", "epoch_2")
            second = Coordinator(store, Scheduler(store), fencing_token=new_token, daemon_epoch="epoch_2")
            resolver_calls: list[str] = []
            live = second.recover_persisted_providers(lambda name: resolver_calls.append(name))
            self.assertEqual(live, ())
            self.assertEqual(resolver_calls, [])
            second.recover_run(run.run_id, force_stale=True)
            self.assertEqual(store.get(WorkItem, item.work_item_id).status, WorkItemStatus.CANCELED)
            self.assertEqual(store.get(Run, run.run_id).status, RunStatus.CANCELED)


if __name__ == "__main__":
    unittest.main()

import tempfile
import threading
import unittest
import signal
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.coordinator import Coordinator, ProviderStartFailure
from agent_dev_platform.control_plane.models import (
    Attempt,
    AttemptStatus,
    Artifact,
    IntegrationResult,
    IntegrationStatus,
    Lease,
    LeaseStatus,
    ContextBundle,
    ContextSource,
    InstructionManifest,
    Project,
    Repository,
    Run,
    RunStatus,
    ProviderExecutionIdentity,
    TaskContract,
    WorkItem,
    WorkItemStatus,
    Workspace,
    TrustLevel,
)
from agent_dev_platform.control_plane.scheduler import Scheduler
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.control_plane.sqlite_store import FencingConflict
from agent_dev_platform.execution.providers.fake import FakeWorkerProvider, FakeWorkerScenario
from agent_dev_platform.execution.providers.base import ProviderResultStatus, WorkerRequest, WorkerSandbox


class CoordinatorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = SQLiteControlPlaneStore(Path(self.temp_dir.name) / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.workspace = self.store.save(Workspace(name="workspace", workspace_id="workspace_1"))
        self.repository = self.store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1"))
        self.project = self.store.save(Project(repository_id="repo_1", name="project", relative_root=".", project_id="project_1"))
        self.token = self.store.activate_daemon("daemon", "epoch_1")
        self.coordinator = Coordinator(self.store, Scheduler(self.store), fencing_token=self.token)

    def _contract(self) -> TaskContract:
        return TaskContract(repository_id="repo_1", project_id="project_1", contract_id="contract_1", base_revision="base", dependencies=(), allowed_write_scopes=("src",), acceptance_criteria=("pass",), output_contract={"format": "patch"})

    def _bundle(self) -> ContextBundle:
        return ContextBundle(
            sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
            instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
            input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
        )

    def test_verification_evidence_cannot_be_replayed_across_integrations(self) -> None:
        contract = self.store.save(self._contract())
        item = self.store.save(WorkItem(
            work_item_id="work-verification-binding", title="verify",
            task_contract_id=contract.contract_id,
            status=WorkItemStatus.AWAITING_VERIFICATION,
        ))
        attempt = self.store.save(Attempt(
            work_item_id=item.work_item_id,
            attempt_id="attempt-verification-binding",
            status=AttemptStatus.OUTPUT_ACCEPTED,
        ))
        integration = self.store.save(IntegrationResult(
            integration_result_id="integration-current",
            repository_id=contract.repository_id,
            tree_hash="tree-current",
            base_sha=contract.base_revision,
            source_contract_id=contract.contract_id,
            checkout_id="checkout-current",
            source_attempt_id=attempt.attempt_id,
            status=IntegrationStatus.APPLIED,
        ))
        evidence = self.store.save(Artifact(
            artifact_id="verification-replayed", kind="verification-report",
            hash="verification-replayed-hash", uri="content://verification-replayed",
            metadata={
                "passed": True,
                "integration_result_id": "integration-other",
                "repository_id": contract.repository_id,
                "checkout_id": integration.checkout_id,
                "tree_hash": integration.tree_hash,
                "source_contract_id": contract.contract_id,
                "source_attempt_id": attempt.attempt_id,
                "contract_revision": contract.revision,
            },
        ))

        with self.assertRaisesRegex(ValueError, "does not match integration"):
            self.coordinator.mark_integration_succeeded(
                item.work_item_id,
                integration,
                verification_evidence_digest=evidence.hash,
            )

    def test_create_and_start_run_persists_dag_and_events(self) -> None:
        run = Run(workspace_id="workspace_1", title="demo", run_id="run_1")
        item = WorkItem(work_item_id="work_1", title="implement", task_contract_id="contract_1", run_id="run_1")
        created = self.coordinator.create_run(run, (self._contract(),), (item,))
        self.assertEqual(created.status, RunStatus.READY)
        started = self.coordinator.start_run(created.run_id)
        self.assertEqual(started.status, RunStatus.RUNNING)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.READY)
        self.assertIn("run.ready", [event.kind for event in self.store.events()])

    def test_output_acceptance_does_not_unlock_work_item_until_verification(self) -> None:
        run = Run(workspace_id="workspace_1", title="demo", run_id="run_1")
        item = WorkItem(work_item_id="work_1", title="implement", task_contract_id="contract_1", run_id="run_1")
        self.coordinator.create_run(run, (self._contract(),), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim("run_1", {"work_1": self._bundle()}, holder="worker")
        attempt = self.store.get(Attempt, lease[0].attempt_id)
        self.coordinator.start_attempt(attempt.attempt_id)
        self.coordinator.accept_output(attempt.attempt_id, (),)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.AWAITING_VERIFICATION)
        self.assertEqual(self.store.get(Run, run.run_id).status, RunStatus.RUNNING)

    def test_pause_stops_claiming_and_cancel_cancels_unstarted_descendants(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="demo", run_id="run_1")
        first = WorkItem(work_item_id="work_1", title="first", task_contract_id=contract.contract_id, run_id="run_1")
        second = WorkItem(work_item_id="work_2", title="second", task_contract_id=contract.contract_id, run_id="run_1", dependencies=("work_1",))
        self.coordinator.create_run(run, (contract,), (first, second))
        self.coordinator.start_run(run.run_id)
        self.coordinator.pause(run.run_id)
        self.assertEqual(self.coordinator.claim("run_1", {}, holder="worker"), ())
        self.coordinator.cancel(run.run_id)
        self.assertEqual(self.store.get(WorkItem, "work_2").status, WorkItemStatus.CANCELED)

    def test_provider_orchestration_persists_events_and_accepts_bound_artifacts(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="demo", run_id="run_provider")
        item = WorkItem(work_item_id="work_provider", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object", "required": ["patch"]},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.success(patch=b"patch")})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        accepted = self.coordinator.reconcile_provider_attempt(handle, provider)
        self.assertEqual(accepted.status.value, "output_accepted")
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.AWAITING_VERIFICATION)
        self.assertTrue(any(event.kind == "provider.completed" for event in self.store.events()))

    def test_maintenance_tick_renews_lease_and_reconciles_provider(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="maintenance", run_id="run_maintenance")
        item = WorkItem(
            work_item_id="work_maintenance", title="implement",
            task_contract_id=contract.contract_id, run_id=run.run_id,
        )
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object", "required": ["patch"]},
            sandbox=WorkerSandbox(
                checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",),
                writable_roots=("/tmp/checkout/src",),
            ),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(
            scenarios={attempt.attempt_id: FakeWorkerScenario(status=ProviderResultStatus.RUNNING)}
        )
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        before = self.store.active_lease(item.work_item_id)
        assert before is not None
        now = before.expires_at - timedelta(seconds=0.5)
        outcomes = self.coordinator.maintenance_tick(now=now)
        self.assertEqual(outcomes[0]["attempt_id"], attempt.attempt_id)
        self.assertEqual(outcomes[0]["status"], "running")
        renewed = self.store.active_lease(item.work_item_id)
        self.assertIsNotNone(renewed)
        assert renewed is not None
        self.assertGreater(renewed.expires_at, before.expires_at)
        self.assertIn(handle.attempt_id, self.coordinator._provider_handles)

    def test_maintenance_renews_all_leases_and_reconciles_providers_concurrently(self) -> None:
        contract = self._contract()
        second_contract = replace(contract, contract_id="contract_2", allowed_write_scopes=("tests",))
        self.coordinator.scheduler.lease_seconds = 1
        run = Run(workspace_id="workspace_1", title="batch renewal", run_id="run_batch_renewal")
        first = WorkItem(work_item_id="work_batch_first", title="first", task_contract_id=contract.contract_id, run_id=run.run_id)
        second = WorkItem(work_item_id="work_batch_second", title="second", task_contract_id=second_contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract, second_contract), (first, second))
        self.coordinator.start_run(run.run_id)
        bundles = {first.work_item_id: self._bundle(), second.work_item_id: self._bundle()}
        leases = self.coordinator.claim(run.run_id, bundles, holder="worker")
        lease_by_item = {lease.work_item_id: lease for lease in leases}
        providers = []
        for item in (first, second):
            attempt = self.store.get(Attempt, lease_by_item[item.work_item_id].attempt_id)
            bundle = bundles[item.work_item_id]
            request = WorkerRequest(
                attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
                context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
                output_schema={"type": "object"},
                sandbox=WorkerSandbox(checkout_root=f"/tmp/{item.work_item_id}", read_roots=(f"/tmp/{item.work_item_id}",), writable_roots=(f"/tmp/{item.work_item_id}",)),
                fencing_token=self.token,
            )
            provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario(status=ProviderResultStatus.RUNNING)})
            self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
            providers.append(provider)

        second_before = lease_by_item[second.work_item_id]
        observed_second_renewed: list[bool] = []
        first_reconcile = providers[0].reconcile
        second_reconcile = providers[1].reconcile
        first_started = threading.Event()
        release_first = threading.Event()
        second_completed = threading.Event()

        def observe_batch_renewal(handle):
            current = self.store.active_lease(second.work_item_id)
            observed_second_renewed.append(current is not None and current.expires_at > second_before.expires_at)
            first_started.set()
            release_first.wait(timeout=2)
            return first_reconcile(handle)

        def observe_second_reconcile(handle):
            result = second_reconcile(handle)
            second_completed.set()
            return result

        providers[0].reconcile = observe_batch_renewal  # type: ignore[method-assign]
        providers[1].reconcile = observe_second_reconcile  # type: ignore[method-assign]
        now = min(lease.expires_at for lease in leases) - timedelta(seconds=0.5)
        failures: list[BaseException] = []

        def maintain() -> None:
            try:
                self.coordinator.maintenance_tick(now=now)
            except BaseException as exc:
                failures.append(exc)

        maintenance = threading.Thread(target=maintain)
        maintenance.start()
        self.assertTrue(first_started.wait(timeout=1))
        try:
            self.assertTrue(second_completed.wait(timeout=0.5))
            self.assertFalse(release_first.wait(timeout=2.2))
        finally:
            release_first.set()
            maintenance.join(timeout=3)

        self.assertFalse(maintenance.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(observed_second_renewed, [True])
        for item in (first, second):
            renewed = self.store.active_lease(item.work_item_id)
            self.assertIsNotNone(renewed)
            assert renewed is not None
            self.assertGreater(renewed.expires_at, lease_by_item[item.work_item_id].expires_at)
            self.assertGreater(renewed.expires_at, self.coordinator.scheduler.clock())

    def test_slow_start_cleanup_does_not_starve_other_provider_reconcile(self) -> None:
        contract = self._contract()
        second_contract = replace(
            contract, contract_id="contract_cleanup_peer",
            allowed_write_scopes=("tests",),
        )
        run = Run(
            workspace_id="workspace_1", title="cleanup concurrency",
            run_id="run_cleanup_concurrency",
        )
        first = WorkItem(
            work_item_id="work_cleanup_slow", title="cleanup",
            task_contract_id=contract.contract_id, run_id=run.run_id,
        )
        second = WorkItem(
            work_item_id="work_cleanup_peer", title="peer",
            task_contract_id=second_contract.contract_id, run_id=run.run_id,
        )
        self.coordinator.create_run(run, (contract, second_contract), (first, second))
        self.coordinator.start_run(run.run_id)
        bundles = {first.work_item_id: self._bundle(), second.work_item_id: self._bundle()}
        leases = self.coordinator.claim(run.run_id, bundles, holder="worker")
        lease_by_item = {lease.work_item_id: lease for lease in leases}
        providers = []
        for item in (first, second):
            attempt = self.store.get(Attempt, lease_by_item[item.work_item_id].attempt_id)
            bundle = bundles[item.work_item_id]
            request = WorkerRequest(
                attempt_id=attempt.attempt_id, work_item_id=item.work_item_id,
                base_sha="base", context_bundle=bundle,
                instruction_manifest=bundle.instruction_manifest,
                output_schema={"type": "object"},
                sandbox=WorkerSandbox(
                    checkout_root=f"/tmp/{item.work_item_id}",
                    read_roots=(f"/tmp/{item.work_item_id}",),
                    writable_roots=(f"/tmp/{item.work_item_id}",),
                ),
                fencing_token=self.token,
            )
            provider = FakeWorkerProvider(scenarios={
                attempt.attempt_id: FakeWorkerScenario(
                    status=ProviderResultStatus.RUNNING,
                ),
            })
            self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
            providers.append(provider)

        first_attempt_id = lease_by_item[first.work_item_id].attempt_id
        first_provider, first_handle = self.coordinator._provider_handles[first_attempt_id]
        cleanup_handle = replace(
            first_handle,
            metadata={
                **dict(first_handle.metadata),
                "start_failure_cleanup": True,
                "start_failure_phase": "initialize",
            },
        )
        self.coordinator._provider_handles[first_attempt_id] = (
            first_provider, cleanup_handle,
        )
        self.coordinator._mark_provider_cleanup_pending(
            cleanup_handle, target_state="failed",
        )
        cleanup_started = threading.Event()
        release_cleanup = threading.Event()
        peer_reconciled = threading.Event()
        original_stop = providers[0].stop
        original_reconcile = providers[1].reconcile

        def slow_stop(handle):
            cleanup_started.set()
            release_cleanup.wait(timeout=2)
            return original_stop(handle)

        def observe_peer(handle):
            result = original_reconcile(handle)
            peer_reconciled.set()
            return result

        providers[0].stop = slow_stop  # type: ignore[method-assign]
        providers[1].reconcile = observe_peer  # type: ignore[method-assign]
        failures = []

        def maintain() -> None:
            try:
                self.coordinator.maintenance_tick()
            except BaseException as exc:
                failures.append(exc)

        maintenance = threading.Thread(target=maintain)
        maintenance.start()
        self.assertTrue(cleanup_started.wait(timeout=1))
        try:
            self.assertTrue(peer_reconciled.wait(timeout=0.5))
        finally:
            release_cleanup.set()
            maintenance.join(timeout=3)
        self.assertFalse(maintenance.is_alive())
        self.assertEqual(failures, [])
        self.assertIsNone(self.store.active_lease(first.work_item_id))
        self.assertIsNotNone(self.store.active_lease(second.work_item_id))

    def test_provider_reconcile_checks_durable_generation_before_provider_call(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="stale", run_id="run_stale")
        item = WorkItem(work_item_id="work_stale", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.success(patch=b"patch")})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        self.store.activate_daemon("new-daemon", "epoch_2")
        with self.assertRaises(FencingConflict):
            self.coordinator.reconcile_provider_attempt(handle, provider)

    def test_identity_persist_and_stop_failure_retains_live_provider_ownership(self) -> None:
        contract = self._contract()
        run = Run(
            workspace_id="workspace_1", title="identity failure",
            run_id="run_identity_failure",
        )
        item = WorkItem(
            work_item_id="work_identity_failure", title="implement",
            task_contract_id=contract.contract_id, run_id=run.run_id,
        )
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(
            run.run_id, {item.work_item_id: self._bundle()}, holder="worker"
        )[0]
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=lease.attempt_id, work_item_id=item.work_item_id,
            base_sha="base", context_bundle=bundle,
            instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(
                checkout_root="/tmp/checkout",
                read_roots=("/tmp/checkout",),
                writable_roots=("/tmp/checkout/src",),
            ),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={
            lease.attempt_id: FakeWorkerScenario.failure(),
        })
        provider.stop = lambda _handle: (_ for _ in ()).throw(  # type: ignore[method-assign]
            RuntimeError("stop failed")
        )

        with patch.object(
            self.coordinator, "_persist_provider_identity",
            side_effect=RuntimeError("identity failed"),
        ), self.assertRaises(ProviderStartFailure) as raised:
            self.coordinator.start_attempt_with_provider(
                lease.attempt_id, request, provider
            )

        self.assertFalse(raised.exception.confirmed)
        self.assertEqual(
            self.store.get(Attempt, lease.attempt_id).status,
            AttemptStatus.RUNNING,
        )
        self.assertIsNotNone(self.store.active_lease(item.work_item_id))
        self.assertIsNotNone(
            self.coordinator.active_provider_handle(lease.attempt_id)
        )

    def test_maintenance_queries_only_active_leases(self) -> None:
        query = self.store.query
        observed: list[dict[str, object] | None] = []

        def observe(entity_type, *, filters=None):
            if entity_type is Lease:
                observed.append(filters)
            return query(entity_type, filters=filters)

        with patch.object(self.store, "query", side_effect=observe):
            self.coordinator.maintenance_tick()

        self.assertIn({"status": LeaseStatus.ACTIVE}, observed)
        self.assertNotIn(None, observed)

    def test_provider_reconcile_exception_releases_lease_and_retries_item(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="failure", run_id="run_failure")
        item = WorkItem(
            work_item_id="work_failure", title="implement",
            task_contract_id=contract.contract_id, run_id=run.run_id,
        )
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(
                checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",),
                writable_roots=("/tmp/checkout/src",),
            ),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.failure()})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        provider.reconcile = lambda _handle: (_ for _ in ()).throw(RuntimeError("provider failed"))  # type: ignore[method-assign]

        with self.assertRaisesRegex(RuntimeError, "provider failed"):
            self.coordinator.reconcile_provider_attempt(handle, provider)

        self.assertIsNone(self.store.active_lease(item.work_item_id))
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status.value, "failed")
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)

    def test_provider_stop_failure_preserves_cleanup_ownership_until_retry_succeeds(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="stop failure", run_id="run_stop_failure")
        item = WorkItem(work_item_id="work_stop_failure", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.failure()})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        original_stop = provider.stop
        provider.stop = lambda _handle: (_ for _ in ()).throw(RuntimeError("stop failed"))  # type: ignore[method-assign]

        pending = self.coordinator.reconcile_provider_attempt(handle, provider)

        self.assertEqual(pending.status, AttemptStatus.RUNNING)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RUNNING)
        self.assertIsNotNone(self.store.active_lease(item.work_item_id))
        self.assertIn(attempt.attempt_id, self.coordinator._provider_handles)
        with self.assertRaisesRegex(ValueError, "only retryable"):
            self.coordinator.retry(item.work_item_id)
        identity = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        self.assertEqual(identity.provider_state, "cleanup_pending")
        self.assertTrue(any(event.kind == "provider.stop_failed" for event in self.store.events()))

        provider.stop = original_stop  # type: ignore[method-assign]
        failed = self.coordinator.reconcile_provider_attempt(handle, provider)

        self.assertEqual(failed.status, AttemptStatus.FAILED)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
        self.assertIsNone(self.store.active_lease(item.work_item_id))
        self.assertNotIn(attempt.attempt_id, self.coordinator._provider_handles)
        identity = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        self.assertEqual(identity.provider_state, "failed")

    def test_restart_reaps_cleanup_pending_process_before_allowing_retry(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="cleanup restart", run_id="run_cleanup_restart")
        item = WorkItem(work_item_id="work_cleanup_restart", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.failure()})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        provider.stop = lambda _handle: (_ for _ in ()).throw(RuntimeError("stop failed"))  # type: ignore[method-assign]
        self.coordinator.reconcile_provider_attempt(handle, provider)
        identity = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        identity = replace(identity, pid=4242, pid_start_time="123", revision=identity.revision + 1)
        self.store.save_fenced(identity, expected_revision=identity.revision - 1, fencing_token=self.token)
        persisted = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        self.assertEqual(persisted.provider_state, "cleanup_pending")
        self.assertEqual(persisted.pid, 4242)
        self.assertEqual(persisted.metadata["cleanup_target_state"], "failed")

        new_token = self.store.activate_daemon("daemon_2", "epoch_2")
        recovered = Coordinator(self.store, Scheduler(self.store), fencing_token=new_token, daemon_epoch="epoch_2")
        with (
            patch.object(recovered, "_process_identity_matches", side_effect=(True, False, False)),
            patch("agent_dev_platform.control_plane.coordinator.os.getpgid", return_value=4242),
            patch("agent_dev_platform.control_plane.coordinator.os.killpg") as killpg,
        ):
            live = recovered.recover_persisted_providers(lambda _name: None)

        self.assertEqual(live, ())
        killpg.assert_called_once_with(4242, signal.SIGTERM)
        identity = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        self.assertEqual(identity.provider_state, "failed")
        recovered.recover_run(run.run_id, force_stale=True, live_attempt_ids=live)
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status, AttemptStatus.TIMED_OUT)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)

    def test_watchdog_interrupt_and_stop_failure_preserve_cleanup_ownership(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="watchdog", run_id="run_watchdog")
        item = WorkItem(work_item_id="work_watchdog", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )

        class InterruptFailureProvider(FakeWorkerProvider):
            def interrupt(self, _handle):
                raise RuntimeError("interrupt failed")

        provider = InterruptFailureProvider(scenarios={attempt.attempt_id: FakeWorkerScenario.success(patch=b"patch")})
        handle = self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        self.coordinator.max_provider_runtime_seconds = 1
        self.coordinator._provider_started_at[attempt.attempt_id] -= 100

        outcomes = self.coordinator.maintenance_tick()

        self.assertEqual(outcomes[0]["status"], "cleanup_pending")
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status, AttemptStatus.RUNNING)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RUNNING)
        self.assertIsNotNone(self.store.active_lease(item.work_item_id))
        self.assertIn(attempt.attempt_id, self.coordinator._provider_handles)
        identity = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id})[0]
        self.assertEqual(identity.provider_state, "cleanup_pending")
        self.assertTrue(any(event.kind == "provider.watchdog_interrupt_failed" for event in self.store.events()))

        provider.interrupt = FakeWorkerProvider.interrupt.__get__(provider, InterruptFailureProvider)  # type: ignore[method-assign]
        outcomes = self.coordinator.maintenance_tick()

        self.assertEqual(outcomes[0]["status"], "timed_out")
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status, AttemptStatus.TIMED_OUT)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
        self.assertIsNone(self.store.active_lease(item.work_item_id))
        self.assertNotIn(attempt.attempt_id, self.coordinator._provider_handles)

    def test_expired_lease_does_not_allow_retry_until_provider_cleanup_succeeds(self) -> None:
        contract = self._contract()
        run = Run(workspace_id="workspace_1", title="lease cleanup", run_id="run_lease_cleanup")
        item = WorkItem(work_item_id="work_lease_cleanup", title="implement", task_contract_id=contract.contract_id, run_id=run.run_id)
        self.coordinator.create_run(run, (contract,), (item,))
        self.coordinator.start_run(run.run_id)
        lease = self.coordinator.claim(run.run_id, {item.work_item_id: self._bundle()}, holder="worker")[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        bundle = self._bundle()
        request = WorkerRequest(
            attempt_id=attempt.attempt_id, work_item_id=item.work_item_id, base_sha="base",
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object"},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=self.token,
        )
        provider = FakeWorkerProvider(scenarios={attempt.attempt_id: FakeWorkerScenario(status=ProviderResultStatus.RUNNING)})
        self.coordinator.start_attempt_with_provider(attempt.attempt_id, request, provider)
        original_stop = provider.stop
        provider.stop = lambda _handle: (_ for _ in ()).throw(RuntimeError("stop failed"))  # type: ignore[method-assign]

        outcomes = self.coordinator.maintenance_tick(now=lease.expires_at + timedelta(seconds=1))

        self.assertTrue(any(outcome["status"] == "cleanup_pending" for outcome in outcomes))
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status, AttemptStatus.RUNNING)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RUNNING)
        self.assertIsNotNone(self.store.active_lease(item.work_item_id))
        with self.assertRaisesRegex(ValueError, "only retryable"):
            self.coordinator.retry(item.work_item_id)

        provider.stop = original_stop  # type: ignore[method-assign]
        self.coordinator.maintenance_tick(now=lease.expires_at + timedelta(seconds=2))

        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status, AttemptStatus.TIMED_OUT)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
        self.assertIsNone(self.store.active_lease(item.work_item_id))

    def test_run_becomes_succeeded_after_last_workflow_stage(self) -> None:
        run = Run(workspace_id="workspace_1", title="terminal", run_id="run_terminal")
        created = self.coordinator.create_run(run, (), ())
        self.coordinator.start_run(created.run_id)
        current = self.store.get(Run, created.run_id)
        for stage in current.workflow_stages:
            current = self.coordinator.complete_workflow_stage(current.run_id, stage)
        self.assertEqual(current.status, RunStatus.SUCCEEDED)


if __name__ == "__main__":
    unittest.main()

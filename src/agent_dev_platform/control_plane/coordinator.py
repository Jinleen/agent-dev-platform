"""Application coordinator for durable runs.

Coordinator methods are intentionally small command boundaries.  The SQLite
store remains the source of truth; every state transition uses a revision/CAS
and emits an event after the snapshot is persisted.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from contextlib import ExitStack
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import os
import signal
import threading
import time
from enum import StrEnum
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .models import (
    Artifact,
    Attempt,
    AttemptStatus,
    ContextBundle,
    Event,
    IntegrationResult,
    IntegrationStatus,
    Lease,
    LeaseStatus,
    ProviderExecutionIdentity,
    Run,
    RunStatus,
    TaskContract,
    WorkItem,
    WorkItemStatus,
)
from .base_resolution import resolve_materialized_base_sha
from .scheduler import DAGValidationError, Scheduler
from .sqlite_store import SQLiteControlPlaneStore, SnapshotConflict
from agent_dev_platform.execution.providers.base import (
    ProviderHandle,
    ProviderResultStatus,
    ProviderStartError,
    WorkerProvider,
    WorkerRequest,
    WorkerSandbox,
)
from agent_dev_platform.execution.verification import verification_evidence_binding


class ProviderStartFailure(RuntimeError):
    """Provider start failed before a usable external handle was returned."""

    def __init__(self, message: str, *, confirmed: bool = False) -> None:
        super().__init__(message)
        self.confirmed = confirmed


class ProviderStartRecoveryStatus(StrEnum):
    NOT_APPLICABLE = "not_applicable"
    CLEANUP_PENDING = "cleanup_pending"
    CLEANED = "cleaned"


class Coordinator:
    def __init__(self, store: SQLiteControlPlaneStore, scheduler: Scheduler, *, fencing_token: int, daemon_epoch: str | None = None, artifact_store=None, max_provider_runtime_seconds: float = 3600.0) -> None:
        self.store = store
        self.scheduler = scheduler
        self.fencing_token = fencing_token
        self.daemon_epoch = daemon_epoch or "unknown"
        self.artifact_store = artifact_store
        if max_provider_runtime_seconds <= 0:
            raise ValueError("max_provider_runtime_seconds must be positive")
        self.max_provider_runtime_seconds = float(max_provider_runtime_seconds)
        if artifact_store is not None and hasattr(artifact_store, "fencing_token"):
            artifact_store.fencing_token = fencing_token
        self._provider_handles: dict[str, tuple[WorkerProvider, ProviderHandle]] = {}
        self._provider_started_at: dict[str, float] = {}
        self._maintenance_lock = threading.RLock()

    def _persist_provider_identity(self, handle: ProviderHandle) -> ProviderExecutionIdentity:
        existing = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": handle.attempt_id})
        identity = self._provider_identity_snapshot(handle, existing[0] if existing else None)
        if existing:
            current = existing[0]
            self.store.save_fenced(identity, expected_revision=current.revision, fencing_token=self.fencing_token)
            return identity
        self.store.save_new_fenced(identity, fencing_token=self.fencing_token)
        return identity

    def _provider_identity_snapshot(
        self, handle: ProviderHandle, current: ProviderExecutionIdentity | None = None,
    ) -> ProviderExecutionIdentity:
        metadata = dict(handle.metadata)
        identity = ProviderExecutionIdentity(
            attempt_id=handle.attempt_id,
            provider_name=handle.provider_name,
            opaque_id=handle.opaque_id,
            daemon_epoch=self.daemon_epoch,
            fencing_token=handle.fencing_token,
            pid=int(metadata["pid"]) if metadata.get("pid") else None,
            pid_start_time=str(metadata["pid_start_time"]) if metadata.get("pid_start_time") else None,
            thread_id=str(metadata["thread_id"]) if metadata.get("thread_id") else None,
            turn_id=str(metadata["turn_id"]) if metadata.get("turn_id") else None,
            metadata=metadata,
        )
        if current is not None:
            updated = replace(
                identity,
                execution_identity_id=current.execution_identity_id,
                revision=current.revision + 1,
                created_at=current.created_at,
            )
            return updated
        return identity

    @staticmethod
    def _recovery_metadata(request: WorkerRequest, handle: ProviderHandle) -> dict[str, Any]:
        """Return the minimum frozen request data needed after daemon restart.

        Provider handles intentionally remain opaque.  The coordinator stores
        only request data that is already bound to the lease/contract so a new
        daemon can reconstruct the same resume call without depending on the
        previous Python process' memory.
        """
        metadata = dict(handle.metadata)
        metadata.update(
            {
                "work_item_id": request.work_item_id,
                "base_sha": request.base_sha,
                "checkout_root": request.sandbox.checkout_root,
                "read_roots": tuple(request.sandbox.read_roots),
                "writable_roots": tuple(request.sandbox.writable_roots),
                "approval_policy": request.sandbox.approval_policy,
                "network_access": request.sandbox.network_access,
                "environment": dict(request.sandbox.environment),
                "output_schema": dict(request.output_schema),
            }
        )
        return metadata

    def _update_provider_identity(self, attempt_id: str, state: str) -> None:
        identities = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": attempt_id})
        if not identities:
            return
        current = identities[0]
        updated = current.update_state(state, daemon_epoch=self.daemon_epoch, fencing_token=self.fencing_token)
        self.store.save_fenced(updated, expected_revision=current.revision, fencing_token=self.fencing_token)

    def active_provider_handle(self, attempt_id: str) -> ProviderHandle | None:
        """Return the in-process handle only when this coordinator owns it."""

        registered = self._provider_handles.get(attempt_id)
        return registered[1] if registered is not None else None

    def materialized_base_sha(self, contract: TaskContract) -> str:
        """Resolve a frozen contract to the exact committed execution base."""

        return resolve_materialized_base_sha(self.store, contract)

    def _mark_provider_cleanup_pending(self, handle: ProviderHandle, *, target_state: str) -> None:
        identities = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": handle.attempt_id})
        if not identities:
            return
        current = identities[0]
        pending = current.update_state(
            "cleanup_pending", daemon_epoch=self.daemon_epoch,
            fencing_token=self.fencing_token,
        )
        pending = replace(
            pending,
            metadata={**dict(pending.metadata), "cleanup_target_state": target_state},
        )
        self.store.save_fenced(
            pending, expected_revision=current.revision,
            fencing_token=self.fencing_token,
        )

    def _stop_provider_handle(self, provider: WorkerProvider, handle: ProviderHandle, *, state: str) -> bool:
        """Stop a provider without surrendering ownership while cleanup is uncertain."""
        try:
            provider.stop(handle)
        except Exception as exc:
            try:
                self._mark_provider_cleanup_pending(handle, target_state=state)
                self.store.append_event_fenced(
                    Event(
                        kind="provider.stop_failed",
                        entity_id=handle.attempt_id,
                        payload={"reason": type(exc).__name__},
                    ),
                    fencing_token=self.fencing_token,
                )
            except Exception:
                pass
            return False
        try:
            self._update_provider_identity(handle.attempt_id, state)
        except Exception as exc:
            try:
                self.store.append_event_fenced(
                    Event(
                        kind="provider.identity_terminal_update_failed",
                        entity_id=handle.attempt_id,
                        payload={"state": state, "reason": type(exc).__name__},
                    ),
                    fencing_token=self.fencing_token,
                )
            except Exception:
                pass
            return False
        self._provider_handles.pop(handle.attempt_id, None)
        self._provider_started_at.pop(handle.attempt_id, None)
        return True

    def retry_provider_start_cleanup(self, attempt_id: str) -> bool:
        """Finish an uncertain startup cleanup before any replacement Attempt."""

        with self._maintenance_lock:
            return self._retry_provider_start_cleanup_unlocked(attempt_id)

    def _retry_provider_start_cleanup_unlocked(self, attempt_id: str) -> bool:
        entry = self._provider_handles.get(attempt_id)
        if entry is None:
            return False
        provider, handle = entry
        if handle.metadata.get("start_failure_cleanup") is not True:
            return False
        if not self._stop_provider_handle(provider, handle, state="failed"):
            return False
        self._fail_provider_attempt(attempt_id)
        self.store.append_event_fenced(
            Event(
                kind="provider.start_cleanup_completed",
                entity_id=attempt_id,
                payload={"phase": str(handle.metadata.get("start_failure_phase") or "unknown")},
            ),
            fencing_token=self.fencing_token,
        )
        return True

    def reconcile_provider_start_cleanup(
        self, work_item_id: str
    ) -> ProviderStartRecoveryStatus:
        """Reconcile only the cleanup protocol for a pending worker start."""

        lease = self.store.active_lease(work_item_id)
        if lease is not None:
            handle = self.active_provider_handle(lease.attempt_id)
            if handle is None or handle.metadata.get("start_failure_cleanup") is not True:
                return ProviderStartRecoveryStatus.NOT_APPLICABLE
            if self.retry_provider_start_cleanup(lease.attempt_id):
                return ProviderStartRecoveryStatus.CLEANED
            return ProviderStartRecoveryStatus.CLEANUP_PENDING
        attempts = self.store.query(Attempt, filters={"work_item_id": work_item_id})
        for attempt in reversed(attempts):
            identities = self.store.query(
                ProviderExecutionIdentity,
                filters={"attempt_id": attempt.attempt_id, "provider_state": "failed"},
            )
            if any(
                identity.metadata.get("start_failure_cleanup") is True
                for identity in identities
            ):
                return ProviderStartRecoveryStatus.CLEANED
        return ProviderStartRecoveryStatus.NOT_APPLICABLE

    def mark_integration_succeeded(self, work_item_id: str, integration: IntegrationResult, *, verification_evidence_digest: str, verification_passed: bool = True) -> WorkItem:
        item = self.store.get(WorkItem, work_item_id)
        if item.status is not WorkItemStatus.AWAITING_VERIFICATION:
            raise ValueError("work item is not awaiting verification")
        persisted = self.store.get(IntegrationResult, integration.integration_result_id)
        if persisted != integration or integration.status not in {
            IntegrationStatus.APPLIED,
            IntegrationStatus.AWAITING_APPROVAL,
        }:
            raise ValueError("integration result is not verified and commit-ready")
        if not verification_passed or not verification_evidence_digest:
            raise ValueError("verification evidence did not pass")
        evidence_matches = self.store.query(Artifact, filters={"hash": verification_evidence_digest})
        if not evidence_matches:
            raise ValueError("verification evidence artifact is not persisted")
        evidence = evidence_matches[-1]
        if evidence.kind != "verification-report" or evidence.hash != verification_evidence_digest:
            raise ValueError("verification evidence artifact is invalid")
        if integration.verification_evidence_digest not in {None, verification_evidence_digest}:
            raise ValueError("verification evidence does not match integration result")
        if evidence.metadata.get("passed") is not True:
            raise ValueError("verification evidence report is not marked passed")
        if self.artifact_store is not None:
            try:
                import json
                report = json.loads(self.artifact_store.get(evidence).decode("utf-8"))
            except Exception as exc:
                raise ValueError("verification evidence content is invalid") from exc
            if report.get("blockers") or any(item.get("passed") is False for item in report.get("completion_checks", ()) if isinstance(item, dict)):
                raise ValueError("verification evidence report contains blockers")
        if integration.source_attempt_id is None:
            raise ValueError("integration result has no source attempt")
        attempt = self.store.get(Attempt, integration.source_attempt_id)
        if attempt.work_item_id != work_item_id or attempt.status is not AttemptStatus.OUTPUT_ACCEPTED:
            raise ValueError("integration result is not bound to accepted attempt")
        contract = self.store.get(TaskContract, item.task_contract_id)
        if integration.source_contract_id != contract.contract_id or integration.repository_id != contract.repository_id:
            raise ValueError("integration result does not match task contract")
        if integration.checkout_id is None:
            raise ValueError("integration result has no checkout")
        if not integration.tree_hash:
            raise ValueError("integration result has no tree hash")
        expected_evidence_binding = verification_evidence_binding(
            integration,
            contract,
            checkout_id=integration.checkout_id,
        )
        if any(
            evidence.metadata.get(key) != value
            for key, value in expected_evidence_binding.items()
        ):
            raise ValueError("verification evidence does not match integration")
        ready = item.transition(WorkItemStatus.READY_FOR_INTEGRATION)
        integrating = ready.transition(WorkItemStatus.INTEGRATING)
        verified = integrating.transition(WorkItemStatus.VERIFIED)
        succeeded = verified.transition(WorkItemStatus.SUCCEEDED)
        with self.store.transaction():
            self.store.save_fenced(ready, expected_revision=item.revision, fencing_token=self.fencing_token)
            self.store.save_fenced(integrating, expected_revision=ready.revision, fencing_token=self.fencing_token)
            self.store.save_fenced(verified, expected_revision=integrating.revision, fencing_token=self.fencing_token)
            self.store.save_fenced(succeeded, expected_revision=verified.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="work_item.succeeded", entity_id=work_item_id, revision=succeeded.revision, payload={"integration_result_id": integration.integration_result_id, "verification_evidence_digest": verification_evidence_digest}))
        return succeeded

    def mark_integration_verified(self, work_item_id: str, integration: IntegrationResult, *, verification_evidence_digest: str, verification_passed: bool = True) -> WorkItem:
        """Advance a verified integration without implying a local commit."""
        return self.mark_integration_succeeded(
            work_item_id, integration,
            verification_evidence_digest=verification_evidence_digest,
            verification_passed=verification_passed,
        )

    def create_run(
        self,
        run: Run,
        contracts: Sequence[TaskContract],
        items: Sequence[WorkItem],
    ) -> Run:
        contracts = tuple(contracts)
        items = tuple(items)
        if run.status is not RunStatus.CREATED:
            raise ValueError("new run must be in created state")
        contracts_by_id = {contract.contract_id: contract for contract in contracts}
        if len(contracts_by_id) != len(tuple(contracts)):
            raise DAGValidationError("duplicate task contract")
        normalized_items = tuple(
            replace(item, run_id=run.run_id) if item.run_id is None else item for item in items
        )
        if any(item.run_id != run.run_id for item in normalized_items):
            raise DAGValidationError("work item belongs to a different run")
        self.scheduler.validate_dag(normalized_items, contracts_by_id)
        self.scheduler.validate_repository_ownership(normalized_items, contracts_by_id)
        ready = run.transition(RunStatus.READY)
        with self.store.transaction():
            self.store.save(run)
            for contract in contracts:
                self.store.save(contract)
            for item in normalized_items:
                self.store.save(item)
            self.store.save_fenced(ready, expected_revision=run.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.ready", entity_id=run.run_id, payload={"work_item_count": len(normalized_items)}))
        return ready

    def start_run(self, run_id: str) -> Run:
        run = self.store.get(Run, run_id)
        if run.status is not RunStatus.READY:
            raise ValueError(f"run is not ready: {run.status}")
        started = run.transition(RunStatus.RUNNING)
        with self.store.transaction():
            self.store.save_fenced(started, expected_revision=run.revision, fencing_token=self.fencing_token)
            for item in self.store.query(WorkItem, filters={"run_id": run_id}):
                if item.status is WorkItemStatus.PENDING and all(
                    self.store.get(WorkItem, dependency).status is WorkItemStatus.SUCCEEDED
                    for dependency in item.dependencies
                ):
                    ready = item.transition(WorkItemStatus.READY)
                    self.store.save_fenced(ready, expected_revision=item.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.started", entity_id=run_id, payload={}))
        return started

    def complete_workflow_stage(self, run_id: str, stage: str) -> Run:
        run = self.store.get(Run, run_id)
        updated = run.complete_stage(stage)
        work_items = self.store.query(WorkItem, filters={"run_id": run_id})
        completed_run = (
            updated.transition(RunStatus.SUCCEEDED)
            if updated.completion_ready
            and updated.status is RunStatus.RUNNING
            and all(item.status is WorkItemStatus.SUCCEEDED for item in work_items)
            else updated
        )
        with self.store.transaction():
            if not self.store.save_fenced(updated, expected_revision=run.revision, fencing_token=self.fencing_token):
                raise SnapshotConflict(f"run changed concurrently: {run_id}")
            self.store.append_event(Event(kind="run.workflow_stage_completed", entity_id=run_id, revision=updated.revision, payload={"stage": stage, "remaining": [item for item in updated.workflow_stages if item not in updated.completed_stages]}))
            if updated.completion_ready and updated.status is RunStatus.RUNNING and all(item.status is WorkItemStatus.SUCCEEDED for item in work_items):
                completed_run = updated.transition(RunStatus.SUCCEEDED)
                self.store.save_fenced(completed_run, expected_revision=updated.revision, fencing_token=self.fencing_token)
                self.store.append_event(Event(kind="run.succeeded", entity_id=run_id, revision=completed_run.revision, payload={"completed_stages": completed_run.completed_stages}))
            else:
                completed_run = updated
        return completed_run

    def assert_completion_gate(self, run_id: str) -> Run:
        run = self.store.get(Run, run_id)
        if not run.completion_ready:
            missing = [stage for stage in run.workflow_stages if stage not in run.completed_stages]
            raise ValueError("run completion gate is blocked: " + ", ".join(missing))
        return run

    def freeze_run(self, run_id: str) -> Run:
        """Finalize a planning snapshot before any worker lease is issued."""
        run = self.store.get(Run, run_id)
        if run.status is RunStatus.READY:
            return run
        if run.status is not RunStatus.CREATED:
            raise ValueError(f"run cannot be frozen from status: {run.status}")
        frozen = run.transition(RunStatus.READY)
        with self.store.transaction():
            self.store.save_fenced(frozen, expected_revision=run.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.frozen", entity_id=run_id, revision=frozen.revision, payload={}))
        return frozen

    def claim(
        self,
        run_id: str,
        bundles: Mapping[str, ContextBundle],
        *,
        holder: str,
        now: datetime | None = None,
    ) -> tuple[Lease, ...]:
        run = self.store.get(Run, run_id)
        if run.status is not RunStatus.RUNNING:
            return ()
        items = tuple(self.store.query(WorkItem, filters={"run_id": run_id}))
        return self.scheduler.claim_ready(
            run_id,
            items,
            bundles,
            holder=holder,
            fencing_token=self.fencing_token,
            now=now,
        )

    def start_attempt(self, attempt_id: str) -> Attempt:
        attempt = self.store.get(Attempt, attempt_id)
        if attempt.status is not AttemptStatus.PENDING:
            raise ValueError("attempt is not pending")
        item = self.store.get(WorkItem, attempt.work_item_id)
        lease = self._live_lease(item.work_item_id, attempt_id)
        running_attempt = attempt.transition(AttemptStatus.RUNNING)
        with self.store.transaction():
            self.store.save_fenced(running_attempt, expected_revision=attempt.revision, fencing_token=self.fencing_token)
            if item.status is WorkItemStatus.LEASED:
                running_item = item.transition(WorkItemStatus.RUNNING)
                self.store.save_fenced(running_item, expected_revision=item.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="attempt.started", entity_id=attempt_id, payload={"work_item_id": item.work_item_id}))
        return running_attempt

    def start_attempt_with_provider(
        self, attempt_id: str, request: WorkerRequest, provider: WorkerProvider
    ) -> ProviderHandle:
        """Start an Attempt and its provider under one coordinator boundary."""

        if request.attempt_id != attempt_id:
            raise ValueError("provider request attempt does not match coordinator attempt")
        attempt = self.store.get(Attempt, attempt_id)
        item = self.store.get(WorkItem, attempt.work_item_id)
        contract = self.store.get(TaskContract, item.task_contract_id)
        expected_base = self.materialized_base_sha(contract)
        if request.work_item_id != item.work_item_id or request.base_sha != expected_base:
            raise ValueError("provider request is not bound to the current work item/base revision")
        if request.fencing_token != self.fencing_token:
            raise PermissionError("provider request fencing token is stale")
        self.start_attempt(attempt_id)
        try:
            if request.fencing_token != self.fencing_token:
                raise PermissionError("provider request fencing token changed before start")
            handle = provider.start(request)
        except Exception as exc:
            typed = exc if isinstance(exc, ProviderStartError) else None
            confirmed = (
                typed.disposition.safe_to_retry
                if typed is not None
                else bool(getattr(exc, "confirmed_failure", False))
            )
            cleanup_handle = typed.cleanup_handle if typed is not None else None
            if confirmed:
                self._fail_provider_attempt(attempt_id)
            elif cleanup_handle is not None:
                cleanup_handle = replace(
                    cleanup_handle,
                    metadata={
                        **self._recovery_metadata(request, cleanup_handle),
                        "start_failure_cleanup": True,
                        "start_failure_phase": typed.phase.value,
                        "start_failure_cleanup_phase": (
                            typed.cleanup_phase.value if typed.cleanup_phase is not None else None
                        ),
                    },
                )
                with self._maintenance_lock:
                    self._provider_handles[attempt_id] = (provider, cleanup_handle)
                    self._provider_started_at[attempt_id] = time.monotonic()
                    try:
                        self._persist_provider_identity(cleanup_handle)
                        self._mark_provider_cleanup_pending(
                            cleanup_handle, target_state="failed",
                        )
                    except Exception as persist_exc:
                        try:
                            self.store.append_event_fenced(
                                Event(
                                    kind="provider.start_cleanup_identity_failed",
                                    entity_id=attempt_id,
                                    payload={"reason": type(persist_exc).__name__},
                                ),
                                fencing_token=self.fencing_token,
                            )
                        except Exception:
                            pass
            self.store.append_event(Event(
                kind="provider.start_failed",
                entity_id=attempt_id,
                payload={
                    "reason": type(exc).__name__,
                    "confirmed": confirmed,
                    "phase": typed.phase.value if typed is not None else "unknown",
                    "disposition": typed.disposition.value if typed is not None else "unknown",
                    "cleanup_owned": cleanup_handle is not None,
                },
            ))
            raise ProviderStartFailure(str(exc), confirmed=confirmed) from exc
        try:
            handle = replace(handle, metadata=self._recovery_metadata(request, handle))
            # Own the live handle in memory before publishing its durable
            # identity. If SQLite fails and provider.stop also fails, the
            # maintenance loop must retain the only available cleanup handle.
            self._provider_handles[attempt_id] = (provider, handle)
            self._provider_started_at[attempt_id] = time.monotonic()
            self._persist_provider_identity(handle)
        except Exception as persist_exc:
            # A provider must never remain unmanaged if durable identity
            # registration fails after the external process was started.
            cleanup_confirmed = self._stop_provider_handle(
                provider, handle, state="failed"
            )
            if cleanup_confirmed:
                self._fail_provider_attempt(attempt_id)
            else:
                # A transient first write may recover. Persist a cleanup-owned
                # identity when possible, but never surrender the in-memory
                # handle or release its Lease while the process may be live.
                try:
                    self._persist_provider_identity(handle)
                    self._mark_provider_cleanup_pending(
                        handle, target_state="failed"
                    )
                except Exception:
                    pass
            self.store.append_event(Event(
                kind="provider.identity_persist_failed",
                entity_id=attempt_id,
                payload={
                    "provider": handle.provider_name,
                    "cleanup_confirmed": cleanup_confirmed,
                },
            ))
            raise ProviderStartFailure(
                str(persist_exc), confirmed=cleanup_confirmed
            ) from persist_exc
        self.store.append_event(Event(kind="provider.started", entity_id=attempt_id, payload={"provider": handle.provider_name}))
        return handle

    def reconcile_provider_attempt(self, handle: ProviderHandle, provider: WorkerProvider) -> Attempt:
        """Reconcile a provider result and apply only verified domain transitions."""

        # Provider reconciliation can publish Artifacts or emit events before
        # the later fenced snapshot CAS. Validate the durable daemon epoch at
        # the boundary so stale generations cannot create side effects.
        self.store._assert_fencing_token(self.fencing_token)  # type: ignore[attr-defined]
        if handle.fencing_token != self.fencing_token:
            raise PermissionError("provider handle fencing token is stale")
        registered = self._provider_handles.get(handle.attempt_id)
        if registered is not None and (registered[0] is not provider or registered[1] != handle):
            raise PermissionError("provider handle is not the registered attempt owner")
        try:
            result = provider.reconcile(handle)
        except Exception:
            if self._stop_provider_handle(provider, handle, state="failed"):
                self._fail_provider_attempt(handle.attempt_id)
            self.store.append_event_fenced(Event(kind="provider.reconcile_failed", entity_id=handle.attempt_id, payload={"reason": "provider_exception"}), fencing_token=self.fencing_token)
            raise
        for provider_event in result.events:
            self.store.append_event_fenced(
                Event(
                    kind=f"provider.event.{provider_event.event_type.value}",
                    entity_id=handle.attempt_id,
                    payload=dict(provider_event.payload),
                ), fencing_token=self.fencing_token,
            )
        self.store.append_event_fenced(Event(kind=f"provider.{result.status.value}", entity_id=handle.attempt_id, payload={"event_count": len(result.events)}), fencing_token=self.fencing_token)
        if result.status is ProviderResultStatus.COMPLETED:
            try:
                if result.handoff is None or result.handoff.attempt_id != handle.attempt_id:
                    raise ValueError("provider handoff does not belong to attempt")
                expected_base_sha = self._attempt_base_sha(handle.attempt_id)
                if result.handoff.base_sha != expected_base_sha:
                    raise ValueError("provider handoff base SHA does not match request")
                if tuple(result.handoff.artifacts) != tuple(result.artifacts):
                    raise ValueError("provider handoff artifacts do not match result artifacts")
                if any(
                    artifact.producer_attempt_id != handle.attempt_id
                    or artifact.base_sha != result.handoff.base_sha
                    for artifact in result.artifacts
                ):
                    raise ValueError("provider artifact provenance does not match attempt")
                accepted = self.accept_output(handle.attempt_id, result.artifacts, handoff=result.handoff)
            except ValueError:
                if self._stop_provider_handle(provider, handle, state="failed"):
                    self._fail_provider_attempt(handle.attempt_id)
                raise
            self._stop_provider_handle(provider, handle, state="completed")
            return accepted
        attempt = self.store.get(Attempt, handle.attempt_id)
        if attempt.status is AttemptStatus.RUNNING:
            target = {
                ProviderResultStatus.TIMED_OUT: AttemptStatus.TIMED_OUT,
                ProviderResultStatus.INTERRUPTED: AttemptStatus.CANCELED,
                ProviderResultStatus.FAILED: AttemptStatus.FAILED,
                ProviderResultStatus.BLOCKED: AttemptStatus.FAILED,
            }.get(result.status)
            if target is not None:
                if not self._stop_provider_handle(provider, handle, state=result.status.value):
                    return attempt
                updated = attempt.transition(target)
                self.store.save_fenced(updated, expected_revision=attempt.revision, fencing_token=self.fencing_token)
                lease = self.store.active_lease(attempt.work_item_id)
                if lease is not None and lease.attempt_id == attempt.attempt_id:
                    self.store.release_lease(lease.release(), expected_revision=lease.revision, fencing_token=self.fencing_token)
                item = self.store.get(WorkItem, attempt.work_item_id)
                if result.status is ProviderResultStatus.INTERRUPTED and item.status is WorkItemStatus.CANCEL_REQUESTED:
                    canceled_item = item.transition(WorkItemStatus.CANCELED)
                    self.store.save_fenced(canceled_item, expected_revision=item.revision, fencing_token=self.fencing_token)
                elif item.status in {WorkItemStatus.RUNNING, WorkItemStatus.LEASED, WorkItemStatus.AWAITING_APPROVAL}:
                    retryable = item.transition(WorkItemStatus.RETRYABLE)
                    self.store.save_fenced(retryable, expected_revision=item.revision, fencing_token=self.fencing_token)
                return updated
        return attempt

    def recover_provider_attempt(
        self,
        identity: ProviderExecutionIdentity,
        request: WorkerRequest,
        provider: WorkerProvider,
    ) -> ProviderHandle:
        """Resume a persisted provider execution after daemon restart.

        Resumption is explicit: the caller supplies a provider adapter and the
        frozen request reconstructed from the persisted lease/context.  A
        different daemon epoch or fencing token can never adopt an old handle.
        If the provider cannot prove the thread/turn is resumable, the caller
        should leave this identity superseded and create a fresh Attempt.
        """
        if identity.attempt_id != request.attempt_id:
            raise ValueError("provider identity does not match request attempt")
        if identity.fencing_token >= self.fencing_token:
            raise PermissionError("persisted provider identity must belong to an older daemon epoch")
        if identity.provider_state not in {"running", "started"}:
            raise ValueError("provider identity is not resumable")
        attempt = self.store.get(Attempt, identity.attempt_id)
        if attempt.status is not AttemptStatus.RUNNING:
            raise ValueError("provider recovery requires a running attempt")
        if identity.pid is not None and identity.pid_start_time is not None:
            if not self._process_identity_matches(identity.pid, identity.pid_start_time) and self._process_is_alive(identity.pid):
                raise PermissionError("persisted provider PID identity is stale or reused")
        elif identity.pid is not None or identity.pid_start_time is not None:
            raise PermissionError("persisted provider PID identity is incomplete")
        persisted = ProviderHandle(
            attempt_id=identity.attempt_id,
            provider_name=identity.provider_name,
            opaque_id=identity.opaque_id,
            # The opaque identity belongs to the old epoch, but the resumed
            # provider handle must be fenced by the newly active daemon.
            fencing_token=self.fencing_token,
            metadata=dict(identity.metadata),
        )
        request = replace(request, fencing_token=self.fencing_token)
        handle = provider.resume(request, persisted)
        try:
            if handle.fencing_token != self.fencing_token:
                raise PermissionError("provider returned a stale fencing token")
            handle = replace(handle, metadata={**dict(identity.metadata), **dict(handle.metadata)})
            self._reap_resumed_provider_process(identity)
            current_lease = self.store.active_lease(attempt.work_item_id)
            if current_lease is None or current_lease.attempt_id != identity.attempt_id:
                raise PermissionError("provider recovery requires the original active lease")
            if current_lease.expires_at <= self.scheduler.clock():
                raise PermissionError("provider recovery lease is expired")
            identities = self.store.query(ProviderExecutionIdentity, filters={"attempt_id": identity.attempt_id})
            current_identity = next(
                (candidate for candidate in identities if candidate.execution_identity_id == identity.execution_identity_id),
                None,
            )
            if current_identity is None:
                raise PermissionError("provider recovery identity disappeared")
            updated_identity = self._provider_identity_snapshot(handle, current_identity)
            self.store.adopt_lease_and_update_provider_identity(
                current_lease,
                updated_identity,
                expected_lease_revision=current_lease.revision,
                expected_identity_revision=current_identity.revision,
                fencing_token=self.fencing_token,
            )
        except Exception:
            self._stop_provider_handle(provider, handle, state="superseded")
            raise
        self._provider_handles[handle.attempt_id] = (provider, handle)
        self._provider_started_at[handle.attempt_id] = time.monotonic()
        return handle

    def _reap_resumed_provider_process(self, identity: ProviderExecutionIdentity) -> None:
        """Stop the old Codex process after a new transport has resumed safely.

        The durable identity is the only authority for this cleanup.  A PID is
        never killed without a matching Linux start-time and a process group
        whose PGID is exactly that PID.  Unknown platforms, reused PIDs, and
        permission failures fail closed and leave an auditable event.
        """
        if identity.pid is None and identity.pid_start_time is None:
            return
        if identity.pid is None or not identity.pid_start_time:
            self.store.append_event(Event(
                kind="provider.reaper_blocked",
                entity_id=identity.attempt_id,
                payload={"reason": "incomplete_pid_identity"},
            ))
            return
        if not self._process_identity_matches(identity.pid, identity.pid_start_time):
            self.store.append_event(Event(
                kind="provider.reaper_blocked",
                entity_id=identity.attempt_id,
                payload={"reason": "pid_identity_mismatch", "pid": identity.pid},
            ))
            return
        try:
            if os.getpgid(identity.pid) != identity.pid:
                raise PermissionError("provider process is not a private process group")
            os.killpg(identity.pid, signal.SIGTERM)
            self.store.append_event(Event(
                kind="provider.reaper_started",
                entity_id=identity.attempt_id,
                payload={"pid": identity.pid, "signal": "SIGTERM"},
            ))
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if not self._process_identity_matches(identity.pid, identity.pid_start_time):
                    break
                time.sleep(0.02)
            if self._process_identity_matches(identity.pid, identity.pid_start_time):
                os.killpg(identity.pid, signal.SIGKILL)
            self.store.append_event(Event(
                kind="provider.reaper_completed",
                entity_id=identity.attempt_id,
                payload={"pid": identity.pid},
            ))
        except (OSError, PermissionError, ValueError) as exc:
            self.store.append_event(Event(
                kind="provider.reaper_blocked",
                entity_id=identity.attempt_id,
                payload={"reason": type(exc).__name__, "pid": identity.pid},
            ))
            raise PermissionError("old provider process could not be safely reaped") from exc

    def build_provider_recovery_request(
        self, identity: ProviderExecutionIdentity, *, sandbox_defaults: Mapping[str, Any] | None = None
    ) -> WorkerRequest:
        """Rebuild a frozen WorkerRequest from durable attempt/lease state."""
        attempt = self.store.get(Attempt, identity.attempt_id)
        item = self.store.get(WorkItem, attempt.work_item_id)
        contract = self.store.get(TaskContract, item.task_contract_id)
        leases = self.store.query(Lease, filters={"attempt_id": identity.attempt_id})
        lease = next((candidate for candidate in reversed(leases) if candidate.status is LeaseStatus.ACTIVE), None)
        if lease is None or lease.context_bundle is None:
            raise ValueError("provider recovery requires an active lease with a context bundle")
        if lease.expires_at <= self.scheduler.clock():
            raise ValueError("provider recovery lease is expired")
        bundle = lease.context_bundle
        bundle.validate()
        metadata = dict(identity.metadata)
        defaults = dict(sandbox_defaults or {})
        checkout_root = str(metadata.get("checkout_root") or defaults.get("checkout_root") or "")
        read_roots = tuple(metadata.get("read_roots") or defaults.get("read_roots") or ())
        writable_roots = tuple(metadata.get("writable_roots") or defaults.get("writable_roots") or ())
        if not checkout_root or not read_roots or not writable_roots:
            raise ValueError("provider recovery metadata is missing sandbox roots")
        output_schema = metadata.get("output_schema", contract.output_contract)
        if not isinstance(output_schema, Mapping):
            raise ValueError("provider recovery requires a mapping output schema")
        base_sha = str(metadata.get("base_sha") or contract.base_revision or "")
        if not base_sha:
            raise ValueError("provider recovery requires a materialized base SHA")
        return WorkerRequest(
            attempt_id=identity.attempt_id,
            work_item_id=item.work_item_id,
            base_sha=base_sha,
            context_bundle=bundle,
            output_schema=output_schema,
            sandbox=WorkerSandbox(
                checkout_root=checkout_root,
                read_roots=read_roots,
                writable_roots=writable_roots,
                approval_policy=str(metadata.get("approval_policy", "never")),
                network_access=bool(metadata.get("network_access", False)),
                environment=dict(metadata.get("environment") or {}),
            ),
            instruction_manifest=bundle.instruction_manifest,  # type: ignore[arg-type]
            fencing_token=self.fencing_token,
        )

    def recover_persisted_providers(
        self,
        provider_resolver: Callable[[str], WorkerProvider | None],
        *,
        sandbox_defaults: Mapping[str, Any] | None = None,
    ) -> tuple[str, ...]:
        """Attempt provider resume before stale leases are reclaimed.

        Each failure is recorded as a structured event and left for the
        normal stale-recovery path.  A successfully resumed attempt is
        returned so ``recover_run`` can preserve its lease and identity.
        """
        live: list[str] = []
        for identity in self.store.query(ProviderExecutionIdentity):
            if identity.provider_state == "cleanup_pending":
                try:
                    target_state = str(identity.metadata.get("cleanup_target_state") or "")
                    if target_state in {"", "running", "started", "cleanup_pending"}:
                        raise ValueError("cleanup target state is invalid")
                    if identity.pid is None or not identity.pid_start_time:
                        raise PermissionError("cleanup identity has no provable process identity")
                    self._reap_resumed_provider_process(identity)
                    self._update_provider_identity(identity.attempt_id, target_state)
                    if identity.metadata.get("start_failure_cleanup") is True:
                        self._fail_provider_attempt(identity.attempt_id)
                    self.store.append_event_fenced(
                        Event(
                            kind="provider.cleanup_completed",
                            entity_id=identity.attempt_id,
                            payload={"state": target_state, "recovered": True},
                        ),
                        fencing_token=self.fencing_token,
                    )
                except Exception as exc:
                    try:
                        attempt = self.store.get(Attempt, identity.attempt_id)
                        lease = self.store.active_lease(attempt.work_item_id)
                        if attempt.status is AttemptStatus.RUNNING and lease is not None and lease.attempt_id == attempt.attempt_id:
                            live.append(attempt.attempt_id)
                    except KeyError:
                        pass
                    self.store.append_event_fenced(
                        Event(
                            kind="provider.cleanup_blocked",
                            entity_id=identity.attempt_id,
                            payload={"reason": type(exc).__name__, "recovered": True},
                        ),
                        fencing_token=self.fencing_token,
                    )
                continue
            if identity.provider_state not in {"running", "started"}:
                continue
            try:
                attempt = self.store.get(Attempt, identity.attempt_id)
                item = self.store.get(WorkItem, attempt.work_item_id)
                run = self.store.get(Run, item.run_id) if item.run_id else None
            except KeyError:
                continue
            if (
                attempt.status is not AttemptStatus.RUNNING
                or item.status in {WorkItemStatus.CANCEL_REQUESTED, WorkItemStatus.CANCELED}
                or run is not None and run.status in {RunStatus.CANCEL_REQUESTED, RunStatus.CANCELED}
            ):
                continue
            try:
                provider = provider_resolver(identity.provider_name)
                if provider is None:
                    raise ValueError("provider resolver returned no adapter")
                request = self.build_provider_recovery_request(identity, sandbox_defaults=sandbox_defaults)
                handle = self.recover_provider_attempt(identity, request, provider)
            except Exception as exc:
                self.store.append_event_fenced(
                    Event(
                        kind="provider.resume_blocked",
                        entity_id=identity.attempt_id,
                        payload={"provider": identity.provider_name, "reason": type(exc).__name__},
                    ),
                    fencing_token=self.fencing_token,
                )
                continue
            live.append(handle.attempt_id)
            self.store.append_event_fenced(
                Event(
                    kind="provider.resumed",
                    entity_id=handle.attempt_id,
                    payload={"provider": handle.provider_name, "fencing_token": self.fencing_token},
                ),
                fencing_token=self.fencing_token,
            )
        return tuple(live)

    def maintenance_tick(self, *, now: datetime | None = None) -> tuple[dict[str, str], ...]:
        """Drive lease expiry, renewal, and provider reconciliation once.

        Startup recovery is not a complete runtime scheduler: a resumed
        provider must continue to receive lease renewals and terminal-state
        reconciliation.  The daemon calls this bounded tick from one
        maintenance thread.  Every provider is isolated so one broken
        transport cannot stop maintenance for other attempts.
        """
        with self._maintenance_lock:
            now = now or self.scheduler.clock()
            outcomes: list[dict[str, str]] = []
            cleanup_pending_attempts: set[str] = set()
            renewal_blocked_attempts: set[str] = set()
            renew_before = max(1.0, float(self.scheduler.lease_seconds) / 3.0)
            for attempt_id in tuple(self._provider_handles):
                try:
                    attempt = self.store.get(Attempt, attempt_id)
                    lease = self.store.active_lease(attempt.work_item_id)
                    if lease is None or lease.attempt_id != attempt_id or lease.expires_at <= now:
                        continue
                    if (lease.expires_at - now).total_seconds() <= renew_before:
                        self.scheduler.renew_lease(
                            lease.lease_id,
                            fencing_token=self.fencing_token,
                            now=now,
                        )
                except Exception as exc:
                    renewal_blocked_attempts.add(attempt_id)
                    outcomes.append({"attempt_id": attempt_id, "status": "blocked", "reason": type(exc).__name__})
                    try:
                        self.store.append_event_fenced(
                            Event(
                                kind="provider.lease_renewal_failed",
                                entity_id=attempt_id,
                                payload={"reason": type(exc).__name__},
                            ),
                            fencing_token=self.fencing_token,
                        )
                    except Exception:
                        pass
            startup_cleanup_targets = [
                attempt_id
                for attempt_id, (_provider, handle) in tuple(self._provider_handles.items())
                if handle.metadata.get("start_failure_cleanup") is True
            ]
            cleanup_pending_attempts.update(startup_cleanup_targets)
            expirable_attempt_ids: set[str] = set()
            for lease in self.store.query(
                Lease, filters={"status": LeaseStatus.ACTIVE}
            ):
                if lease.expires_at > now:
                    continue
                if lease.attempt_id in cleanup_pending_attempts:
                    continue
                entry = self._provider_handles.get(lease.attempt_id)
                if entry is None:
                    expirable_attempt_ids.add(lease.attempt_id)
                    continue
                provider, handle = entry
                if self._stop_provider_handle(provider, handle, state="timed_out"):
                    expirable_attempt_ids.add(lease.attempt_id)
                    continue
                cleanup_pending_attempts.add(lease.attempt_id)
                outcomes.append({
                    "attempt_id": lease.attempt_id,
                    "status": "cleanup_pending",
                    "reason": "lease_expired",
                })
            expired = self.scheduler.expire_leases(
                now=now,
                fencing_token=self.fencing_token,
                attempt_ids=expirable_attempt_ids,
            )
            for lease in expired:
                outcomes.append({"attempt_id": lease.attempt_id, "status": "timed_out"})
            reconcile_targets: list[tuple[str, WorkerProvider, ProviderHandle]] = []
            for attempt_id, (provider, handle) in tuple(self._provider_handles.items()):
                if attempt_id in cleanup_pending_attempts or attempt_id in renewal_blocked_attempts:
                    continue
                try:
                    started_at = self._provider_started_at.get(attempt_id)
                    if started_at is not None:
                        elapsed = time.monotonic() - started_at
                        if elapsed < 0:
                            # Monotonic clocks should not move backwards; a
                            # platform/runtime anomaly is safer as a blocker
                            # than allowing an unbounded provider to run.
                            self.store.append_event_fenced(Event(kind="provider.watchdog_clock_anomaly", entity_id=attempt_id, payload={"elapsed_seconds": elapsed}), fencing_token=self.fencing_token)
                            elapsed = self.max_provider_runtime_seconds
                        if elapsed > self.max_provider_runtime_seconds:
                            try:
                                provider.interrupt(handle)
                            except Exception as exc:
                                try:
                                    self.store.append_event_fenced(
                                        Event(kind="provider.watchdog_interrupt_failed", entity_id=attempt_id, payload={"reason": type(exc).__name__}),
                                        fencing_token=self.fencing_token,
                                    )
                                except Exception:
                                    pass
                            if not self._stop_provider_handle(provider, handle, state="timed_out"):
                                outcomes.append({
                                    "attempt_id": attempt_id,
                                    "status": "cleanup_pending",
                                    "reason": "provider_watchdog",
                                })
                                continue
                            attempt = self.store.get(Attempt, attempt_id)
                            if attempt.status is AttemptStatus.RUNNING:
                                timed_out = attempt.transition(AttemptStatus.TIMED_OUT)
                                self.store.save_fenced(timed_out, expected_revision=attempt.revision, fencing_token=self.fencing_token)
                            item = self.store.get(WorkItem, attempt.work_item_id)
                            if item.status in {WorkItemStatus.RUNNING, WorkItemStatus.LEASED, WorkItemStatus.AWAITING_APPROVAL}:
                                self.store.save_fenced(
                                    item.transition(WorkItemStatus.RETRYABLE),
                                    expected_revision=item.revision,
                                    fencing_token=self.fencing_token,
                                )
                            lease = self.store.active_lease(attempt.work_item_id)
                            if lease is not None and lease.attempt_id == attempt_id:
                                self.store.release_lease(lease.release(), expected_revision=lease.revision, fencing_token=self.fencing_token)
                            outcomes.append({"attempt_id": attempt_id, "status": "timed_out", "reason": "provider_watchdog"})
                            self.store.append_event_fenced(Event(kind="provider.watchdog_timeout", entity_id=attempt_id, payload={"elapsed_seconds": elapsed, "limit_seconds": self.max_provider_runtime_seconds}), fencing_token=self.fencing_token)
                            continue
                    attempt = self.store.get(Attempt, attempt_id)
                    lease = self.store.active_lease(attempt.work_item_id)
                    if lease is None or lease.attempt_id != attempt_id:
                        self._stop_provider_handle(provider, handle, state="superseded")
                        outcomes.append({"attempt_id": attempt_id, "status": "superseded", "reason": "lease_missing"})
                        continue
                    reconcile_targets.append((attempt_id, provider, handle))
                except Exception as exc:
                    outcomes.append({"attempt_id": attempt_id, "status": "blocked", "reason": type(exc).__name__})
                    try:
                        self.store.append_event_fenced(
                            Event(
                                kind="provider.maintenance_failed",
                                entity_id=attempt_id,
                                payload={"reason": type(exc).__name__},
                            ),
                            fencing_token=self.fencing_token,
                        )
                    except Exception:
                        pass
            if reconcile_targets or startup_cleanup_targets:
                with ThreadPoolExecutor(
                    max_workers=min(
                        len(reconcile_targets) + len(startup_cleanup_targets),
                        self.scheduler.max_concurrency,
                    ),
                    thread_name_prefix="provider-reconcile",
                ) as executor:
                    futures = {
                        executor.submit(self.reconcile_provider_attempt, handle, provider): ("reconcile", attempt_id)
                        for attempt_id, provider, handle in reconcile_targets
                    }
                    futures.update({
                        executor.submit(self._retry_provider_start_cleanup_unlocked, attempt_id): ("start_cleanup", attempt_id)
                        for attempt_id in startup_cleanup_targets
                    })
                    pending = set(futures)
                    while pending:
                        done, pending = wait(
                            pending,
                            timeout=max(0.05, min(1.0, renew_before / 2.0)),
                            return_when=FIRST_COMPLETED,
                        )
                        for future in done:
                            kind, attempt_id = futures[future]
                            try:
                                result = future.result()
                                if kind == "start_cleanup":
                                    outcomes.append({
                                        "attempt_id": attempt_id,
                                        "status": "failed" if result else "cleanup_pending",
                                        "reason": (
                                            "start_cleanup_completed" if result
                                            else "start_cleanup_incomplete"
                                        ),
                                    })
                                else:
                                    outcomes.append({
                                        "attempt_id": attempt_id,
                                        "status": result.status.value,
                                    })
                            except Exception as exc:
                                outcomes.append({"attempt_id": attempt_id, "status": "blocked", "reason": type(exc).__name__})
                                try:
                                    self.store.append_event_fenced(
                                        Event(
                                            kind="provider.maintenance_failed",
                                            entity_id=attempt_id,
                                            payload={"reason": type(exc).__name__},
                                        ),
                                        fencing_token=self.fencing_token,
                                    )
                                except Exception:
                                    pass
                        if pending:
                            renewal_now = self.scheduler.clock()
                            for active_attempt_id in tuple(self._provider_handles):
                                try:
                                    active_attempt = self.store.get(Attempt, active_attempt_id)
                                    active_lease = self.store.active_lease(active_attempt.work_item_id)
                                    if (
                                        active_lease is not None
                                        and active_lease.attempt_id == active_attempt_id
                                        and (active_lease.expires_at - renewal_now).total_seconds() <= renew_before
                                    ):
                                        self.scheduler.renew_lease(
                                            active_lease.lease_id,
                                            fencing_token=self.fencing_token,
                                            now=renewal_now,
                                        )
                                except Exception as exc:
                                    try:
                                        self.store.append_event_fenced(
                                            Event(
                                                kind="provider.lease_renewal_failed",
                                                entity_id=active_attempt_id,
                                                payload={"reason": type(exc).__name__, "during_reconcile": True},
                                            ),
                                            fencing_token=self.fencing_token,
                                        )
                                    except Exception:
                                        pass
            return tuple(outcomes)

    @staticmethod
    def _process_identity_matches(pid: int, expected_start_time: str) -> bool:
        if pid <= 0 or not expected_start_time:
            return False
        try:
            os.kill(pid, 0)
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return False
        closing = raw.rfind(")")
        if closing < 0:
            return False
        fields = raw[closing + 2 :].split()
        return len(fields) > 19 and fields[19] == expected_start_time

    @staticmethod
    def _process_is_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return False
        return True

    def _attempt_base_sha(self, attempt_id: str) -> str:
        attempt = self.store.get(Attempt, attempt_id)
        item = self.store.get(WorkItem, attempt.work_item_id)
        contract = self.store.get(TaskContract, item.task_contract_id)
        return self.materialized_base_sha(contract)

    def accept_output(self, attempt_id: str, artifacts: Sequence[Artifact], *, handoff=None) -> Attempt:
        self.store._assert_fencing_token(self.fencing_token)  # type: ignore[attr-defined]
        artifacts = tuple(artifacts)
        attempt = self.store.get(Attempt, attempt_id)
        if attempt.status is not AttemptStatus.RUNNING:
            raise ValueError("only running attempt output can be accepted")
        item = self.store.get(WorkItem, attempt.work_item_id)
        lease = self._live_lease(item.work_item_id, attempt_id)
        accepted = attempt.transition(AttemptStatus.OUTPUT_ACCEPTED, artifacts=artifacts)
        awaiting = item.transition(WorkItemStatus.AWAITING_VERIFICATION)
        with ExitStack() as locks:
            if self.artifact_store is not None:
                for digest in sorted({artifact.hash for artifact in artifacts}):
                    locks.enter_context(self.artifact_store.digest_lock(digest))
            with self.store.transaction():
                for artifact in artifacts:
                    try:
                        if self.artifact_store is not None:
                            self.artifact_store.register(
                                artifact,
                                lock_held=True,
                                fencing_token=self.fencing_token,
                            )
                        else:
                            self.store.save(artifact)
                    except SnapshotConflict:
                        # An immutable artifact already registered is safe to reuse.
                        existing = self.store.get(Artifact, artifact.artifact_id)
                        if existing != artifact:
                            raise
                if handoff is not None:
                    self.store.save(handoff)
                self.store.save_fenced(accepted, expected_revision=attempt.revision, fencing_token=self.fencing_token)
                self.store.save_fenced(awaiting, expected_revision=item.revision, fencing_token=self.fencing_token)
                released = lease.release()
                self.store.release_lease(released, expected_revision=lease.revision, fencing_token=self.fencing_token)
                self.store.append_event(Event(kind="attempt.output_accepted", entity_id=attempt_id, payload={"artifact_count": len(artifacts)}))
        return accepted

    def pause(self, run_id: str) -> Run:
        run = self.store.get(Run, run_id)
        if run.status is not RunStatus.RUNNING:
            return run
        paused = run.transition(RunStatus.PAUSED)
        with self.store.transaction():
            self.store.save_fenced(paused, expected_revision=run.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.paused", entity_id=run_id, payload={}))
        return paused

    def retry(self, work_item_id: str) -> WorkItem:
        item = self.store.get(WorkItem, work_item_id)
        if item.status is not WorkItemStatus.RETRYABLE:
            raise ValueError("only retryable work items can be retried")
        retried = item.transition(WorkItemStatus.READY)
        with self.store.transaction():
            self.store.save_fenced(retried, expected_revision=item.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="work_item.retry_requested", entity_id=work_item_id, payload={}))
        return retried

    def resume(self, run_id: str) -> Run:
        run = self.store.get(Run, run_id)
        if run.status is not RunStatus.PAUSED:
            return run
        resumed = run.transition(RunStatus.RUNNING)
        with self.store.transaction():
            self.store.save_fenced(resumed, expected_revision=run.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.resumed", entity_id=run_id, payload={}))
        return resumed

    def cancel(self, run_id: str) -> Run:
        run = self.store.get(Run, run_id)
        if run.is_terminal:
            return run
        requested = run if run.status is RunStatus.CANCEL_REQUESTED else run.transition(RunStatus.CANCEL_REQUESTED)
        # Interrupting an external provider while holding the SQLite write
        # transaction can block every other daemon request.  Snapshot the
        # handles first and perform the side effect before opening the short
        # state-transition transaction.
        interrupt_targets: list[tuple[object, object, str]] = []
        for item in self.store.query(WorkItem, filters={"run_id": run_id}):
            if item.status not in {WorkItemStatus.LEASED, WorkItemStatus.RUNNING, WorkItemStatus.AWAITING_APPROVAL}:
                continue
            for attempt in self.store.query(Attempt, filters={"work_item_id": item.work_item_id}):
                entry = self._provider_handles.get(attempt.attempt_id)
                if entry is not None:
                    interrupt_targets.append((entry[0], entry[1], attempt.attempt_id))
        interrupt_failures: list[tuple[str, str]] = []
        for provider, handle, attempt_id in interrupt_targets:
            try:
                provider.interrupt(handle)  # type: ignore[attr-defined]
            except Exception as exc:
                interrupt_failures.append((attempt_id, type(exc).__name__))
        with self.store.transaction():
            if requested is not run:
                self.store.save_fenced(requested, expected_revision=run.revision, fencing_token=self.fencing_token)
            active = False
            for item in self.store.query(WorkItem, filters={"run_id": run_id}):
                if item.status in {WorkItemStatus.PENDING, WorkItemStatus.READY, WorkItemStatus.BLOCKED, WorkItemStatus.RETRYABLE}:
                    requested_item = item.transition(WorkItemStatus.CANCEL_REQUESTED)
                    canceled = requested_item.transition(WorkItemStatus.CANCELED)
                    self.store.save_fenced(requested_item, expected_revision=item.revision, fencing_token=self.fencing_token)
                    self.store.save_fenced(canceled, expected_revision=requested_item.revision, fencing_token=self.fencing_token)
                elif item.status in {WorkItemStatus.LEASED, WorkItemStatus.RUNNING, WorkItemStatus.AWAITING_APPROVAL}:
                    active = True
                    if item.status is not WorkItemStatus.CANCEL_REQUESTED:
                        self.store.save_fenced(item.transition(WorkItemStatus.CANCEL_REQUESTED), expected_revision=item.revision, fencing_token=self.fencing_token)
                elif item.status is WorkItemStatus.CANCEL_REQUESTED:
                    attempts = self.store.query(Attempt, filters={"work_item_id": item.work_item_id})
                    if any(attempt.status in {AttemptStatus.PENDING, AttemptStatus.RUNNING, AttemptStatus.CANCEL_REQUESTED} for attempt in attempts):
                        active = True
                    else:
                        canceled = item.transition(WorkItemStatus.CANCELED)
                        self.store.save_fenced(canceled, expected_revision=item.revision, fencing_token=self.fencing_token)
            for attempt_id, reason in interrupt_failures:
                self.store.append_event(Event(kind="provider.interrupt_failed", entity_id=attempt_id, payload={"reason": reason}))
            if active:
                self.store.append_event(Event(kind="run.cancel_requested", entity_id=run_id, payload={}))
                return requested
            canceled_run = requested.transition(RunStatus.CANCELED)
            self.store.save_fenced(canceled_run, expected_revision=requested.revision, fencing_token=self.fencing_token)
            self.store.append_event(Event(kind="run.canceled", entity_id=run_id, payload={}))
            return canceled_run

    def recover_run(self, run_id: str, *, live_attempt_ids: Sequence[str] = (), now: datetime | None = None, force_stale: bool = False) -> None:
        live = set(live_attempt_ids)
        now = now or self.scheduler.clock()
        run_items = {
            item.work_item_id
            for item in self.store.query(WorkItem, filters={"run_id": run_id})
        }
        expired_attempt_ids = {
            lease.attempt_id
            for lease in self.store.query(
                Lease, filters={"status": LeaseStatus.ACTIVE}
            )
            if lease.work_item_id in run_items
            and lease.attempt_id not in live
            and (force_stale or lease.expires_at <= now)
        }
        expired = self.scheduler.expire_leases(
            now=now,
            fencing_token=self.fencing_token,
            run_id=run_id,
            attempt_ids=expired_attempt_ids,
            force=force_stale,
        )
        recovered_attempt_ids = {lease.attempt_id for lease in expired}
        if force_stale:
            run_attempt_ids = {
                attempt.attempt_id
                for item_id in run_items
                for attempt in self.store.query(Attempt, filters={"work_item_id": item_id})
            }
            for identity in self.store.query(ProviderExecutionIdentity):
                if identity.attempt_id not in run_attempt_ids or identity.provider_state not in {"running", "started"}:
                    continue
                if identity.attempt_id in live:
                    continue
                updated_identity = identity.update_state(
                    "superseded", daemon_epoch=self.daemon_epoch,
                    fencing_token=self.fencing_token, at=now,
                )
                self.store.save_fenced(updated_identity, expected_revision=identity.revision, fencing_token=self.fencing_token)
                self.store.append_event(Event(
                    kind="provider.identity_superseded",
                    entity_id=identity.attempt_id,
                    revision=updated_identity.revision,
                    payload={"previous_epoch": identity.daemon_epoch},
                ))
        # A daemon can crash after persisting Attempt=RUNNING but before the
        # Lease row is visible.  Reclassify that orphan as timed out so a
        # restart never leaves a non-terminal attempt permanently stuck.
        for item in self.store.query(WorkItem, filters={"run_id": run_id}):
            active_lease = self.store.active_lease(item.work_item_id)
            for attempt in self.store.query(Attempt, filters={"work_item_id": item.work_item_id}):
                if attempt.status is not AttemptStatus.RUNNING or active_lease is not None:
                    continue
                timed_out = attempt.transition(AttemptStatus.TIMED_OUT, at=now)
                retryable = item.transition(WorkItemStatus.RETRYABLE, at=now) if item.status in {WorkItemStatus.RUNNING, WorkItemStatus.LEASED} else None
                with self.store.transaction():
                    self.store.save_fenced(timed_out, expected_revision=attempt.revision, fencing_token=self.fencing_token)
                    if retryable is not None:
                        self.store.save_fenced(retryable, expected_revision=item.revision, fencing_token=self.fencing_token)
                recovered_attempt_ids.add(attempt.attempt_id)
        # Cancellation is a two-phase request. Once recovery has made every
        # attempt terminal, finish the item/run transition without requiring
        # another provider callback.
        for item in self.store.query(WorkItem, filters={"run_id": run_id}):
            if item.status is not WorkItemStatus.CANCEL_REQUESTED:
                continue
            attempts = self.store.query(Attempt, filters={"work_item_id": item.work_item_id})
            if any(attempt.status in {AttemptStatus.PENDING, AttemptStatus.RUNNING, AttemptStatus.CANCEL_REQUESTED} for attempt in attempts):
                continue
            canceled = item.transition(WorkItemStatus.CANCELED)
            self.store.save_fenced(canceled, expected_revision=item.revision, fencing_token=self.fencing_token)
        self.store.append_event(Event(kind="run.recovered", entity_id=run_id, payload={"attempt_count": len(recovered_attempt_ids), "forced": force_stale}))
        run = self.store.get(Run, run_id)
        if run.status is RunStatus.CANCEL_REQUESTED:
            items = self.store.query(WorkItem, filters={"run_id": run_id})
            if all(item.status in {WorkItemStatus.CANCELED, WorkItemStatus.FAILED, WorkItemStatus.SUCCEEDED} for item in items):
                canceled = run.transition(RunStatus.CANCELED)
                self.store.save_fenced(canceled, expected_revision=run.revision, fencing_token=self.fencing_token)
                self.store.append_event(Event(kind="run.canceled", entity_id=run_id, revision=canceled.revision, payload={"recovered": True}))

    def _fail_provider_attempt(self, attempt_id: str) -> None:
        attempt = self.store.get(Attempt, attempt_id)
        item = self.store.get(WorkItem, attempt.work_item_id)
        lease = self.store.active_lease(item.work_item_id)
        with self.store.transaction():
            if attempt.status is AttemptStatus.RUNNING:
                failed = attempt.transition(AttemptStatus.FAILED)
                self.store.save_fenced(failed, expected_revision=attempt.revision, fencing_token=self.fencing_token)
            if lease is not None and lease.attempt_id == attempt_id:
                self.store.release_lease(lease.release(), expected_revision=lease.revision, fencing_token=self.fencing_token)
            current_item = self.store.get(WorkItem, item.work_item_id)
            if current_item.status in {WorkItemStatus.RUNNING, WorkItemStatus.LEASED, WorkItemStatus.AWAITING_APPROVAL}:
                retryable = current_item.transition(WorkItemStatus.RETRYABLE)
                self.store.save_fenced(retryable, expected_revision=current_item.revision, fencing_token=self.fencing_token)
            elif current_item.status is WorkItemStatus.CANCEL_REQUESTED:
                canceled = current_item.transition(WorkItemStatus.CANCELED)
                self.store.save_fenced(canceled, expected_revision=current_item.revision, fencing_token=self.fencing_token)

    def close(self) -> None:
        """Stop provider transports before the stores are closed."""
        with self._maintenance_lock:
            for attempt_id, (provider, handle) in tuple(self._provider_handles.items()):
                if handle.metadata.get("start_failure_cleanup") is True:
                    if self._stop_provider_handle(provider, handle, state="failed"):
                        self._fail_provider_attempt(attempt_id)
                    continue
                self._stop_provider_handle(provider, handle, state="stopped")

    def _live_lease(self, work_item_id: str, attempt_id: str) -> Lease:
        lease = self.store.active_lease(work_item_id)
        if lease is None or lease.attempt_id != attempt_id or lease.expires_at <= self.scheduler.clock():
            raise ValueError("attempt does not have a live lease")
        return lease


__all__ = ["Coordinator"]

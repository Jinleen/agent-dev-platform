"""Durable, conservative scheduling for the control plane.

The scheduler owns ready-set calculation and lease/attempt acquisition.  It
never calls a worker or performs repository side effects; those belong to the
Coordinator and later provider/integration units.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Mapping, Sequence

from .models import (
    Attempt,
    AttemptStatus,
    Artifact,
    ContextBundle,
    Event,
    InstructionManifest,
    Lease,
    LeaseStatus,
    TaskContract,
    Project,
    WorkItem,
    WorkItemStatus,
    utc_now,
)
from .sqlite_store import SQLiteControlPlaneStore, SnapshotConflict
from .limits import (
    MAX_CONTRACT_DEPENDENCIES,
    MAX_ITEM_DEPENDENCIES,
    MAX_RUN_CONTRACTS,
    MAX_RUN_ITEMS,
)


class DAGValidationError(ValueError):
    """The frozen work graph is malformed or unsafe to schedule."""


class Scheduler:
    def __init__(
        self,
        store: SQLiteControlPlaneStore,
        *,
        max_concurrency: int = 2,
        lease_seconds: int = 300,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        if max_concurrency <= 0:
            raise ValueError("max_concurrency must be positive")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        self.store = store
        self.max_concurrency = int(max_concurrency)
        self.lease_seconds = int(lease_seconds)
        self.clock = clock

    def validate_repository_ownership(self, items: Sequence[WorkItem], contracts: Mapping[str, TaskContract]) -> None:
        """同一 Repository 的写入任务默认串行，避免 Monorepo 共享索引竞争。"""
        grouped: dict[str, list[WorkItem]] = {}
        for item in items:
            grouped.setdefault(contracts[item.task_contract_id].repository_id, []).append(item)
        for repository_id, group in grouped.items():
            for index, left in enumerate(group):
                for right in group[index + 1:]:
                    left_contract = contracts[left.task_contract_id]
                    right_contract = contracts[right.task_contract_id]
                    if left_contract.project_id == right_contract.project_id:
                        continue
                    try:
                        left_root = self.store.get(Project, left_contract.project_id).relative_root
                        right_root = self.store.get(Project, right_contract.project_id).relative_root
                    except KeyError:
                        continue
                    roots_overlap = left_root == "." or right_root == "." or left_root == right_root or left_root.startswith(right_root + "/") or right_root.startswith(left_root + "/")
                    if roots_overlap and right.work_item_id not in left.dependencies and left.work_item_id not in right.dependencies:
                        raise DAGValidationError(f"repository ownership requires serial dependency: {repository_id}")

    def validate_dag(
        self,
        items: Sequence[WorkItem],
        contracts: Mapping[str, TaskContract] | None = None,
        dependency_map: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        items = tuple(items)
        if len(items) > MAX_RUN_ITEMS:
            raise DAGValidationError("run exceeds the work item limit")
        item_ids = {item.work_item_id for item in items}
        if len(item_ids) != len(items):
            raise DAGValidationError("duplicate work item")
        contracts = dict(contracts or {})
        if len(contracts) > MAX_RUN_CONTRACTS:
            raise DAGValidationError("run exceeds the task contract limit")
        for item in items:
            if len(item.dependencies) > MAX_ITEM_DEPENDENCIES:
                raise DAGValidationError("work item exceeds the dependency limit")
            if item.task_contract_id not in contracts:
                try:
                    contracts[item.task_contract_id] = self.store.get(TaskContract, item.task_contract_id)
                except KeyError as exc:
                    raise DAGValidationError(f"unknown task contract: {item.task_contract_id}") from exc
        for contract in contracts.values():
            if len(contract.dependencies) > MAX_CONTRACT_DEPENDENCIES:
                raise DAGValidationError("task contract exceeds the dependency limit")
            try:
                project = self.store.get(Project, contract.project_id)
            except KeyError as exc:
                raise DAGValidationError(f"unknown project: {contract.project_id}") from exc
            if project.repository_id != contract.repository_id:
                raise DAGValidationError(
                    f"task contract repository does not match project: {contract.contract_id}"
                )
        graph: dict[str, tuple[str, ...]] = {}
        for item in items:
            dependencies = tuple(dependency_map.get(item.work_item_id, item.dependencies) if dependency_map else item.dependencies)
            graph[item.work_item_id] = dependencies
            for dependency in dependencies:
                if dependency not in item_ids:
                    raise DAGValidationError(f"unknown dependency: {dependency}")
            contract = contracts[item.task_contract_id]
            if contract.dependencies:
                contract_ids = {other.task_contract_id for other in items}
                if any(dep not in contract_ids for dep in contract.dependencies):
                    raise DAGValidationError(f"unknown contract dependency: {contract.dependencies[0]}")
                dependency_contract_ids = {
                    next_item.task_contract_id
                    for next_item in items
                    if next_item.work_item_id in graph[item.work_item_id]
                }
                missing_contract_dependencies = set(contract.dependencies) - dependency_contract_ids
                if missing_contract_dependencies:
                    missing = sorted(missing_contract_dependencies)[0]
                    raise DAGValidationError(
                        f"work item dependencies do not satisfy contract dependency: {missing}"
                    )
        # Kahn's algorithm keeps validation bounded for very deep DAGs.  A
        # recursive DFS would fail before reaching the scheduler's own limits.
        indegree = {item_id: len(dependencies) for item_id, dependencies in graph.items()}
        dependents: dict[str, list[str]] = {item_id: [] for item_id in graph}
        for item_id, dependencies in graph.items():
            for dependency in dependencies:
                dependents[dependency].append(item_id)
        ready = [item_id for item_id, degree in indegree.items() if degree == 0]
        topological_order: list[str] = []
        while ready:
            item_id = ready.pop()
            topological_order.append(item_id)
            for dependent in dependents[item_id]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    ready.append(dependent)
        if len(topological_order) != len(graph):
            raise DAGValidationError("cycle in work item dependencies")
        selected_contracts = tuple(contracts[item.task_contract_id] for item in items)
        try:
            unique_contracts = tuple({contract.contract_id: contract for contract in selected_contracts}.values())
            TaskContract.validate_compatible(unique_contracts)
        except ValueError as exc:
            raise DAGValidationError(str(exc)) from exc
        # The model-level check is contract-ID based.  A run can reuse one
        # contract for multiple WorkItems, so always inspect the frozen item
        # graph directly to prevent parallel duplicate scopes.
        item_index = {item_id: index for index, item_id in enumerate(topological_order)}
        ancestors: dict[str, int] = {item_id: 0 for item_id in graph}
        for item_id in topological_order:
            for dependent in dependents[item_id]:
                ancestors[dependent] |= ancestors[item_id] | (1 << item_index[item_id])
        for index, left in enumerate(items):
            left_contract = contracts[left.task_contract_id]
            for right in items[index + 1 :]:
                if left_contract.repository_id != contracts[right.task_contract_id].repository_id:
                    continue
                if (
                    ancestors[right.work_item_id] & (1 << item_index[left.work_item_id])
                    or ancestors[left.work_item_id] & (1 << item_index[right.work_item_id])
                ):
                    continue
                right_contract = contracts[right.task_contract_id]
                if any(
                    self._scopes_overlap(left_scope, right_scope)
                    for left_scope in left_contract.allowed_write_scopes
                    for right_scope in right_contract.allowed_write_scopes
                ):
                    raise DAGValidationError("overlapping write scopes require an explicit dependency")

    @staticmethod
    def _scopes_overlap(left: str, right: str) -> bool:
        return left == "." or right == "." or left == right or left.startswith(right + "/") or right.startswith(left + "/")

    def claim_ready(
        self,
        run_id: str,
        items: Sequence[WorkItem],
        bundles: Mapping[str, ContextBundle],
        *,
        holder: str,
        fencing_token: int,
        now: datetime | None = None,
    ) -> tuple[Lease, ...]:
        if not holder:
            raise ValueError("holder is required")
        now = now or self.clock()
        claimed: list[Lease] = []
        with self.store.transaction():
            current_items = {item.work_item_id: self.store.get(WorkItem, item.work_item_id) for item in items}
            active_count = sum(
                1
                for lease in self.store.query(
                    Lease, filters={"status": LeaseStatus.ACTIVE}
                )
                if lease.expires_at > now
            )
            capacity = max(0, self.max_concurrency - active_count)
            if capacity == 0:
                return ()
            for item in sorted(current_items.values(), key=lambda value: value.work_item_id):
                if len(claimed) >= capacity:
                    break
                if item.run_id not in (None, run_id):
                    continue
                if item.status not in {WorkItemStatus.PENDING, WorkItemStatus.READY, WorkItemStatus.RETRYABLE}:
                    continue
                if any(self.store.get(WorkItem, dependency).status is not WorkItemStatus.SUCCEEDED for dependency in item.dependencies):
                    continue
                bundle = bundles.get(item.work_item_id)
                if bundle is None:
                    continue
                bundle.validate()
                self._ensure_context_bundle(bundle)
                if item.status in {WorkItemStatus.PENDING, WorkItemStatus.RETRYABLE}:
                    ready = item.transition(WorkItemStatus.READY)
                    if not self.store.compare_and_set(WorkItem, item.work_item_id, item.revision, ready):
                        continue
                    item = ready
                attempt = Attempt(work_item_id=item.work_item_id)
                self.store.save_new_fenced(attempt, fencing_token=fencing_token)
                leased_item = item.transition(WorkItemStatus.LEASED)
                if not self.store.compare_and_set(WorkItem, item.work_item_id, item.revision, leased_item):
                    raise DAGValidationError(f"work item changed while claiming: {item.work_item_id}")
                acquired_at = now
                lease = Lease(
                    work_item_id=item.work_item_id,
                    attempt_id=attempt.attempt_id,
                    holder=holder,
                    context_bundle=bundle,
                    expires_at=acquired_at + timedelta(seconds=self.lease_seconds),
                    acquired_at=acquired_at,
                )
                self.store.acquire_lease(lease, expected_revision=lease.revision, fencing_token=fencing_token)
                self.store.append_event(Event(kind="work_item.leased", entity_id=item.work_item_id, payload={"attempt_id": attempt.attempt_id, "lease_id": lease.lease_id}))
                claimed.append(lease)
        return tuple(claimed)

    def expire_leases(
        self,
        *,
        now: datetime | None = None,
        fencing_token: int,
        run_id: str | None = None,
        attempt_ids: set[str] | frozenset[str] | None = None,
        force: bool = False,
    ) -> tuple[Lease, ...]:
        now = now or self.clock()
        expired: list[Lease] = []
        for lease in tuple(
            self.store.query(Lease, filters={"status": LeaseStatus.ACTIVE})
        ):
            if not force and lease.expires_at > now:
                continue
            if run_id is not None:
                try:
                    item = self.store.get(WorkItem, lease.work_item_id)
                except KeyError:
                    continue
                if item.run_id != run_id:
                    continue
            if attempt_ids is not None and lease.attempt_id not in attempt_ids:
                continue
            with self.store.transaction():
                current = self.store.get(Lease, lease.lease_id)
                if current.status is not LeaseStatus.ACTIVE or (not force and current.expires_at > now):
                    continue
                timed_out = current.expire(at=max(now, current.expires_at))
                self.store.expire_lease(timed_out, expected_revision=current.revision, fencing_token=fencing_token)
                attempt = self.store.get(Attempt, current.attempt_id)
                if attempt.status in {AttemptStatus.PENDING, AttemptStatus.RUNNING}:
                    failed = attempt.transition(AttemptStatus.TIMED_OUT, at=now)
                    self.store.save_fenced(failed, expected_revision=attempt.revision, fencing_token=fencing_token)
                item = self.store.get(WorkItem, current.work_item_id)
                if item.status in {WorkItemStatus.LEASED, WorkItemStatus.RUNNING, WorkItemStatus.AWAITING_APPROVAL}:
                    retryable = item.transition(WorkItemStatus.RETRYABLE, at=now)
                    self.store.save_fenced(retryable, expected_revision=item.revision, fencing_token=fencing_token)
                self.store.append_event(Event(kind="lease.expired", entity_id=current.lease_id, payload={"work_item_id": current.work_item_id, "attempt_id": current.attempt_id}))
                expired.append(timed_out)
        return tuple(expired)

    def renew_lease(
        self,
        lease_id: str,
        *,
        fencing_token: int,
        now: datetime | None = None,
        extension_seconds: int | None = None,
    ) -> Lease:
        current = self.store.get(Lease, lease_id)
        if current.status is not LeaseStatus.ACTIVE:
            raise ValueError("only an active lease can be renewed")
        now = now or self.clock()
        if current.expires_at <= now:
            raise ValueError("expired lease cannot be renewed")
        extension = int(extension_seconds or self.lease_seconds)
        if extension <= 0:
            raise ValueError("extension_seconds must be positive")
        renewed = current.renew(max(current.expires_at, now) + timedelta(seconds=extension))
        result = self.store.renew_lease(
            renewed,
            expected_revision=current.revision,
            fencing_token=fencing_token,
        )
        self.store.append_event(
            Event(kind="lease.renewed", entity_id=lease_id, payload={"expires_at": result.expires_at.isoformat()})
        )
        return result

    def _ensure_context_bundle(self, bundle: ContextBundle) -> None:
        """Materialize an in-memory bundle and its immutable references once."""
        try:
            existing = self.store.get(ContextBundle, bundle.bundle_id)
            if existing != bundle:
                raise SnapshotConflict(f"ContextBundle already exists with different content: {bundle.bundle_id}")
            return
        except KeyError:
            pass
        if bundle.instruction_manifest is not None:
            self._save_if_absent(bundle.instruction_manifest)
        for artifact in bundle.input_artifacts:
            self._save_if_absent(artifact)
        self._save_if_absent(bundle)

    def _save_if_absent(self, snapshot: Artifact | ContextBundle | InstructionManifest) -> None:
        try:
            self.store.save(snapshot)
        except SnapshotConflict:
            if isinstance(snapshot, ContextBundle):
                snapshot_type, entity_id = ContextBundle, snapshot.bundle_id
            elif isinstance(snapshot, InstructionManifest):
                snapshot_type, entity_id = InstructionManifest, snapshot.manifest_id
            else:
                snapshot_type, entity_id = Artifact, snapshot.artifact_id
            existing = self.store.get(snapshot_type, entity_id)
            if existing != snapshot:
                raise


__all__ = ["DAGValidationError", "Scheduler"]

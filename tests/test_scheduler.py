import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.models import (
    Artifact,
    Attempt,
    AttemptStatus,
    ContextBundle,
    ContextSource,
    InstructionManifest,
    LeaseStatus,
    Project,
    Repository,
    TaskContract,
    TrustLevel,
    WorkItem,
    WorkItemStatus,
    Workspace,
)
from agent_dev_platform.control_plane.scheduler import DAGValidationError, Scheduler
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.control_plane.sqlite_store import FencingConflict, SnapshotConflict


UTC = timezone.utc


class SchedulerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = SQLiteControlPlaneStore(Path(self.temp_dir.name) / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.workspace = self.store.save(Workspace(name="workspace", workspace_id="workspace_1"))
        self.repository = self.store.save(
            Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_1")
        )
        self.project = self.store.save(
            Project(repository_id="repo_1", name="project", relative_root=".", project_id="project_1")
        )
        self.token = self.store.activate_daemon("daemon", "epoch_1")
        self.scheduler = Scheduler(self.store, max_concurrency=2, lease_seconds=60)

    def _contract(self, contract_id: str, *, dependencies=(), base_source=None, scope="src") -> TaskContract:
        kwargs = {
            "repository_id": "repo_1",
            "project_id": "project_1",
            "contract_id": contract_id,
            "dependencies": tuple(dependencies),
            "allowed_write_scopes": (scope,),
            "acceptance_criteria": ("tests pass",),
            "output_contract": {"format": "patch"},
        }
        if base_source is None:
            kwargs["base_revision"] = "base-sha"
        else:
            kwargs["base_source"] = base_source
        return TaskContract(**kwargs)

    def _bundle(self, bundle_id: str) -> ContextBundle:
        return self.store.save(
            ContextBundle(
                bundle_id=bundle_id,
                sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
                instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
                input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
            )
        )

    def test_rejects_unknown_dependencies_and_cycles(self) -> None:
        root = WorkItem(work_item_id="work_root", title="root", task_contract_id="contract_root")
        with self.assertRaisesRegex(DAGValidationError, "unknown dependency"):
            self.scheduler.validate_dag((root,), {"contract_root": self._contract("contract_root")}, {"work_root": ("missing",)})

        first = WorkItem(work_item_id="work_a", title="a", task_contract_id="contract_a", dependencies=("work_b",))
        second = WorkItem(work_item_id="work_b", title="b", task_contract_id="contract_b", dependencies=("work_a",))
        contracts = {"contract_a": self._contract("contract_a"), "contract_b": self._contract("contract_b")}
        with self.assertRaisesRegex(DAGValidationError, "cycle"):
            self.scheduler.validate_dag((first, second), contracts)

    def test_claim_respects_dependencies_and_concurrency_without_duplicate_attempts(self) -> None:
        contracts = {
            "contract_a": self._contract("contract_a"),
            "contract_b": self._contract("contract_b", dependencies=("contract_a",), base_source="integration:contract_a", scope="tests"),
            "contract_c": self._contract("contract_c", scope="docs"),
        }
        items = (
            WorkItem(work_item_id="work_a", title="a", task_contract_id="contract_a"),
            WorkItem(work_item_id="work_b", title="b", task_contract_id="contract_b", dependencies=("work_a",)),
            WorkItem(work_item_id="work_c", title="c", task_contract_id="contract_c"),
        )
        for contract in contracts.values():
            self.store.save(contract)
        for item in items:
            self.store.save(item)
        bundles = {item.work_item_id: self._bundle(f"bundle_{item.work_item_id}") for item in items}

        claimed = self.scheduler.claim_ready(
            "run_1", items, bundles, holder="worker", fencing_token=self.token
        )
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(self.store.query(Attempt)), 2)
        self.assertEqual(len(self.store.query(type(claimed[0]))), 2)
        again = self.scheduler.claim_ready("run_1", items, bundles, holder="worker", fencing_token=self.token)
        self.assertEqual(again, ())

        first = self.store.get(WorkItem, "work_a")
        self.assertEqual(first.status, WorkItemStatus.LEASED)
        self.assertEqual(self.store.get(WorkItem, "work_b").status, WorkItemStatus.PENDING)
        self.assertEqual(self.store.get(WorkItem, "work_c").status, WorkItemStatus.LEASED)

    def test_claim_counts_only_indexed_active_leases(self) -> None:
        contract = self._contract("contract_bounded_leases")
        item = WorkItem(
            work_item_id="work_bounded_leases",
            title="bounded",
            task_contract_id=contract.contract_id,
        )
        self.store.save(contract)
        self.store.save(item)
        bundle = self._bundle("bundle_bounded_leases")

        with patch.object(self.store, "query", wraps=self.store.query) as query:
            claimed = self.scheduler.claim_ready(
                "run_1", (item,), {item.work_item_id: bundle},
                holder="worker", fencing_token=self.token,
            )

        self.assertEqual(len(claimed), 1)
        self.assertIn(
            unittest.mock.call(type(claimed[0]), filters={"status": LeaseStatus.ACTIVE}),
            query.call_args_list,
        )

    def test_expired_lease_times_out_attempt_and_makes_work_retryable(self) -> None:
        contract = self._contract("contract_a")
        item = WorkItem(work_item_id="work_a", title="a", task_contract_id=contract.contract_id)
        self.store.save(contract)
        self.store.save(item)
        bundle = self._bundle("bundle_a")
        claimed = self.scheduler.claim_ready("run_1", (item,), {item.work_item_id: bundle}, holder="worker", fencing_token=self.token)
        lease = claimed[0]
        attempt = self.store.get(Attempt, lease.attempt_id)
        running = attempt.transition(AttemptStatus.RUNNING)
        self.store.save_fenced(running, expected_revision=attempt.revision, fencing_token=self.token)
        self.scheduler.expire_leases(now=lease.expires_at + timedelta(seconds=1), fencing_token=self.token)
        self.assertEqual(self.store.get(WorkItem, item.work_item_id).status, WorkItemStatus.RETRYABLE)
        self.assertEqual(self.store.get(Attempt, attempt.attempt_id).status.value, "timed_out")
        self.assertEqual(self.store.query(type(lease))[0].status, LeaseStatus.EXPIRED)

    def test_heartbeat_extends_lease_and_stale_generation_is_fenced(self) -> None:
        contract = self._contract("contract_heartbeat")
        item = WorkItem(work_item_id="work_heartbeat", title="heartbeat", task_contract_id=contract.contract_id)
        self.store.save(contract)
        self.store.save(item)
        lease = self.scheduler.claim_ready(
            "run_1", (item,), {item.work_item_id: self._bundle("bundle_heartbeat")},
            holder="worker", fencing_token=self.token,
        )[0]
        renewed = self.scheduler.renew_lease(lease.lease_id, fencing_token=self.token, extension_seconds=120)
        self.assertGreater(renewed.expires_at, lease.expires_at)
        stale_token = self.store.activate_daemon("daemon_2", "epoch_2")
        with self.assertRaises(FencingConflict):
            self.scheduler.renew_lease(renewed.lease_id, fencing_token=self.token, extension_seconds=120)
        self.assertGreater(stale_token, self.token)

    def test_expired_lease_cannot_be_renewed(self) -> None:
        contract = self._contract("contract_expired_heartbeat")
        item = WorkItem(work_item_id="work_expired_heartbeat", title="heartbeat", task_contract_id=contract.contract_id)
        self.store.save(contract)
        self.store.save(item)
        lease = self.scheduler.claim_ready(
            "run_1", (item,), {item.work_item_id: self._bundle("bundle_expired_heartbeat")},
            holder="worker", fencing_token=self.token,
        )[0]
        with self.assertRaises(ValueError):
            self.scheduler.renew_lease(
                lease.lease_id,
                fencing_token=self.token,
                now=lease.expires_at + timedelta(seconds=1),
            )

    def test_context_bundle_identity_collision_is_rejected(self) -> None:
        contract = self._contract("contract_bundle_collision")
        item = WorkItem(work_item_id="work_bundle_collision", title="collision", task_contract_id=contract.contract_id)
        self.store.save(contract)
        self.store.save(item)
        original = self._bundle("bundle_collision")
        changed = ContextBundle(
            bundle_id=original.bundle_id,
            sources=(ContextSource(source_id="repo", revision="r2", hash="changed", trust=TrustLevel.TRUSTED),),
            instruction_manifest=original.instruction_manifest,
            input_artifacts=original.input_artifacts,
        )
        with self.assertRaises(SnapshotConflict):
            self.scheduler.claim_ready(
                "run_1", (item,), {item.work_item_id: changed}, holder="worker", fencing_token=self.token,
            )

    def test_overlapping_scopes_without_dependency_are_rejected(self) -> None:
        first = self._contract("contract_a", scope="src")
        second = self._contract("contract_b", scope="src/main.py")
        first_item = WorkItem(work_item_id="work_a", title="a", task_contract_id=first.contract_id)
        second_item = WorkItem(work_item_id="work_b", title="b", task_contract_id=second.contract_id)
        with self.assertRaisesRegex(DAGValidationError, "overlapping"):
            self.scheduler.validate_dag((first_item, second_item), {first.contract_id: first, second.contract_id: second})

    def test_item_dependency_cannot_replace_contract_base_dependency(self) -> None:
        first = self._contract("contract_serial_a", scope="src")
        second = self._contract("contract_serial_b", scope="src/main.py")
        first_item = WorkItem(
            work_item_id="work_serial_a",
            title="a",
            task_contract_id=first.contract_id,
        )
        second_item = WorkItem(
            work_item_id="work_serial_b",
            title="b",
            task_contract_id=second.contract_id,
            dependencies=(first_item.work_item_id,),
        )

        with self.assertRaisesRegex(DAGValidationError, "overlapping"):
            self.scheduler.validate_dag(
                (first_item, second_item),
                {first.contract_id: first, second.contract_id: second},
            )

    def test_deep_dag_validation_is_iterative(self) -> None:
        contract = self._contract("contract_deep", scope="docs")
        items = tuple(
            WorkItem(
                work_item_id=f"work_{index}",
                title=str(index),
                task_contract_id=contract.contract_id,
                dependencies=(f"work_{index - 1}",) if index else (),
            )
            for index in range(2_000)
        )
        self.scheduler.validate_dag(items, {contract.contract_id: contract})

    def test_reusing_one_contract_still_rejects_parallel_overlapping_items(self) -> None:
        contract = self._contract("contract_shared", scope="src")
        items = (
            WorkItem(work_item_id="work_shared_a", title="a", task_contract_id=contract.contract_id),
            WorkItem(work_item_id="work_shared_b", title="b", task_contract_id=contract.contract_id),
        )
        with self.assertRaisesRegex(DAGValidationError, "overlapping"):
            self.scheduler.validate_dag(items, {contract.contract_id: contract})

    def test_rejects_contract_project_repository_mismatch(self) -> None:
        mismatched = TaskContract(
            repository_id="repo_other",
            project_id="project_1",
            contract_id="contract_mismatch",
            base_revision="base",
            dependencies=(),
            allowed_write_scopes=("src",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
        )
        item = WorkItem(work_item_id="work_mismatch", title="mismatch", task_contract_id=mismatched.contract_id)
        with self.assertRaisesRegex(DAGValidationError, "does not match project"):
            self.scheduler.validate_dag((item,), {mismatched.contract_id: mismatched})


if __name__ == "__main__":
    unittest.main()

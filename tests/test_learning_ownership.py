import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.models import (
    Project,
    Repository,
    Run,
    TaskContract,
    WorkItem,
    WorkItemStatus,
    Workspace,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.learning import LearningOwnershipError, LearningProposal, LearningProposalService


class LearningOwnershipTests(unittest.TestCase):
    @staticmethod
    def _save_learning_item(
        store: SQLiteControlPlaneStore,
        *,
        project_id: str = "project_1",
        workspace_id: str = "ws_1",
        work_item_id: str = "learning_work",
    ) -> WorkItem:
        contract = store.save(TaskContract(
            repository_id="repo_1", project_id=project_id,
            contract_id=f"contract-{work_item_id}", base_revision="base",
            dependencies=(), allowed_write_scopes=(".",),
            acceptance_criteria=("capture learning",),
            output_contract={"format": "learning"},
        ))
        try:
            store.get(Workspace, workspace_id)
        except KeyError:
            run_id = None
        else:
            run = store.save(Run(
                workspace_id=workspace_id, title="learning",
                run_id=f"run-{work_item_id}",
            ))
            run_id = run.run_id
        return store.save(WorkItem(
            work_item_id=work_item_id, title="learn",
            task_contract_id=contract.contract_id, work_type="learning",
            status=WorkItemStatus.READY, run_id=run_id,
        ))

    def test_project_learning_cannot_target_workspace_and_cross_project_defaults_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Workspace(name="ws", workspace_id="ws_1"))
            store.save(Repository(name="repo", locator="git@example.com:org/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id="repo_1", name="project", relative_root=".", project_id="project_1"))
            service = LearningProposalService(store)
            project = service.create(LearningProposal(
                title="project fix", content="details", owner_scope="project", owner_id="project_1", source_ids=("a",), target_path="docs/solutions/fix.md"
            ))
            self.assertEqual(project.owner_scope, "project")
            with self.assertRaises(LearningOwnershipError):
                service.materialize(project.proposal_id, target_scope="workspace", work_item_id="learning_work")
            global_proposal = service.create_cross_project(
                title="shared finding", content="compare qml/tauri", source_ids=("a", "b"), workspace_id="ws_1"
            )
            self.assertEqual(global_proposal.owner_scope, "workspace")

    def test_only_approved_learning_work_item_can_materialize(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "project").mkdir()
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Workspace(name="ws", workspace_id="ws_1"))
            store.save(Repository(name="repo", locator="git@example.com:org/repo.git", repository_id="repo_1"))
            store.save(Project(
                repository_id="repo_1", name="project", relative_root=".",
                project_id="project_1", knowledge_root=str(root / "project"),
            ))
            service = LearningProposalService(store)
            proposal = service.create(LearningProposal(
                title="finding", content="details", owner_scope="project", owner_id="project_1", source_ids=("a",), target_path="docs/solutions/finding.md"
            ))
            with self.assertRaises(LearningOwnershipError):
                service.materialize(proposal.proposal_id, target_scope="project", work_item_id="other")
            self._save_learning_item(store)
            approved = service.approve(proposal.proposal_id, work_item_id="learning_work")
            materialized = service.materialize(approved.proposal_id, target_scope="project", work_item_id="learning_work")
            self.assertTrue(materialized.materialized)

    def test_materialize_without_knowledge_root_fails_without_marking_proposal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Repository(
                name="repo", locator="git@example.com:org/repo.git",
                repository_id="repo_1",
            ))
            store.save(Project(
                repository_id="repo_1", name="project", relative_root=".",
                project_id="project_1", knowledge_root=None,
            ))
            self._save_learning_item(store)
            service = LearningProposalService(store)
            proposal = service.create(LearningProposal(
                title="finding", content="details", owner_scope="project",
                owner_id="project_1", source_ids=("a",),
                target_path="docs/solutions/finding.md",
            ))
            approved = service.approve(
                proposal.proposal_id, work_item_id="learning_work"
            )

            with self.assertRaisesRegex(LearningOwnershipError, "knowledge root"):
                service.materialize(
                    approved.proposal_id,
                    target_scope="project",
                    work_item_id="learning_work",
                )

            self.assertFalse(
                store.get(LearningProposal, approved.proposal_id).materialized
            )

    def test_materialize_writes_project_knowledge_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "project").mkdir()
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Workspace(name="ws", workspace_id="ws_1"))
            store.save(Repository(name="repo", locator="git@example.com:org/repo.git", repository_id="repo_1"))
            store.save(Project(repository_id="repo_1", name="project", relative_root=".", project_id="project_1", knowledge_root=str(root / "project")))
            service = LearningProposalService(store)
            proposal = service.create(LearningProposal(title="finding", content="details", owner_scope="project", owner_id="project_1", source_ids=("a",), target_path="docs/solutions/finding.md"))
            self._save_learning_item(store)
            approved = service.approve(proposal.proposal_id, work_item_id="learning_work")
            transaction_depths: list[int] = []
            compare_and_set = store.compare_and_set

            def observed_compare_and_set(*args, **kwargs):
                transaction_depths.append(
                    int(getattr(store._transaction_state, "depth", 0))
                )
                return compare_and_set(*args, **kwargs)

            durability_events: list[str] = []
            fsync_impl = os.fsync
            replace_impl = os.replace

            def observed_fsync(fd):
                durability_events.append("fsync")
                return fsync_impl(fd)

            def observed_replace(source, destination):
                durability_events.append("replace")
                return replace_impl(source, destination)

            with patch.object(
                store, "compare_and_set", side_effect=observed_compare_and_set
            ), patch(
                "agent_dev_platform.execution.learning.os.fsync",
                side_effect=observed_fsync,
            ), patch(
                "agent_dev_platform.execution.learning.os.replace",
                side_effect=observed_replace,
            ):
                service.materialize(
                    approved.proposal_id,
                    target_scope="project",
                    work_item_id="learning_work",
                )
            self.assertEqual((root / "project/docs/solutions/finding.md").read_text(encoding="utf-8"), "# finding\n\ndetails\n")
            self.assertTrue(transaction_depths)
            self.assertGreater(transaction_depths[-1], 0)
            self.assertEqual(durability_events, ["fsync", "replace", "fsync"])

    def test_project_learning_rejects_a_work_item_owned_by_another_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "project-one").mkdir()
            store = SQLiteControlPlaneStore(root / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Workspace(name="ws", workspace_id="ws_1"))
            store.save(Repository(
                name="repo", locator="local:repo", repository_id="repo_1",
            ))
            store.save(Project(
                repository_id="repo_1", name="one", relative_root="one",
                project_id="project_1", knowledge_root=str(root / "project-one"),
            ))
            store.save(Project(
                repository_id="repo_1", name="two", relative_root="two",
                project_id="project_2", knowledge_root=str(root / "project-one"),
            ))
            self._save_learning_item(store, project_id="project_2")
            service = LearningProposalService(store)
            proposal = service.create(LearningProposal(
                title="project one", content="details", owner_scope="project",
                owner_id="project_1", source_ids=("source",),
                target_path="docs/solutions/one.md",
            ))

            with self.assertRaisesRegex(LearningOwnershipError, "owner"):
                service.approve(
                    proposal.proposal_id, work_item_id="learning_work"
                )


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_plane.models import Project, Repository, WorkItem, WorkItemStatus, Workspace
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.learning import LearningOwnershipError, LearningProposal, LearningProposalService


class LearningOwnershipTests(unittest.TestCase):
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
            store.save(WorkItem(work_item_id="learning_work", title="learn", task_contract_id="contract", work_type="learning", status=WorkItemStatus.READY))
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
            store.save(WorkItem(
                work_item_id="learning_work", title="learn",
                task_contract_id="contract", work_type="learning",
                status=WorkItemStatus.READY,
            ))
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
            store.save(WorkItem(work_item_id="learning_work", title="learn", task_contract_id="contract", work_type="learning", status=WorkItemStatus.READY))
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


if __name__ == "__main__":
    unittest.main()

"""经验沉淀提案与归属门禁。"""

from __future__ import annotations

from dataclasses import replace
import os
import tempfile
from pathlib import Path

from agent_dev_platform.control_plane.models import (
    LearningProposal,
    Project,
    Run,
    TaskContract,
    WorkItem,
    WorkItemStatus,
    Workspace,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore


class LearningOwnershipError(PermissionError):
    pass


class LearningProposalService:
    def __init__(self, store: SQLiteControlPlaneStore) -> None:
        self.store = store

    def create(self, proposal: LearningProposal) -> LearningProposal:
        if proposal.owner_scope == "workspace":
            try:
                self.store.get(Workspace, proposal.owner_id)
            except KeyError as exc:
                raise LearningOwnershipError("learning owner workspace is not registered") from exc
        else:
            try:
                self.store.get(Project, proposal.owner_id)
            except KeyError as exc:
                raise LearningOwnershipError("learning owner project is not registered") from exc
        return self.store.save(proposal)

    def create_cross_project(self, *, title: str, content: str, source_ids: tuple[str, ...], workspace_id: str) -> LearningProposal:
        return self.create(LearningProposal(title=title, content=content, owner_scope="workspace", owner_id=workspace_id, source_ids=source_ids, target_path="docs/solutions/shared.md"))

    def _validate_work_item_owner(
        self, proposal: LearningProposal, item: WorkItem
    ) -> None:
        try:
            contract = self.store.get(TaskContract, item.task_contract_id)
        except KeyError as exc:
            raise LearningOwnershipError(
                "learning work item contract is not registered"
            ) from exc
        if proposal.owner_scope == "project":
            if contract.project_id != proposal.owner_id:
                raise LearningOwnershipError(
                    "learning work item does not match proposal owner project"
                )
            return
        if not item.run_id:
            raise LearningOwnershipError(
                "workspace learning work item is not attached to a run"
            )
        try:
            run = self.store.get(Run, item.run_id)
        except KeyError as exc:
            raise LearningOwnershipError(
                "workspace learning run is not registered"
            ) from exc
        if run.workspace_id != proposal.owner_id:
            raise LearningOwnershipError(
                "learning work item does not match proposal owner workspace"
            )

    def approve(self, proposal_id: str, *, work_item_id: str) -> LearningProposal:
        proposal = self.store.get(LearningProposal, proposal_id)
        if proposal.materialized or not work_item_id:
            raise LearningOwnershipError("learning proposal is already materialized or missing work item")
        try:
            item = self.store.get(WorkItem, work_item_id)
        except KeyError as exc:
            raise LearningOwnershipError("learning work item is not registered") from exc
        if item.work_type != "learning":
            raise LearningOwnershipError("approval requires a dedicated learning work item")
        self._validate_work_item_owner(proposal, item)
        approved = replace(proposal, approved_work_item_id=work_item_id, revision=proposal.revision + 1)
        return self.store.compare_and_set(LearningProposal, proposal.proposal_id, proposal.revision, approved) and approved or self.store.get(LearningProposal, proposal.proposal_id)

    def materialize(self, proposal_id: str, *, target_scope: str, work_item_id: str) -> LearningProposal:
        # The local file and SQLite snapshot form one logical write. Holding the
        # bounded write transaction prevents another daemon command from
        # changing the proposal between the durable rename and its CAS publish.
        with self.store.transaction():
            proposal = self.store.get(LearningProposal, proposal_id)
            if target_scope != proposal.owner_scope:
                raise LearningOwnershipError("learning target scope does not match proposal owner")
            if proposal.approved_work_item_id != work_item_id:
                raise LearningOwnershipError("only the approved learning work item may materialize proposal")
            item = self.store.get(WorkItem, work_item_id)
            if item.work_type != "learning":
                raise LearningOwnershipError("materialization requires a dedicated learning work item")
            self._validate_work_item_owner(proposal, item)
            if item.status not in {WorkItemStatus.READY, WorkItemStatus.RUNNING, WorkItemStatus.AWAITING_VERIFICATION, WorkItemStatus.READY_FOR_INTEGRATION, WorkItemStatus.SUCCEEDED}:
                raise LearningOwnershipError("learning work item is not executable")
            if proposal.target_path is None:
                raise LearningOwnershipError("learning proposal has no target path")
            owner = self.store.get(Project, proposal.owner_id) if proposal.owner_scope == "project" else self.store.get(Workspace, proposal.owner_id)
            root_value = getattr(owner, "knowledge_root", None)
            if not root_value:
                raise LearningOwnershipError("learning owner has no knowledge root")
            root = Path(root_value).expanduser().resolve()
            if root == Path(root.anchor) or not root.is_dir():
                raise LearningOwnershipError("learning owner knowledge root is not a valid directory")
            target = (root / proposal.target_path).resolve()
            if not target.is_relative_to(root):
                raise LearningOwnershipError("learning target escapes knowledge root")
            target.parent.mkdir(parents=True, exist_ok=True)
            content = f"# {proposal.title}\n\n{proposal.content.rstrip()}\n"
            if target.exists():
                existing = target.read_text(encoding="utf-8")
                if existing != content:
                    raise LearningOwnershipError("learning target exists with conflicting content")
            else:
                fd, temporary_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(content)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temporary_name, target)
                    directory_fd = os.open(
                        target.parent,
                        os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                    )
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                finally:
                    if os.path.exists(temporary_name):
                        os.unlink(temporary_name)
            materialized = replace(proposal, materialized=True, revision=proposal.revision + 1)
            if not self.store.compare_and_set(LearningProposal, proposal.proposal_id, proposal.revision, materialized):
                raise LearningOwnershipError("learning proposal changed concurrently")
            return materialized


__all__ = ["LearningOwnershipError", "LearningProposal", "LearningProposalService"]

import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_dev_platform.control_plane.models import (
    Checkout,
    Project,
    ProjectBinding,
    TaskContract,
    WorkItem,
    WorkItemStatus,
    Workspace,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.execution.learning import LearningProposal, LearningProposalService
from agent_dev_platform.workspace.discovery import WorkspaceDiscovery
from agent_dev_platform.workspace.registry import WorkspaceRegistry


class WorkspacePortabilityTests(unittest.TestCase):
    def test_export_import_and_rebind_preserve_ids_without_machine_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = base / "original"
            self._repo(original / "qml")
            source_store = SQLiteControlPlaneStore(base / "source.sqlite")
            source_store.initialize()
            self.addCleanup(source_store.close)
            source_registry = WorkspaceRegistry(source_store)
            registered = source_registry.register(
                WorkspaceDiscovery(original).discover(), workspace_id="workspace_1"
            )
            source_store.save(
                Checkout(
                    repository_id=registered.repositories[0].repository_id,
                    project_id=registered.projects[0].project_id,
                    absolute_path=str((base / "cache" / "checkout").resolve()),
                    base_sha="base",
                )
            )

            package = source_registry.export_workspace("workspace_1")
            encoded = json.dumps(package, sort_keys=True)
            self.assertNotIn(str(original), encoded)
            self.assertNotIn(str(base / "cache"), encoded)
            self.assertNotIn("absolute_path", encoded)
            self.assertNotIn("Checkout", encoded)
            self.assertNotIn("token", encoded.lower())

            moved = base / "moved"
            original.rename(moved)
            destination_store = SQLiteControlPlaneStore(base / "destination.sqlite")
            destination_store.initialize()
            self.addCleanup(destination_store.close)
            destination_registry = WorkspaceRegistry(destination_store)
            imported = destination_registry.import_workspace(package)
            rebound = destination_registry.rebind_imported(
                imported,
                {registered.repositories[0].repository_id: moved / "qml"},
                workspace_knowledge_root=moved,
            )
            rebound_project = destination_store.get(
                Project, registered.projects[0].project_id
            )
            cleared_project = replace(
                rebound_project,
                knowledge_root=None,
                revision=rebound_project.revision + 1,
            )
            self.assertTrue(destination_store.compare_and_set(
                Project,
                rebound_project.project_id,
                rebound_project.revision,
                cleared_project,
            ))
            repeated = destination_registry.rebind_imported(
                imported,
                {registered.repositories[0].repository_id: moved / "qml"},
                workspace_knowledge_root=moved,
            )

            self.assertEqual(rebound.workspace.workspace_id, registered.workspace.workspace_id)
            self.assertEqual(
                {item.repository_id for item in rebound.repositories},
                {item.repository_id for item in registered.repositories},
            )
            self.assertEqual(
                {item.project_id for item in rebound.projects},
                {item.project_id for item in registered.projects},
            )
            self.assertEqual(
                {item.binding_id for item in rebound.bindings},
                {item.binding_id for item in registered.bindings},
            )
            self.assertEqual(repeated.bindings, rebound.bindings)
            self.assertEqual(len(destination_store.query(Checkout)), 0)
            rebound_project = destination_store.get(
                Project, registered.projects[0].project_id
            )
            self.assertEqual(
                rebound_project.knowledge_root, str((moved / "qml").resolve())
            )
            self.assertEqual(
                destination_store.get(Workspace, "workspace_1").knowledge_root,
                str(moved.resolve()),
            )

            destination_store.save(TaskContract(
                repository_id=rebound_project.repository_id,
                project_id=rebound_project.project_id,
                contract_id="learning_contract", base_revision="base",
                dependencies=(), allowed_write_scopes=(".",),
                acceptance_criteria=("capture learning",),
                output_contract={"format": "learning"},
            ))
            destination_store.save(WorkItem(
                work_item_id="learning_work", title="learn",
                task_contract_id="learning_contract", work_type="learning",
                status=WorkItemStatus.READY,
            ))
            learning = LearningProposalService(destination_store)
            proposal = learning.create(LearningProposal(
                title="portable finding", content="moved safely",
                owner_scope="project", owner_id=rebound_project.project_id,
                source_ids=("portable-test",),
                target_path="docs/solutions/portable.md",
            ))
            approved = learning.approve(
                proposal.proposal_id, work_item_id="learning_work"
            )
            learning.materialize(
                approved.proposal_id,
                target_scope="project",
                work_item_id="learning_work",
            )
            self.assertTrue(
                (moved / "qml/docs/solutions/portable.md").is_file()
            )
            self.assertFalse(
                (original / "qml/docs/solutions/portable.md").exists()
            )

    def test_import_rejects_absolute_paths_and_secret_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)

            registered_store = SQLiteControlPlaneStore(Path(tmp) / "source.sqlite")
            registered_store.initialize()
            self.addCleanup(registered_store.close)
            source_root = Path(tmp) / "workspace"
            self._repo(source_root / "app")
            source_registry = WorkspaceRegistry(registered_store)
            registered = source_registry.register(
                WorkspaceDiscovery(source_root).discover(), workspace_id="workspace_1"
            )
            package = source_registry.export_workspace("workspace_1")

            credentialed = json.loads(json.dumps(package))
            credentialed["repositories"][0]["locator"] = (
                "https://user:password@example.com/org/app.git?token=hidden"
            )
            imported = registry.import_workspace(credentialed)
            self.assertEqual(
                imported.repositories[0].locator,
                "https://example.com/org/app.git",
            )

            forged = json.loads(json.dumps(package))
            forged["bindings"][0]["repository_fingerprint"] = "forged"
            with self.assertRaisesRegex(ValueError, "fingerprint does not match"):
                registry.import_workspace(forged)
            missing_fingerprint = json.loads(json.dumps(package))
            missing_fingerprint["bindings"][0].pop("repository_fingerprint")
            with self.assertRaisesRegex(ValueError, "fingerprint is required"):
                registry.import_workspace(missing_fingerprint)
            base = {
                "schema_version": 1,
                "workspace": {"workspace_id": "workspace_1", "name": "Portable", "revision": 0},
                "repositories": [],
                "projects": [],
                "bindings": [],
            }
            for mutation in (
                {"absolute_path": "/home/user/project"},
                {"api_token": "secret"},
                {"nested": {"password": "secret"}},
            ):
                package = dict(base)
                package.update(mutation)
                with self.subTest(mutation=mutation):
                    with self.assertRaisesRegex(ValueError, "portable"):
                        registry.import_workspace(package)

    def test_export_sanitizes_a_legacy_credentialed_locator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            repository = registered.repositories[0]
            credentialed = replace(
                repository,
                locator="https://user:password@example.com/org/app.git?token=hidden",
                revision=repository.revision + 1,
            )
            self.assertTrue(
                store.compare_and_set(
                    type(repository),
                    repository.repository_id,
                    repository.revision,
                    credentialed,
                )
            )

            package = registry.export_workspace("workspace_1")

            self.assertEqual(
                package["repositories"][0]["locator"],
                "https://example.com/org/app.git",
            )
            self.assertNotIn("password", json.dumps(package))

    def test_repeated_imported_rebind_revalidates_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "mono")
            project_root = root / "mono" / "apps" / "qml"
            project_root.mkdir(parents=True)
            (project_root / "CMakeLists.txt").write_text("project(qml)\n")
            source = SQLiteControlPlaneStore(base / "source.sqlite")
            source.initialize()
            self.addCleanup(source.close)
            source_registry = WorkspaceRegistry(source)
            registered = source_registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            package = source_registry.export_workspace("workspace_1")
            destination = SQLiteControlPlaneStore(base / "destination.sqlite")
            destination.initialize()
            self.addCleanup(destination.close)
            registry = WorkspaceRegistry(destination)
            imported = registry.import_workspace(package)
            paths = {registered.repositories[0].repository_id: root / "mono"}
            registry.rebind_imported(imported, paths)
            outside = base / "outside"
            outside.mkdir()
            (project_root / "CMakeLists.txt").unlink()
            project_root.rmdir()
            project_root.symlink_to(outside, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "escapes repository"):
                registry.rebind_imported(imported, paths)

    def test_import_rejects_dangling_entity_relationships_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            package = {
                "schema_version": 1,
                "workspace": {
                    "workspace_id": "workspace_1",
                    "name": "Portable",
                    "revision": 0,
                },
                "repositories": [],
                "projects": [
                    {
                        "repository_id": "missing_repo",
                        "name": "Dangling",
                        "relative_root": ".",
                        "project_id": "project_1",
                    }
                ],
                "bindings": [],
            }

            with self.assertRaisesRegex(ValueError, "unknown repository"):
                registry.import_workspace(package)

            self.assertEqual(store.query(Workspace), [])
            self.assertEqual(store.query(Project), [])

    def test_failed_multi_repository_rebind_rolls_back_all_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "qml")
            self._repo(root / "tauri")
            source = SQLiteControlPlaneStore(base / "source.sqlite")
            source.initialize()
            self.addCleanup(source.close)
            registered = WorkspaceRegistry(source).register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            package = WorkspaceRegistry(source).export_workspace("workspace_1")

            destination = SQLiteControlPlaneStore(base / "destination.sqlite")
            destination.initialize()
            self.addCleanup(destination.close)
            registry = WorkspaceRegistry(destination)
            imported = registry.import_workspace(package)
            paths = {
                registered.repositories[0].repository_id: root / "qml",
                registered.repositories[1].repository_id: base / "missing",
            }

            with self.assertRaises(ValueError):
                registry.rebind_imported(imported, paths)

            self.assertEqual(destination.query(ProjectBinding), [])

    @staticmethod
    def _repo(path: Path) -> None:
        path.mkdir(parents=True)
        (path / "README.md").write_text("repo\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-qm", "baseline"], check=True)


if __name__ == "__main__":
    unittest.main()

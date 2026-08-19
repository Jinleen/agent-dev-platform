import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.control_plane.models import Project, ProjectBinding, Repository, Workspace
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.workspace.discovery import WorkspaceDiscovery
from agent_dev_platform.workspace.registry import WorkspaceRegistry


class WorkspaceRegistryTests(unittest.TestCase):
    def test_registers_independent_and_monorepo_projects_with_stable_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = base / "original"
            self._repo(original / "qml")
            self._repo(original / "mono")
            (original / "mono" / "apps" / "qml").mkdir(parents=True)
            (original / "mono" / "apps" / "qml" / "CMakeLists.txt").write_text("project(qml)\n")
            (original / "mono" / "apps" / "tauri").mkdir(parents=True)
            (original / "mono" / "apps" / "tauri" / "package.json").write_text('{"name":"tauri"}')

            first = self._register(base / "first.sqlite", original)
            moved = base / "moved"
            original.rename(moved)
            second = self._register(base / "second.sqlite", moved)

            self.assertEqual(
                {item.repository_id for item in first.repositories},
                {item.repository_id for item in second.repositories},
            )
            self.assertEqual(
                {item.project_id for item in first.projects},
                {item.project_id for item in second.projects},
            )
            mono_projects = [item for item in first.projects if item.relative_root.startswith("apps/")]
            self.assertEqual(len({item.repository_id for item in mono_projects}), 1)
            self.assertNotEqual(
                {item.absolute_path for item in first.bindings},
                {item.absolute_path for item in second.bindings},
            )

    def test_registration_is_idempotent_and_does_not_modify_project_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            agents = root / "app" / "AGENTS.md"
            agents.write_text("rules\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root / "app"), "add", "AGENTS.md"], check=True)
            subprocess.run(["git", "-C", str(root / "app"), "commit", "-qm", "rules"], check=True)
            before_bytes = agents.read_bytes()
            before_mtime = agents.stat().st_mtime_ns
            before_status = self._status(root / "app")

            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            discovered = WorkspaceDiscovery(root).discover()
            first = registry.register(discovered, workspace_id="workspace_1")
            second = registry.register(discovered, workspace_id="workspace_1")

            self.assertEqual(first, second)
            self.assertEqual(len(store.query(Workspace)), 1)
            self.assertEqual(len(store.query(Repository)), 1)
            self.assertEqual(len(store.query(Project)), 1)
            self.assertEqual(len(store.query(ProjectBinding)), 1)
            self.assertEqual(agents.read_bytes(), before_bytes)
            self.assertEqual(agents.stat().st_mtime_ns, before_mtime)
            self.assertEqual(self._status(root / "app"), before_status)

    def test_registration_does_not_implicitly_rebind_a_moved_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            original = base / "original"
            self._repo(original / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(
                WorkspaceDiscovery(original).discover(), workspace_id="workspace_1"
            )
            moved = base / "moved"
            original.rename(moved)

            with self.assertRaisesRegex(ValueError, "use explicit rebind"):
                registry.register(
                    WorkspaceDiscovery(moved).discover(), workspace_id="workspace_1"
                )

            binding = store.get(ProjectBinding, registered.bindings[0].binding_id)
            self.assertEqual(binding, registered.bindings[0])
            rebound = registry.rebind(binding, moved / "app")
            refreshed = registry.register(
                WorkspaceDiscovery(moved).discover(), workspace_id="workspace_1"
            )

            self.assertEqual(refreshed.bindings, (rebound,))
            self.assertEqual(
                refreshed.repositories[0].repository_id,
                registered.repositories[0].repository_id,
            )

    def test_repository_rename_requires_rebind_then_reuses_stable_ids(self) -> None:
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
            binding = registered.bindings[0]
            renamed = root / "renamed"
            (root / "app").rename(renamed)

            with self.assertRaisesRegex(ValueError, "use explicit rebind"):
                registry.register(
                    WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
                )

            rebound = registry.rebind(binding, renamed)
            refreshed = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )

            self.assertEqual(len(store.query(Repository)), 1)
            self.assertEqual(refreshed.repositories[0].repository_id, registered.repositories[0].repository_id)
            self.assertEqual(refreshed.projects[0].project_id, registered.projects[0].project_id)
            self.assertEqual(refreshed.bindings, (rebound,))

    def test_repository_rename_requires_rebind_when_old_path_is_recreated(self) -> None:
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
            renamed = root / "renamed"
            (root / "app").rename(renamed)
            (root / "app").mkdir()

            with self.assertRaisesRegex(ValueError, "use explicit rebind"):
                registry.register(
                    WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
                )

            self.assertEqual(store.query(Repository), list(registered.repositories))
            self.assertEqual(store.query(Project), list(registered.projects))
            self.assertEqual(store.query(ProjectBinding), list(registered.bindings))

    def test_registration_refreshes_repository_head_without_changing_stable_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            first = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            (root / "app" / "feature.txt").write_text("new\n")
            subprocess.run(["git", "-C", str(root / "app"), "add", "feature.txt"], check=True)
            subprocess.run(["git", "-C", str(root / "app"), "commit", "-qm", "feature"], check=True)

            refreshed = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )

            self.assertEqual(
                refreshed.repositories[0].repository_id,
                first.repositories[0].repository_id,
            )
            self.assertNotEqual(refreshed.repositories[0].base_sha, first.repositories[0].base_sha)
            self.assertGreater(refreshed.repositories[0].revision, first.repositories[0].revision)
            self.assertEqual(refreshed.projects[0].project_id, first.projects[0].project_id)

            repeated = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            self.assertEqual(repeated, refreshed)

    def test_registration_refreshes_remote_and_default_branch_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            first = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(root / "app"),
                    "remote",
                    "add",
                    "origin",
                    "https://example.com/org/app.git",
                ],
                check=True,
            )
            subprocess.run(
                ["git", "-C", str(root / "app"), "branch", "-m", "trunk"],
                check=True,
            )

            refreshed = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )

            self.assertEqual(refreshed.repositories[0].repository_id, first.repositories[0].repository_id)
            self.assertEqual(refreshed.repositories[0].locator, "https://example.com/org/app.git")
            self.assertEqual(refreshed.repositories[0].default_branch, "trunk")
            self.assertEqual(refreshed.repositories[0].revision, first.repositories[0].revision + 1)

    def test_registration_refreshes_project_display_name(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "mono")
            app = root / "mono" / "apps" / "web"
            app.mkdir(parents=True)
            manifest = app / "package.json"
            manifest.write_text('{"name":"before"}')
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            first = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            original = next(item for item in first.projects if item.relative_root == "apps/web")
            manifest.write_text('{"name":"after"}')

            refreshed = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            updated = next(
                item for item in refreshed.projects if item.project_id == original.project_id
            )

            self.assertEqual(updated.name, "after")
            self.assertEqual(updated.revision, original.revision + 1)

    def test_repository_and_binding_fingerprints_round_trip_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            db_path = base / "state.sqlite"
            store = SQLiteControlPlaneStore(db_path)
            store.initialize()
            registered = WorkspaceRegistry(store).register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            store.close()

            reopened = SQLiteControlPlaneStore(db_path)
            reopened.initialize()
            self.addCleanup(reopened.close)

            self.assertEqual(
                reopened.get(Repository, registered.repositories[0].repository_id),
                registered.repositories[0],
            )
            self.assertEqual(
                reopened.get(ProjectBinding, registered.bindings[0].binding_id),
                registered.bindings[0],
            )

    def test_byte_identical_local_repositories_receive_distinct_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "first")
            subprocess.run(
                ["git", "clone", "-q", str(root / "first"), str(root / "second")],
                check=True,
            )

            registered = self._register(base / "state.sqlite", root)

            self.assertEqual(len(registered.repositories), 2)
            self.assertEqual(len({item.repository_id for item in registered.repositories}), 2)

    def test_rebind_preserves_identity_and_rejects_project_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "mono")
            project_root = root / "mono" / "apps" / "qml"
            project_root.mkdir(parents=True)
            (project_root / "CMakeLists.txt").write_text("project(qml)\n")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(WorkspaceDiscovery(root).discover(), workspace_id="workspace_1")
            project = next(item for item in registered.projects if item.relative_root == "apps/qml")
            binding = next(item for item in registered.bindings if item.project_id == project.project_id)

            moved_repo = base / "moved-mono"
            (root / "mono").rename(moved_repo)
            rebound = registry.rebind(binding, moved_repo)
            self.assertEqual(rebound.binding_id, binding.binding_id)
            self.assertEqual(rebound.project_id, binding.project_id)
            self.assertEqual(rebound.absolute_path, str(moved_repo.resolve()))

            outside = base / "outside"
            outside.mkdir()
            (moved_repo / "apps" / "qml" / "CMakeLists.txt").unlink()
            (moved_repo / "apps" / "qml").rmdir()
            (moved_repo / "apps" / "qml").symlink_to(outside, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "escapes repository"):
                registry.rebind(rebound, moved_repo)

    def test_rebind_is_idempotent_for_the_same_validated_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            binding = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            ).bindings[0]

            repeated = registry.rebind(binding, root / "app")

            self.assertEqual(repeated, binding)
            self.assertEqual(store.get(ProjectBinding, binding.binding_id), binding)

    def test_rebind_rejects_missing_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "mono")
            project_root = root / "mono" / "apps" / "qml"
            project_root.mkdir(parents=True)
            (project_root / "CMakeLists.txt").write_text("project(qml)\n")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            project = next(
                item for item in registered.projects if item.relative_root == "apps/qml"
            )
            binding = next(
                item for item in registered.bindings if item.project_id == project.project_id
            )
            (project_root / "CMakeLists.txt").unlink()
            project_root.rmdir()

            with self.assertRaisesRegex(ValueError, "does not exist"):
                registry.rebind(binding, root / "mono")

    def test_rebind_rejects_a_different_repository_without_mutating_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "first")
            self._repo(root / "second")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
            binding = next(
                item
                for item in registered.bindings
                if item.absolute_path == str((root / "first").resolve())
            )

            with self.assertRaisesRegex(ValueError, "fingerprint does not match"):
                registry.rebind(binding, root / "second")

            self.assertEqual(
                store.get(ProjectBinding, binding.binding_id),
                binding,
            )

    def test_rebind_rejects_a_forged_binding_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            self._repo(root / "app")
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            binding = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            ).bindings[0]
            forged = ProjectBinding(
                workspace_id="workspace_other",
                project_id=binding.project_id,
                repository_id=binding.repository_id,
                absolute_path=binding.absolute_path,
                repository_fingerprint=binding.repository_fingerprint,
                binding_id=binding.binding_id,
                revision=binding.revision,
                bound_at=binding.bound_at,
            )

            with self.assertRaisesRegex(ValueError, "authoritative snapshot"):
                registry.rebind(forged, root / "app")

            self.assertEqual(store.get(ProjectBinding, binding.binding_id), binding)

    def test_unborn_repository_can_register_but_cannot_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "workspace"
            repository = root / "empty"
            repository.mkdir(parents=True)
            subprocess.run(
                ["git", "init", "-q", "-b", "main", str(repository)], check=True
            )
            store = SQLiteControlPlaneStore(base / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = WorkspaceRegistry(store)
            registered = registry.register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )

            self.assertIsNone(registered.repositories[0].base_sha)
            with self.assertRaisesRegex(ValueError, "base commit"):
                registry.rebind(registered.bindings[0], repository)

    def _register(self, db_path: Path, root: Path):
        store = SQLiteControlPlaneStore(db_path)
        store.initialize()
        try:
            return WorkspaceRegistry(store).register(
                WorkspaceDiscovery(root).discover(), workspace_id="workspace_1"
            )
        finally:
            store.close()

    @staticmethod
    def _repo(path: Path) -> None:
        path.mkdir(parents=True)
        (path / "README.md").write_text(f"{path.name}\n")
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-qm", "baseline"], check=True)

    @staticmethod
    def _status(path: Path) -> str:
        return subprocess.run(
            ["git", "-C", str(path), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout


if __name__ == "__main__":
    unittest.main()

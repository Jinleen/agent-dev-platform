import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.control_plane.models import Checkout, CheckoutStatus, Project, Repository
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.workspace.git import (
    BaselineBlocked,
    CheckoutCleanupBlocked,
    CheckoutManager,
    GitRepositoryInspector,
    PathSafetyError,
)


class CheckoutManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.repository_path = self.root / "repo"
        self._git_repo(self.repository_path)
        self.store = SQLiteControlPlaneStore(self.root / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)
        self.repository = self.store.save(
            Repository(
                name="repo",
                locator="git@example.com:team/repo.git",
                repository_id="repo_1",
            )
        )
        self.store.save(
            Project(
                repository_id=self.repository.repository_id,
                name="repo-project",
                relative_root=".",
                project_id="project_1",
            )
        )
        self.manager = CheckoutManager(self.root / "checkouts", self.store)

    def test_creates_isolated_worktree_from_confirmed_clean_base(self) -> None:
        head = self._head()
        original = (self.repository_path / "README.md").read_bytes()

        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            project_id="project_1",
            work_item_id="work_1",
            confirmed_base_sha=head,
        )

        self.assertEqual(checkout.status, CheckoutStatus.READY)
        self.assertEqual(checkout.base_sha, head)
        self.assertEqual(checkout.work_item_id, "work_1")
        self.assertEqual(self.manager.inspector.current_sha(checkout.absolute_path), head)
        self.assertEqual((self.repository_path / "README.md").read_bytes(), original)
        self.assertEqual(self.store.get(Checkout, checkout.checkout_id), checkout)

    def test_same_and_different_repositories_receive_distinct_checkouts(self) -> None:
        first = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            work_item_id="work_1",
            confirmed_base_sha=self._head(),
        )
        second_repo_path = self.root / "repo-2"
        self._git_repo(second_repo_path)
        second_repo = self.store.save(
            Repository(
                name="repo-2",
                locator="git@example.com:team/repo-2.git",
                repository_id="repo_2",
            )
        )
        second = self.manager.create(
            second_repo,
            source_path=second_repo_path,
            work_item_id="work_2",
            confirmed_base_sha=self._head_at(second_repo_path),
        )
        self.assertNotEqual(first.absolute_path, second.absolute_path)
        self.assertNotEqual(first.repository_id, second.repository_id)

    def test_blocks_unborn_and_dirty_sources(self) -> None:
        unborn = self.root / "unborn"
        unborn.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(unborn)], check=True)
        unborn_repo = Repository(name="unborn", locator="git@example.com:team/unborn.git", repository_id="repo_unborn")
        with self.assertRaisesRegex(BaselineBlocked, "no base commit"):
            self.manager.create(unborn_repo, source_path=unborn, confirmed_base_sha="missing")

        (self.repository_path / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        with self.assertRaisesRegex(BaselineBlocked, "dirty"):
            self.manager.create(
                self.repository,
                source_path=self.repository_path,
                confirmed_base_sha=self._head(),
            )

    def test_rejects_project_and_checkout_path_escape(self) -> None:
        head = self._head()
        with self.assertRaisesRegex(PathSafetyError, "project root"):
            self.manager.validate_project_root(Path(self.temp_dir.name) / "outside", "src")
        with self.assertRaisesRegex(PathSafetyError, "project root"):
            self.manager.validate_project_root(self.repository_path, "../outside")
        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            project_id="project_1",
            confirmed_base_sha=head,
        )
        outside = self.root / "outside"
        outside.mkdir()
        (Path(checkout.absolute_path) / "link").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(PathSafetyError, "escapes"):
            self.manager.validate_write_path(checkout, "link/file.txt")
        with self.assertRaisesRegex(PathSafetyError, "relative"):
            self.manager.validate_write_path(checkout, "/absolute.txt")
        with self.assertRaisesRegex(PathSafetyError, "parent traversal"):
            self.manager.validate_write_path(checkout, "../outside.txt")

    def test_enforces_monorepo_project_write_scope(self) -> None:
        project = Project(
            repository_id=self.repository.repository_id,
            name="nested",
            relative_root="apps/qml",
            project_id="project_nested",
        )
        self.store.save(project)
        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            project_id=project.project_id,
            confirmed_base_sha=self._head(),
        )
        self.assertTrue(self.manager.validate_write_path(checkout, "apps/qml/main.cpp"))
        with self.assertRaisesRegex(PathSafetyError, "project scope"):
            self.manager.validate_write_path(checkout, "apps/tauri/src/main.rs")

    def test_failed_worktree_creation_rolls_back_to_failed_checkout(self) -> None:
        class FailingInspector(GitRepositoryInspector):
            def create_worktree(self, source_path, checkout_path, base_sha):
                raise RuntimeError("injected worktree failure")

        manager = CheckoutManager(
            self.root / "failed-checkouts", self.store, inspector=FailingInspector()
        )
        with self.assertRaisesRegex(RuntimeError, "injected"):
            manager.create(
                self.repository,
                source_path=self.repository_path,
                confirmed_base_sha=self._head(),
            )
        failed = self.store.query(Checkout)
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].status, CheckoutStatus.FAILED)

    def test_cleanup_refuses_unknown_or_running_checkout(self) -> None:
        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            confirmed_base_sha=self._head(),
        )
        with self.assertRaises(CheckoutCleanupBlocked):
            self.manager.cleanup(checkout, source_path=self.repository_path)
        active = checkout.transition(CheckoutStatus.ACTIVE)
        self.assertTrue(self.store.compare_and_set(Checkout, checkout.checkout_id, checkout.revision, active))
        with self.assertRaises(CheckoutCleanupBlocked):
            self.manager.cleanup(active, source_path=self.repository_path)

    def test_cleanup_refuses_a_repository_that_does_not_own_the_worktree(self) -> None:
        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            confirmed_base_sha=self._head(),
        )
        released = self.manager.release(checkout)
        other = self.root / "other"
        self._git_repo(other)
        with self.assertRaises(CheckoutCleanupBlocked):
            self.manager.cleanup(released, source_path=other)
        self.assertTrue(Path(released.absolute_path).exists())

    def test_release_and_cleanup_are_idempotent_and_preserve_user_tree(self) -> None:
        head = self._head()
        checkout = self.manager.create(
            self.repository,
            source_path=self.repository_path,
            work_item_id="work_1",
            confirmed_base_sha=head,
        )
        released = self.manager.release(checkout)
        self.assertEqual(released.status, CheckoutStatus.RELEASED)
        cleaned = self.manager.cleanup(released, source_path=self.repository_path)
        self.assertEqual(cleaned.status, CheckoutStatus.CLEANED)
        self.assertFalse(Path(cleaned.absolute_path).exists())
        self.assertTrue((self.repository_path / "README.md").exists())
        self.assertEqual(self.manager.cleanup(cleaned, source_path=self.repository_path), cleaned)

    def _head(self) -> str:
        return subprocess.check_output(["git", "-C", str(self.repository_path), "rev-parse", "HEAD"], text=True).strip()

    @staticmethod
    def _head_at(path: Path) -> str:
        return subprocess.check_output(["git", "-C", str(path), "rev-parse", "HEAD"], text=True).strip()

    @staticmethod
    def _git_repo(path: Path) -> None:
        path.mkdir(parents=True)
        (path / "README.md").write_text("# repo\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-qm", "baseline"], check=True)


if __name__ == "__main__":
    unittest.main()

import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.workspace.git import BaselineBlocked, GitRepositoryInspector


class GitRepositoryInspectorTests(unittest.TestCase):
    def test_inspects_clean_repository_and_detects_dirty_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp) / "repo"
            self._git_repo(repository)
            inspector = GitRepositoryInspector()

            clean = inspector.inspect(repository)

            self.assertEqual(clean.root, repository.resolve())
            self.assertIsNotNone(clean.head_sha)
            self.assertFalse(clean.dirty)
            self.assertEqual(len(clean.fingerprint), 64)

            (repository / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            dirty = inspector.inspect(repository)

            self.assertTrue(dirty.dirty)

    def test_baseline_gate_rejects_unborn_dirty_and_wrong_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unborn = root / "unborn"
            unborn.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(unborn)], check=True)
            inspector = GitRepositoryInspector()

            with self.assertRaisesRegex(BaselineBlocked, "no base commit"):
                inspector.require_clean_baseline(unborn, confirmed_sha="missing")

            repository = root / "repo"
            self._git_repo(repository)
            state = inspector.inspect(repository)
            with self.assertRaisesRegex(BaselineBlocked, "does not match"):
                inspector.require_clean_baseline(repository, confirmed_sha="wrong")
            (repository / "dirty.txt").write_text("dirty\n", encoding="utf-8")
            with self.assertRaisesRegex(BaselineBlocked, "dirty"):
                inspector.require_clean_baseline(repository, confirmed_sha=state.head_sha)

    def test_worktree_paths_are_listed_without_accepting_arbitrary_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp) / "repo"
            self._git_repo(repository)
            inspector = GitRepositoryInspector()

            worktrees = inspector.list_worktrees(repository)

            self.assertIn(repository.resolve(), worktrees)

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

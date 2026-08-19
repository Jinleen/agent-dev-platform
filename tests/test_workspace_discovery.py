import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.workspace.discovery import WorkspaceDiscovery, sanitize_remote


class WorkspaceDiscoveryTests(unittest.TestCase):
    def test_remote_sanitization_rejects_machine_paths_and_remote_helpers(self) -> None:
        cases = {
            "git@example.com:org/app.git": "git@example.com:org/app.git",
            "git@example.com:org/app.git?token=hidden#fragment": "git@example.com:org/app.git",
            "ssh://git:secret@example.com/org/app.git?token=hidden": "ssh://git@example.com/org/app.git",
            "../local/repository": "",
            "C:\\work\\repository": "",
            "\\\\server\\share\\repository": "",
            "ext::sh -c command %S repo": "",
            "file:///tmp/repository": "",
            "file:/tmp/repository": "",
            "FILE:///tmp/repository": "",
            "https://example.com:bad/repository": "",
        }

        for remote, expected in cases.items():
            with self.subTest(remote=remote):
                self.assertEqual(sanitize_remote(remote), expected)

    def test_discovers_independent_repositories_and_agent_documents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "qml", "qml-app")
            self._git_repo(root / "tauri", "tauri-app")
            (root / "qml" / "AGENTS.md").write_text("qml rules\n", encoding="utf-8")
            (root / "tauri" / "docs").mkdir()
            (root / "tauri" / "docs" / "plan.md").write_text("plan\n", encoding="utf-8")

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual([item.relative_path for item in result.repositories], ["qml", "tauri"])
            self.assertEqual(result.repositories[0].default_branch, "main")
            self.assertEqual(len(result.repositories[0].repository_fingerprint), 64)
            self.assertNotEqual(result.repositories[0].head_sha, result.repositories[0].repository_fingerprint)
            self.assertEqual(
                [(item.repository_path, item.relative_path) for item in result.projects],
                [("qml", "."), ("tauri", ".")],
            )
            self.assertEqual(
                [(item.relative_path, item.kind) for item in result.documents],
                [("qml/AGENTS.md", "agent-instructions"), ("tauri/docs/plan.md", "plan")],
            )

    def test_indexes_plan_and_solution_directories_without_filename_keywords(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "app", "app")
            (root / "app" / "docs" / "plans").mkdir(parents=True)
            (root / "app" / "docs" / "plans" / "2026-feature.md").write_text(
                "plan\n", encoding="utf-8"
            )
            (root / "app" / "docs" / "solutions").mkdir()
            (root / "app" / "docs" / "solutions" / "threading.md").write_text(
                "learning\n", encoding="utf-8"
            )

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual(
                [(item.repository_relative_path, item.kind) for item in result.documents],
                [
                    ("docs/plans/2026-feature.md", "plan"),
                    ("docs/solutions/threading.md", "learning"),
                ],
            )

    def test_remote_changes_do_not_change_repository_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "app", "app")
            first = WorkspaceDiscovery(root).discover().repositories[0]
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

            second = WorkspaceDiscovery(root).discover().repositories[0]

            self.assertEqual(first.repository_fingerprint, second.repository_fingerprint)

    def test_discovers_monorepo_projects_from_manifests_and_skips_noise(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "mono", "mono")
            mono = root / "mono"
            (mono / "apps" / "qml").mkdir(parents=True)
            (mono / "apps" / "qml" / "CMakeLists.txt").write_text("project(qml)\n", encoding="utf-8")
            (mono / "apps" / "tauri").mkdir(parents=True)
            (mono / "apps" / "tauri" / "package.json").write_text(
                json.dumps({"name": "tauri-app"}), encoding="utf-8"
            )
            (mono / ".venv").mkdir()
            (mono / ".venv" / "AGENTS.md").write_text("ignore\n", encoding="utf-8")
            (mono / "node_modules").mkdir()
            (mono / "node_modules" / "package.json").write_text("{}", encoding="utf-8")

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual([item.relative_path for item in result.repositories], ["mono"])
            self.assertEqual(
                [item.relative_path for item in result.projects],
                [".", "apps/qml", "apps/tauri"],
            )
            self.assertNotIn(".venv/AGENTS.md", [item.relative_path for item in result.documents])
            self.assertNotIn("node_modules/package.json", [item.relative_path for item in result.documents])

    def test_nested_git_repository_is_separate_and_symlink_escape_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "outer", "outer")
            self._git_repo(root / "outer" / "nested", "nested")
            outside = root / "outside"
            outside.mkdir()
            (outside / "AGENTS.md").write_text("outside\n", encoding="utf-8")
            (root / "outer" / "link").symlink_to(outside, target_is_directory=True)

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual(
                [item.relative_path for item in result.repositories], ["outer", "outer/nested"]
            )
            self.assertEqual(result.repositories[0].kind, "repository")
            self.assertEqual(result.repositories[1].kind, "nested")
            self.assertEqual(result.repositories[1].parent_repository_path, "outer")
            self.assertNotIn("outer/link/AGENTS.md", [item.relative_path for item in result.documents])

    def test_invalid_git_markers_are_not_repositories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fake-file").mkdir()
            (root / "fake-file" / ".git").write_text("not a gitdir\n")
            (root / "fake-dir" / ".git").mkdir(parents=True)

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual(result.repositories, ())

    def test_deep_workspace_tree_does_not_hit_python_recursion_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            current = root
            for _ in range(1_100):
                current /= "d"
                current.mkdir()

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual(result.repositories, ())
            self.assertEqual(result.projects, ())
            self.assertEqual(result.documents, ())

    def test_deep_repository_tree_does_not_hit_python_recursion_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repository = root / "app"
            self._git_repo(repository, "app")
            current = repository
            for _ in range(1_100):
                current /= "d"
                current.mkdir()

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual([item.relative_path for item in result.repositories], ["app"])

    def test_discovery_enforces_depth_and_authorized_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a" / "b" / "c").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "authorized"):
                WorkspaceDiscovery(root, allowed_root=root / "a")
            result = WorkspaceDiscovery(root, max_depth=1).discover()
            self.assertEqual(result.repositories, ())

    def test_discovery_stops_at_directory_and_entry_budgets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            self._git_repo(root, "root")
            for name in ("a", "b", "c", "d"):
                project = root / name
                project.mkdir()
                (project / "package.json").write_text(
                    '{"name":"' + name + '"}', encoding="utf-8"
                )

            directory_limited = WorkspaceDiscovery(
                root, max_directories=2, max_entries=100
            ).discover()
            entry_limited = WorkspaceDiscovery(
                root, max_directories=100, max_entries=2
            ).discover()

            self.assertIn(
                "discovery directory budget exhausted",
                directory_limited.diagnostics,
            )
            self.assertIn(
                "discovery entry budget exhausted", entry_limited.diagnostics
            )
            self.assertLess(len(directory_limited.projects), 5)
            self.assertLess(len(entry_limited.projects), 5)

    def test_directory_discovery_keeps_depth_first_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "mono", "mono")
            (root / "mono" / "a" / "nested").mkdir(parents=True)
            (root / "mono" / "a" / "nested" / "package.json").write_text("{}")
            (root / "mono" / "b").mkdir()
            (root / "mono" / "b" / "package.json").write_text("{}")

            result = WorkspaceDiscovery(root).discover()

            self.assertEqual(
                [item.relative_path for item in result.projects],
                [".", "a/nested", "b"],
            )

    def test_submodule_git_file_is_distinguished_from_nested_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "outer", "outer")
            self._git_repo(root / "source", "source")
            subprocess.run(
                [
                    "git",
                    "-c",
                    "protocol.file.allow=always",
                    "-C",
                    str(root / "outer"),
                    "submodule",
                    "add",
                    "-q",
                    str(root / "source"),
                    "vendor/source",
                ],
                check=True,
            )

            result = WorkspaceDiscovery(root / "outer").discover()
            submodule = next(
                item for item in result.repositories if item.relative_path == "vendor/source"
            )

            self.assertEqual(submodule.kind, "submodule")
            self.assertEqual(submodule.parent_repository_path, ".")

    def test_oversized_documents_and_credentialed_remote_values_are_safely_filtered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "app", "app")
            app = root / "app"
            (app / "AGENTS.md").write_text("larger than limit\n", encoding="utf-8")
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(app),
                    "remote",
                    "add",
                    "origin",
                    "https://operator:secret@example.com/org/app.git?token=hidden",
                ],
                check=True,
            )

            result = WorkspaceDiscovery(root, max_file_bytes=4).discover()

            self.assertEqual(result.documents, ())
            self.assertEqual(result.diagnostics, ("skipped oversized document: app/AGENTS.md",))
            self.assertEqual(
                result.repositories[0].remote_hints,
                ("https://example.com/org/app.git",),
            )

    def test_linked_worktree_git_file_is_not_classified_as_submodule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "outer", "outer")
            self._git_repo(root / "source", "source")
            linked = root / "outer" / "linked"
            subprocess.run(
                ["git", "-C", str(root / "source"), "worktree", "add", "-q", str(linked)],
                check=True,
            )

            result = WorkspaceDiscovery(root / "outer").discover()
            repository = next(item for item in result.repositories if item.relative_path == "linked")

            self.assertEqual(repository.kind, "nested")

    def test_repository_fingerprint_survives_new_commits_and_parent_move(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "original"
            self._git_repo(root / "app", "app")
            first = WorkspaceDiscovery(root).discover().repositories[0]

            (root / "app" / "feature.txt").write_text("new\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root / "app"), "add", "feature.txt"], check=True)
            subprocess.run(["git", "-C", str(root / "app"), "commit", "-qm", "feature"], check=True)
            moved = Path(tmp) / "moved"
            root.rename(moved)
            second = WorkspaceDiscovery(moved).discover().repositories[0]

            self.assertNotEqual(first.head_sha, second.head_sha)
            self.assertEqual(first.repository_fingerprint, second.repository_fingerprint)

    def test_repository_fingerprint_survives_repository_directory_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            self._git_repo(workspace / "original-name", "app")
            first = WorkspaceDiscovery(workspace).discover().repositories[0]

            (workspace / "original-name").rename(workspace / "renamed")
            second = WorkspaceDiscovery(workspace).discover().repositories[0]

            self.assertEqual(first.repository_fingerprint, second.repository_fingerprint)

    def test_orphan_side_branch_does_not_change_head_history_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._git_repo(root / "app", "app")
            app = root / "app"
            first = WorkspaceDiscovery(root).discover().repositories[0]
            subprocess.run(["git", "-C", str(app), "checkout", "--orphan", "docs"], check=True, capture_output=True)
            (app / "docs.txt").write_text("docs\n")
            subprocess.run(["git", "-C", str(app), "add", "docs.txt"], check=True)
            subprocess.run(["git", "-C", str(app), "commit", "-qm", "docs"], check=True)
            subprocess.run(["git", "-C", str(app), "checkout", "main"], check=True, capture_output=True)

            second = WorkspaceDiscovery(root).discover().repositories[0]

            self.assertEqual(first.repository_fingerprint, second.repository_fingerprint)

    @staticmethod
    def _git_repo(path: Path, name: str) -> None:
        path.mkdir(parents=True)
        (path / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(path)], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True)
        subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-qm", "baseline"], check=True)


if __name__ == "__main__":
    unittest.main()

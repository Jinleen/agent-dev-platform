import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from agent_dev_platform.models import DevelopmentTask, Project, TestJob, TestResult, TestResultStatus
from agent_dev_platform.sqlite_store import SQLiteStore


class SQLiteStoreTests(unittest.TestCase):
    def test_persists_project_task_job_and_result_across_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            first = SQLiteStore(db_path)
            first.initialize()

            project = first.save_project(
                Project(project_id="project_1", name="Example", repo_url="git@example.com:team/app.git")
            )
            task = DevelopmentTask(
                project_id=project.project_id,
                title="Add API",
                description="Add an endpoint",
                requester_id="user_1",
            )
            task.mark_planned(["Implement"], ["Tests pass"])
            first.save_task(task)
            job = first.save_test_job(
                TestJob(
                    project_id=project.project_id,
                    task_id=task.task_id,
                    repo_url=project.repo_url,
                    branch="agent/task-1",
                    commit_sha="abc123",
                    test_profile="unit",
                    command_id="run_unit_tests",
                    timeout_seconds=1800,
                    artifacts=["test-results/junit.xml"],
                )
            )
            first.save_test_result(
                TestResult(job_id=job.job_id, status=TestResultStatus.PASSED, summary="passed")
            )
            first.close()

            second = SQLiteStore(db_path)
            second.initialize()

            self.assertEqual(second.get_project("project_1").repo_url, project.repo_url)
            self.assertEqual(second.get_task(task.task_id).status.value, "planned")
            self.assertEqual(second.get_test_job(job.job_id).commit_sha, "abc123")
            self.assertEqual(second.get_test_result(job.job_id).status.value, "passed")
            self.assertGreaterEqual(len(second.audit_logs), 4)
            second.close()

    def test_allows_threaded_access_for_http_server_handlers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteStore(Path(tmp) / "state.sqlite")
            store.initialize()
            errors = []

            def save_project() -> None:
                try:
                    store.save_project(
                        Project(
                            project_id="project_thread",
                            name="Threaded",
                            repo_url="git@example.com:team/threaded.git",
                        )
                    )
                except Exception as exc:  # pragma: no cover - failure is asserted below.
                    errors.append(exc)

            thread = threading.Thread(target=save_project)
            thread.start()
            thread.join()

            self.assertEqual(errors, [])
            self.assertEqual(store.get_project("project_thread").name, "Threaded")
            store.close()

    def test_initialize_also_prepares_control_plane_schema_without_changing_legacy_api(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            store = SQLiteStore(db_path)
            store.initialize()
            store.save_project(Project("project_1", "Legacy", "git@example.com:legacy.git"))
            store.initialize()

            connection = sqlite3.connect(db_path)
            self.addCleanup(connection.close)
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn("schema_migrations", tables)
            self.assertIn("workspaces", tables)
            self.assertEqual(store.get_project("project_1").name, "Legacy")
            store.close()


if __name__ == "__main__":
    unittest.main()

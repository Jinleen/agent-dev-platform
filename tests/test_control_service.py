import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.control_service import ControlService
from agent_dev_platform.models import Project


class ControlServiceTests(unittest.TestCase):
    def test_creates_task_job_and_accepts_callback(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        service.register_project(
            Project(project_id="project_1", name="Example", repo_url="git@example.com:team/app.git")
        )

        task = service.create_task(
            {
                "project_id": "project_1",
                "title": "Add API",
                "description": "Add integration API",
                "requester_id": "user_1",
                "chat_id": "chat_1",
            }
        )
        job = service.create_test_job(
            {
                "task_id": task["task_id"],
                "branch": "agent/task-1",
                "commit_sha": "abc123",
            }
        )
        result = service.receive_test_callback(
            job["job_id"],
            {
                "status": "passed",
                "summary": "integration passed",
                "chat_id": "chat_1",
            },
        )

        self.assertEqual(result["status"], "passed")
        self.assertEqual(service.get_task(task["task_id"])["status"], "passed")

    def test_sqlite_service_exposes_control_plane_store_on_same_database(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "state.sqlite"
            service = ControlService.sqlite(db_path, "scripts/remote")
            self.addCleanup(service.close)

            self.assertIsNotNone(service.control_plane_store)
            self.assertEqual(service.control_plane_store.db_path, db_path)
            self.assertEqual(service.control_plane_store.schema_diagnostics()["schema_version"], 1)


if __name__ == "__main__":
    unittest.main()

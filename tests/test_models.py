import unittest

from agent_dev_platform.models import DevelopmentTask, Project, TestJob, TestResult, TestResultStatus


class ModelTests(unittest.TestCase):
    def test_project_serializes_to_dict(self) -> None:
        project = Project(
            project_id="project_1",
            name="Example",
            repo_url="git@example.com:team/app.git",
        )

        self.assertEqual(
            project.to_dict(),
            {
                "project_id": "project_1",
                "name": "Example",
                "repo_url": "git@example.com:team/app.git",
                "default_branch": "main",
            },
        )

    def test_task_mark_planned_requires_plan_and_acceptance_criteria(self) -> None:
        task = DevelopmentTask(
            project_id="project_1",
            title="Add API",
            description="Add one endpoint",
            requester_id="user_1",
        )

        task.mark_planned(["Implement endpoint"], ["Endpoint returns 200"])

        self.assertEqual(task.status.value, "planned")
        self.assertEqual(task.plan, ["Implement endpoint"])
        self.assertEqual(task.acceptance_criteria, ["Endpoint returns 200"])

    def test_test_job_validation_rejects_missing_commit_sha(self) -> None:
        job = TestJob(
            project_id="project_1",
            task_id="task_1",
            repo_url="git@example.com:team/app.git",
            branch="agent/task-1",
            commit_sha="",
            test_profile="unit",
            command_id="run_unit_tests",
            timeout_seconds=1800,
            artifacts=["test-results/junit.xml"],
        )

        with self.assertRaisesRegex(ValueError, "commit_sha"):
            job.validate()

    def test_passed_result_rejects_failures(self) -> None:
        result = TestResult(
            job_id="job_1",
            status=TestResultStatus.PASSED,
            summary="passed",
            failures=["unexpected failure"],
        )

        with self.assertRaisesRegex(ValueError, "passed result cannot include failures"):
            result.validate()


if __name__ == "__main__":
    unittest.main()

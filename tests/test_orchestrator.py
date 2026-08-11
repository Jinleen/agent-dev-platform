import unittest

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import MemoryFeishuClient
from agent_dev_platform.models import Project, TestResult, TestResultStatus
from agent_dev_platform.orchestrator import AgentOrchestrator, CreateTaskRequest
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.store import InMemoryStore


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = InMemoryStore()
        self.feishu = MemoryFeishuClient()
        self.orchestrator = AgentOrchestrator(
            store=self.store,
            feishu=self.feishu,
            runner_protocol=RemoteRunnerProtocol("scripts/remote"),
            planner=PlannerAgentStub(),
            tester=TesterAgentStub(),
            reviewer=ReviewerAgentStub(),
        )
        self.orchestrator.register_project(
            Project(
                project_id="project_1",
                name="Example",
                repo_url="git@example.com:team/app.git",
            )
        )

    def test_create_task_plans_and_sends_card(self) -> None:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id="project_1",
                title="Add API endpoint",
                description="Add an integration API endpoint",
                requester_id="user_1",
                chat_id="chat_1",
            )
        )

        self.assertEqual(task.status.value, "planned")
        self.assertTrue(task.plan)
        self.assertEqual(len(self.feishu.sent_cards), 1)
        self.assertEqual(self.feishu.sent_cards[0].metadata["task_id"], task.task_id)

    def test_create_test_job_uses_profile_from_task_text(self) -> None:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id="project_1",
                title="Add integration endpoint",
                description="Needs API integration coverage",
                requester_id="user_1",
                chat_id="chat_1",
            )
        )

        job = self.orchestrator.create_test_job(
            task_id=task.task_id,
            branch="agent/task-1",
            commit_sha="abc123",
        )

        self.assertEqual(job.test_profile, "integration")
        self.assertEqual(job.command_id, "run_integration_tests")
        self.assertEqual(self.store.get_task(task.task_id).status.value, "testing")

    def test_receive_test_result_updates_task_and_sends_card(self) -> None:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id="project_1",
                title="Add unit-tested helper",
                description="Small helper",
                requester_id="user_1",
                chat_id="chat_1",
            )
        )
        job = self.orchestrator.create_test_job(task.task_id, "agent/task-1", "abc123")

        updated = self.orchestrator.receive_test_result(
            TestResult(
                job_id=job.job_id,
                status=TestResultStatus.PASSED,
                summary="12 tests passed",
                log_path="logs/test.log",
            ),
            chat_id="chat_1",
        )

        self.assertEqual(updated.status.value, "passed")
        self.assertEqual(self.store.get_test_job(job.job_id).status.value, "passed")
        self.assertEqual(len(self.feishu.sent_cards), 2)
        self.assertIn("approve_next_step", self.feishu.sent_cards[-1].actions)


if __name__ == "__main__":
    unittest.main()

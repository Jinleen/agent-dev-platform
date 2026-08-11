import unittest

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import MemoryFeishuClient
from agent_dev_platform.models import Project, TestResultStatus
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.store import InMemoryStore
from agent_dev_platform.workflow import LocalWorkflow, WorkflowRequest


class LocalWorkflowTests(unittest.TestCase):
    def test_runs_request_to_passed_result(self) -> None:
        store = InMemoryStore()
        feishu = MemoryFeishuClient()
        workflow = LocalWorkflow.create(
            store=store,
            feishu=feishu,
            runner_protocol=RemoteRunnerProtocol("scripts/remote"),
            planner=PlannerAgentStub(),
            tester=TesterAgentStub(),
            reviewer=ReviewerAgentStub(),
        )
        workflow.register_project(
            Project(project_id="project_1", name="Example", repo_url="git@example.com:team/app.git")
        )

        outcome = workflow.run_once(
            WorkflowRequest(
                project_id="project_1",
                title="Add integration endpoint",
                description="Needs API integration coverage",
                requester_id="user_1",
                chat_id="chat_1",
                branch="agent/task-1",
                commit_sha="abc123",
                result_status=TestResultStatus.PASSED,
                result_summary="integration passed",
            )
        )

        self.assertEqual(outcome.task.status.value, "passed")
        self.assertEqual(outcome.job.command_id, "run_integration_tests")
        self.assertEqual(outcome.result.summary, "integration passed")
        self.assertEqual(len(feishu.sent_cards), 2)


if __name__ == "__main__":
    unittest.main()

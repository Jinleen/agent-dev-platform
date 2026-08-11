from __future__ import annotations

from dataclasses import dataclass

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import FeishuClient
from agent_dev_platform.models import DevelopmentTask, Project, TestJob, TestResult, TestResultStatus
from agent_dev_platform.orchestrator import AgentOrchestrator, CreateTaskRequest
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.store import InMemoryStore


@dataclass(frozen=True)
class WorkflowRequest:
    project_id: str
    title: str
    description: str
    requester_id: str
    chat_id: str
    branch: str
    commit_sha: str
    result_status: TestResultStatus
    result_summary: str


@dataclass(frozen=True)
class WorkflowOutcome:
    task: DevelopmentTask
    job: TestJob
    result: TestResult


@dataclass
class LocalWorkflow:
    orchestrator: AgentOrchestrator

    @classmethod
    def create(
        cls,
        store: InMemoryStore,
        feishu: FeishuClient,
        runner_protocol: RemoteRunnerProtocol,
        planner: PlannerAgentStub,
        tester: TesterAgentStub,
        reviewer: ReviewerAgentStub,
    ) -> LocalWorkflow:
        return cls(
            orchestrator=AgentOrchestrator(
                store=store,
                feishu=feishu,
                runner_protocol=runner_protocol,
                planner=planner,
                tester=tester,
                reviewer=reviewer,
            )
        )

    def register_project(self, project: Project) -> Project:
        return self.orchestrator.register_project(project)

    def run_once(self, request: WorkflowRequest) -> WorkflowOutcome:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id=request.project_id,
                title=request.title,
                description=request.description,
                requester_id=request.requester_id,
                chat_id=request.chat_id,
            )
        )
        job = self.orchestrator.create_test_job(
            task_id=task.task_id,
            branch=request.branch,
            commit_sha=request.commit_sha,
        )
        result = TestResult(
            job_id=job.job_id,
            status=request.result_status,
            summary=request.result_summary,
            junit_path="test-results/junit.xml",
            report_path="test-results/report.json",
            log_path="logs/test.log",
        )
        updated = self.orchestrator.receive_test_result(result=result, chat_id=request.chat_id)
        return WorkflowOutcome(task=updated, job=job, result=result)

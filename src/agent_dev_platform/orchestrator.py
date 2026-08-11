from __future__ import annotations

from dataclasses import dataclass

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import FeishuClient
from agent_dev_platform.models import (
    DevelopmentTask,
    FeishuCard,
    Project,
    TestJob,
    TestJobStatus,
    TestResult,
)
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.store import InMemoryStore


@dataclass(frozen=True)
class CreateTaskRequest:
    project_id: str
    title: str
    description: str
    requester_id: str
    chat_id: str


@dataclass
class AgentOrchestrator:
    store: InMemoryStore
    feishu: FeishuClient
    runner_protocol: RemoteRunnerProtocol
    planner: PlannerAgentStub
    tester: TesterAgentStub
    reviewer: ReviewerAgentStub

    def register_project(self, project: Project) -> Project:
        return self.store.save_project(project)

    def create_task(self, request: CreateTaskRequest) -> DevelopmentTask:
        self.store.get_project(request.project_id)
        task = DevelopmentTask(
            project_id=request.project_id,
            title=request.title,
            description=request.description,
            requester_id=request.requester_id,
        )
        plan = self.planner.plan(task)
        task.mark_planned(plan.steps, plan.acceptance_criteria)
        self.store.save_task(task)
        self.feishu.send_card(
            FeishuCard(
                chat_id=request.chat_id,
                title="Agent task planned",
                body=self.reviewer.card_body(task),
                actions=["create_test_job"],
                metadata={"task_id": task.task_id},
            )
        )
        return task

    def create_test_job(self, task_id: str, branch: str, commit_sha: str) -> TestJob:
        task = self.store.get_task(task_id)
        project = self.store.get_project(task.project_id)
        task.mark_testing(branch=branch, commit_sha=commit_sha)
        self.store.save_task(task)
        profile = self.tester.choose_profile(task)
        job = TestJob(
            project_id=project.project_id,
            task_id=task.task_id,
            repo_url=project.repo_url,
            branch=branch,
            commit_sha=commit_sha,
            test_profile=profile,
            command_id=self.tester.command_for_profile(profile),
            timeout_seconds=1800,
            artifacts=[
                "test-results/junit.xml",
                "test-results/report.json",
                "logs/test.log",
            ],
        )
        self.runner_protocol.validate_job(job)
        return self.store.save_test_job(job)

    def mark_test_running(self, job_id: str) -> TestJob:
        job = self.store.get_test_job(job_id).with_status(TestJobStatus.RUNNING)
        return self.store.save_test_job(job)

    def receive_test_result(self, result: TestResult, chat_id: str) -> DevelopmentTask:
        job = self.store.get_test_job(result.job_id)
        result.validate()
        self.store.save_test_result(result)
        self.store.save_test_job(
            job.with_status(TestJobStatus.PASSED if result.status.value == "passed" else TestJobStatus.FAILED)
        )
        task = self.store.get_task(job.task_id)
        task.mark_result(result.status)
        self.store.save_task(task)
        self.feishu.send_card(
            FeishuCard(
                chat_id=chat_id,
                title="Remote test result",
                body=self.reviewer.card_body(task, result),
                actions=["retry_tests", "approve_next_step"] if result.status.value == "passed" else ["fix_and_retry"],
                metadata={"task_id": task.task_id, "job_id": job.job_id},
            )
        )
        return task

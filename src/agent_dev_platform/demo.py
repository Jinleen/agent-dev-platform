from __future__ import annotations

import tempfile
from pathlib import Path

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import MemoryFeishuClient
from agent_dev_platform.models import Project, TestResult, TestResultStatus
from agent_dev_platform.orchestrator import AgentOrchestrator, CreateTaskRequest
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.store import InMemoryStore


def build_demo_orchestrator() -> tuple[AgentOrchestrator, MemoryFeishuClient]:
    feishu = MemoryFeishuClient()
    orchestrator = AgentOrchestrator(
        store=InMemoryStore(),
        feishu=feishu,
        runner_protocol=RemoteRunnerProtocol("scripts/remote"),
        planner=PlannerAgentStub(),
        tester=TesterAgentStub(),
        reviewer=ReviewerAgentStub(),
    )
    orchestrator.register_project(
        Project(
            project_id="project_demo",
            name="Demo Project",
            repo_url="git@example.com:team/demo.git",
        )
    )
    return orchestrator, feishu


def run_demo() -> None:
    orchestrator, feishu = build_demo_orchestrator()
    task = orchestrator.create_task(
        CreateTaskRequest(
            project_id="project_demo",
            title="Add integration API endpoint",
            description="Create an API endpoint and validate it with integration tests.",
            requester_id="user_demo",
            chat_id="chat_demo",
        )
    )
    job = orchestrator.create_test_job(
        task_id=task.task_id,
        branch="agent/demo-task",
        commit_sha="abc123demo",
    )
    with tempfile.TemporaryDirectory(prefix="agent-dev-platform-demo-") as payload_root:
        payload_dir = Path(payload_root)
        invocation = RemoteRunnerProtocol("scripts/remote", payload_dir=payload_dir).build_invocation(
            job, str(payload_dir / "agent-dev-platform-job.json")
        )
    updated = orchestrator.receive_test_result(
        TestResult(
            job_id=job.job_id,
            status=TestResultStatus.PASSED,
            summary="integration placeholder passed",
            junit_path="test-results/junit.xml",
            report_path="test-results/report.json",
            log_path="logs/test.log",
        ),
        chat_id="chat_demo",
    )

    print(f"task_id={updated.task_id}")
    print(f"task_status={updated.status.value}")
    print(f"test_job_id={job.job_id}")
    script_display = str(Path(invocation.argv[1]).relative_to(Path.cwd())) if Path(invocation.argv[1]).is_relative_to(Path.cwd()) else invocation.argv[1]
    print(f"runner_command={' '.join((invocation.argv[0], script_display, invocation.argv[2]))}")
    print(f"feishu_cards={len(feishu.sent_cards)}")


if __name__ == "__main__":
    run_demo()

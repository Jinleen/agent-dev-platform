from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.integrations.feishu import MemoryFeishuClient
from agent_dev_platform.models import Project, TestResult, TestResultStatus
from agent_dev_platform.orchestrator import AgentOrchestrator, CreateTaskRequest
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.sqlite_store import SQLiteStore
from agent_dev_platform.store import InMemoryStore


@dataclass
class ControlService:
    orchestrator: AgentOrchestrator
    feishu: MemoryFeishuClient

    @classmethod
    def in_memory(cls, scripts_dir: str | Path) -> ControlService:
        return cls.from_store(InMemoryStore(), scripts_dir)

    @classmethod
    def sqlite(cls, db_path: str | Path, scripts_dir: str | Path) -> ControlService:
        store = SQLiteStore(db_path)
        store.initialize()
        return cls.from_store(store, scripts_dir)

    @classmethod
    def from_store(cls, store: Any, scripts_dir: str | Path) -> ControlService:
        feishu = MemoryFeishuClient()
        orchestrator = AgentOrchestrator(
            store=store,
            feishu=feishu,
            runner_protocol=RemoteRunnerProtocol(scripts_dir),
            planner=PlannerAgentStub(),
            tester=TesterAgentStub(),
            reviewer=ReviewerAgentStub(),
        )
        return cls(orchestrator=orchestrator, feishu=feishu)

    def health(self) -> dict[str, Any]:
        return {"status": "ok", "component": "control-service"}

    def register_project(self, project: Project) -> dict[str, Any]:
        return self.orchestrator.register_project(project).to_dict()

    def create_project(self, payload: dict[str, Any]) -> dict[str, Any]:
        project = Project(
            project_id=payload["project_id"],
            name=payload["name"],
            repo_url=payload["repo_url"],
            default_branch=payload.get("default_branch", "main"),
        )
        return self.register_project(project)

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id=payload["project_id"],
                title=payload["title"],
                description=payload["description"],
                requester_id=payload["requester_id"],
                chat_id=payload["chat_id"],
            )
        )
        return task.to_dict()

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self.orchestrator.store.get_task(task_id).to_dict()

    def create_test_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.orchestrator.create_test_job(
            task_id=payload["task_id"],
            branch=payload["branch"],
            commit_sha=payload["commit_sha"],
        )
        return job.to_dict()

    def receive_test_callback(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        task = self.orchestrator.receive_test_result(
            result=TestResult(
                job_id=job_id,
                status=TestResultStatus(payload["status"]),
                summary=payload["summary"],
                junit_path=payload.get("junit_path"),
                report_path=payload.get("report_path"),
                log_path=payload.get("log_path"),
                failures=payload.get("failures", []),
            ),
            chat_id=payload["chat_id"],
        )
        return task.to_dict()

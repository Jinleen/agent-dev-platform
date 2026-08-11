from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


class TaskStatus(StrEnum):
    CREATED = "created"
    PLANNED = "planned"
    TESTING = "testing"
    PASSED = "passed"
    FAILED = "failed"
    WAITING_APPROVAL = "waiting_approval"


class TestJobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    CANCELED = "canceled"


class TestResultStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"


@dataclass(frozen=True)
class Project:
    project_id: str
    name: str
    repo_url: str
    default_branch: str = "main"

    def validate(self) -> None:
        if not self.project_id:
            raise ValueError("project_id is required")
        if not self.name:
            raise ValueError("name is required")
        if not self.repo_url:
            raise ValueError("repo_url is required")

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


@dataclass
class DevelopmentTask:
    project_id: str
    title: str
    description: str
    requester_id: str
    task_id: str = field(default_factory=lambda: new_id("task"))
    status: TaskStatus = TaskStatus.CREATED
    plan: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)
    branch: str | None = None
    commit_sha: str | None = None
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)

    def mark_planned(self, plan: list[str], acceptance_criteria: list[str]) -> None:
        if not plan:
            raise ValueError("plan must not be empty")
        if not acceptance_criteria:
            raise ValueError("acceptance_criteria must not be empty")
        self.plan = plan
        self.acceptance_criteria = acceptance_criteria
        self.status = TaskStatus.PLANNED
        self.updated_at = utc_now()

    def mark_testing(self, branch: str, commit_sha: str) -> None:
        if not branch:
            raise ValueError("branch is required")
        if not commit_sha:
            raise ValueError("commit_sha is required")
        self.branch = branch
        self.commit_sha = commit_sha
        self.status = TaskStatus.TESTING
        self.updated_at = utc_now()

    def mark_result(self, status: TestResultStatus) -> None:
        self.status = TaskStatus.PASSED if status == TestResultStatus.PASSED else TaskStatus.FAILED
        self.updated_at = utc_now()

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


@dataclass(frozen=True)
class TestJob:
    project_id: str
    task_id: str
    repo_url: str
    branch: str
    commit_sha: str
    test_profile: str
    command_id: str
    timeout_seconds: int
    artifacts: list[str]
    job_id: str = field(default_factory=lambda: new_id("job"))
    status: TestJobStatus = TestJobStatus.QUEUED
    created_at: datetime = field(default_factory=utc_now)

    def validate(self) -> None:
        required = {
            "project_id": self.project_id,
            "task_id": self.task_id,
            "repo_url": self.repo_url,
            "branch": self.branch,
            "commit_sha": self.commit_sha,
            "test_profile": self.test_profile,
            "command_id": self.command_id,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError(f"missing required field(s): {', '.join(missing)}")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not self.artifacts:
            raise ValueError("artifacts must not be empty")

    def with_status(self, status: TestJobStatus) -> TestJob:
        return TestJob(
            project_id=self.project_id,
            task_id=self.task_id,
            repo_url=self.repo_url,
            branch=self.branch,
            commit_sha=self.commit_sha,
            test_profile=self.test_profile,
            command_id=self.command_id,
            timeout_seconds=self.timeout_seconds,
            artifacts=list(self.artifacts),
            job_id=self.job_id,
            status=status,
            created_at=self.created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


@dataclass(frozen=True)
class TestResult:
    job_id: str
    status: TestResultStatus
    summary: str
    junit_path: str | None = None
    report_path: str | None = None
    log_path: str | None = None
    failures: list[str] = field(default_factory=list)
    received_at: datetime = field(default_factory=utc_now)

    def validate(self) -> None:
        if not self.job_id:
            raise ValueError("job_id is required")
        if not self.summary:
            raise ValueError("summary is required")
        if self.status == TestResultStatus.PASSED and self.failures:
            raise ValueError("passed result cannot include failures")

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


@dataclass(frozen=True)
class FeishuCard:
    chat_id: str
    title: str
    body: str
    actions: list[str] = field(default_factory=list)
    metadata: dict[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.chat_id:
            raise ValueError("chat_id is required")
        if not self.title:
            raise ValueError("title is required")
        if not self.body:
            raise ValueError("body is required")

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


@dataclass(frozen=True)
class AuditLog:
    event_type: str
    entity_id: str
    payload: dict[str, Any]
    created_at: datetime = field(default_factory=utc_now)

    def to_dict(self) -> dict[str, Any]:
        return serialize_dataclass(self)


def serialize_dataclass(value: Any) -> dict[str, Any]:
    raw = asdict(value)
    return {key: serialize_value(item) for key, item in raw.items()}


def serialize_value(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {key: serialize_value(item) for key, item in value.items()}
    return value

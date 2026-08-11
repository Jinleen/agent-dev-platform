from __future__ import annotations

from dataclasses import dataclass, field
from threading import RLock

from agent_dev_platform.models import AuditLog, DevelopmentTask, Project, TestJob, TestResult


@dataclass
class InMemoryStore:
    projects: dict[str, Project] = field(default_factory=dict)
    tasks: dict[str, DevelopmentTask] = field(default_factory=dict)
    test_jobs: dict[str, TestJob] = field(default_factory=dict)
    test_results: dict[str, TestResult] = field(default_factory=dict)
    audit_logs: list[AuditLog] = field(default_factory=list)
    _lock: RLock = field(default_factory=RLock)

    def save_project(self, project: Project) -> Project:
        project.validate()
        with self._lock:
            self.projects[project.project_id] = project
            self.record("project.saved", project.project_id, project.to_dict())
        return project

    def get_project(self, project_id: str) -> Project:
        with self._lock:
            try:
                return self.projects[project_id]
            except KeyError as exc:
                raise KeyError(f"project not found: {project_id}") from exc

    def save_task(self, task: DevelopmentTask) -> DevelopmentTask:
        with self._lock:
            self.tasks[task.task_id] = task
            self.record("task.saved", task.task_id, task.to_dict())
        return task

    def get_task(self, task_id: str) -> DevelopmentTask:
        with self._lock:
            try:
                return self.tasks[task_id]
            except KeyError as exc:
                raise KeyError(f"task not found: {task_id}") from exc

    def save_test_job(self, job: TestJob) -> TestJob:
        job.validate()
        with self._lock:
            self.test_jobs[job.job_id] = job
            self.record("test_job.saved", job.job_id, job.to_dict())
        return job

    def get_test_job(self, job_id: str) -> TestJob:
        with self._lock:
            try:
                return self.test_jobs[job_id]
            except KeyError as exc:
                raise KeyError(f"test job not found: {job_id}") from exc

    def save_test_result(self, result: TestResult) -> TestResult:
        result.validate()
        with self._lock:
            self.test_results[result.job_id] = result
            self.record("test_result.saved", result.job_id, result.to_dict())
        return result

    def get_test_result(self, job_id: str) -> TestResult:
        with self._lock:
            try:
                return self.test_results[job_id]
            except KeyError as exc:
                raise KeyError(f"test result not found: {job_id}") from exc

    def record(self, event_type: str, entity_id: str, payload: dict) -> None:
        self.audit_logs.append(AuditLog(event_type=event_type, entity_id=entity_id, payload=payload))

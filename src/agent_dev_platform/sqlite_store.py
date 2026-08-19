from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import RLock
from typing import Any

from agent_dev_platform.control_plane.migrations import apply_migrations, configure_connection

from agent_dev_platform.models import (
    AuditLog,
    DevelopmentTask,
    Project,
    TaskStatus,
    TestJob,
    TestJobStatus,
    TestResult,
    TestResultStatus,
)


def parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


@dataclass
class SQLiteStore:
    db_path: str | Path
    _connection: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: RLock = field(default_factory=RLock, init=False, repr=False)

    def initialize(self) -> None:
        with self._lock:
            connection = self._connect()
            configure_connection(connection, busy_timeout_ms=5_000)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS entities (
                    kind TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (kind, entity_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            apply_migrations(connection)
            connection.commit()

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    @property
    def audit_logs(self) -> list[AuditLog]:
        rows = self._connect().execute(
            "SELECT event_type, entity_id, payload, created_at FROM audit_logs ORDER BY id"
        )
        return [
            AuditLog(
                event_type=row["event_type"],
                entity_id=row["entity_id"],
                payload=json.loads(row["payload"]),
                created_at=parse_datetime(row["created_at"]),
            )
            for row in rows
        ]

    def save_project(self, project: Project) -> Project:
        project.validate()
        payload = project.to_dict()
        with self._lock:
            connection = self._connect()
            try:
                self._write_entity(connection, "project", project.project_id, payload)
                apply_migrations(connection, legacy_project_id=project.project_id)
                self._write_audit_log(
                    connection,
                    AuditLog(
                        event_type="project.saved",
                        entity_id=project.project_id,
                        payload=payload,
                    ),
                )
                connection.commit()
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
        return project

    def get_project(self, project_id: str) -> Project:
        data = self._load_entity("project", project_id)
        return Project(
            project_id=data["project_id"],
            name=data["name"],
            repo_url=data["repo_url"],
            default_branch=data.get("default_branch", "main"),
        )

    def save_task(self, task: DevelopmentTask) -> DevelopmentTask:
        self._save_entity("task", task.task_id, task.to_dict())
        self.record("task.saved", task.task_id, task.to_dict())
        return task

    def get_task(self, task_id: str) -> DevelopmentTask:
        data = self._load_entity("task", task_id)
        return DevelopmentTask(
            project_id=data["project_id"],
            title=data["title"],
            description=data["description"],
            requester_id=data["requester_id"],
            task_id=data["task_id"],
            status=TaskStatus(data["status"]),
            plan=list(data.get("plan", [])),
            acceptance_criteria=list(data.get("acceptance_criteria", [])),
            branch=data.get("branch"),
            commit_sha=data.get("commit_sha"),
            created_at=parse_datetime(data["created_at"]),
            updated_at=parse_datetime(data["updated_at"]),
        )

    def save_test_job(self, job: TestJob) -> TestJob:
        job.validate()
        self._save_entity("test_job", job.job_id, job.to_dict())
        self.record("test_job.saved", job.job_id, job.to_dict())
        return job

    def get_test_job(self, job_id: str) -> TestJob:
        data = self._load_entity("test_job", job_id)
        return TestJob(
            project_id=data["project_id"],
            task_id=data["task_id"],
            repo_url=data["repo_url"],
            branch=data["branch"],
            commit_sha=data["commit_sha"],
            test_profile=data["test_profile"],
            command_id=data["command_id"],
            timeout_seconds=int(data["timeout_seconds"]),
            artifacts=list(data["artifacts"]),
            job_id=data["job_id"],
            status=TestJobStatus(data["status"]),
            created_at=parse_datetime(data["created_at"]),
        )

    def save_test_result(self, result: TestResult) -> TestResult:
        result.validate()
        self._save_entity("test_result", result.job_id, result.to_dict())
        self.record("test_result.saved", result.job_id, result.to_dict())
        return result

    def get_test_result(self, job_id: str) -> TestResult:
        data = self._load_entity("test_result", job_id)
        return TestResult(
            job_id=data["job_id"],
            status=TestResultStatus(data["status"]),
            summary=data["summary"],
            junit_path=data.get("junit_path"),
            report_path=data.get("report_path"),
            log_path=data.get("log_path"),
            failures=list(data.get("failures", [])),
            received_at=parse_datetime(data["received_at"]),
        )

    def record(self, event_type: str, entity_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            log = AuditLog(event_type=event_type, entity_id=entity_id, payload=payload)
            connection = self._connect()
            self._write_audit_log(connection, log)
            connection.commit()

    def _save_entity(self, kind: str, entity_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            connection = self._connect()
            self._write_entity(connection, kind, entity_id, payload)
            connection.commit()

    @staticmethod
    def _write_entity(
        connection: sqlite3.Connection,
        kind: str,
        entity_id: str,
        payload: dict[str, Any],
    ) -> None:
        connection.execute(
            """
            INSERT INTO entities (kind, entity_id, payload)
            VALUES (?, ?, ?)
            ON CONFLICT(kind, entity_id) DO UPDATE SET payload = excluded.payload
            """,
            (kind, entity_id, json.dumps(payload, sort_keys=True)),
        )

    @staticmethod
    def _write_audit_log(connection: sqlite3.Connection, log: AuditLog) -> None:
        connection.execute(
            "INSERT INTO audit_logs (event_type, entity_id, payload, created_at) VALUES (?, ?, ?, ?)",
            (
                log.event_type,
                log.entity_id,
                json.dumps(log.payload, sort_keys=True),
                log.created_at.isoformat(),
            ),
        )

    def _load_entity(self, kind: str, entity_id: str) -> dict[str, Any]:
        row = self._connect().execute(
            "SELECT payload FROM entities WHERE kind = ? AND entity_id = ?",
            (kind, entity_id),
        ).fetchone()
        if row is None:
            raise KeyError(f"{kind} not found: {entity_id}")
        return json.loads(row["payload"])

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
            self._connection.row_factory = sqlite3.Row
        return self._connection

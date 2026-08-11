from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from agent_dev_platform.models import TestJob


ALLOWED_COMMANDS: dict[str, str] = {
    "run_unit_tests": "run_unit_tests.sh",
    "run_integration_tests": "run_integration_tests.sh",
    "run_e2e_tests": "run_e2e_tests.sh",
    "build_image": "build_image.sh",
    "deploy_test_env": "deploy_test_env.sh",
    "cleanup_workspace": "cleanup_workspace.sh",
}


class RemoteRunnerError(ValueError):
    pass


@dataclass(frozen=True)
class RunnerInvocation:
    argv: list[str]
    payload_json: str


class RemoteRunnerProtocol:
    def __init__(self, scripts_dir: str | Path, max_timeout_seconds: int = 3600) -> None:
        self.scripts_dir = Path(scripts_dir)
        self.max_timeout_seconds = max_timeout_seconds

    def validate_job(self, job: TestJob) -> None:
        try:
            job.validate()
        except ValueError as exc:
            raise RemoteRunnerError(str(exc)) from exc
        if job.command_id not in ALLOWED_COMMANDS:
            raise RemoteRunnerError(f"command_id is not allowed: {job.command_id}")
        if job.timeout_seconds > self.max_timeout_seconds:
            raise RemoteRunnerError(
                f"timeout_seconds exceeds maximum {self.max_timeout_seconds}: {job.timeout_seconds}"
            )

    def build_invocation(self, job: TestJob, payload_path: str) -> RunnerInvocation:
        self.validate_job(job)
        script = self.scripts_dir / ALLOWED_COMMANDS[job.command_id]
        argv = ["/bin/bash", str(script), payload_path]
        payload_json = json.dumps(job.to_dict(), sort_keys=True, indent=2)
        return RunnerInvocation(argv=argv, payload_json=payload_json)

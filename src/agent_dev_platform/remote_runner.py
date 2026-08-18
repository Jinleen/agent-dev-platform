from __future__ import annotations

import json
import os
import stat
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
    def __init__(self, scripts_dir: str | Path, max_timeout_seconds: int = 3600, *, payload_dir: str | Path | None = None) -> None:
        self._scripts_dir_input = Path(scripts_dir).expanduser()
        self.scripts_dir = self._scripts_dir_input.resolve(strict=False)
        self._payload_dir_input = Path(payload_dir).expanduser() if payload_dir is not None else self.scripts_dir / ".payloads"
        self.payload_dir = self._payload_dir_input.resolve(strict=False)
        self.max_timeout_seconds = max_timeout_seconds

    @staticmethod
    def _validate_owned_directory(path: Path, label: str) -> Path:
        if path.is_symlink() or not path.exists() or not path.is_dir():
            raise RemoteRunnerError(f"{label} must be an existing regular directory")
        stat_result = path.stat()
        if stat_result.st_uid != os.getuid() or stat_result.st_mode & 0o022:
            raise RemoteRunnerError(f"{label} must be current-user-owned and not group/world writable")
        return path.resolve()

    @staticmethod
    def _validate_script(path: Path, scripts_dir: Path) -> Path:
        if path.is_symlink():
            raise RemoteRunnerError("script must not be a symlink")
        if not path.exists() or not path.is_file():
            raise RemoteRunnerError("whitelisted script is missing")
        resolved = path.resolve()
        if not resolved.is_relative_to(scripts_dir):
            raise RemoteRunnerError("script must remain inside scripts directory")
        mode = resolved.stat()
        if mode.st_uid != os.getuid() or mode.st_mode & 0o022:
            raise RemoteRunnerError("script must be current-user-owned and not group/world writable")
        if not stat.S_ISREG(mode.st_mode):
            raise RemoteRunnerError("script must be a regular file")
        return resolved

    def _validate_payload_path(self, payload_path: str | Path) -> Path:
        raw = Path(payload_path).expanduser()
        if raw.is_symlink():
            raise RemoteRunnerError("payload path must not be a symlink")
        candidate = raw.resolve(strict=False)
        payload_dir = self._validate_owned_directory(self.payload_dir, "payload directory")
        if not candidate.is_relative_to(payload_dir):
            raise RemoteRunnerError("payload path must remain inside payload directory")
        if candidate.exists():
            if not candidate.is_file() or candidate.is_symlink():
                raise RemoteRunnerError("payload must be a regular non-symlink file")
            mode = candidate.stat()
            if mode.st_uid != os.getuid() or mode.st_mode & 0o022:
                raise RemoteRunnerError("payload must be current-user-owned and not group/world writable")
        elif not candidate.parent.exists() or candidate.parent.is_symlink():
            raise RemoteRunnerError("payload parent directory is invalid")
        return candidate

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
        scripts_dir = self._validate_owned_directory(self._scripts_dir_input, "scripts directory")
        script = self._validate_script(self._scripts_dir_input / ALLOWED_COMMANDS[job.command_id], scripts_dir)
        payload = self._validate_payload_path(payload_path)
        argv = ["/bin/bash", str(script), str(payload)]
        payload_json = json.dumps(job.to_dict(), sort_keys=True, indent=2)
        return RunnerInvocation(argv=argv, payload_json=payload_json)

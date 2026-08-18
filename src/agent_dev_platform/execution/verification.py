"""受控构建、测试、审查和完成前验证流水线。"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from agent_dev_platform.control_plane.models import Artifact, IntegrationResult, IntegrationStatus, TaskContract
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.remote_runner import ALLOWED_COMMANDS


@dataclass(frozen=True)
class ReviewGate:
    findings: tuple[tuple[str, str], ...] = ()

    @property
    def passed(self) -> bool:
        return not any(level in {"P0", "P1"} for level, _ in self.findings)


@dataclass(frozen=True)
class VerificationRequest:
    checkout_path: Path
    command_ids: tuple[str, ...]
    review: ReviewGate = ReviewGate()
    completion_checks: tuple[str, ...] = ()
    timeout_seconds: int = 900
    integration: IntegrationResult | None = None
    contract: TaskContract | None = None
    allowed_checkout_root: Path | None = None
    checkout_id: str | None = None


@dataclass(frozen=True)
class VerificationResult:
    passed: bool
    evidence: Artifact
    blockers: tuple[str, ...] = ()


class VerificationPipeline:
    SAFE_COMMANDS = frozenset({"run_unit_tests", "run_integration_tests", "run_e2e_tests"})
    COMPLETION_CHECKS = frozenset({"checkout-present", "commands-passed", "handoff-bound"})

    def __init__(self, scripts_dir: str | Path, artifacts: ArtifactStore) -> None:
        self.scripts_dir = Path(scripts_dir).resolve(strict=False)
        self.artifacts = artifacts

    def run(self, request: VerificationRequest) -> VerificationResult:
        if request.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        checkout = request.checkout_path.expanduser().resolve(strict=False)
        if not checkout.is_dir() or checkout.is_symlink():
            raise ValueError("checkout_path must be a directory")
        if request.allowed_checkout_root is not None:
            root = request.allowed_checkout_root.expanduser().resolve(strict=False)
            if not checkout.is_relative_to(root):
                raise ValueError("checkout_path is outside the authorized root")
        if not self.scripts_dir.is_dir() or self.scripts_dir.is_symlink():
            raise ValueError("verification scripts directory is unavailable")
        scripts_stat = self.scripts_dir.stat()
        if scripts_stat.st_uid != os.getuid() or scripts_stat.st_mode & 0o022:
            raise ValueError("verification scripts directory must be current-user-owned and not group/world writable")
        if not request.command_ids:
            raise ValueError("verification requires at least one command")
        if request.integration is not None:
            if request.integration.status not in {IntegrationStatus.APPLIED, IntegrationStatus.AWAITING_APPROVAL}:
                raise ValueError("integration result is not verifiable")
            if request.contract is None or request.integration.source_contract_id != request.contract.contract_id:
                raise ValueError("verification integration is not bound to task contract")
            if request.integration.checkout_id and request.checkout_id != request.integration.checkout_id:
                raise ValueError("verification checkout does not match integration result")
        unknown_checks = set(request.completion_checks) - self.COMPLETION_CHECKS
        if unknown_checks:
            raise ValueError(f"completion check is not allowlisted: {sorted(unknown_checks)!r}")
        records: list[dict[str, object]] = []
        blockers: list[str] = []
        for command_id in request.command_ids:
            if command_id not in self.SAFE_COMMANDS:
                raise ValueError(f"verification command is not allowlisted: {command_id}")
            raw_script = self.scripts_dir / ALLOWED_COMMANDS[command_id]
            if raw_script.is_symlink():
                raise ValueError(f"verification script must not be a symlink: {command_id}")
            script = raw_script.resolve(strict=False)
            if not script.is_file() or not script.is_relative_to(self.scripts_dir):
                raise ValueError(f"verification script is unavailable: {command_id}")
            script_stat = script.stat()
            if script_stat.st_uid != os.getuid() or script_stat.st_mode & 0o022 or not stat.S_ISREG(script_stat.st_mode):
                raise ValueError(f"verification script must not be group/world writable: {command_id}")
            try:
                completed = subprocess.Popen(
                    ["/bin/bash", str(script), str(checkout)], cwd=checkout,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                try:
                    stdout, stderr = completed.communicate(timeout=request.timeout_seconds)
                    returncode = completed.returncode
                except subprocess.TimeoutExpired as exc:
                    os.killpg(completed.pid, signal.SIGTERM)
                    try:
                        stdout, stderr = completed.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(completed.pid, signal.SIGKILL)
                        stdout, stderr = completed.communicate()
                    returncode = None
                    stderr = f"timeout\n{stderr or ''}"
                record = {"command_id": command_id, "returncode": returncode, "stdout": (stdout or "")[-20000:], "stderr": (stderr or "")[-20000:]}
            except subprocess.TimeoutExpired as exc:
                record = {"command_id": command_id, "returncode": None, "stdout": str(exc.stdout or "")[-20000:], "stderr": "timeout"}
            records.append(record)
            if record["returncode"] != 0:
                blockers.append("command_failed")
        if not request.review.passed:
            blockers.append("review_gate")
        if not request.completion_checks:
            blockers.append("missing_completion_checks")
        check_records = self._run_completion_checks(request, checkout, records)
        blockers.extend(item["blocker"] for item in check_records if item.get("blocker"))
        payload = {"commands": records, "review": list(request.review.findings), "completion_checks": check_records, "blockers": sorted(set(blockers))}
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=json.dumps(payload, sort_keys=True).encode("utf-8"),
            metadata={"passed": not blockers, "blockers": tuple(sorted(set(blockers)))},
        )
        return VerificationResult(passed=not blockers, evidence=evidence, blockers=tuple(sorted(set(blockers))))

    @staticmethod
    def _run_completion_checks(request: VerificationRequest, checkout: Path, records: Sequence[dict[str, object]]) -> list[dict[str, object]]:
        checks: list[dict[str, object]] = []
        for check in request.completion_checks:
            passed = False
            if check == "checkout-present":
                passed = checkout.is_dir() and not checkout.is_symlink()
            elif check == "commands-passed":
                passed = bool(records) and all(record.get("returncode") == 0 for record in records)
            elif check == "handoff-bound":
                passed = request.integration is not None and request.contract is not None and request.integration.source_contract_id == request.contract.contract_id
            checks.append({"check": check, "passed": passed, **({"blocker": f"completion_check:{check}"} if not passed else {})})
        return checks


__all__ = ["ReviewGate", "VerificationPipeline", "VerificationRequest", "VerificationResult"]

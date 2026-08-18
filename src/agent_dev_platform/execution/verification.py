"""受控构建、测试、审查和完成前验证流水线。"""

from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from agent_dev_platform.control_plane.models import Artifact, IntegrationResult, IntegrationStatus, TaskContract
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.remote_runner import ALLOWED_COMMANDS


class _BoundedTextTail:
    """Drain one text pipe while retaining only its final characters."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._chunks: list[str] = []
        self._length = 0
        self.error: BaseException | None = None

    def drain(self, stream) -> None:
        try:
            while True:
                chunk = stream.read(8192)
                if not chunk:
                    break
                self._chunks.append(chunk)
                self._length += len(chunk)
                excess = self._length - self.limit
                while excess > 0 and self._chunks:
                    first = self._chunks[0]
                    if len(first) <= excess:
                        self._chunks.pop(0)
                        self._length -= len(first)
                        excess -= len(first)
                    else:
                        self._chunks[0] = first[excess:]
                        self._length -= excess
                        excess = 0
        except BaseException as exc:
            self.error = exc
        finally:
            stream.close()

    def value(self) -> str:
        if self.error is not None:
            raise self.error
        return "".join(self._chunks)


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


def verification_evidence_binding(
    integration: IntegrationResult,
    contract: TaskContract,
    *,
    checkout_id: str | None,
) -> dict[str, object]:
    """Return the canonical identity binding for verification evidence."""
    return {
        "integration_result_id": integration.integration_result_id,
        "repository_id": integration.repository_id,
        "checkout_id": checkout_id or integration.checkout_id,
        "tree_hash": integration.tree_hash,
        "source_contract_id": contract.contract_id,
        "source_attempt_id": integration.source_attempt_id,
        "contract_revision": contract.revision,
        "base_sha": integration.base_sha,
    }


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
        blockers = list(self._checkout_state_blockers(request, checkout))
        command_ids = () if blockers else request.command_ids
        for command_id in command_ids:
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
                assert completed.stdout is not None and completed.stderr is not None
                stdout_tail = _BoundedTextTail(20_000)
                stderr_tail = _BoundedTextTail(20_000)
                drain_threads = (
                    threading.Thread(
                        target=stdout_tail.drain,
                        args=(completed.stdout,),
                        daemon=True,
                    ),
                    threading.Thread(
                        target=stderr_tail.drain,
                        args=(completed.stderr,),
                        daemon=True,
                    ),
                )
                for thread in drain_threads:
                    thread.start()
                timed_out = False
                try:
                    completed.wait(timeout=request.timeout_seconds)
                    returncode = completed.returncode
                except subprocess.TimeoutExpired:
                    timed_out = True
                    try:
                        os.killpg(completed.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        completed.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(completed.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        completed.wait()
                    returncode = None
                for thread in drain_threads:
                    thread.join()
                stdout = stdout_tail.value()
                stderr = stderr_tail.value()
                if timed_out:
                    stderr = ("timeout\n" + stderr)[-20_000:]
                record = {
                    "command_id": command_id,
                    "returncode": returncode,
                    "stdout": stdout,
                    "stderr": stderr,
                }
            except OSError:
                raise
            records.append(record)
            if record["returncode"] != 0:
                blockers.append("command_failed")
            blockers.extend(self._checkout_state_blockers(request, checkout))
            if any(blocker.startswith("checkout_") for blocker in blockers):
                break
        if not request.review.passed:
            blockers.append("review_gate")
        if not request.completion_checks:
            blockers.append("missing_completion_checks")
        check_records = self._run_completion_checks(request, checkout, records)
        blockers.extend(item["blocker"] for item in check_records if item.get("blocker"))
        binding: dict[str, object] = {}
        if request.integration is not None and request.contract is not None:
            binding = verification_evidence_binding(
                request.integration,
                request.contract,
                checkout_id=request.checkout_id,
            )
        unique_blockers = tuple(sorted(set(blockers)))
        payload = {
            "schema_version": "verification-report/v1",
            "commands": records,
            "review": list(request.review.findings),
            "completion_checks": check_records,
            "blockers": unique_blockers,
            "binding": binding,
        }
        evidence = self.artifacts.put_bytes(
            kind="verification-report", content=json.dumps(payload, sort_keys=True).encode("utf-8"),
            metadata={
                "passed": not blockers,
                "blockers": unique_blockers,
                **binding,
            },
        )
        return VerificationResult(
            passed=not blockers,
            evidence=evidence,
            blockers=unique_blockers,
        )

    @staticmethod
    def _checkout_state_blockers(
        request: VerificationRequest,
        checkout: Path,
    ) -> tuple[str, ...]:
        if request.integration is None:
            return ()
        try:
            tree = subprocess.run(
                ["git", "-C", str(checkout), "write-tree"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if tree.returncode != 0 or not tree.stdout.strip():
                return ("checkout_tree_unavailable",)
            blockers: list[str] = []
            if tree.stdout.strip() != request.integration.tree_hash:
                blockers.append("checkout_tree_mismatch")
            tracked = subprocess.run(
                ["git", "-C", str(checkout), "diff", "--quiet", "--"],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if tracked.returncode == 1:
                blockers.append("checkout_worktree_dirty")
            elif tracked.returncode != 0:
                blockers.append("checkout_tree_unavailable")
            untracked = subprocess.run(
                [
                    "git", "-C", str(checkout), "ls-files", "--others",
                    "--exclude-standard", "-z",
                ],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if untracked.returncode != 0:
                blockers.append("checkout_tree_unavailable")
            elif untracked.stdout:
                blockers.append("checkout_worktree_dirty")
            return tuple(dict.fromkeys(blockers))
        except (OSError, subprocess.SubprocessError):
            return ("checkout_tree_unavailable",)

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


__all__ = [
    "ReviewGate",
    "VerificationPipeline",
    "VerificationRequest",
    "VerificationResult",
    "verification_evidence_binding",
]

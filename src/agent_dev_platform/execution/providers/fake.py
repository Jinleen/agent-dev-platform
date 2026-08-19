"""Deterministic provider used by scheduler and integration tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from agent_dev_platform.control_plane.models import Artifact, Decision, Handoff, HandoffStatus
from agent_dev_platform.execution.artifacts import ArtifactStore
from .base import (
    ProviderCapabilities, ProviderEvent, ProviderEventType, ProviderHandle,
    ProviderResult, ProviderResultStatus, WorkerRequest,
)


@dataclass(frozen=True)
class FakeWorkerScenario:
    status: ProviderResultStatus
    patch: bytes = b""
    reason: str | None = None

    @classmethod
    def success(cls, *, patch: bytes) -> "FakeWorkerScenario":
        return cls(ProviderResultStatus.COMPLETED, patch=patch)

    @classmethod
    def failure(cls, reason: str = "fake worker failed") -> "FakeWorkerScenario":
        return cls(ProviderResultStatus.FAILED, reason=reason)

    @classmethod
    def timeout(cls) -> "FakeWorkerScenario":
        return cls(ProviderResultStatus.TIMED_OUT, reason="fake worker timed out")

    @classmethod
    def crash(cls) -> "FakeWorkerScenario":
        return cls(ProviderResultStatus.FAILED, reason="fake worker crashed")


@dataclass
class _FakeRun:
    request: WorkerRequest
    scenario: FakeWorkerScenario
    events: list[ProviderEvent]
    interrupted: bool = False
    reconciled: bool = False
    result: ProviderResult | None = None


class FakeWorkerProvider:
    def __init__(self, *, scenarios: Mapping[str, FakeWorkerScenario], artifact_store: ArtifactStore | None = None) -> None:
        self.scenarios = dict(scenarios)
        self.artifact_store = artifact_store
        self._runs: dict[str, _FakeRun] = {}
        self._fencing_token = 0

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="fake",
            methods=("start", "interrupt", "stop", "reconcile"),
            supports_resume=True,
            supports_output_schema=True,
            supports_instruction_sources=True,
        )

    def start(self, request: WorkerRequest) -> ProviderHandle:
        request.validate()
        if request.attempt_id in self._runs:
            raise ValueError("fake attempt is already started")
        if self._fencing_token and request.fencing_token < self._fencing_token:
            raise PermissionError("worker request fencing token is stale")
        self._fencing_token = request.fencing_token
        scenario = self.scenarios.get(request.attempt_id, FakeWorkerScenario.failure("no fake scenario configured"))
        run = _FakeRun(request=request, scenario=scenario, events=[ProviderEvent(request.attempt_id, ProviderEventType.STARTED)])
        self._runs[request.attempt_id] = run
        return ProviderHandle(request.attempt_id, "fake", request.attempt_id, request.fencing_token, {"base_sha": request.base_sha})

    def events(self, handle: ProviderHandle) -> tuple[ProviderEvent, ...]:
        run = self._get(handle)
        return tuple(run.events)

    def reconcile(self, handle: ProviderHandle) -> ProviderResult:
        run = self._get(handle)
        if run.request.fencing_token < self._fencing_token:
            raise PermissionError("worker handle fencing token is stale")
        if run.reconciled:
            assert run.result is not None
            return run.result
        run.reconciled = True
        status = ProviderResultStatus.INTERRUPTED if run.interrupted else run.scenario.status
        artifacts: tuple[Artifact, ...] = ()
        handoff = None
        if status is ProviderResultStatus.COMPLETED:
            if self.artifact_store is not None:
                artifact = self.artifact_store.put_bytes(
                    kind="patch", content=run.scenario.patch,
                    producer_attempt_id=run.request.attempt_id, base_sha=run.request.base_sha,
                    fencing_token=run.request.fencing_token,
                )
            else:
                import hashlib
                digest = hashlib.sha256(run.scenario.patch).hexdigest()
                artifact = Artifact(
                    kind="patch", hash=digest, uri=f"artifact://sha256/{digest}",
                    size_bytes=len(run.scenario.patch), producer_attempt_id=run.request.attempt_id,
                    base_sha=run.request.base_sha,
                )
            artifacts = (artifact,)
            handoff = Handoff(
                attempt_id=run.request.attempt_id,
                base_sha=run.request.base_sha,
                verification_summary="fake provider output accepted",
                artifacts=artifacts,
                decisions=(Decision(kind="provider", outcome="fake"),),
                risks=(), incomplete_items=(),
            ).transition(HandoffStatus.READY_FOR_INTEGRATION)
            run.events.extend([
                ProviderEvent(run.request.attempt_id, ProviderEventType.OUTPUT_ACCEPTED, {"artifact_count": 1}),
                ProviderEvent(run.request.attempt_id, ProviderEventType.COMPLETED),
            ])
        else:
            event_type = ProviderEventType.INTERRUPTED if status is ProviderResultStatus.INTERRUPTED else ProviderEventType.TIMED_OUT if status is ProviderResultStatus.TIMED_OUT else ProviderEventType.FAILED
            run.events.append(ProviderEvent(run.request.attempt_id, event_type, {"reason": run.scenario.reason or event_type.value}))
        run.result = ProviderResult(status, run.request.attempt_id, artifacts, handoff, run.scenario.reason, tuple(run.events))
        return run.result

    def resume(self, request: WorkerRequest, handle: ProviderHandle | None = None) -> ProviderHandle:
        """Resume a known fake attempt without replaying a completed result."""

        request.validate()
        if handle is not None:
            run = self._get(handle)
            if run.request.attempt_id != request.attempt_id or run.request.fencing_token != request.fencing_token:
                raise PermissionError("resume request does not match worker handle")
            return handle
        run = self._runs.get(request.attempt_id)
        if run is None:
            return self.start(request)
        if run.request.fencing_token != request.fencing_token:
            raise PermissionError("resume request fencing token is stale")
        return ProviderHandle(request.attempt_id, "fake", request.attempt_id, request.fencing_token, {"base_sha": request.base_sha})

    def interrupt(self, handle: ProviderHandle) -> None:
        run = self._get(handle)
        if run.reconciled:
            return
        run.interrupted = True

    def stop(self, handle: ProviderHandle) -> None:
        self.interrupt(handle)

    def fence(self, fencing_token: int) -> None:
        if fencing_token < self._fencing_token:
            raise ValueError("fencing token cannot move backwards")
        self._fencing_token = fencing_token

    def _get(self, handle: ProviderHandle) -> _FakeRun:
        run = self._runs.get(handle.opaque_id)
        if run is None or run.request.attempt_id != handle.attempt_id:
            raise KeyError(handle.opaque_id)
        if handle.fencing_token < self._fencing_token:
            raise PermissionError("worker handle fencing token is stale")
        return run

    @staticmethod
    def _result(run: _FakeRun) -> ProviderResult:
        if run.result is None:
            raise RuntimeError("fake run has not been reconciled")
        return run.result


__all__ = ["FakeWorkerProvider", "FakeWorkerScenario"]

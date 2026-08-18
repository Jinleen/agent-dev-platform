"""Restricted Codex App Server provider with an injectable JSON-RPC transport."""

from __future__ import annotations

import hashlib
import json
import math
import os
import signal
import selectors
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from agent_dev_platform.control_plane.models import Artifact, Decision, Handoff, HandoffStatus
from agent_dev_platform.workspace.artifacts import ArtifactStore
from .base import (
    ProviderCapabilities,
    ProviderEvent,
    ProviderEventType,
    ProviderHandle,
    ProviderResult,
    ProviderResultStatus,
    ProviderStartDisposition,
    ProviderStartError,
    ProviderStartPhase,
    WorkerRequest,
)


class JsonRpcProtocolError(RuntimeError):
    """The stable App Server contract was not satisfied."""


def _json_default(value: Any) -> Any:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (tuple, set, frozenset)):
        return list(value)
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


class CodexTransport:
    def request(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        return None


class TransportSetupError(RuntimeError):
    """Transport construction failed after cleanup was attempted."""

    def __init__(
        self,
        message: str,
        *,
        transport: CodexTransport,
        cleanup_confirmed: bool,
    ) -> None:
        super().__init__(message)
        self.transport = transport
        self.cleanup_confirmed = cleanup_confirmed


class SubprocessCodexTransport(CodexTransport):
    """Bounded JSONL transport for one ``codex app-server --stdio`` child.

    The transport deliberately exposes only request/response JSON-RPC.  It
    never forwards arbitrary shell commands and does not persist raw protocol
    lines.  Each instance owns exactly one process and can therefore be
    fenced and reaped independently by the Provider.
    """

    def __init__(
        self,
        executable: str = "codex",
        *,
        timeout_seconds: float = 120.0,
        max_line_bytes: int = 1024 * 1024,
        max_buffer_bytes: int = 2 * 1024 * 1024,
        max_pending_notifications: int = 4096,
        max_pending_notification_bytes: int = 8 * 1024 * 1024,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        if (
            not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be positive")
        if max_line_bytes <= 0 or max_buffer_bytes < max_line_bytes:
            raise ValueError("max_buffer_bytes must be at least max_line_bytes")
        if max_pending_notifications <= 0 or max_pending_notification_bytes <= 0:
            raise ValueError("pending notification limits must be positive")
        self.executable = executable
        self.timeout_seconds = float(timeout_seconds)
        self.max_line_bytes = int(max_line_bytes)
        self.max_buffer_bytes = int(max_buffer_bytes)
        self.max_pending_notifications = int(max_pending_notifications)
        self.max_pending_notification_bytes = int(max_pending_notification_bytes)
        safe_environment = {"PATH": os.environ.get("PATH", "")}
        if environment is not None:
            for key, value in environment.items():
                lowered = key.lower()
                if any(secret in lowered for secret in ("token", "password", "secret", "api_key")):
                    raise ValueError("worker environment cannot contain secret-like keys")
                safe_environment[key] = value
        self.process = subprocess.Popen(
            [executable, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=safe_environment,
            start_new_session=True,
            text=False,
            bufsize=0,
        )
        self.pid = self.process.pid
        self.pid_start_time = self._read_pid_start_time(self.pid)
        self._next_id = 1
        self._closed = False
        self._selector: selectors.BaseSelector | None = None
        try:
            self._selector = selectors.DefaultSelector()
            assert self.process.stdout is not None
            self._selector.register(self.process.stdout, selectors.EVENT_READ)
        except Exception as setup_exc:
            # Report cleanup outcome explicitly: provider startup may only
            # retry after a spawned child is proven gone.
            try:
                self.close()
            except Exception as cleanup_exc:
                raise TransportSetupError(
                    f"{setup_exc}; transport cleanup failed: {cleanup_exc}",
                    transport=self,
                    cleanup_confirmed=False,
                ) from setup_exc
            raise TransportSetupError(
                str(setup_exc), transport=self, cleanup_confirmed=True,
            ) from setup_exc
        self._pending_notifications: list[Mapping[str, Any]] = []
        self._pending_notification_bytes = 0
        # Keep bytes until a complete line is available. Decoding each read
        # chunk independently would turn a split UTF-8 sequence into U+FFFD
        # and could make a valid protocol message unverifiable.
        self._read_buffer = b""

    @staticmethod
    def _read_pid_start_time(pid: int) -> str | None:
        """Return Linux process start-time identity, never a reusable PID alone."""
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        except (OSError, ValueError):
            return None
        closing = raw.rfind(")")
        if closing < 0:
            return None
        fields = raw[closing + 2 :].split()
        return fields[19] if len(fields) > 19 and fields[19].isdigit() else None

    def request(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        if self._closed or self.process.poll() is not None:
            raise JsonRpcProtocolError("Codex App Server transport is closed")
        assert self.process.stdin is not None
        request_id = self._next_id
        self._next_id += 1
        # ``turn/completed`` is a server notification in the v2 protocol, not
        # a client request.  Keep it behind the stable request API so the
        # provider can reconcile both injected transports and a real process.
        if method == "turn/completed":
            return self._wait_for_turn_completed(params)
        payload = {"method": method, "id": request_id, "params": dict(params)}
        try:
            self.process.stdin.write((json.dumps(payload, separators=(",", ":"), default=_json_default) + "\n").encode("utf-8"))
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise JsonRpcProtocolError("Codex App Server stdin disconnected") from exc
        deadline = time.monotonic() + self.timeout_seconds
        while time.monotonic() < deadline:
            responses = self._read_json_lines(deadline)
            for index, response in enumerate(responses):
                if "method" in response:
                    self._queue_notification(response)
                    continue
                if response.get("id") != request_id:
                    continue
                if "error" in response:
                    raise JsonRpcProtocolError(str(response["error"]))
                result = response.get("result")
                if not isinstance(result, Mapping):
                    raise JsonRpcProtocolError(f"Codex response for {method} omitted object result")
                for candidate in responses[index + 1:]:
                    if "method" in candidate:
                        self._queue_notification(candidate)
                return result
        raise JsonRpcProtocolError(f"Codex App Server request timed out: {method}")

    def _wait_for_turn_completed(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        deadline = time.monotonic() + self.timeout_seconds
        expected_thread = str(params.get("threadId", ""))
        expected_turn = str(params.get("turnId", ""))
        while time.monotonic() < deadline:
            pending = tuple(self._pending_notifications)
            self._pending_notifications.clear()
            self._pending_notification_bytes = 0
            for message in pending:
                completed = self._match_turn_completed(message, expected_thread, expected_turn)
                if completed is not None:
                    return completed
            for message in self._read_json_lines(deadline):
                if "method" in message:
                    completed = self._match_turn_completed(message, expected_thread, expected_turn)
                    if completed is not None:
                        return completed
        raise JsonRpcProtocolError("Codex App Server turn/completed notification timed out")

    def _read_json_lines(self, deadline: float) -> list[Mapping[str, Any]]:
        ready = self._selector.select(timeout=max(0.0, deadline - time.monotonic()))
        if not ready:
            return []
        chunk = os.read(self.process.stdout.fileno(), 65536)  # type: ignore[union-attr]
        if not chunk:
            raise JsonRpcProtocolError("Codex App Server stdout reached EOF")
        return self._parse_json_lines(chunk)

    def _parse_json_lines(self, chunk: bytes) -> list[Mapping[str, Any]]:
        """Append one stdout chunk and decode only complete, bounded lines."""
        self._read_buffer += chunk
        raw_lines = self._read_buffer.split(b"\n")
        self._read_buffer = raw_lines.pop() or b""
        if len(self._read_buffer) > self.max_line_bytes:
            raise JsonRpcProtocolError("Codex App Server JSONL line exceeded safety limit")
        # Complete lines are consumed in this call, so only the incomplete
        # tail counts toward the retained-buffer budget. This keeps small,
        # intentionally configured buffers compatible with a larger OS read
        # chunk when that chunk contains several complete messages.
        if len(self._read_buffer) > self.max_buffer_bytes:
            raise JsonRpcProtocolError("Codex App Server JSONL buffer exceeded safety limit")
        messages: list[Mapping[str, Any]] = []
        for raw_line in raw_lines:
            if len(raw_line) > self.max_line_bytes:
                raise JsonRpcProtocolError("Codex App Server JSONL line exceeded safety limit")
            if not raw_line:
                continue
            try:
                line = raw_line.decode("utf-8")
                message = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise JsonRpcProtocolError("Codex App Server emitted invalid JSONL") from exc
            if not isinstance(message, Mapping):
                raise JsonRpcProtocolError("Codex App Server emitted a non-object JSONL message")
            messages.append(message)
        return messages

    def _queue_notification(self, message: Mapping[str, Any]) -> None:
        try:
            size = len(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError) as exc:
            raise JsonRpcProtocolError("Codex App Server notification is not serializable") from exc
        if len(self._pending_notifications) >= self.max_pending_notifications:
            raise JsonRpcProtocolError("Codex App Server pending notification limit exceeded")
        if self._pending_notification_bytes + size > self.max_pending_notification_bytes:
            raise JsonRpcProtocolError("Codex App Server pending notification bytes exceeded safety limit")
        self._pending_notifications.append(message)
        self._pending_notification_bytes += size

    @staticmethod
    def _match_turn_completed(message: Mapping[str, Any], expected_thread: str, expected_turn: str) -> Mapping[str, Any] | None:
        if message.get("method") != "turn/completed":
            return None
        payload = message.get("params")
        if not isinstance(payload, Mapping):
            raise JsonRpcProtocolError("turn/completed notification omitted params")
        if expected_thread and str(payload.get("threadId", "")) != expected_thread:
            return None
        turn = payload.get("turn")
        if isinstance(turn, Mapping):
            if expected_turn and str(turn.get("id", "")) != expected_turn:
                return None
            return dict(turn)
        if expected_turn and str(payload.get("turnId", "")) != expected_turn:
            return None
        return dict(payload)

    def notify(self, method: str, params: Mapping[str, Any]) -> None:
        if self._closed or self.process.poll() is not None:
            raise JsonRpcProtocolError("Codex App Server transport is closed")
        assert self.process.stdin is not None
        try:
            self.process.stdin.write((json.dumps({"method": method, "params": dict(params)}, separators=(",", ":"), default=_json_default) + "\n").encode("utf-8"))
            self.process.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            raise JsonRpcProtocolError("Codex App Server stdin disconnected") from exc

    def close(self) -> None:
        if self._closed:
            return
        if self._selector is not None:
            self._selector.close()
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.process.wait(timeout=1.0)
        if self.process.stdin is not None:
            self.process.stdin.close()
        if self.process.stdout is not None:
            self.process.stdout.close()
        self._closed = True


@dataclass
class StaticCodexTransport(CodexTransport):
    responses: Mapping[str, Mapping[str, Any]]
    calls: list[tuple[str, Mapping[str, Any]]] = field(default_factory=list)

    def request(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append((method, dict(params)))
        if method not in self.responses:
            raise JsonRpcProtocolError(f"missing fake response: {method}")
        response = self.responses[method]
        if "error" in response:
            raise JsonRpcProtocolError(str(response["error"]))
        return response


@dataclass
class _CodexRun:
    request: WorkerRequest
    transport: CodexTransport
    thread_id: str
    turn_id: str
    events: list[ProviderEvent]
    completed: Mapping[str, Any] | None = None
    result: ProviderResult | None = None
    interrupted: bool = False


class CodexAppServerProvider:
    def __init__(self, *, transport_factory: Callable[[WorkerRequest], CodexTransport], capabilities: Callable[[], bool] | ProviderCapabilities, artifact_store: ArtifactStore | None = None) -> None:
        self.transport_factory = transport_factory
        self._capability_probe = capabilities
        self.artifact_store = artifact_store
        self._runs: dict[str, _CodexRun] = {}
        self._cleanup_runs: dict[str, _CodexRun] = {}
        self._capabilities_cache: ProviderCapabilities | None = None

    def capabilities(self) -> ProviderCapabilities:
        if self._capabilities_cache is not None:
            return self._capabilities_cache
        result = self._capability_probe() if callable(self._capability_probe) else self._capability_probe
        if result is False:
            self._capabilities_cache = ProviderCapabilities(provider_name="codex-app-server")
            return self._capabilities_cache
        if result is True:
            self._capabilities_cache = ProviderCapabilities(
                provider_name="codex-app-server",
                methods=("initialize", "thread/start", "thread/resume", "turn/start", "turn/interrupt", "turn/completed"),
                supports_resume=True,
                supports_output_schema=True,
                supports_instruction_sources=True,
            )
            return self._capabilities_cache
        if isinstance(result, ProviderCapabilities):
            self._capabilities_cache = result
            return self._capabilities_cache
        supported = getattr(result, "supported", None)
        capability_flags = getattr(result, "capabilities", None)
        methods = tuple(getattr(result, "methods", ()))
        if supported is False or not isinstance(capability_flags, Mapping):
            self._capabilities_cache = ProviderCapabilities(provider_name="codex-app-server")
            return self._capabilities_cache
        self._capabilities_cache = ProviderCapabilities(
            provider_name="codex-app-server",
            methods=methods,
            supports_resume=bool(capability_flags.get("resume")),
            supports_output_schema=bool(capability_flags.get("output_schema")),
            supports_instruction_sources=bool(capability_flags.get("instruction_sources")),
            supports_interrupt=bool(capability_flags.get("turn_interrupt")),
        )
        return self._capabilities_cache

    def start(self, request: WorkerRequest) -> ProviderHandle:
        try:
            request.validate()
        except Exception as exc:
            raise ProviderStartError(
                str(exc),
                phase=ProviderStartPhase.REQUEST_VALIDATION,
                disposition=ProviderStartDisposition.NO_WORKER_SIDE_EFFECT,
            ) from exc
        existing = self._runs.get(request.attempt_id) or self._cleanup_runs.get(request.attempt_id)
        if existing is not None:
            pending_cleanup = request.attempt_id in self._cleanup_runs
            raise ProviderStartError(
                "Codex attempt cleanup is pending" if pending_cleanup else "Codex attempt is already started",
                phase=ProviderStartPhase.OWNERSHIP,
                disposition=ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
                cleanup_handle=ProviderHandle(
                    request.attempt_id,
                    "codex-app-server",
                    request.attempt_id,
                    request.fencing_token,
                    {
                        "pid": getattr(existing.transport, "pid", None),
                        "pid_start_time": getattr(existing.transport, "pid_start_time", None),
                        "thread_id": existing.thread_id or None,
                        "turn_id": existing.turn_id or None,
                        "base_sha": request.base_sha,
                    },
                ),
            )
        try:
            capabilities = self.capabilities()
            required = {"initialize", "thread/start", "turn/start", "turn/interrupt"}
            if not required.issubset(capabilities.methods) or "turn/completed" not in capabilities.methods or not capabilities.supports_output_schema:
                raise JsonRpcProtocolError("Codex App Server capability matrix is blocked")
        except Exception as exc:
            raise ProviderStartError(
                str(exc),
                phase=ProviderStartPhase.CAPABILITY,
                disposition=ProviderStartDisposition.NO_WORKER_SIDE_EFFECT,
            ) from exc
        try:
            transport = self.transport_factory(request)
        except TransportSetupError as exc:
            if exc.cleanup_confirmed:
                raise ProviderStartError(
                    str(exc), phase=ProviderStartPhase.TRANSPORT,
                    disposition=ProviderStartDisposition.CLEANED_UP,
                ) from exc
            transport = exc.transport
            run = _CodexRun(
                request, transport, "", "",
                [ProviderEvent(request.attempt_id, ProviderEventType.STARTED)],
            )
            self._cleanup_runs[request.attempt_id] = run
            raise ProviderStartError(
                str(exc), phase=ProviderStartPhase.TRANSPORT,
                disposition=ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
                cleanup_handle=ProviderHandle(
                    request.attempt_id, "codex-app-server", request.attempt_id,
                    request.fencing_token,
                    {
                        "pid": getattr(transport, "pid", None),
                        "pid_start_time": getattr(transport, "pid_start_time", None),
                        "thread_id": None, "turn_id": None,
                        "base_sha": request.base_sha,
                    },
                ),
                cleanup_phase=ProviderStartPhase.TRANSPORT_CLOSE,
            ) from exc
        except Exception as exc:
            raise ProviderStartError(
                str(exc),
                phase=ProviderStartPhase.TRANSPORT,
                disposition=ProviderStartDisposition.NO_WORKER_SIDE_EFFECT,
            ) from exc
        run = _CodexRun(
            request,
            transport,
            "",
            "",
            [ProviderEvent(request.attempt_id, ProviderEventType.STARTED)],
        )
        self._runs[request.attempt_id] = run
        phase = ProviderStartPhase.INITIALIZE
        try:
            transport.request("initialize", {"clientInfo": {"name": "agent-dev-platform", "version": "0.1.0"}})
            transport.notify("initialized", {})
            phase = ProviderStartPhase.THREAD_START
            thread = transport.request(
                "thread/start",
                {
                    "cwd": request.sandbox.checkout_root,
                    "approvalPolicy": "never",
                    "sandbox": "workspace-write",
                    "instructionManifest": list(request.instruction_manifest.entries),
                },
            )
            thread_id = self._thread_id(thread)
            if not thread_id:
                raise JsonRpcProtocolError("thread/start did not return threadId")
            run.thread_id = thread_id
            self._validate_instruction_sources(request, thread)
            phase = ProviderStartPhase.TURN_START
            turn = transport.request(
                "turn/start",
                {
                    "threadId": thread_id,
                    "input": [{"type": "text", "text": self._turn_input(request)}],
                    "outputSchema": request.output_schema,
                    "inputArtifacts": [artifact.hash for artifact in request.context_bundle.input_artifacts],
                    "approvalPolicy": "never",
                    "sandboxPolicy": {
                        "type": "workspaceWrite",
                        "writableRoots": list(request.sandbox.writable_roots),
                        "networkAccess": False,
                    },
                    "networkAccess": False,
                    "writableRoots": list(request.sandbox.writable_roots),
                    "readRoots": list(request.sandbox.read_roots),
                },
            )
            turn_id = self._turn_id(turn)
            if not turn_id:
                raise JsonRpcProtocolError("turn/start did not return turnId")
            run.turn_id = turn_id
        except Exception as exc:
            cleanup_handle = ProviderHandle(
                request.attempt_id,
                "codex-app-server",
                request.attempt_id,
                request.fencing_token,
                {
                    "pid": getattr(transport, "pid", None),
                    "pid_start_time": getattr(transport, "pid_start_time", None),
                    "thread_id": run.thread_id or None,
                    "turn_id": run.turn_id or None,
                    "base_sha": request.base_sha,
                },
            )
            try:
                transport.close()
            except Exception as close_exc:
                self._cleanup_runs[request.attempt_id] = self._runs.pop(request.attempt_id)
                raise ProviderStartError(
                    f"{exc}; transport cleanup failed: {close_exc}",
                    phase=phase,
                    disposition=ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
                    cleanup_handle=cleanup_handle,
                    cleanup_phase=ProviderStartPhase.TRANSPORT_CLOSE,
                ) from exc
            self._runs.pop(request.attempt_id, None)
            raise ProviderStartError(
                str(exc), phase=phase,
                disposition=ProviderStartDisposition.CLEANED_UP,
            ) from exc
        return ProviderHandle(request.attempt_id, "codex-app-server", request.attempt_id, request.fencing_token, {"pid": getattr(transport, "pid", None), "pid_start_time": getattr(transport, "pid_start_time", None), "thread_id": thread_id, "turn_id": turn_id, "base_sha": request.base_sha})

    def events(self, handle: ProviderHandle) -> tuple[ProviderEvent, ...]:
        return tuple(self._get(handle).events)

    def reconcile(self, handle: ProviderHandle) -> ProviderResult:
        run = self._get(handle)
        if run.result is not None:
            return run.result
        if run.interrupted:
            run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.INTERRUPTED))
            run.result = ProviderResult(ProviderResultStatus.INTERRUPTED, run.request.attempt_id, termination_reason="interrupted", events=tuple(run.events))
            return run.result
        try:
            if run.completed is None:
                run.completed = run.transport.request("turn/completed", {"threadId": run.thread_id, "turnId": run.turn_id})
        except JsonRpcProtocolError as exc:
            run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.BLOCKED, {"reason": "protocol", "detail": str(exc)[:240]}))
            run.result = ProviderResult(ProviderResultStatus.BLOCKED, run.request.attempt_id, termination_reason="protocol error", events=tuple(run.events))
            return run.result
        status = str(run.completed.get("status", "failed"))
        if status != "completed":
            if status in {"blocked", "in_progress", "inProgress"}:
                error = run.completed.get("error")
                payload = {"status": status}
                if error is not None:
                    payload["error"] = str(error)[:240]
                run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.BLOCKED, payload))
                run.result = ProviderResult(ProviderResultStatus.BLOCKED, run.request.attempt_id, termination_reason=str(error or "terminal state could not be proven"), events=tuple(run.events))
                return run.result
            mapped = {
                "interrupted": ProviderResultStatus.INTERRUPTED,
                "canceled": ProviderResultStatus.INTERRUPTED,
                "cancelled": ProviderResultStatus.INTERRUPTED,
                "timed_out": ProviderResultStatus.TIMED_OUT,
                "timeout": ProviderResultStatus.TIMED_OUT,
            }.get(status, ProviderResultStatus.FAILED)
            event_type = ProviderEventType.INTERRUPTED if mapped is ProviderResultStatus.INTERRUPTED else ProviderEventType.TIMED_OUT if mapped is ProviderResultStatus.TIMED_OUT else ProviderEventType.FAILED
            error = run.completed.get("error")
            payload = {"status": status}
            if error is not None:
                payload["error"] = str(error)[:240]
            run.events.append(ProviderEvent(run.request.attempt_id, event_type, payload))
            run.result = ProviderResult(mapped, run.request.attempt_id, termination_reason=status, events=tuple(run.events))
            return run.result
        output = self._completed_output(run.completed)
        try:
            self._validate_output_schema(output, run.request.output_schema)
            if not isinstance(output, Mapping) or not isinstance(output.get("patch"), str):
                raise JsonRpcProtocolError("turn/completed output does not match frozen schema")
        except JsonRpcProtocolError as exc:
            run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.BLOCKED, {"reason": "output_schema", "detail": str(exc)[:240]}))
            run.result = ProviderResult(ProviderResultStatus.BLOCKED, run.request.attempt_id, termination_reason="output schema rejected", events=tuple(run.events))
            return run.result
        try:
            content = output["patch"].encode("utf-8")
            digest = hashlib.sha256(content).hexdigest()
            artifact = self.artifact_store.put_bytes(kind="patch", content=content, producer_attempt_id=run.request.attempt_id, base_sha=run.request.base_sha, fencing_token=run.request.fencing_token) if self.artifact_store is not None else Artifact(kind="patch", hash=digest, uri=f"artifact://sha256/{digest}", size_bytes=len(content), producer_attempt_id=run.request.attempt_id, base_sha=run.request.base_sha)
        except Exception as exc:
            run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.FAILED, {"reason": "artifact", "detail": type(exc).__name__}))
            run.result = ProviderResult(ProviderResultStatus.FAILED, run.request.attempt_id, termination_reason="artifact persistence failed", events=tuple(run.events))
            return run.result
        handoff = Handoff(attempt_id=run.request.attempt_id, base_sha=run.request.base_sha, verification_summary="Codex turn completed", artifacts=(artifact,), decisions=(Decision(kind="provider", outcome="codex-app-server"),)).transition(HandoffStatus.READY_FOR_INTEGRATION)
        run.events.extend([ProviderEvent(run.request.attempt_id, ProviderEventType.OUTPUT_ACCEPTED, {"artifact_count": 1}), ProviderEvent(run.request.attempt_id, ProviderEventType.COMPLETED)])
        run.result = ProviderResult(ProviderResultStatus.COMPLETED, run.request.attempt_id, (artifact,), handoff, events=tuple(run.events))
        return run.result

    def resume(self, request: WorkerRequest, handle: ProviderHandle | None = None) -> ProviderHandle:
        request.validate()
        if handle is not None:
            if handle.attempt_id != request.attempt_id or handle.fencing_token != request.fencing_token:
                raise PermissionError("resume request does not match worker handle")
            run = self._runs.get(handle.opaque_id)
            if run is not None:
                return handle
        run = self._runs.get(request.attempt_id)
        if run is not None:
            if run.request.fencing_token != request.fencing_token:
                raise PermissionError("resume request fencing token is stale")
            return ProviderHandle(request.attempt_id, "codex-app-server", request.attempt_id, request.fencing_token, {"thread_id": run.thread_id, "turn_id": run.turn_id, "base_sha": request.base_sha})
        capabilities = self.capabilities()
        if not capabilities.supports_resume or "thread/resume" not in capabilities.methods:
            raise JsonRpcProtocolError("Codex App Server resume capability is blocked")
        transport = self.transport_factory(request)
        resumed_terminal: Mapping[str, Any] | None = None
        try:
            transport.request("initialize", {"clientInfo": {"name": "agent-dev-platform", "version": "0.1.0"}})
            transport.notify("initialized", {})
            thread_id_hint = str(handle.metadata.get("thread_id", "")) if handle is not None else ""
            thread = transport.request(
                "thread/resume",
                {
                    "threadId": thread_id_hint or request.attempt_id,
                    "cwd": request.sandbox.checkout_root,
                    "approvalPolicy": "never",
                    "sandbox": "workspace-write",
                },
            )
            thread_id = self._thread_id(thread)
            if not thread_id:
                raise JsonRpcProtocolError("thread/resume did not return threadId")
            self._validate_instruction_sources(request, thread)
            # A restarted App Server may return the durable thread history
            # without a top-level ``turn`` object.  Select the persisted turn
            # by identity (or the newest turn when no hint is available) and
            # carry its terminal state into reconciliation.  This is the
            # important crash boundary: an interrupted turn must be observed
            # as interrupted, never replayed as a new turn.
            thread_payload = thread.get("thread") if isinstance(thread.get("thread"), Mapping) else thread
            turns = thread_payload.get("turns") if isinstance(thread_payload, Mapping) else None
            if isinstance(turns, list):
                turn_hint = str(handle.metadata.get("turn_id", "")) if handle is not None else ""
                candidates = [turn for turn in turns if isinstance(turn, Mapping)]
                selected = next((turn for turn in candidates if turn_hint and str(turn.get("id", "")) == turn_hint), None)
                if selected is None and turn_hint:
                    # A persisted turn identity is part of the Attempt
                    # contract. Never reinterpret a missing historical ID as
                    # the newest turn, which could belong to another retry or
                    # a later user action.
                    selected = {
                        "id": turn_hint,
                        "status": "blocked",
                        "error": "persisted turn identity was not found in resumed thread history",
                    }
                elif selected is None and candidates:
                    selected = candidates[-1]
                if selected is not None:
                    turn_id = str(selected.get("id", ""))
                    selected_status = str(selected.get("status", ""))
                    if selected_status.lower() in {
                        "completed", "interrupted", "canceled", "cancelled", "failed", "timed_out", "timeout", "blocked"
                    }:
                        resumed_terminal = dict(selected)
                    elif selected_status in {"inProgress", "in_progress"}:
                        resumed_terminal = {
                            "status": "blocked",
                            "error": "resumed turn remains in progress; terminal state is unproven after process restart",
                        }
                else:
                    turn_id = self._turn_id(thread)
            else:
                turn_id = self._turn_id(thread)
            if not turn_id:
                raise JsonRpcProtocolError("thread/resume did not return turnId")
        except Exception:
            transport.close()
            raise
        self._runs[request.attempt_id] = _CodexRun(
            request,
            transport,
            thread_id,
            turn_id,
            [ProviderEvent(request.attempt_id, ProviderEventType.STARTED)],
            completed=resumed_terminal,
        )
        return ProviderHandle(request.attempt_id, "codex-app-server", request.attempt_id, request.fencing_token, {"pid": getattr(transport, "pid", None), "pid_start_time": getattr(transport, "pid_start_time", None), "thread_id": thread_id, "turn_id": turn_id, "base_sha": request.base_sha})

    def interrupt(self, handle: ProviderHandle) -> None:
        run = self._get(handle)
        if run.result is not None:
            return
        run.transport.request("turn/interrupt", {"threadId": run.thread_id, "turnId": run.turn_id})
        run.interrupted = True
        run.events.append(ProviderEvent(run.request.attempt_id, ProviderEventType.INTERRUPTED))

    def stop(self, handle: ProviderHandle) -> None:
        run = self._runs.get(handle.opaque_id) or self._cleanup_runs.get(handle.opaque_id)
        if run is None or run.request.attempt_id != handle.attempt_id or run.request.fencing_token != handle.fencing_token:
            raise PermissionError("unknown or stale Codex worker handle")
        try:
            run.transport.close()
        except Exception:
            self._cleanup_runs[handle.opaque_id] = run
            raise
        finally:
            # Failed close attempts move to the cleanup registry.  They no
            # longer look like running turns, but the transport remains owned
            # and retryable by the coordinator.
            self._runs.pop(handle.opaque_id, None)
        self._cleanup_runs.pop(handle.opaque_id, None)

    def _get(self, handle: ProviderHandle) -> _CodexRun:
        run = self._runs.get(handle.opaque_id)
        if run is None or run.request.attempt_id != handle.attempt_id or run.request.fencing_token != handle.fencing_token:
            raise PermissionError("unknown or stale Codex worker handle")
        return run

    @staticmethod
    def _validate_instruction_sources(request: WorkerRequest, thread: Mapping[str, Any]) -> None:
        sources = thread.get("instructionSources")
        if not isinstance(sources, list):
            raise JsonRpcProtocolError("thread response omitted instructionSources")
        actual_values: list[str] = []
        for item in sources:
            if isinstance(item, Mapping):
                path = item.get("path")
                if not isinstance(path, str) or not path.strip():
                    raise JsonRpcProtocolError("instructionSources contains an invalid entry")
                actual_values.append(path)
            elif isinstance(item, str) and item.strip():
                actual_values.append(item)
            else:
                # Do not silently drop malformed entries before the exact
                # manifest comparison. A filtered extra value could otherwise
                # make a hostile response appear to match by length.
                raise JsonRpcProtocolError("instructionSources contains an invalid entry")
        actual = tuple(actual_values)
        expected = tuple(request.instruction_manifest.entries)
        normalized_actual = tuple(path.replace("\\", "/") for path in actual)
        normalized_expected = tuple(path.replace("\\", "/") for path in expected)
        matched_actual = tuple(
            next((expected_path for expected_path in normalized_expected if path == expected_path or path.endswith("/" + expected_path)), "")
            for path in normalized_actual
        )
        if len(matched_actual) != len(normalized_expected) or sorted(matched_actual) != sorted(normalized_expected):
            raise JsonRpcProtocolError("instructionSources do not match frozen InstructionManifest")
        for expected_path, expected_hash in request.instruction_manifest.source_hashes.items():
            normalized_path = expected_path.replace("\\", "/")
            source_path = (Path(request.sandbox.checkout_root) / normalized_path).resolve()
            checkout_root = Path(request.sandbox.checkout_root).resolve()
            if not source_path.is_relative_to(checkout_root) or not source_path.is_file() or source_path.is_symlink():
                raise JsonRpcProtocolError("frozen instruction source is missing or escapes checkout")
            try:
                actual_hash = hashlib.sha256(source_path.read_bytes()).hexdigest()
            except OSError as exc:
                raise JsonRpcProtocolError("frozen instruction source cannot be read") from exc
            if actual_hash != expected_hash:
                raise JsonRpcProtocolError("frozen instruction source hash drifted")

    @staticmethod
    def _completed_output(completed: Mapping[str, Any]) -> Any:
        """Normalize legacy ``output`` and v2 final agent-message payloads."""
        output = completed.get("output")
        if output is not None:
            return output
        items = completed.get("items")
        if not isinstance(items, list):
            return None
        for item in reversed(items):
            if not isinstance(item, Mapping) or item.get("type") != "agentMessage":
                continue
            if item.get("phase") not in (None, "final_answer"):
                continue
            text = item.get("text")
            if not isinstance(text, str):
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {"patch": text}
            return parsed
        return None

    @staticmethod
    def _thread_id(payload: Mapping[str, Any]) -> str:
        if payload.get("threadId"):
            return str(payload["threadId"])
        thread = payload.get("thread")
        return str(thread.get("id", "")) if isinstance(thread, Mapping) else ""

    @staticmethod
    def _turn_id(payload: Mapping[str, Any]) -> str:
        if payload.get("turnId"):
            return str(payload["turnId"])
        turn = payload.get("turn")
        return str(turn.get("id", "")) if isinstance(turn, Mapping) else str(payload.get("id", ""))

    @staticmethod
    def _turn_input(request: WorkerRequest) -> str:
        return json.dumps(
            {
                "attempt_id": request.attempt_id,
                "work_item_id": request.work_item_id,
                "base_sha": request.base_sha,
                "context_sources": [source.to_dict() for source in request.context_bundle.sources],
                "input_artifacts": [artifact.hash for artifact in request.context_bundle.input_artifacts],
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @staticmethod
    def _validate_output_schema(output: Any, schema: Mapping[str, Any]) -> None:
        if not isinstance(output, Mapping):
            raise JsonRpcProtocolError("turn/completed output must be an object")
        if schema.get("type") == "object" and not isinstance(output, Mapping):
            raise JsonRpcProtocolError("output schema requires an object")
        required = schema.get("required", ())
        if isinstance(required, (list, tuple)):
            missing = [str(name) for name in required if name not in output]
            if missing:
                raise JsonRpcProtocolError(f"output schema missing required fields: {','.join(missing)}")
        properties = schema.get("properties", {})
        if isinstance(properties, Mapping):
            for name, definition in properties.items():
                if name not in output or not isinstance(definition, Mapping):
                    continue
                expected = definition.get("type")
                actual = output[name]
                if expected == "string" and not isinstance(actual, str):
                    raise JsonRpcProtocolError(f"output schema field {name} must be string")
                if expected == "object" and not isinstance(actual, Mapping):
                    raise JsonRpcProtocolError(f"output schema field {name} must be object")
        if schema.get("additionalProperties") is False and isinstance(properties, Mapping):
            unknown = set(output) - set(properties)
            if unknown:
                raise JsonRpcProtocolError(f"output schema has unknown fields: {','.join(sorted(map(str, unknown)))}")


__all__ = [
    "CodexAppServerProvider", "CodexTransport", "JsonRpcProtocolError",
    "StaticCodexTransport", "SubprocessCodexTransport", "TransportSetupError",
]

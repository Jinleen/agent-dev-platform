import hashlib
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from agent_dev_platform.control_plane.models import Artifact, ContextBundle, ContextSource, InstructionManifest, TrustLevel
from agent_dev_platform.execution.providers.base import WorkerRequest, WorkerSandbox
from agent_dev_platform.execution.providers.base import ProviderHandle
from agent_dev_platform.execution.providers.base import (
    ProviderStartDisposition,
    ProviderStartError,
    ProviderStartPhase,
)
from agent_dev_platform.execution.providers.codex_app_server import (
    CodexAppServerProvider,
    CodexTransport,
    JsonRpcProtocolError,
    StaticCodexTransport,
    SubprocessCodexTransport,
    TransportSetupError,
)


class NotificationCodexTransport(CodexTransport):
    def __init__(self, responses):
        self.responses = dict(responses)
        self.calls = []

    def request(self, method, params):
        self.calls.append((method, dict(params)))
        response = self.responses[method]
        if method == "turn/completed" and isinstance(response, list):
            for notification in response:
                if notification.get("method") == "turn/completed":
                    return notification["params"]["turn"]
        return response

    def notify(self, method, params):
        self.calls.append((method, dict(params)))


class FailingCloseTransport(StaticCodexTransport):
    def close(self):
        raise RuntimeError("close failed")


class FailOnceCloseTransport(StaticCodexTransport):
    def __init__(self, responses):
        super().__init__(responses)
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        if self.close_calls == 1:
            raise RuntimeError("close failed")


class CodexAppServerProviderTests(unittest.TestCase):
    def _request(self) -> WorkerRequest:
        bundle = ContextBundle(
            sources=(ContextSource(source_id="repo", revision="r1", hash="source", trust=TrustLevel.TRUSTED),),
            instruction_manifest=InstructionManifest(entries=("AGENTS.md",), manifest_hash="manifest"),
            input_artifacts=(Artifact(kind="input", hash="input", uri="memory://input"),),
        )
        return WorkerRequest(
            attempt_id="attempt_1", work_item_id="work_1", base_sha="a" * 40,
            context_bundle=bundle, instruction_manifest=bundle.instruction_manifest,
            output_schema={"type": "object", "required": ["patch"]},
            sandbox=WorkerSandbox(checkout_root="/tmp/checkout", read_roots=("/tmp/checkout",), writable_roots=("/tmp/checkout/src",)),
            fencing_token=3,
        )

    def _request_with_frozen_source(self, content: bytes = b"frozen rules") -> WorkerRequest:
        request = self._request()
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        checkout = Path(root.name)
        (checkout / "AGENTS.md").write_bytes(content)
        manifest = InstructionManifest(
            entries=("AGENTS.md",),
            manifest_hash="manifest-with-source-hash",
            source_hashes={"AGENTS.md": hashlib.sha256(content).hexdigest()},
        )
        bundle = ContextBundle(
            sources=request.context_bundle.sources,
            instruction_manifest=manifest,
            input_artifacts=request.context_bundle.input_artifacts,
        )
        return WorkerRequest(
            attempt_id=request.attempt_id,
            work_item_id=request.work_item_id,
            base_sha=request.base_sha,
            context_bundle=bundle,
            instruction_manifest=manifest,
            output_schema=request.output_schema,
            sandbox=WorkerSandbox(checkout_root=str(checkout), read_roots=(str(checkout),), writable_roots=(str(checkout / "src"),)),
            fencing_token=request.fencing_token,
        )

    def test_lifecycle_order_and_instruction_manifest_gate(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {"capabilities": {"stable": True}},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
                "turn/completed": {"status": "completed", "output": {"patch": "diff"}},
            }
        )
        provider = CodexAppServerProvider(
            transport_factory=lambda _request: transport,
            capabilities=lambda: True,
        )
        handle = provider.start(self._request())
        self.assertEqual([method for method, _ in transport.calls], ["initialize", "thread/start", "turn/start"])
        turn_params = dict(transport.calls[-1][1])
        self.assertEqual(turn_params["approvalPolicy"], "never")
        self.assertFalse(turn_params["networkAccess"])
        self.assertEqual(turn_params["writableRoots"], ["/tmp/checkout/src"])
        result = provider.reconcile(handle)
        self.assertEqual(result.status.value, "completed")
        self.assertEqual(result.handoff.attempt_id, "attempt_1")
        again = provider.reconcile(handle)
        self.assertIs(again, result)
        self.assertEqual([method for method, _ in transport.calls].count("turn/completed"), 1)

    def test_start_failures_report_phase_and_retry_disposition(self) -> None:
        successful_responses = {
            "initialize": {},
            "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
            "turn/start": {"turnId": "turn_1"},
        }
        for phase, failed_method in (
            (ProviderStartPhase.INITIALIZE, "initialize"),
            (ProviderStartPhase.THREAD_START, "thread/start"),
            (ProviderStartPhase.TURN_START, "turn/start"),
        ):
            with self.subTest(phase=phase):
                failed = StaticCodexTransport(
                    responses={**successful_responses, failed_method: {"error": "boom"}}
                )
                succeeding = StaticCodexTransport(responses=successful_responses)
                transports = iter((failed, succeeding))
                provider = CodexAppServerProvider(
                    transport_factory=lambda _request: next(transports), capabilities=lambda: True,
                )
                with self.assertRaises(ProviderStartError) as raised:
                    provider.start(self._request())
                self.assertEqual(raised.exception.phase, phase)
                self.assertEqual(
                    raised.exception.disposition,
                    ProviderStartDisposition.CLEANED_UP,
                )
                self.assertIsNone(raised.exception.cleanup_handle)
                self.assertEqual(provider.start(self._request()).attempt_id, "attempt_1")

    def test_capability_failure_is_typed_as_no_worker_side_effect(self) -> None:
        calls = 0

        def capabilities():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("capability probe failed")
            return True

        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
            }
        )
        provider = CodexAppServerProvider(
            transport_factory=lambda _request: transport, capabilities=capabilities,
        )
        with self.assertRaises(ProviderStartError) as raised:
            provider.start(self._request())
        self.assertEqual(raised.exception.phase, ProviderStartPhase.CAPABILITY)
        self.assertEqual(
            raised.exception.disposition,
            ProviderStartDisposition.NO_WORKER_SIDE_EFFECT,
        )
        self.assertIsNone(raised.exception.cleanup_handle)
        self.assertEqual(provider.start(self._request()).attempt_id, "attempt_1")

    def test_close_failure_retains_cleanup_handle_until_cleanup_is_confirmed(self) -> None:
        failed = FailOnceCloseTransport(
            responses={
                "initialize": {"error": "initialize failed"},
            }
        )
        succeeding = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
            }
        )
        transports = iter((failed, succeeding))
        provider = CodexAppServerProvider(
            transport_factory=lambda _request: next(transports), capabilities=lambda: True,
        )
        with self.assertRaises(ProviderStartError) as raised:
            provider.start(self._request())
        self.assertEqual(raised.exception.phase, ProviderStartPhase.INITIALIZE)
        self.assertEqual(
            raised.exception.cleanup_phase,
            ProviderStartPhase.TRANSPORT_CLOSE,
        )
        self.assertEqual(
            raised.exception.disposition,
            ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
        )
        handle = raised.exception.cleanup_handle
        self.assertIsNotNone(handle)
        assert handle is not None
        with self.assertRaisesRegex(ProviderStartError, "cleanup is pending") as pending:
            provider.start(self._request())
        self.assertEqual(
            pending.exception.disposition,
            ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
        )
        provider.stop(handle)
        self.assertEqual(failed.close_calls, 2)
        self.assertEqual(provider.start(self._request()).attempt_id, "attempt_1")

    def test_instruction_source_drift_blocks_turn(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "OTHER.md"}]},
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        with self.assertRaises(ProviderStartError):
            provider.start(self._request())
        self.assertEqual([method for method, _ in transport.calls], ["initialize", "thread/start"])

    def test_instruction_source_extra_entry_blocks_turn(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {
                    "threadId": "thread_1",
                    "instructionSources": [{"path": "AGENTS.md"}, {"path": "EXTRA.md"}],
                },
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        with self.assertRaises(ProviderStartError):
            provider.start(self._request())

    def test_instruction_source_malformed_entry_blocks_turn(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {
                    "threadId": "thread_1",
                    "instructionSources": [{"path": "AGENTS.md"}, {"unexpected": True}],
                },
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        with self.assertRaises(ProviderStartError):
            provider.start(self._request())

    def test_instruction_source_hash_drift_blocks_turn(self) -> None:
        request = self._request_with_frozen_source()
        Path(request.sandbox.checkout_root, "AGENTS.md").write_bytes(b"changed rules")
        transport = StaticCodexTransport(
            responses={"initialize": {}, "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]} }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        with self.assertRaisesRegex(ProviderStartError, "hash drifted"):
            provider.start(request)

    def test_interrupt_targets_thread_and_turn(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
                "turn/interrupt": {},
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        handle = provider.start(self._request())
        provider.interrupt(handle)
        self.assertEqual(transport.calls[-1], ("turn/interrupt", {"threadId": "thread_1", "turnId": "turn_1"}))

    def test_stop_forgets_run_when_transport_close_fails(self) -> None:
        transport = FailingCloseTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        handle = provider.start(self._request())
        with self.assertRaisesRegex(RuntimeError, "close failed"):
            provider.stop(handle)
        self.assertNotIn(handle.opaque_id, provider._runs)
        self.assertIn(handle.opaque_id, provider._cleanup_runs)

    def test_subprocess_transport_rejects_unbounded_jsonl_lines(self) -> None:
        transport = object.__new__(SubprocessCodexTransport)
        transport._read_buffer = b""
        transport.max_line_bytes = 4
        transport.max_buffer_bytes = 8
        with self.assertRaisesRegex(JsonRpcProtocolError, "line exceeded"):
            transport._parse_json_lines(b"12345")

    def test_subprocess_transport_constructor_reaps_child_when_setup_fails(self) -> None:
        process = Mock()
        process.pid = 4321
        process.stdout = Mock()
        process.stdin = Mock()
        process.poll.return_value = None
        selector = Mock()
        selector.register.side_effect = RuntimeError("selector setup failed")
        with (
            patch("agent_dev_platform.execution.providers.codex_app_server.subprocess.Popen", return_value=process),
            patch("agent_dev_platform.execution.providers.codex_app_server.selectors.DefaultSelector", return_value=selector),
            patch("agent_dev_platform.execution.providers.codex_app_server.os.killpg") as killpg,
            patch.object(SubprocessCodexTransport, "_read_pid_start_time", return_value="start"),
        ):
            with self.assertRaisesRegex(TransportSetupError, "selector setup failed") as raised:
                SubprocessCodexTransport()
        self.assertTrue(raised.exception.cleanup_confirmed)
        killpg.assert_called_once_with(4321, __import__("signal").SIGTERM)
        process.wait.assert_called_once_with(timeout=1.0)
        selector.close.assert_called_once_with()
        process.stdin.close.assert_called_once_with()
        process.stdout.close.assert_called_once_with()

    def test_subprocess_transport_reaps_child_when_selector_creation_fails(self) -> None:
        process = Mock()
        process.pid = 4321
        process.stdout = Mock()
        process.stdin = Mock()
        process.poll.return_value = None
        with (
            patch("agent_dev_platform.execution.providers.codex_app_server.subprocess.Popen", return_value=process),
            patch("agent_dev_platform.execution.providers.codex_app_server.selectors.DefaultSelector", side_effect=RuntimeError("selector unavailable")),
            patch("agent_dev_platform.execution.providers.codex_app_server.os.killpg") as killpg,
            patch.object(SubprocessCodexTransport, "_read_pid_start_time", return_value="start"),
        ):
            with self.assertRaisesRegex(TransportSetupError, "selector unavailable") as raised:
                SubprocessCodexTransport()
        self.assertTrue(raised.exception.cleanup_confirmed)
        killpg.assert_called_once_with(4321, __import__("signal").SIGTERM)
        process.wait.assert_called_once_with(timeout=1.0)

    def test_subprocess_transport_close_can_retry_after_cleanup_error(self) -> None:
        transport = object.__new__(SubprocessCodexTransport)
        transport._closed = False
        transport._selector = Mock()
        transport.process = Mock()
        transport.process.pid = 4321
        transport.process.poll.return_value = None
        transport.process.wait.side_effect = (RuntimeError("wait failed"), None)
        transport.process.stdin = Mock()
        transport.process.stdout = Mock()
        with patch("agent_dev_platform.execution.providers.codex_app_server.os.killpg"):
            with self.assertRaisesRegex(RuntimeError, "wait failed"):
                transport.close()
            self.assertFalse(transport._closed)
            transport.close()
        self.assertTrue(transport._closed)
        self.assertEqual(transport.process.wait.call_count, 2)

    def test_subprocess_constructor_exposes_transport_when_cleanup_fails(self) -> None:
        process = Mock()
        process.pid = 4321
        process.stdout = Mock()
        process.stdin = Mock()
        process.poll.return_value = None
        process.wait.side_effect = RuntimeError("wait failed")
        selector = Mock()
        selector.register.side_effect = RuntimeError("selector setup failed")
        with (
            patch("agent_dev_platform.execution.providers.codex_app_server.subprocess.Popen", return_value=process),
            patch("agent_dev_platform.execution.providers.codex_app_server.selectors.DefaultSelector", return_value=selector),
            patch("agent_dev_platform.execution.providers.codex_app_server.os.killpg"),
            patch.object(SubprocessCodexTransport, "_read_pid_start_time", return_value="start"),
        ):
            with self.assertRaises(TransportSetupError) as raised:
                SubprocessCodexTransport()
        self.assertFalse(raised.exception.cleanup_confirmed)
        self.assertIs(raised.exception.transport.process, process)

    def test_provider_retains_transport_when_factory_setup_cleanup_is_unknown(self) -> None:
        failed = FailOnceCloseTransport(responses={})
        failed.close_calls = 1
        succeeding = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
            }
        )
        calls = 0

        def factory(_request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TransportSetupError(
                    "setup cleanup failed", transport=failed,
                    cleanup_confirmed=False,
                )
            return succeeding

        provider = CodexAppServerProvider(
            transport_factory=factory, capabilities=lambda: True,
        )
        with self.assertRaises(ProviderStartError) as raised:
            provider.start(self._request())
        self.assertEqual(
            raised.exception.disposition,
            ProviderStartDisposition.EXTERNAL_STATE_UNKNOWN,
        )
        handle = raised.exception.cleanup_handle
        self.assertIsNotNone(handle)
        assert handle is not None
        provider.stop(handle)
        self.assertEqual(provider.start(self._request()).attempt_id, "attempt_1")

    def test_subprocess_transport_bounds_unmatched_notifications(self) -> None:
        transport = object.__new__(SubprocessCodexTransport)
        transport._read_buffer = b""
        transport.max_line_bytes = 128
        transport.max_buffer_bytes = 256
        transport.max_pending_notifications = 1
        transport.max_pending_notification_bytes = 256
        transport._pending_notifications = []
        transport._pending_notification_bytes = 0
        first = {"method": "noise", "params": {}}
        second = {"method": "noise2", "params": {}}
        transport._queue_notification(first)
        with self.assertRaisesRegex(JsonRpcProtocolError, "notification limit"):
            transport._queue_notification(second)

    def test_subprocess_transport_rejects_non_finite_timeout(self) -> None:
        with self.assertRaisesRegex(ValueError, "positive"):
            SubprocessCodexTransport(timeout_seconds=math.inf)

    def test_subprocess_transport_preserves_split_utf8_until_complete_line(self) -> None:
        transport = object.__new__(SubprocessCodexTransport)
        transport._read_buffer = b""
        transport.max_line_bytes = 128
        transport.max_buffer_bytes = 256
        encoded = '{"text":"€"}\n'.encode("utf-8")
        split = encoded.index(b"\xe2") + 1
        self.assertEqual(transport._parse_json_lines(encoded[:split]), [])
        self.assertEqual(transport._parse_json_lines(encoded[split:])[0]["text"], "€")

    def test_subprocess_transport_consumes_many_complete_lines_with_small_buffer(self) -> None:
        transport = object.__new__(SubprocessCodexTransport)
        transport._read_buffer = b""
        transport.max_line_bytes = 64
        transport.max_buffer_bytes = 128
        messages = transport._parse_json_lines((b'{"x":1}\n') * 30)
        self.assertEqual(len(messages), 30)

    def test_malformed_output_is_structured_blocker_and_idempotent(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/start": {"threadId": "thread_1", "instructionSources": [{"path": "AGENTS.md"}]},
                "turn/start": {"turnId": "turn_1"},
                "turn/completed": {"status": "completed", "output": {"wrong": 1}},
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        handle = provider.start(self._request())
        result = provider.reconcile(handle)
        self.assertEqual(result.status.value, "blocked")
        self.assertIs(provider.reconcile(handle), result)

    def test_resume_uses_thread_resume_without_restarting_turn(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/resume": {"threadId": "thread_1", "turnId": "turn_1", "instructionSources": [{"path": "AGENTS.md"}]},
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        handle = provider.resume(self._request())
        self.assertEqual(handle.opaque_id, "attempt_1")
        self.assertEqual([method for method, _ in transport.calls], ["initialize", "thread/resume"])

    def test_nested_v2_thread_turn_shapes_and_completed_notification_are_supported(self) -> None:
        transport = NotificationCodexTransport({
            "initialize": {},
            "thread/start": {
                "thread": {"id": "thread_v2"},
                "instructionSources": ["/workspace/AGENTS.md"],
            },
            "turn/start": {"turn": {"id": "turn_v2", "status": "inProgress"}},
            "turn/completed": [{
                "method": "turn/completed",
                "params": {
                    "threadId": "thread_v2",
                    "turn": {"id": "turn_v2", "status": "completed", "output": {"patch": "diff"}},
                },
            }],
        })
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        request = self._request()
        handle = provider.start(request)
        self.assertEqual(handle.metadata["thread_id"], "thread_v2")
        self.assertEqual(handle.metadata["turn_id"], "turn_v2")
        result = provider.reconcile(handle)
        self.assertEqual(result.status.value, "completed")

    def test_resume_reads_terminal_turn_from_nested_thread_history(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/resume": {
                    "thread": {
                        "id": "thread_v2",
                        "turns": [
                            {
                                "id": "turn_old",
                                "status": "completed",
                            },
                            {
                                "id": "turn_1",
                                "status": "interrupted",
                                "error": None,
                            },
                        ],
                    },
                    "instructionSources": ["/workspace/AGENTS.md"],
                },
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        request = self._request()
        persisted = provider.resume(request)
        self.assertEqual(persisted.metadata["thread_id"], "thread_v2")
        self.assertEqual(persisted.metadata["turn_id"], "turn_1")
        result = provider.reconcile(persisted)
        self.assertEqual(result.status.value, "interrupted")
        self.assertIs(provider.reconcile(persisted), result)

    def test_resume_blocks_unproven_in_progress_turn_after_process_restart(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/resume": {
                    "thread": {
                        "id": "thread_v2",
                        "turns": [{"id": "turn_1", "status": "inProgress"}],
                    },
                    "instructionSources": ["/workspace/AGENTS.md"],
                },
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        resumed = provider.resume(self._request())
        result = provider.reconcile(resumed)
        self.assertEqual(result.status.value, "blocked")
        self.assertIn("unproven", result.termination_reason or "")

    def test_resume_blocks_when_persisted_turn_id_is_missing(self) -> None:
        transport = StaticCodexTransport(
            responses={
                "initialize": {},
                "thread/resume": {
                    "thread": {"id": "thread_v2", "turns": [{"id": "newer", "status": "completed", "output": {"patch": "wrong"}}]},
                    "instructionSources": [{"path": "AGENTS.md"}],
                },
            }
        )
        provider = CodexAppServerProvider(transport_factory=lambda _request: transport, capabilities=lambda: True)
        persisted = ProviderHandle("attempt_1", "codex-app-server", "attempt_1", 3, {"thread_id": "thread_v2", "turn_id": "missing"})
        resumed = provider.resume(self._request(), persisted)
        result = provider.reconcile(resumed)
        self.assertEqual(result.status.value, "blocked")
        self.assertIn("identity", result.termination_reason or "")


if __name__ == "__main__":
    unittest.main()

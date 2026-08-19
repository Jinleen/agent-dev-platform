import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


from agent_dev_platform.execution.providers.codex_capabilities import (
    REQUIRED_METHODS,
    CapabilityStatus,
    build_capability_report,
    inspect_schema_bundle,
    persist_capability_report,
    probe_stdio,
    terminate_process_bounded,
)


class CodexCapabilitiesTests(unittest.TestCase):
    def _write_schema_bundle(self, root: Path, *, instruction_sources=True) -> None:
        v2 = root / "v2"
        v2.mkdir()
        methods = [
            "initialize",
            "thread/start",
            "thread/resume",
            "turn/start",
            "turn/interrupt",
            "turn/completed",
        ]
        files = {
            "ThreadStartParams.json": {
                "properties": {"approvalPolicy": {"enum": ["never"]}, "sandbox": {}}
            },
            "ThreadResumeParams.json": {"properties": {"threadId": {}}},
            "TurnStartParams.json": {
                "properties": {
                    "outputSchema": {},
                    "sandboxPolicy": {"enum": ["readOnly", "workspaceWrite"]},
                    "networkAccess": {"default": False},
                    "writableRoots": {},
                }
            },
            "TurnInterruptParams.json": {"properties": {"threadId": {}, "turnId": {}}},
            "ThreadStartResponse.json": {
                "properties": {
                    **({"instructionSources": {}} if instruction_sources else {}),
                    "sandbox": {},
                }
            },
            "ThreadResumeResponse.json": {
                "properties": {
                    **({"instructionSources": {}} if instruction_sources else {}),
                    "sandbox": {},
                }
            },
            "TurnCompletedNotification.json": {"properties": {"turn": {}}},
        }
        for name, payload in files.items():
            (v2 / name).write_text(json.dumps(payload), encoding="utf-8")
        (root / "codex_app_server_protocol.v2.schemas.json").write_text(
            json.dumps(
                {
                    "methods": methods,
                    "ignoredSecret": "must-not-appear-in-report",
                }
            ),
            encoding="utf-8",
        )

    def test_supported_schema_produces_supported_matrix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            schema = inspect_schema_bundle(root)
            report = build_capability_report(
                version="codex-cli 0.147.0",
                schema=schema,
                handshake_ok=True,
                termination_ok=True,
            )

        self.assertEqual(report.status, CapabilityStatus.SUPPORTED)
        self.assertTrue(report.supported)
        self.assertEqual(set(REQUIRED_METHODS), set(report.methods))
        self.assertFalse(report.blockers)
        self.assertEqual(report.report_version, 1)

    def test_missing_instruction_sources_blocks_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root, instruction_sources=False)
            schema = inspect_schema_bundle(root)
            report = build_capability_report(
                version="codex-cli 0.147.0",
                schema=schema,
                handshake_ok=True,
                termination_ok=True,
            )

        self.assertEqual(report.status, CapabilityStatus.BLOCKED)
        self.assertFalse(report.supported)
        self.assertIn("instructionSources", " ".join(report.blockers))

    def test_output_schema_must_be_on_turn_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            path = root / "v2" / "TurnStartParams.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            del payload["properties"]["outputSchema"]
            path.write_text(json.dumps(payload), encoding="utf-8")

            schema = inspect_schema_bundle(root)

        self.assertEqual(schema.status, CapabilityStatus.BLOCKED)
        self.assertIn("missing field: outputSchema", schema.blockers)

    def test_network_access_must_be_restricted_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            path = root / "v2" / "TurnStartParams.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["properties"]["networkAccess"] = {"default": True}
            path.write_text(json.dumps(payload), encoding="utf-8")

            schema = inspect_schema_bundle(root)

        self.assertEqual(schema.status, CapabilityStatus.BLOCKED)
        self.assertIn("network access is not restricted by default", schema.blockers)

    def test_interrupt_must_be_declared_by_v2_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            path = root / "codex_app_server_protocol.v2.schemas.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["methods"].remove("turn/interrupt")
            path.write_text(json.dumps(payload), encoding="utf-8")

            schema = inspect_schema_bundle(root)

        self.assertEqual(schema.status, CapabilityStatus.BLOCKED)
        self.assertIn("missing method: turn/interrupt", schema.blockers)

    def test_malformed_schema_is_a_diagnostic_protocol_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "codex_app_server_protocol.v2.schemas.json"
            path.write_text("{not-json", encoding="utf-8")

            schema = inspect_schema_bundle(Path(tmp))

        self.assertEqual(schema.status, CapabilityStatus.ERROR)
        self.assertIn("JSON", " ".join(schema.blockers))

    def test_bounded_termination_reaps_uncooperative_process(self):
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import signal,time; "
                    "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                    "print('ready', flush=True); time.sleep(30)"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            assert process.stdout is not None
            self.assertEqual(process.stdout.readline().strip(), "ready")
            result = terminate_process_bounded(process, grace_seconds=0.05)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if process.stdout is not None:
                process.stdout.close()

        self.assertTrue(result.terminated)
        self.assertTrue(result.forced)
        self.assertIsNotNone(process.returncode)
        self.assertLess(result.elapsed_seconds, 2.0)

    def test_process_identity_mismatch_prevents_termination(self):
        process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            result = terminate_process_bounded(process, expected_pid=process.pid + 1)
            self.assertFalse(result.terminated)
            self.assertIsNone(process.poll())
        finally:
            process.kill()
            process.wait()

    def test_invalid_jsonl_is_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "fake-codex"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "print('not-json', flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            executable.chmod(0o700)

            result = probe_stdio(str(executable), timeout_seconds=0.2)

        self.assertFalse(result.initialized)
        self.assertEqual(result.detail, "app server emitted invalid JSONL")
        self.assertTrue(result.termination.terminated)

    def test_partial_jsonl_is_bounded_and_does_not_block_until_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "fake-codex"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import sys, time\n"
                "sys.stdin.readline()\n"
                "sys.stdout.write('{\\\"partial\\\":')\n"
                "sys.stdout.flush()\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            executable.chmod(0o700)
            started = time.monotonic()
            result = probe_stdio(str(executable), timeout_seconds=0.2)

        self.assertFalse(result.initialized)
        self.assertEqual(result.detail, "app server initialize handshake timed out")
        self.assertTrue(result.termination.terminated)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_metadata_probe_output_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "noisy-codex"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stdout.write('x' * 400000)\n"
                "sys.stdout.flush()\n",
                encoding="utf-8",
            )
            executable.chmod(0o700)
            with self.assertRaisesRegex(RuntimeError, "output exceeded"):
                from agent_dev_platform.execution.providers.codex_capabilities import _run_text
                _run_text([str(executable)], timeout_seconds=1.0)

    def test_preflight_rejects_non_finite_timeout(self):
        with self.assertRaisesRegex(ValueError, "finite"):
            from agent_dev_platform.execution.providers.codex_capabilities import run_preflight
            run_preflight(timeout_seconds=float("inf"))

    def test_early_eof_is_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "fake-codex"
            executable.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                "sys.stdin.readline()\n",
                encoding="utf-8",
            )
            executable.chmod(0o700)

            result = probe_stdio(str(executable), timeout_seconds=0.2)

        self.assertFalse(result.initialized)
        self.assertEqual(result.detail, "app server reached EOF before initialize completed")
        self.assertTrue(result.termination.terminated)

    def test_report_is_json_serializable_without_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            report = build_capability_report(
                version="codex-cli 0.147.0",
                schema=inspect_schema_bundle(root),
                handshake_ok=True,
                termination_ok=True,
            )

        payload = report.to_dict()
        encoded = json.dumps(payload)
        self.assertNotIn(str(root), encoded)
        self.assertNotIn("must-not-appear-in-report", encoded)
        self.assertIn("supported", payload["status"])

    def test_capability_report_persists_atomically_with_private_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write_schema_bundle(root)
            report = build_capability_report(
                version="codex-cli 0.147.0",
                schema=inspect_schema_bundle(root),
                handshake_ok=True,
                termination_ok=True,
            )
            destination = root / "data" / "codex-capabilities.json"
            persist_capability_report(report, destination)
            self.assertEqual(json.loads(destination.read_text(encoding="utf-8"))["status"], "supported")
            self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
            self.assertFalse(any(path.name.endswith(".tmp") for path in destination.parent.iterdir()))


if __name__ == "__main__":
    unittest.main()

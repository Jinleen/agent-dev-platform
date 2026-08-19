import json
import http.client
import os
import pwd
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_dev_platform.interfaces import cli
from agent_dev_platform.config import Settings
from agent_dev_platform.control_plane.models import ApprovalRequest
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.interfaces.daemon import DaemonEndpoint, _read_pid_start_time


class CliTests(unittest.TestCase):
    def test_background_daemon_start_waits_for_matching_endpoint(self) -> None:
        process = MagicMock(pid=4321)
        process.poll.return_value = None
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 4321,
            pid_start_time="1",
        )
        with tempfile.TemporaryFile(mode="w+b") as diagnostics, patch.object(
            cli.DaemonEndpoint,
            "from_path",
            side_effect=[FileNotFoundError(), endpoint],
        ) as load, patch.object(cli.time, "sleep"), patch("builtins.print") as printed:
            with patch.object(cli, "read_token", return_value="token"), patch.object(
                cli, "request_json", return_value={"status": "ok"}
            ) as health:
                result = cli._wait_for_background_daemon(
                    process,
                    Path("/tmp/endpoint.json"),
                    diagnostics,
                    timeout_seconds=1.0,
                )

        self.assertEqual(result, 0)
        self.assertEqual(load.call_count, 2)
        health.assert_called_once_with(endpoint, "token", "GET", "/v1/health")
        process.terminate.assert_not_called()
        self.assertIn('"pid": 4321', printed.call_args.args[0])

    def test_background_daemon_start_waits_for_authenticated_health(self) -> None:
        process = MagicMock(pid=4321)
        process.poll.return_value = None
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 4321,
            pid_start_time="1",
        )
        with tempfile.TemporaryFile(mode="w+b") as diagnostics, patch.object(
            cli.DaemonEndpoint, "from_path", return_value=endpoint
        ), patch.object(cli, "read_token", return_value="token"), patch.object(
            cli, "request_json", side_effect=[RuntimeError("not ready"), {"status": "ok"}]
        ) as health, patch.object(cli.time, "sleep"), patch("builtins.print"):
            result = cli._wait_for_background_daemon(
                process,
                Path("/tmp/endpoint.json"),
                diagnostics,
                timeout_seconds=1.0,
            )

        self.assertEqual(result, 0)
        self.assertEqual(health.call_count, 2)

    def test_background_daemon_start_reports_child_failure(self) -> None:
        process = MagicMock(pid=4321)
        process.poll.return_value = 1
        with tempfile.TemporaryFile(mode="w+b") as diagnostics:
            diagnostics.write(b"another daemon already owns the control-plane lock\n")
            diagnostics.flush()
            with patch("builtins.print") as printed:
                result = cli._wait_for_background_daemon(
                    process,
                    Path("/tmp/endpoint.json"),
                    diagnostics,
                    timeout_seconds=1.0,
                )

        self.assertEqual(result, 1)
        self.assertIn("another daemon already owns", printed.call_args.args[0])

    def test_background_start_timeout_reaps_separate_child_process_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child_pid_path = root / "provider.pid"
            provider_code = (
                "import signal,time\n"
                "signal.signal(signal.SIGTERM, lambda *_: None)\n"
                "time.sleep(60)\n"
            )
            daemon_code = (
                "import pathlib,signal,subprocess,sys,time\n"
                f"child=subprocess.Popen([sys.executable,'-c',{provider_code!r}],start_new_session=True)\n"
                f"pathlib.Path({str(child_pid_path)!r}).write_text(str(child.pid))\n"
                "signal.signal(signal.SIGTERM, lambda *_: None)\n"
                "time.sleep(60)\n"
            )
            process = subprocess.Popen(
                [sys.executable, "-c", daemon_code],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            provider_pid = None
            try:
                for _ in range(100):
                    if child_pid_path.exists():
                        provider_pid = int(child_pid_path.read_text())
                        break
                    time.sleep(0.01)
                self.assertIsNotNone(provider_pid)
                with tempfile.TemporaryFile(mode="w+b") as diagnostics, patch(
                    "builtins.print"
                ):
                    result = cli._wait_for_background_daemon(
                        process,
                        root / "missing-endpoint.json",
                        diagnostics,
                        timeout_seconds=0.05,
                        shutdown_timeout_seconds=0.1,
                    )

                self.assertEqual(result, 1)
                self.assertIsNotNone(process.poll())
                assert provider_pid is not None
                for _ in range(100):
                    stat_path = Path(f"/proc/{provider_pid}/stat")
                    if not stat_path.exists() or ") Z " in stat_path.read_text():
                        break
                    time.sleep(0.01)
                stat_path = Path(f"/proc/{provider_pid}/stat")
                self.assertTrue(
                    not stat_path.exists() or ") Z " in stat_path.read_text(),
                    "provider process survived daemon startup timeout",
                )
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, 9)
                    process.wait(timeout=2)
                if provider_pid is not None:
                    try:
                        os.killpg(provider_pid, 9)
                    except ProcessLookupError:
                        pass

    def test_background_daemon_start_returns_nonzero_when_port_is_occupied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, socket.socket() as occupied:
            occupied.bind(("127.0.0.1", 0))
            occupied.listen()
            env = dict(os.environ)
            env.update({
                "AGENT_DEV_DATA_DIR": tmp,
                "AGENT_DEV_HTTP_HOST": "127.0.0.1",
                "AGENT_DEV_HTTP_PORT": str(occupied.getsockname()[1]),
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            })
            result = subprocess.run(
                [sys.executable, "-m", "agent_dev_platform.interfaces.cli", "daemon-start"],
                capture_output=True,
                env=env,
                text=True,
                timeout=15,
                check=False,
            )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Address already in use", result.stderr)

    def test_foreground_daemon_sigterm_cleans_endpoint_and_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {
                **os.environ,
                "AGENT_DEV_DATA_DIR": str(root),
                "AGENT_DEV_HTTP_HOST": "127.0.0.1",
                "AGENT_DEV_HTTP_PORT": "0",
                "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            }
            process = subprocess.Popen(
                [
                    sys.executable, "-m", "agent_dev_platform.interfaces.cli",
                    "daemon-start", "--foreground",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                text=True,
            )
            endpoint = root / "endpoint.json"
            try:
                for _ in range(200):
                    if endpoint.exists():
                        break
                    if process.poll() is not None:
                        break
                    time.sleep(0.01)
                self.assertTrue(endpoint.exists())
                process.terminate()
                stdout, stderr = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertIn('"instance_id"', stdout)
                self.assertFalse(endpoint.exists())

                restarted = subprocess.run(
                    [
                        sys.executable, "-m", "agent_dev_platform.interfaces.cli",
                        "daemon-start",
                    ],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(restarted.returncode, 0, restarted.stderr)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=2)
                if endpoint.exists():
                    try:
                        running = json.loads(endpoint.read_text())
                        os.kill(int(running["pid"]), signal.SIGTERM)
                    except (OSError, ValueError, KeyError, json.JSONDecodeError):
                        pass

    def test_request_json_and_health_command_are_stateless(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"status": "ok"}) as request:
            with patch("builtins.print") as printed:
                self.assertEqual(cli.main(["health"]), 0)
            request.assert_called_once_with(endpoint, "token", "GET", "/v1/health")
            self.assertIn('"status": "ok"', printed.call_args.args[0])

    def test_command_returns_nonzero_for_structured_daemon_error(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"ok": False, "error": {"code": "revision_conflict"}}):
            with patch("builtins.print"):
                self.assertEqual(cli.main(["command", "run_pause", "--payload", '{"run_id":"run_1","revision":0}']), 1)

    def test_endpoint_rejects_non_loopback_host_and_insecure_token_file(self) -> None:
        endpoint = DaemonEndpoint("192.0.2.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with self.assertRaises(ValueError):
            cli.validate_endpoint(endpoint)

    def test_read_token_rejects_broad_permissions_and_short_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_path = Path(tmp) / "token"
            token_path.write_text("short\n", encoding="utf-8")
            token_path.chmod(0o644)
            endpoint = DaemonEndpoint("127.0.0.1", 1234, str(token_path), "instance", "epoch", 1, pid_start_time="1")
            with self.assertRaises(ValueError):
                cli.read_token(endpoint)

    def test_endpoint_uses_configured_environment_path(self) -> None:
        with patch.dict("os.environ", {"AGENT_DEV_ENDPOINT_PATH": "/tmp/configured-endpoint.json"}):
            with patch.object(cli.DaemonEndpoint, "from_path", return_value=DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "i", "e", 1, pid_start_time="1")) as load:
                cli._endpoint()
            load.assert_called_once_with(Path("/tmp/configured-endpoint.json"))

    def test_cli_rejects_endpoint_with_unverifiable_pid_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            endpoint_path = root / "endpoint.json"
            token_path = root / "token"
            token_path.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token_path.chmod(0o600)
            payload = DaemonEndpoint(
                "127.0.0.1", 1234, str(token_path), "instance", "epoch", os.getpid(),
                pid_start_time=str(int(_read_pid_start_time(os.getpid())) + 1),
            ).to_dict()
            endpoint_path.write_text(json.dumps(payload), encoding="utf-8")
            endpoint_path.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "identity does not match"):
                cli._endpoint(str(endpoint_path))

    def test_approval_issue_rejects_non_interactive_and_forged_operator(self) -> None:
        with patch.object(cli.sys.stdin, "isatty", return_value=False):
            with self.assertRaisesRegex(SystemExit, "interactive terminal"):
                cli.main(["command", "approval_issue", "--payload", '{"request_id":"approval_1"}'])
        with patch.object(cli.sys.stdin, "isatty", return_value=True):
            with self.assertRaisesRegex(SystemExit, "approved_by is server-owned"):
                cli.main([
                    "command", "approval_issue", "--payload",
                    '{"request_id":"approval_1","approved_by":"operator"}',
                ])

    def test_approval_issue_displays_and_confirms_exact_request(self) -> None:
        current = pwd.getpwuid(os.getuid()).pw_name
        with tempfile.TemporaryDirectory() as tmp:
            settings = cli.load_settings({
                "AGENT_DEV_DATA_DIR": tmp,
                "AGENT_DEV_TRUSTED_OPERATORS": current,
            })
            service = ControlService.sqlite(settings.db_path, settings.scripts_dir)
            request = service.control_plane_store.save(ApprovalRequest(
                principal=current,
                action="commit",
                resource="repo:repo_1",
                task_contract_revision=3,
                repository_id="repo_1",
                base_sha="base-sha",
                integration_tree_hash="tree-hash",
                verification_evidence_digest="verification-digest",
                parameters={"message": "Commit reviewed change"},
                scope=("src",),
                request_id="approval-exact",
            ))
            service.close()

            with patch.object(cli, "load_settings", return_value=settings), patch.object(
                cli.sys.stdin, "isatty", return_value=True
            ), patch.object(
                cli.sys.stdout, "isatty", return_value=True
            ), patch(
                "builtins.input", return_value=request.request_id
            ) as confirmed, patch("builtins.print") as printed:
                self.assertEqual(cli.main([
                    "command", "approval_issue", "--payload",
                    json.dumps({"request_id": request.request_id}),
                ]), 0)

        confirmation_prompt = confirmed.call_args.args[0]
        self.assertIn(request.request_id, confirmation_prompt)
        displayed = json.loads(printed.call_args_list[0].args[0])
        self.assertEqual(displayed["request_id"], request.request_id)
        self.assertEqual(displayed["principal"], current)
        self.assertEqual(displayed["action"], "commit")
        self.assertEqual(displayed["resource"], "repo:repo_1")
        self.assertEqual(displayed["repository_id"], "repo_1")
        self.assertEqual(displayed["base_sha"], "base-sha")
        self.assertEqual(displayed["integration_tree_hash"], "tree-hash")
        self.assertEqual(
            displayed["verification_evidence_digest"], "verification-digest"
        )
        self.assertEqual(displayed["parameters"], {"message": "Commit reviewed change"})
        self.assertEqual(displayed["scope"], ["src"])
        self.assertIn("expires_at", displayed)

    def test_default_trusted_operator_is_current_os_user(self) -> None:
        current = pwd.getpwuid(os.getuid()).pw_name
        settings = cli.load_settings({})
        self.assertEqual(settings.trusted_operators, (current,))

    def test_daemon_stop_pending_waits_for_confirmed_shutdown(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"ok": True, "result": {"status": "stop_pending"}}), patch.object(cli, "_confirm_daemon_stopped", return_value=True) as confirm, patch("builtins.print") as printed:
            self.assertEqual(cli.main(["daemon-stop"]), 0)
            confirm.assert_called_once()
            self.assertIn("stopped", printed.call_args.args[0])

    def test_daemon_stop_pending_remains_nonzero_without_confirmation(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"ok": True, "result": {"status": "stop_pending"}}), patch.object(cli, "_confirm_daemon_stopped", return_value=False):
            self.assertEqual(cli.main(["daemon-stop"]), 1)

    def test_daemon_stop_confirms_incomplete_http_response(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cli, "_endpoint", return_value=endpoint
        ), patch.object(cli, "read_token", return_value="token"), patch.object(
            cli, "request_json", side_effect=http.client.IncompleteRead(b"{")
        ), patch.object(
            cli, "_confirm_daemon_stopped", return_value=True
        ) as confirm, patch("builtins.print"):
            endpoint_path = Path(tmp) / "endpoint.json"
            self.assertEqual(
                cli.main(["daemon-stop", "--endpoint", str(endpoint_path)]), 0
            )
        confirm.assert_called_once_with(endpoint, endpoint_path)

    def test_daemon_stop_confirms_success_after_response_disconnect(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp:
            endpoint_path = Path(tmp) / "endpoint.json"
            endpoint_path.write_text("{}", encoding="utf-8")

            def disconnect_after_stop(*_args: object, **_kwargs: object) -> dict[str, object]:
                endpoint_path.unlink()
                raise ConnectionResetError("remote end closed connection without response")

            with (
                patch.object(cli, "_endpoint", return_value=endpoint),
                patch.object(cli, "read_token", return_value="token"),
                patch.object(cli, "request_json", side_effect=disconnect_after_stop),
                patch.object(cli, "_linux_process_stat", return_value=None),
                patch.object(cli.os, "kill", side_effect=ProcessLookupError),
                patch("builtins.print") as printed,
            ):
                self.assertEqual(
                    cli.main(["daemon-stop", "--endpoint", str(endpoint_path)]),
                    0,
                )
            self.assertIn("stopped", printed.call_args.args[0])

    def test_daemon_stop_disconnect_fails_while_identity_is_still_live(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp:
            endpoint_path = Path(tmp) / "endpoint.json"
            with (
                patch.object(cli, "_endpoint", return_value=endpoint),
                patch.object(cli, "read_token", return_value="token"),
                patch.object(cli, "request_json", side_effect=RuntimeError("disconnect")),
                patch.object(cli, "_confirm_daemon_stopped", return_value=False),
            ):
                self.assertEqual(
                    cli.main(["daemon-stop", "--endpoint", str(endpoint_path)]),
                    1,
                )

    def test_daemon_stop_does_not_treat_programming_errors_as_response_loss(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cli, "_endpoint", return_value=endpoint
        ), patch.object(cli, "read_token", return_value="token"), patch.object(
            cli, "request_json", side_effect=ValueError("invalid response")
        ), patch.object(
            cli, "_confirm_daemon_stopped", return_value=True
        ) as confirm:
            self.assertEqual(
                cli.main([
                    "daemon-stop", "--endpoint", str(Path(tmp) / "endpoint.json")
                ]),
                1,
            )
        confirm.assert_not_called()

    def test_stop_confirmation_requires_dead_or_reused_process_identity(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp:
            endpoint_path = Path(tmp) / "endpoint.json"
            for stat, expected in (
                (("start", 1, 42, "S"), False),
                (("reused", 1, 42, "S"), True),
                (("start", 1, 42, "Z"), True),
            ):
                with self.subTest(stat=stat), patch.object(
                    cli, "_linux_process_stat", return_value=stat
                ):
                    self.assertEqual(
                        cli._confirm_daemon_stopped(
                            endpoint, endpoint_path, timeout_seconds=0
                        ),
                        expected,
                    )

    def test_stop_confirmation_fails_closed_when_proc_identity_is_unreadable(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cli, "_linux_process_stat", return_value=None
        ), patch.object(cli.os, "kill", return_value=None):
            self.assertFalse(cli._confirm_daemon_stopped(
                endpoint, Path(tmp) / "endpoint.json", timeout_seconds=0
            ))

    def test_stop_confirmation_default_covers_maintenance_drain_timeout(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 42,
            pid_start_time="start",
        )
        settings = MagicMock(maintenance_stop_timeout_seconds=5.0)
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            cli, "load_settings", return_value=settings
        ), patch.object(
            cli, "_linux_process_stat", return_value=("start", 1, 42, "S")
        ) as process_stat, patch.object(
            cli.time, "monotonic", side_effect=[0.0, 2.5, 6.1]
        ), patch.object(cli.time, "sleep"):
            self.assertFalse(cli._confirm_daemon_stopped(
                endpoint, Path(tmp) / "endpoint.json"
            ))
        self.assertEqual(process_stat.call_count, 2)

    def test_run_start_dedicated_command_forwards_action(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"ok": True}) as request, patch("builtins.print"):
            self.assertEqual(cli.main(["run-start", "--payload", '{"run_id":"run_1","revision":1}']), 0)
        payload = request.call_args.args[4]
        self.assertEqual(payload["action"], "run_start")
        self.assertTrue(payload["command_id"])

    def test_context_commands_use_write_and_read_idempotency_contracts(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1,
            pid_start_time="1",
        )
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(
            cli, "read_token", return_value="token"
        ), patch.object(
            cli,
            "request_json",
            return_value={"ok": True},
        ) as request, patch("builtins.print"):
            self.assertEqual(cli.main([
                "context-compile", "--payload",
                '{"run_id":"run","work_item_id":"work","capsule_id":"capsule","capsule_revision":"1"}',
            ]), 0)
            self.assertEqual(cli.main([
                "context-get", "--payload",
                '{"run_id":"run","work_item_id":"work","context_bundle_id":"bundle","context_bundle_revision":1}',
            ]), 0)

        payloads = [call.args[4] for call in request.call_args_list]
        self.assertEqual(payloads[0]["action"], "context_compile")
        self.assertIn("command_id", payloads[0])
        self.assertEqual(payloads[1]["action"], "context_get")
        self.assertNotIn("command_id", payloads[1])

    def test_events_always_use_the_get_pagination_envelope(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1,
            pid_start_time="1",
        )
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(
            cli, "read_token", return_value="token"
        ), patch.object(
            cli, "request_json", return_value={"events": [], "next_cursor": None}
        ) as request, patch("builtins.print"):
            self.assertEqual(cli.main(["events"]), 0)
            self.assertEqual(cli.main(["events", "--page-size", "25"]), 0)
            self.assertEqual(cli.main([
                "events", "--page-size", "25", "--cursor", "cursor / +",
            ]), 0)

        calls = [call.args[2:] for call in request.call_args_list]
        self.assertEqual(calls[0], ("GET", "/v1/events"))
        self.assertEqual(calls[1], ("GET", "/v1/events?page_size=25"))
        self.assertEqual(
            calls[2],
            ("GET", "/v1/events?page_size=25&cursor=cursor+%2F+%2B"),
        )

    def test_experiment_environment_forwards_only_toolchain_identifier(self) -> None:
        endpoint = DaemonEndpoint(
            "127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1,
            pid_start_time="1",
        )
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(
            cli, "read_token", return_value="token"
        ), patch.object(
            cli, "request_json", return_value={"ok": True}
        ) as request, patch("builtins.print"):
            self.assertEqual(cli.main([
                "experiment-environment", "--toolchain", "python",
                "--dependency-lock-digest", "lock-digest",
            ]), 0)

        payload = request.call_args.args[4]
        self.assertEqual(payload, {
            "action": "experiment_environment",
            "toolchain": "python",
            "dependency_lock_digest": "lock-digest",
        })


if __name__ == "__main__":
    unittest.main()

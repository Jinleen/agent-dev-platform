import json
import os
import pwd
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.interfaces import cli
from agent_dev_platform.config import Settings
from agent_dev_platform.interfaces.daemon import DaemonEndpoint, _read_pid_start_time


class CliTests(unittest.TestCase):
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

    def test_default_trusted_operator_is_current_os_user(self) -> None:
        current = pwd.getpwuid(os.getuid()).pw_name
        settings = cli.load_settings({})
        self.assertEqual(settings.trusted_operators, (current,))

    def test_daemon_stop_pending_is_nonzero_and_reported(self) -> None:
        endpoint = DaemonEndpoint("127.0.0.1", 1234, "/tmp/token", "instance", "epoch", 1, pid_start_time="1")
        with patch.object(cli, "_endpoint", return_value=endpoint), patch.object(cli, "read_token", return_value="token"), patch.object(cli, "request_json", return_value={"ok": True, "result": {"status": "stop_pending"}}), patch("builtins.print") as printed:
            self.assertEqual(cli.main(["daemon-stop"]), 1)
            self.assertIn("stop_pending", printed.call_args.args[0])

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

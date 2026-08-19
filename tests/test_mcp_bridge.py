import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_dev_platform.control_service import ControlService
from agent_dev_platform.control_plane.models import Checkout
from agent_dev_platform.execution.providers.fake import FakeWorkerProvider
from agent_dev_platform.interfaces.mcp_bridge import MCPBridge
from agent_dev_platform.interfaces.daemon import _read_pid_start_time


class MCPBridgeTests(unittest.TestCase):
    def test_mcp_can_discover_compile_context_and_start_worker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_root = Path(tmp)
            workspace_root = state_root / "workspace"
            workspace_root.mkdir()
            subprocess.run(
                ["git", "init", "-q", str(workspace_root)], check=True
            )
            (workspace_root / "AGENTS.md").write_text(
                "project instructions\n", encoding="utf-8"
            )
            (workspace_root / "pyproject.toml").write_text(
                "[project]\nname='demo'\nversion='0.1.0'\n", encoding="utf-8"
            )
            token = state_root / "token"
            token.write_text(
                "local-token-012345678901234567890123\n", encoding="utf-8"
            )
            token.chmod(0o600)
            endpoint = state_root / "endpoint.json"
            endpoint.write_text(
                '{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}'
                % (token, os.getpid(), _read_pid_start_time(os.getpid())),
                encoding="utf-8",
            )
            endpoint.chmod(0o600)
            service = ControlService.sqlite(
                state_root / "state.sqlite", "scripts/remote"
            )
            self.addCleanup(service.close)
            service.activate_daemon("daemon", "epoch-mcp-context")
            store = service.control_plane_store

            class CheckoutStub:
                def create(self, repository, **kwargs):
                    return store.save(Checkout(
                        repository_id=repository.repository_id,
                        absolute_path=str(state_root / "checkout"),
                        base_sha=str(kwargs["confirmed_base_sha"]),
                        project_id=kwargs["project_id"],
                        work_item_id=kwargs["work_item_id"],
                    ))

            service.checkout_manager = CheckoutStub()
            provider = FakeWorkerProvider(scenarios={})
            service.provider_resolver = lambda _name: provider
            bridge = MCPBridge(endpoint)

            def route(_endpoint, _token, method, path, payload=None):
                if method == "POST" and path == "/v1/commands":
                    return service.execute_command(payload)
                raise AssertionError(f"unexpected MCP request: {method} {path}")

            with patch(
                "agent_dev_platform.interfaces.mcp_bridge.request_json",
                side_effect=route,
            ):
                discovered = bridge.call(
                    "workspace_discover", {"root": str(workspace_root)}
                )
                self.assertTrue(discovered["projects"])
                registered = bridge.call(
                    "workspace_register",
                    {"root": str(workspace_root), "name": "MCP workspace"},
                )
                project = registered["projects"][0]
                repository = registered["repositories"][0]
                created = bridge.call("run_create", {
                    "workspace_id": registered["workspace"]["workspace_id"],
                    "title": "MCP context run",
                    "contracts": [{
                        "repository_id": repository["repository_id"],
                        "project_id": project["project_id"],
                        "contract_id": "contract-mcp-context",
                        "base_revision": "base-mcp-context",
                        "dependencies": [],
                        "allowed_write_scopes": ["."],
                        "acceptance_criteria": ["provider starts"],
                        "output_contract": {"format": "patch"},
                    }],
                    "items": [{
                        "title": "implement",
                        "task_contract_id": "contract-mcp-context",
                        "work_item_id": "work-mcp-context",
                    }],
                })
                started = bridge.call("run_start", {
                    "run_id": created["run_id"], "revision": created["revision"]
                })
                capsule = bridge.call("capsule_refresh", {
                    "root": str(workspace_root), "project_id": project["project_id"]
                })
                compiled = bridge.call("context_compile", {
                    "run_id": started["run_id"],
                    "work_item_id": "work-mcp-context",
                    "capsule_id": capsule["capsule"]["capsule_id"],
                    "capsule_revision": capsule["capsule"]["revision"],
                })
                loaded = bridge.call("context_get", {
                    "run_id": started["run_id"],
                    "work_item_id": "work-mcp-context",
                    "context_bundle_id": compiled["reference"]["bundle_id"],
                    "context_bundle_revision": compiled["reference"]["revision"],
                })
                worker = bridge.call("worker_start", {
                    "run_id": started["run_id"],
                    "work_item_id": "work-mcp-context",
                    "source_path": str(workspace_root),
                    "context_bundle_id": loaded["reference"]["bundle_id"],
                    "context_bundle_revision": loaded["reference"]["revision"],
                })

            self.assertEqual(worker["attempt"]["status"], "running")
            self.assertEqual(worker["provider"]["provider_name"], "fake")

    def test_bridge_forwards_operator_commands_but_blocks_daemon_and_grant_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            self.assertFalse(bridge.call("daemon_start", {})["ok"])
            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json", return_value={"ok": True}) as request:
                self.assertEqual(bridge.call("events", {})["ok"], True)
                request.assert_called_once()
            output = io.StringIO()
            bridge.serve(io.StringIO('{"name":"daemon_stop","arguments":{}}\n'), output)
            self.assertIn("forbidden_tool", output.getvalue())

    def test_events_pagination_keeps_the_same_response_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text(
                "local-token-012345678901234567890123\n", encoding="utf-8"
            )
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text(
                '{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}'
                % (token, os.getpid(), _read_pid_start_time(os.getpid())),
                encoding="utf-8",
            )
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            response = {"events": [], "next_cursor": None}

            with patch(
                "agent_dev_platform.interfaces.mcp_bridge.request_json",
                return_value=response,
            ) as request:
                first = bridge.call("events", {})
                paged = bridge.call("events", {"page_size": 25, "cursor": "abc"})

            self.assertEqual(first, response)
            self.assertEqual(paged, response)
            self.assertEqual(request.call_args_list[0].args[2:4], ("GET", "/v1/events"))
            self.assertEqual(
                request.call_args_list[1].args[2:4],
                ("GET", "/v1/events?page_size=25&cursor=abc"),
            )

    def test_query_actions_use_same_http_shapes_as_cli_and_writes_get_idempotency_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json", return_value={"status": "ok"}) as request:
                self.assertEqual(bridge.call("run_status", {"run_id": "run_1"}), {"status": "ok"})
                request.assert_called_once_with(bridge.endpoint, bridge.token, "GET", "/v1/runs/run_1")
            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json", return_value={"ok": True}) as request:
                bridge.call("run_pause", {"run_id": "run_1", "revision": 1})
                payload = request.call_args.args[4]
                self.assertEqual(payload["action"], "run_pause")
                self.assertTrue(payload["command_id"])

    def test_tool_arguments_cannot_override_the_declared_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)

            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json") as request:
                for tool_name in ("resource_audit", "events"):
                    with self.subTest(tool_name=tool_name):
                        result = bridge.call(tool_name, {"action": "run_cancel", "run_id": "run_1"})
                        self.assertFalse(result["ok"])
                        self.assertEqual(result["error"]["code"], "invalid_request")
                request.assert_not_called()

    def test_capsule_refresh_is_sent_as_idempotent_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json", return_value={"ok": True}) as request:
                bridge.call("capsule_refresh", {"root": str(root), "project_id": "p"})
                payload = request.call_args.args[4]
            self.assertEqual(payload["action"], "capsule_refresh")
            self.assertTrue(payload["command_id"])

    def test_context_compile_is_a_write_and_context_get_is_a_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            with patch(
                "agent_dev_platform.interfaces.mcp_bridge.request_json",
                return_value={"ok": True},
            ) as request:
                bridge.call("context_compile", {
                    "run_id": "run", "work_item_id": "work",
                    "capsule_id": "capsule", "capsule_revision": "1",
                })
                bridge.call("context_get", {
                    "run_id": "run", "work_item_id": "work",
                    "context_bundle_id": "bundle", "context_bundle_revision": 1,
                })

            payloads = [call.args[4] for call in request.call_args_list]
            self.assertTrue(payloads[0]["command_id"])
            self.assertNotIn("command_id", payloads[1])

    def test_repeated_write_calls_receive_distinct_command_ids_unless_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            payloads = []
            with patch("agent_dev_platform.interfaces.mcp_bridge.request_json", side_effect=lambda *args: payloads.append(args[4]) or {"ok": True}):
                bridge.call("capsule_refresh", {"root": str(root), "project_id": "p"})
                bridge.call("capsule_refresh", {"root": str(root), "project_id": "p"})
                bridge.call("run_pause", {"run_id": "run_1", "revision": 1, "command_id": "retry-1"})
            self.assertNotEqual(payloads[0]["command_id"], payloads[1]["command_id"])
            self.assertEqual(payloads[2]["command_id"], "retry-1")

    def test_json_rpc_mcp_initialize_list_and_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text("local-token-012345678901234567890123\n", encoding="utf-8")
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text('{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}' % (token, os.getpid(), _read_pid_start_time(os.getpid())), encoding="utf-8")
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            with patch.object(bridge, "call", side_effect=lambda name, args: {"actions": {"run_status": {}}} if name == "capabilities" else {"status": "ok"}):
                output = io.StringIO()
                bridge.serve(io.StringIO(
                    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
                    '{"jsonrpc":"2.0","id":2,"method":"notifications/initialized"}\n'
                    '{"jsonrpc":"2.0","id":3,"method":"tools/list","params":{}}\n'
                    '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"run_status","arguments":{"run_id":"run_1"}}}\n'
                ), output)
            lines = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertEqual([item["id"] for item in lines], [1, 3, 4])
            self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "agent-dev-platform")
            self.assertTrue(any(tool["name"] == "run_status" for tool in lines[1]["result"]["tools"]))
            self.assertFalse(lines[2]["result"]["isError"])

    def test_tool_list_projects_the_daemon_input_schema(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            token = root / "token"
            token.write_text(
                "local-token-012345678901234567890123\n", encoding="utf-8"
            )
            token.chmod(0o600)
            endpoint = root / "endpoint.json"
            endpoint.write_text(
                '{"host":"127.0.0.1","port":1234,"token_path":"%s","instance_id":"i","epoch":"e","pid":%d,"pid_start_time":"%s"}'
                % (token, os.getpid(), _read_pid_start_time(os.getpid())),
                encoding="utf-8",
            )
            endpoint.chmod(0o600)
            bridge = MCPBridge(endpoint)
            schema = {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
                "additionalProperties": False,
            }
            with patch.object(
                bridge,
                "call",
                return_value={
                    "actions": {
                        "run_status": {
                            "description": "Read one Run snapshot.",
                            "input_schema": schema,
                        }
                    }
                },
            ):
                tools = bridge._tool_definitions()

            run_status = next(tool for tool in tools if tool["name"] == "run_status")
            self.assertEqual(run_status["description"], "Read one Run snapshot.")
            self.assertEqual(run_status["inputSchema"], schema)


if __name__ == "__main__":
    unittest.main()

"""stdio MCP bridge。

The bundled server speaks newline-delimited JSON-RPC as required by MCP.  A
small legacy ``{"name", "arguments"}`` compatibility path is retained for
older local scripts, but new hosts should use ``initialize``/``tools/list``/
``tools/call``.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlencode

from .cli import read_token, validate_endpoint, request_json
from .daemon import DaemonEndpoint
from agent_dev_platform.config import load_settings
from agent_dev_platform.control_service import ControlService


class MCPBridge:
    READ_ACTIONS = ControlService.READ_ACTIONS
    def __init__(self, endpoint_path: str | Path | None = None) -> None:
        endpoint_path = endpoint_path or load_settings().endpoint_path
        self.endpoint = validate_endpoint(DaemonEndpoint.from_path(Path(endpoint_path).expanduser()))
        self.token = read_token(self.endpoint)

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if "action" in arguments:
            return {"ok": False, "error": {"code": "invalid_request", "message": "action is reserved by the MCP bridge"}}
        if name in {"daemon_start", "daemon_stop", "approval_grant", "approval_issue", "git_commit", "worker_stop"}:
            return {"ok": False, "error": {"code": "forbidden_tool", "message": "MCP bridge cannot manage daemon or issue grants"}}
        if name == "health":
            return request_json(self.endpoint, self.token, "GET", "/v1/health")
        if name == "capabilities":
            return request_json(self.endpoint, self.token, "GET", "/v1/capabilities")
        if name == "events":
            query = urlencode([
                (key, arguments[key])
                for key in ("page_size", "cursor")
                if key in arguments
            ])
            path = "/v1/events" + (f"?{query}" if query else "")
            return request_json(self.endpoint, self.token, "GET", path)
        if name == "run_status":
            run_id = arguments.get("run_id")
            if not isinstance(run_id, str) or not run_id.strip():
                return {"ok": False, "error": {"code": "invalid_request", "message": "run_id is required"}}
            return request_json(self.endpoint, self.token, "GET", f"/v1/runs/{run_id}")
        payload = {"action": name, **arguments}
        if name not in self.READ_ACTIONS:
            payload.setdefault(
                "command_id",
                "mcp-" + uuid.uuid4().hex,
            )
        return request_json(self.endpoint, self.token, "POST", "/v1/commands", payload)

    def _tool_definitions(self) -> list[dict[str, Any]]:
        """Expose the daemon capability contract as MCP tools."""
        capabilities = self.call("capabilities", {})
        actions = capabilities.get("actions", {})
        tools: list[dict[str, Any]] = []
        for name in sorted(actions):
            if name in {"health", "capabilities"}:
                continue
            tools.append({
                "name": name,
                "description": str(
                    actions[name].get(
                        "description", f"Agent Dev control-plane action: {name}"
                    )
                ),
                "inputSchema": actions[name].get(
                    "input_schema",
                    {"type": "object", "additionalProperties": False},
                ),
            })
        tools.extend([
            {
                "name": "health",
                "description": "Read the local Agent Dev daemon health.",
                "inputSchema": {"type": "object", "additionalProperties": False},
            },
            {
                "name": "capabilities",
                "description": "Read the local Agent Dev capability contract.",
                "inputSchema": {"type": "object", "additionalProperties": False},
            },
        ])
        return tools

    @staticmethod
    def _jsonrpc_error(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
        error: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": request_id, "error": error}

    def _jsonrpc(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Handle one MCP JSON-RPC request; notifications return ``None``."""
        request_id = message.get("id")
        if message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return self._jsonrpc_error(request_id, -32600, "invalid JSON-RPC request")
        method = message["method"]
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return self._jsonrpc_error(request_id, -32602, "params must be an object")
        try:
            if method == "notifications/initialized":
                return None
            if method == "initialize":
                return {
                    "jsonrpc": "2.0", "id": request_id,
                    "result": {
                        "protocolVersion": str(params.get("protocolVersion", "2024-11-05")),
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {"name": "agent-dev-platform", "version": "0.1.0"},
                    },
                }
            if method == "ping":
                return {"jsonrpc": "2.0", "id": request_id, "result": {}}
            if method == "tools/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": self._tool_definitions()}}
            if method == "tools/call":
                name = params.get("name")
                arguments = params.get("arguments") or {}
                if not isinstance(name, str) or not name.strip() or not isinstance(arguments, dict):
                    return self._jsonrpc_error(request_id, -32602, "tools/call requires name and object arguments")
                result = self.call(name, arguments)
                is_error = result.get("ok") is False or "error" in result
                return {
                    "jsonrpc": "2.0", "id": request_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, sort_keys=True)}],
                        "isError": is_error,
                    },
                }
            if method == "resources/list":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"resources": []}}
            return self._jsonrpc_error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:
            return self._jsonrpc_error(request_id, -32000, str(exc))

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            if not line.strip():
                continue
            message: Any = None
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError("request must be an object")
                if "method" in message or message.get("jsonrpc") == "2.0":
                    result = self._jsonrpc(message)
                else:
                    # Compatibility with the pre-MCP local bridge protocol.
                    result = self.call(str(message.get("name", "")), dict(message.get("arguments") or {}))
            except Exception as exc:
                result = self._jsonrpc_error(None, -32600, str(exc)) if isinstance(message, dict) and ("method" in message or message.get("jsonrpc") == "2.0") else {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}}
            if result is not None:
                stdout.write(json.dumps(result, ensure_ascii=False, sort_keys=True) + "\n")
                stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="agent-dev-mcp",
        description="Run the Agent Dev Platform MCP stdio bridge.",
    )
    parser.parse_args(argv)
    MCPBridge().serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["MCPBridge", "main"]

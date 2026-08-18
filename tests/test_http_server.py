import json
import socket
import threading
import time
import unittest
from contextlib import closing
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agent_dev_platform.control_service import ControlService, IntegrationCommandError
from agent_dev_platform.http_server import create_authenticated_server, create_server


class HttpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.server = create_server(
            ControlService.in_memory("scripts/remote"),
            "127.0.0.1",
            0,
        )
        self.addCleanup(self.server.server_close)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.shutdown_server)
        port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{port}"

    def shutdown_server(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.assertFalse(self.thread.is_alive())

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
    ) -> tuple[int, str, dict[str, object]]:
        headers = {"Content-Type": "application/json"} if body is not None else {}
        request = Request(
            f"{self.base_url}{path}",
            data=body,
            headers=headers,
            method=method,
        )

        try:
            response = urlopen(request, timeout=5)
        except HTTPError as exc:
            response = exc

        with closing(response):
            status = response.getcode()
            content_type = response.headers.get("Content-Type", "")
            raw_body = response.read()

        payload = json.loads(raw_body.decode("utf-8"))
        self.assertIsInstance(payload, dict)
        return status, content_type, payload

    def assert_json_response(
        self,
        status: int,
        content_type: str,
        expected_status: HTTPStatus,
    ) -> None:
        self.assertEqual(status, expected_status)
        self.assertEqual(content_type, "application/json; charset=utf-8")

    def test_health_returns_existing_json_status(self) -> None:
        status, content_type, payload = self.request("GET", "/health")

        self.assert_json_response(status, content_type, HTTPStatus.OK)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["component"], "control-service")

    def test_unknown_get_path_returns_json_not_found(self) -> None:
        status, content_type, payload = self.request("GET", "/unknown")

        self.assert_json_response(status, content_type, HTTPStatus.NOT_FOUND)
        self.assertEqual(payload["error"], "not found")

    def test_unknown_post_path_with_valid_json_returns_json_not_found(self) -> None:
        status, content_type, payload = self.request("POST", "/unknown", b"{}")

        self.assert_json_response(status, content_type, HTTPStatus.NOT_FOUND)
        self.assertEqual(payload["error"], "not found")

    def test_missing_project_field_returns_bad_request(self) -> None:
        status, content_type, payload = self.request("POST", "/projects", b"{}")

        self.assert_json_response(status, content_type, HTTPStatus.BAD_REQUEST)
        self.assertIn("missing field", payload["error"])
        self.assertIn("project_id", payload["error"])

    def test_invalid_json_on_known_post_path_returns_bad_request(self) -> None:
        status, content_type, payload = self.request("POST", "/projects", b"{invalid")

        self.assert_json_response(status, content_type, HTTPStatus.BAD_REQUEST)
        self.assertIn("Expecting property name", payload["error"])

    def test_missing_task_returns_bad_request(self) -> None:
        status, content_type, payload = self.request("GET", "/tasks/missing")

        self.assert_json_response(status, content_type, HTTPStatus.BAD_REQUEST)
        self.assertIn("task not found", payload["error"])
        self.assertIn("missing", payload["error"])

    def test_partial_request_body_times_out_and_server_can_drain(self) -> None:
        self.server.RequestHandlerClass.request_read_timeout = 0.1  # type: ignore[attr-defined]
        host, port = self.server.server_address
        client = socket.create_connection((host, port), timeout=2)
        self.addCleanup(client.close)
        client.sendall(
            b"POST /projects HTTP/1.1\r\n"
            b"Host: localhost\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: 8\r\n\r\n"
            b"{\"x"
        )
        client.settimeout(2)
        response = b""
        while b"\r\n\r\n" not in response or len(response) < int(response.split(b"Content-Length: ", 1)[1].split(b"\r\n", 1)[0]) + response.index(b"\r\n\r\n") + 4:
            response += client.recv(4096)
        self.assertIn(b"400", response)
        self.assertIn(b"request body read timed out", response)
        self.assertTrue(self.server.wait_for_request_drain(timeout=1.0))  # type: ignore[attr-defined]
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def test_slow_connections_cannot_create_threads_beyond_concurrency_limit(self) -> None:
        server = create_server(
            ControlService.in_memory("scripts/remote"),
            "127.0.0.1",
            0,
            max_concurrency=2,
        )
        server.RequestHandlerClass.request_read_timeout = 2.0  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        clients: list[socket.socket] = []
        try:
            host, port = server.server_address
            for _ in range(12):
                clients.append(socket.create_connection((host, port), timeout=2))

            deadline = time.monotonic() + 1.0
            peak_active_threads = 0
            while time.monotonic() < deadline:
                with server._request_condition:  # type: ignore[attr-defined]
                    active_threads = len(server._active_request_threads)  # type: ignore[attr-defined]
                peak_active_threads = max(peak_active_threads, active_threads)
                time.sleep(0.01)

            self.assertEqual(peak_active_threads, 2)
        finally:
            for client in clients:
                client.close()
            self.assertTrue(server.wait_for_request_drain(timeout=3.0))  # type: ignore[attr-defined]
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()
            self.assertFalse(thread.is_alive())

    def test_integration_errors_preserve_domain_code_and_http_status(self) -> None:
        class FailingService:
            error = IntegrationCommandError(
                "scope_violation", "path is outside scope", http_status=400,
                details={"integration_result_id": "integration-1"},
            )

            def execute_command(self, _payload):
                raise self.error

        service = FailingService()
        server = create_authenticated_server(
            service, "127.0.0.1", 0, "local-token"
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = server.server_address
            for code, expected_status in (
                ("scope_violation", HTTPStatus.BAD_REQUEST),
                ("conflict", HTTPStatus.CONFLICT),
                ("repository_lock_timeout", HTTPStatus.SERVICE_UNAVAILABLE),
            ):
                service.error = IntegrationCommandError(
                    code, f"integration failed: {code}",
                    http_status=expected_status.value,
                    details={"integration_result_id": "integration-1"},
                )
                request = Request(
                    f"http://{host}:{port}/v1/commands",
                    data=b'{"action":"integration_apply","command_id":"cmd"}',
                    method="POST",
                    headers={
                        "Authorization": "Bearer local-token",
                        "Content-Type": "application/json",
                    },
                )
                with self.assertRaises(HTTPError) as raised:
                    urlopen(request, timeout=5)
                with closing(raised.exception):
                    payload = json.loads(raised.exception.read())
                    self.assertEqual(raised.exception.code, expected_status.value)
                    self.assertEqual(payload["error"]["code"], code)
                    self.assertEqual(
                        payload["error"]["details"]["integration_result_id"],
                        "integration-1",
                    )
        finally:
            server.shutdown()
            thread.join(timeout=5)
            server.server_close()


if __name__ == "__main__":
    unittest.main()

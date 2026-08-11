import json
import threading
import unittest
from contextlib import closing
from http import HTTPStatus
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agent_dev_platform.control_service import ControlService
from agent_dev_platform.http_server import create_server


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


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from agent_dev_platform.config import load_settings
from agent_dev_platform.control_service import ControlService


class ControlRequestHandler(BaseHTTPRequestHandler):
    service: ControlService

    def do_GET(self) -> None:
        try:
            path = urlparse(self.path).path
            if path == "/health":
                self.send_json(HTTPStatus.OK, self.service.health())
                return
            if path.startswith("/tasks/"):
                self.send_json(HTTPStatus.OK, self.service.get_task(path.removeprefix("/tasks/")))
                return
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except (KeyError, ValueError) as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        try:
            path = urlparse(self.path).path
            payload = self.read_json()
            if path == "/projects":
                self.send_json(HTTPStatus.CREATED, self.service.create_project(payload))
                return
            if path == "/tasks":
                self.send_json(HTTPStatus.CREATED, self.service.create_task(payload))
                return
            if path == "/test-jobs":
                self.send_json(HTTPStatus.CREATED, self.service.create_test_job(payload))
                return
            if path.startswith("/test-jobs/") and path.endswith("/callback"):
                job_id = path.removeprefix("/test-jobs/").removesuffix("/callback").strip("/")
                self.send_json(HTTPStatus.OK, self.service.receive_test_callback(job_id, payload))
                return
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except KeyError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": f"missing field: {exc}"})
        except ValueError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("request body must be a JSON object")
        return data

    def send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status.value)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def create_server(service: ControlService, host: str, port: int) -> ThreadingHTTPServer:
    class BoundControlRequestHandler(ControlRequestHandler):
        pass

    BoundControlRequestHandler.service = service
    return ThreadingHTTPServer((host, port), BoundControlRequestHandler)


def main() -> None:
    settings = load_settings()
    service = ControlService.sqlite(settings.db_path, settings.scripts_dir)
    server = create_server(service, settings.http_host, settings.http_port)
    print(f"agent-dev-platform listening on http://{settings.http_host}:{settings.http_port}")
    server.serve_forever()


if __name__ == "__main__":
    main()

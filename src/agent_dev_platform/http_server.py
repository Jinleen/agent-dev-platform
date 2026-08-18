from __future__ import annotations

import json
import socket
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from agent_dev_platform.config import load_settings
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.control_service import (
    CommandError,
    CommandIdRequired,
    CommandNotFound,
    IntegrationCommandError,
    RevisionConflict,
    StateConflict,
    UnsupportedCommand,
)
from agent_dev_platform.control_plane.sqlite_store import IdempotencyConflict, FencingConflict, LeaseConflict, SnapshotConflict


class ControlRequestHandler(BaseHTTPRequestHandler):
    request_read_timeout = 5.0
    max_body_bytes = 1_048_576
    max_header_bytes = 64 * 1024
    service: ControlService
    auth_token: str | None = None
    stop_callback: Any = None
    protect_legacy: bool = False

    def setup(self) -> None:
        super().setup()
        # The server acquires capacity before creating this handler thread.
        has_slot = getattr(self.server, "_has_request_slot", None)
        self._request_slot = has_slot is None or has_slot(threading.current_thread())
        # A partial body must not hold a daemon request thread forever.
        self.connection.settimeout(self.request_read_timeout)

    def parse_request(self) -> bool:
        ok = super().parse_request()
        if not ok:
            return False
        header_bytes = sum(len(str(key)) + len(str(value)) + 4 for key, value in self.headers.items())
        if header_bytes > self.max_header_bytes:
            self.send_error(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, "request headers are too large")
            return False
        return True

    def finish(self) -> None:
        super().finish()

    def do_GET(self) -> None:
        if not getattr(self, "_request_slot", True):
            self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": {"code": "concurrency_limit", "message": "request concurrency limit reached"}})
            return
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if not path.startswith("/v1/") and self.protect_legacy:
                self.require_auth(required=True)
            if path.startswith("/v1/"):
                self.require_auth(required=True)
                if path == "/v1/health":
                    self.send_json(HTTPStatus.OK, {**self.service.health(), "version": "0.1.0"})
                    return
                if path == "/v1/capabilities":
                    self.send_json(HTTPStatus.OK, self.service.capabilities())
                    return
                if path == "/v1/events":
                    query = parse_qs(parsed.query, keep_blank_values=True)
                    unsupported = set(query) - {"page_size", "cursor"}
                    if unsupported:
                        raise CommandError(
                            "unsupported events query fields: "
                            + ", ".join(sorted(unsupported))
                        )
                    if any(len(values) != 1 for values in query.values()):
                        raise CommandError("events query fields must not be repeated")
                    if query.get("cursor") == [""]:
                        raise CommandError("invalid cursor")
                    payload = {
                        "action": "events",
                        **{key: values[0] for key, values in query.items()},
                    }
                    if "page_size" in payload:
                        try:
                            payload["page_size"] = int(payload["page_size"])
                        except (TypeError, ValueError) as exc:
                            raise CommandError(
                                "page_size must be a positive integer"
                            ) from exc
                    self.send_json(
                        HTTPStatus.OK, self.service.execute_command(payload)
                    )
                    return
                if path.startswith("/v1/runs/"):
                    run_id = path.removeprefix("/v1/runs/").strip("/")
                    if not run_id or "/" in run_id:
                        self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": "run not found"}})
                        return
                    try:
                        result = self.service.execute_command({"action": "run_status", "run_id": run_id})
                    except KeyError as exc:
                        self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": str(exc)}})
                        return
                    self.send_json(HTTPStatus.OK, result)
                    return
                self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "route_not_found", "message": "not found"}})
                return
            if path == "/health":
                self.send_json(HTTPStatus.OK, self.service.health())
                return
            if path.startswith("/tasks/"):
                self.send_json(HTTPStatus.OK, self.service.get_task(path.removeprefix("/tasks/")))
                return
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except CommandNotFound as exc:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": str(exc)}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except CommandError as exc:
            self.send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "error": {"code": exc.code, "message": str(exc)}},
            )
        except (KeyError, ValueError) as exc:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except socket.timeout:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": "request body read timed out"}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "request body read timed out"})
        except PermissionError as exc:
            self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": {"code": "unauthorized", "message": str(exc)}})
        except Exception as exc:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": {"code": "internal_error", "message": "internal server error"}})

    def do_POST(self) -> None:
        if not getattr(self, "_request_slot", True):
            self.send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": {"code": "concurrency_limit", "message": "request concurrency limit reached"}})
            return
        path = urlparse(self.path).path
        try:
            if not path.startswith("/v1/") and self.protect_legacy:
                self.require_auth(required=True)
            if path.startswith("/v1/"):
                self.require_auth(required=True)
                if path == "/v1/daemon/stop":
                    setattr(self.server, "_stop_request_thread", threading.current_thread())
                    target = self.stop_callback or self.server.shutdown
                    completed = threading.Event()
                    stop_result: dict[str, Any] = {}

                    def stop_and_signal() -> None:
                        try:
                            stop_result["completed"] = target() is not False
                        finally:
                            completed.set()

                    # ``shutdown`` must run outside the request handler, but
                    # the HTTP response should not claim completion while the
                    # daemon still owns its SQLite connection and lock.
                    threading.Thread(target=stop_and_signal, daemon=True, name="agent-dev-daemon-stop").start()
                    completed.wait(timeout=5)
                    result = "stopped" if stop_result.get("completed", False) else "stop_pending"
                    self.send_json(HTTPStatus.OK, {"ok": True, "result": {"status": result}})
                    return
                if path != "/v1/commands":
                    self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "route_not_found", "message": "not found"}})
                    return
                payload = self.read_json()
                result = self.service.execute_command(payload)
                self.send_json(HTTPStatus.OK, {"ok": True, "result": result})
                return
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
        except CommandNotFound as exc:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": {"code": "not_found", "message": str(exc)}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except IdempotencyConflict as exc:
            self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": {"code": "idempotency_conflict", "message": str(exc)}})
        except IntegrationCommandError as exc:
            self.send_json(
                HTTPStatus(exc.http_status),
                {
                    "ok": False,
                    "error": {
                        "code": exc.code,
                        "message": str(exc),
                        "details": exc.details,
                    },
                },
            )
        except RevisionConflict as exc:
            self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except StateConflict as exc:
            self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except (FencingConflict, LeaseConflict, SnapshotConflict) as exc:
            self.send_json(HTTPStatus.CONFLICT, {"ok": False, "error": {"code": "state_conflict", "message": str(exc)}})
        except CommandIdRequired as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except UnsupportedCommand as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except CommandError as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": exc.code, "message": str(exc)}})
        except KeyError as exc:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": f"missing field: {exc}"}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": f"missing field: {exc}"})
        except ValueError as exc:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": str(exc)}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except socket.timeout:
            if path.startswith("/v1/"):
                self.send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "error": {"code": "invalid_request", "message": "request body read timed out"}})
            else:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "request body read timed out"})
        except PermissionError as exc:
            self.send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": {"code": "unauthorized", "message": str(exc)}})
        except Exception as exc:
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": {"code": "internal_error", "message": "internal server error"}})

    def require_auth(self, *, required: bool = False) -> None:
        if not self.auth_token:
            if required:
                raise PermissionError("authenticated daemon endpoint is required")
            return
        authorization = self.headers.get("Authorization", "")
        expected = f"Bearer {self.auth_token}"
        import hmac
        if not hmac.compare_digest(authorization, expected):
            raise PermissionError("valid local bearer token is required")

    def read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if length < 0 or length > self.max_body_bytes:
            raise ValueError("request body is too large")
        try:
            raw = self.rfile.read(length) if length else b"{}"
        except (socket.timeout, TimeoutError) as exc:
            raise ValueError("request body read timed out") from exc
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


class _TrackedThreadingHTTPServer(ThreadingHTTPServer):
    # Keep request threads alive until their handler has returned, but do not
    # let server_close wait for the stop request itself. Daemon.stop performs
    # an explicit bounded drain of all other in-flight requests.
    daemon_threads = True
    block_on_close = False

    def __init__(self, *args: Any, max_concurrency: int = 32, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if max_concurrency <= 0:
            raise ValueError("max_concurrency must be positive")
        self._request_semaphore = threading.BoundedSemaphore(max_concurrency)
        self._request_condition = threading.Condition()
        self._active_request_threads: set[threading.Thread] = set()
        self._inflight_requests = 0
        self._stop_request_thread: threading.Thread | None = None

    def _begin_request(self, thread: threading.Thread, *, already_admitted: bool = False) -> None:
        with self._request_condition:
            if not already_admitted:
                self._inflight_requests += 1
            self._active_request_threads.add(thread)

    def _end_request(self, thread: threading.Thread) -> None:
        with self._request_condition:
            self._active_request_threads.discard(thread)
            self._inflight_requests -= 1
            self._request_condition.notify_all()

    def _has_request_slot(self, thread: threading.Thread) -> bool:
        with self._request_condition:
            return thread in self._active_request_threads

    def process_request(self, request: Any, client_address: Any) -> None:
        # ThreadingMixIn normally creates a thread before the handler can
        # inspect capacity. Reserve the slot here so slow or idle connections
        # cannot create an unbounded number of request threads.
        if not self._request_semaphore.acquire(blocking=False):
            self.shutdown_request(request)
            return
        with self._request_condition:
            self._inflight_requests += 1
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._request_condition:
                self._inflight_requests -= 1
                self._request_condition.notify_all()
            self._request_semaphore.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        thread = threading.current_thread()
        began_request = False
        try:
            self._begin_request(thread, already_admitted=True)
            began_request = True
            super().process_request_thread(request, client_address)
        finally:
            try:
                if began_request:
                    self._end_request(thread)
                else:
                    with self._request_condition:
                        self._inflight_requests -= 1
                        self._request_condition.notify_all()
            finally:
                self._request_semaphore.release()

    def wait_for_request_drain(self, *, timeout: float | None, exclude: threading.Thread | None = None) -> bool:
        import time
        end_at = None if timeout is None else time.monotonic() + timeout
        with self._request_condition:
            while True:
                excluded = 1 if exclude in self._active_request_threads else 0
                if self._inflight_requests - excluded <= 0:
                    return True
                if end_at is None:
                    self._request_condition.wait()
                    continue
                left = end_at - time.monotonic()
                if left <= 0:
                    return False
                self._request_condition.wait(timeout=left)


def create_server(service: ControlService, host: str, port: int, *, token: str | None = None, max_body_bytes: int = 1_048_576, max_header_bytes: int = 64 * 1024, max_concurrency: int = 32) -> ThreadingHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("legacy HTTP server must use a loopback host")
    class BoundControlRequestHandler(ControlRequestHandler):
        pass

    BoundControlRequestHandler.service = service
    BoundControlRequestHandler.auth_token = token
    BoundControlRequestHandler.protect_legacy = token is not None
    BoundControlRequestHandler.max_body_bytes = max_body_bytes
    BoundControlRequestHandler.max_header_bytes = max_header_bytes
    return _TrackedThreadingHTTPServer((host, port), BoundControlRequestHandler, max_concurrency=max_concurrency)


def create_authenticated_server(service: ControlService, host: str, port: int, token: str, *, stop_callback: Any = None, protect_legacy: bool = True, max_body_bytes: int = 1_048_576, max_header_bytes: int = 64 * 1024, max_concurrency: int = 32) -> ThreadingHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("authenticated HTTP server must use a loopback host")
    class BoundControlRequestHandler(ControlRequestHandler):
        pass

    BoundControlRequestHandler.service = service
    BoundControlRequestHandler.auth_token = token
    BoundControlRequestHandler.stop_callback = stop_callback
    BoundControlRequestHandler.protect_legacy = protect_legacy
    BoundControlRequestHandler.max_body_bytes = max_body_bytes
    BoundControlRequestHandler.max_header_bytes = max_header_bytes
    return _TrackedThreadingHTTPServer((host, port), BoundControlRequestHandler, max_concurrency=max_concurrency)


def main() -> None:
    from agent_dev_platform.interfaces.daemon import Daemon
    daemon = Daemon(load_settings())
    daemon.start(background=False)


if __name__ == "__main__":
    main()

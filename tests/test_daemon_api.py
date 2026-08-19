import json
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from agent_dev_platform.config import Settings
from agent_dev_platform.interfaces.daemon import Daemon, DaemonEndpoint, DaemonLockError
from agent_dev_platform.http_server import create_authenticated_server
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.control_plane.models import Event


class DaemonApiTests(unittest.TestCase):
    def test_lock_open_failure_resets_startup_latch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            with patch(
                "agent_dev_platform.interfaces.daemon.Path.open",
                side_effect=OSError("lock open failed"),
            ), self.assertRaisesRegex(OSError, "lock open failed"):
                daemon.start()

            self.assertFalse(daemon._starting)
            self.assertIsNone(daemon._start_owner)
            self.assertTrue(daemon._start_complete.is_set())

    def test_http_thread_start_failure_closes_unserved_server_without_shutdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
            )

            class UnservedServer:
                server_address = ("127.0.0.1", 43210)

                def __init__(self) -> None:
                    self.closed = False

                def serve_forever(self) -> None:
                    return None

                def shutdown(self) -> None:
                    raise AssertionError("shutdown must not run before serve_forever")

                def server_close(self) -> None:
                    self.closed = True

            server = UnservedServer()
            daemon = Daemon(settings)
            with patch(
                "agent_dev_platform.http_server.create_authenticated_server",
                return_value=server,
            ), patch(
                "agent_dev_platform.interfaces.daemon.threading.Thread.start",
                side_effect=RuntimeError("thread start failed"),
            ), self.assertRaisesRegex(RuntimeError, "thread start failed"):
                daemon.start()

            self.assertTrue(server.closed)
            self.assertIsNone(daemon._lock_handle)

    def test_endpoint_is_not_published_before_maintenance_thread_starts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint_states: list[bool] = []
            real_start = threading.Thread.start

            def start_thread(thread: threading.Thread) -> None:
                if thread.name == "agent-dev-maintenance":
                    endpoint_states.append(Path(settings.endpoint_path).exists())
                    raise RuntimeError("maintenance start failed")
                real_start(thread)

            with patch.object(
                threading.Thread, "start", autospec=True, side_effect=start_thread
            ), self.assertRaisesRegex(RuntimeError, "maintenance start failed"):
                daemon.start()

            self.assertEqual(endpoint_states, [False])
            self.assertFalse(Path(settings.endpoint_path).exists())
            self.assertIsNone(daemon._lock_handle)

    def test_get_events_paginates_without_duplicates_or_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            assert daemon.service is not None
            store = daemon.service.control_plane_store
            expected = [f"event-http-page-{index}" for index in range(5)]
            for event_id in expected:
                store.append_event(Event(
                    event_id=event_id, kind="http.pagination", entity_id=event_id,
                    payload={},
                ))
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()
            cursor = None
            observed: list[str] = []
            page_lengths: list[int] = []

            while True:
                query = "page_size=2"
                if cursor is not None:
                    from urllib.parse import quote
                    query += "&cursor=" + quote(cursor, safe="")
                request = Request(
                    f"http://{endpoint.host}:{endpoint.port}/v1/events?{query}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                with urlopen(request, timeout=5) as response:
                    page = json.loads(response.read().decode("utf-8"))
                page_lengths.append(len(page["events"]))
                observed.extend(item["event_id"] for item in page["events"])
                cursor = page["next_cursor"]
                if cursor is None:
                    break

            self.assertEqual(len(observed), len(set(observed)))
            self.assertTrue(set(expected).issubset(observed))
            self.assertGreater(len(page_lengths), 1)
            self.assertLessEqual(max(page_lengths), 2)
            for invalid_query in (
                "unknown=value",
                "page_size=1&page_size=2",
                "cursor=",
            ):
                with self.subTest(query=invalid_query), self.assertRaises(
                    HTTPError
                ) as invalid:
                    urlopen(Request(
                        f"http://{endpoint.host}:{endpoint.port}/v1/events?{invalid_query}",
                        headers={"Authorization": f"Bearer {token}"},
                    ), timeout=5)
                self.assertEqual(invalid.exception.code, 400)
                error = json.loads(invalid.exception.read().decode("utf-8"))
                self.assertEqual(error["error"]["code"], "invalid_command")
                invalid.exception.close()

    def test_daemon_state_remains_private_under_permissive_umask(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
                checkout_root=str(root / "checkouts"), artifact_root=str(root / "artifacts"),
            )
            previous = os.umask(0)
            daemon = None
            try:
                daemon = Daemon(settings)
                daemon.start()
            finally:
                os.umask(previous)
                if daemon is not None:
                    daemon.stop()
            for directory in (Path(settings.data_dir), Path(settings.checkout_root), Path(settings.artifact_root)):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            for path in (Path(settings.db_path), Path(settings.daemon_lock_path)):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_startup_reconciliation_failure_does_not_block_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            with patch("agent_dev_platform.interfaces.daemon.Integrator.reconcile_commits", side_effect=RuntimeError("damaged checkout")):
                daemon = Daemon(settings)
                endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            self.assertTrue(endpoint.port > 0)
            assert daemon.service is not None
            self.assertTrue(any(event.kind == "integration.reconciliation" and event.payload.get("status") == "blocked" for event in daemon.service.control_plane_store.events()))

    def test_maintenance_loop_drives_coordinator_and_integrator(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
                maintenance_interval_seconds=0.05,
            )
            daemon = Daemon(settings)
            daemon.start()
            self.addCleanup(daemon.stop)
            assert daemon.service is not None
            coordinator = daemon.service.coordinator
            self.assertIsNotNone(coordinator)
            calls = {"provider": 0, "integration": 0}

            def provider_tick(*, now=None):
                calls["provider"] += 1
                return ()

            def integration_tick(*, fencing_token, bound_only=False):
                self.assertTrue(bound_only)
                calls["integration"] += 1
                return ()

            coordinator.maintenance_tick = provider_tick  # type: ignore[method-assign]
            assert daemon._maintenance_integrator is not None
            daemon._maintenance_integrator.reconcile_commits = integration_tick  # type: ignore[method-assign]
            deadline = __import__("time").monotonic() + 2
            while __import__("time").monotonic() < deadline and min(calls.values()) == 0:
                threading.Event().wait(0.02)
            self.assertGreater(calls["provider"], 0)
            self.assertGreater(calls["integration"], 0)

    def test_stop_defers_cleanup_when_maintenance_tick_exceeds_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"),
                daemon_lock_path=str(root / "data" / "daemon.lock"),
                maintenance_interval_seconds=0.01,
                maintenance_stop_timeout_seconds=0.05,
            )
            daemon = Daemon(settings)
            daemon.start()
            assert daemon.service is not None
            entered = threading.Event()
            release = threading.Event()
            coordinator = daemon.service.coordinator
            self.assertIsNotNone(coordinator)

            def blocked_tick(*, now=None):
                entered.set()
                release.wait(timeout=2)
                return ()

            coordinator.maintenance_tick = blocked_tick  # type: ignore[method-assign]
            self.assertTrue(entered.wait(timeout=2))
            self.assertFalse(daemon.stop())
            self.assertIsNotNone(daemon._lock_handle)
            release.set()
            deadline = __import__("time").monotonic() + 3
            while __import__("time").monotonic() < deadline and daemon._lock_handle is not None:
                threading.Event().wait(0.02)
            self.assertIsNone(daemon._lock_handle)

    def test_endpoint_persists_pid_start_time_and_rejects_pid_reuse_or_legacy_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            payload = json.loads(Path(settings.endpoint_path).read_text(encoding="utf-8"))
            self.assertEqual(payload["pid_start_time"], endpoint.pid_start_time)
            self.assertTrue(endpoint.pid_start_time)

            payload["pid_start_time"] = str(int(endpoint.pid_start_time) + 1)
            Path(settings.endpoint_path).write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "identity does not match"):
                DaemonEndpoint.from_path(settings.endpoint_path)

            payload.pop("pid_start_time")
            Path(settings.endpoint_path).write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "start time is required"):
                DaemonEndpoint.from_path(settings.endpoint_path)

    def test_daemon_publishes_authenticated_loopback_endpoint_and_cleans_up(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            self.assertTrue(Path(endpoint.token_path).stat().st_mode & 0o077 == 0)
            self.assertEqual(endpoint, type(endpoint).from_path(settings.endpoint_path))
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()
            url = f"http://{endpoint.host}:{endpoint.port}/v1/health"
            with self.assertRaises(HTTPError) as denied:
                urlopen(Request(url), timeout=5)
            with denied.exception:
                self.assertEqual(denied.exception.code, 401)
            with urlopen(Request(url, headers={"Authorization": f"Bearer {token}"}), timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertEqual(payload["status"], "ok")
            with self.assertRaises(DaemonLockError):
                Daemon(settings).start()
            daemon.stop()
            self.assertFalse(Path(settings.endpoint_path).exists())

    def test_authenticated_unknown_route_and_malformed_json_have_stable_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = ControlService.in_memory("scripts/remote")
            server = create_authenticated_server(service, "127.0.0.1", 0, "token")
            self.addCleanup(server.server_close)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=5)))
            host, port = server.server_address[:2]
            url = f"http://{host}:{port}/v1/unknown"
            with self.assertRaises(HTTPError) as exc:
                urlopen(Request(url, data=b"{bad", method="POST"), timeout=5)
            with exc.exception:
                self.assertEqual(exc.exception.code, 401)
            with self.assertRaises(HTTPError) as exc:
                urlopen(Request(url, data=b"{}", headers={"Authorization": "Bearer token"}, method="POST"), timeout=5)
            with exc.exception:
                self.assertEqual(exc.exception.code, 404)

    def test_authenticated_server_tracks_and_drains_inflight_request_threads(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        server = create_authenticated_server(service, "127.0.0.1", 0, "token")
        self.addCleanup(server.server_close)
        current = threading.current_thread()
        server._begin_request(current)  # type: ignore[attr-defined]
        self.assertFalse(server.wait_for_request_drain(timeout=0.01))  # type: ignore[attr-defined]
        server._end_request(current)  # type: ignore[attr-defined]
        self.assertTrue(server.wait_for_request_drain(timeout=0.1))  # type: ignore[attr-defined]

    def test_request_drain_can_wait_past_bounded_timeout_without_releasing_generation(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        server = create_authenticated_server(service, "127.0.0.1", 0, "token")
        self.addCleanup(server.server_close)
        request_thread = threading.current_thread()
        server._begin_request(request_thread)  # type: ignore[attr-defined]
        finished = threading.Event()

        def wait_forever() -> None:
            self.assertTrue(server.wait_for_request_drain(timeout=None))  # type: ignore[attr-defined]
            finished.set()

        waiter = threading.Thread(target=wait_forever, daemon=True)
        waiter.start()
        self.assertFalse(finished.wait(timeout=0.05))
        self.assertFalse(server.wait_for_request_drain(timeout=0.01))  # type: ignore[attr-defined]
        server._end_request(request_thread)  # type: ignore[attr-defined]
        self.assertTrue(finished.wait(timeout=1))
        waiter.join(timeout=1)

    def test_daemon_stop_keeps_lock_until_a_real_inflight_request_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.addCleanup(daemon.stop)
            assert daemon.service is not None
            assert daemon._server is not None
            entered = threading.Event()
            release = threading.Event()
            bounded_drain_seen = threading.Event()
            response_errors: list[BaseException] = []
            original_health = daemon.service.health
            original_drain = daemon._server.wait_for_request_drain

            def blocking_health() -> dict[str, str]:
                entered.set()
                if not release.wait(timeout=5):
                    raise RuntimeError("test request was not released")
                return original_health()

            def controlled_drain(*, timeout, exclude=None):
                if timeout == 5.0:
                    bounded_drain_seen.set()
                    return False
                return original_drain(timeout=timeout, exclude=exclude)

            daemon.service.health = blocking_health  # type: ignore[method-assign]
            daemon._server.wait_for_request_drain = controlled_drain  # type: ignore[attr-defined]
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()

            def request_health() -> None:
                try:
                    request = Request(
                        f"http://{endpoint.host}:{endpoint.port}/v1/health",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    with urlopen(request, timeout=10) as response:
                        response.read()
                except BaseException as exc:  # Keep assertion on the test thread.
                    response_errors.append(exc)

            request_thread = threading.Thread(target=request_health, daemon=True)
            request_thread.start()
            self.assertTrue(entered.wait(timeout=2))
            stop_thread = threading.Thread(target=daemon.stop, daemon=True)
            stop_thread.start()
            self.assertTrue(bounded_drain_seen.wait(timeout=2))
            self.assertTrue(stop_thread.is_alive())
            with self.assertRaises(DaemonLockError):
                Daemon(settings).start()
            release.set()
            stop_thread.join(timeout=5)
            request_thread.join(timeout=5)
            self.assertFalse(stop_thread.is_alive())
            self.assertFalse(request_thread.is_alive())
            self.assertEqual(response_errors, [])

            restarted = Daemon(settings)
            restarted.start()
            restarted.stop()

    def test_v1_is_never_exposed_by_legacy_unauthenticated_server(self) -> None:
        service = ControlService.in_memory("scripts/remote")
        server = __import__("agent_dev_platform.http_server", fromlist=["create_server"]).create_server(service, "127.0.0.1", 0)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=5)))
        host, port = server.server_address[:2]
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(f"http://{host}:{port}/v1/health"), timeout=5)
        with exc.exception:
            self.assertEqual(exc.exception.code, 401)

    def test_authenticated_server_rejects_non_loopback_bind(self) -> None:
        with self.assertRaisesRegex(ValueError, "loopback"):
            create_authenticated_server(
                ControlService.in_memory("scripts/remote"),
                "0.0.0.0",
                0,
                "token",
            )

    def test_v1_errors_use_stable_envelope_and_status_mapping(self) -> None:
        service = ControlService.sqlite(":memory:", "scripts/remote")
        service.activate_daemon("daemon", "epoch")
        server = create_authenticated_server(service, "127.0.0.1", 0, "token")
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(timeout=5), service.close()))
        host, port = server.server_address[:2]

        def post(payload: bytes) -> tuple[int, dict]:
            request = Request(
                f"http://{host}:{port}/v1/commands",
                data=payload,
                headers={"Authorization": "Bearer token", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                response = urlopen(request, timeout=5)
            except HTTPError as exc:
                response = exc
            with response:
                return response.getcode(), json.loads(response.read().decode("utf-8"))

        status, payload = post(b'{"action":"not-a-command","command_id":"c1"}')
        self.assertEqual(status, 400)
        self.assertEqual(payload["ok"], False)
        self.assertEqual(payload["error"]["code"], "unsupported_action")

        status, payload = post(b'{"action":"run_start","run_id":"missing"}')
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "command_id_required")

        status, payload = post(b'{"action":"run_start","command_id":"missing-field"}')
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_request")

        status, payload = post(b'{"action":"health","command_id":"same"}')
        self.assertEqual(status, 200)
        self.assertEqual(payload["ok"], True)
        status, payload = post(b'{"action":"events","command_id":"same"}')
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "idempotency_conflict")

        request = Request(
            f"http://{host}:{port}/v1/runs/missing",
            headers={"Authorization": "Bearer token"},
        )
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as exc:
            response = exc
        with response:
            self.assertEqual(response.getcode(), 404)
            payload = json.loads(response.read().decode("utf-8"))
        self.assertEqual(payload["error"]["code"], "not_found")

    def test_restart_replaces_stale_endpoint_without_removing_new_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"), endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            Path(settings.data_dir).mkdir()
            Path(settings.endpoint_path).write_text('{"host":"127.0.0.1","port":1,"token_path":"%s","instance_id":"stale","epoch":"old","pid":999999}' % (root / "data" / "token"), encoding="utf-8")
            daemon = Daemon(settings)
            endpoint = daemon.start()
            self.assertNotEqual(endpoint.instance_id, "stale")
            daemon.stop()
            self.assertFalse(Path(settings.endpoint_path).exists())

    def test_daemon_restart_keeps_durable_events_and_uses_new_epoch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"), endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            first = Daemon(settings)
            endpoint_one = first.start()
            first.service.control_plane_store.append_event(__import__("agent_dev_platform.control_plane.models", fromlist=["Event"]).Event(kind="test", entity_id="e", payload={}))
            first.stop()
            second = Daemon(settings)
            endpoint_two = second.start()
            self.addCleanup(second.stop)
            self.assertNotEqual(endpoint_one.epoch, endpoint_two.epoch)
            self.assertEqual(len(second.service.control_plane_store.events()), 1)

    def test_http_stop_releases_daemon_resources_and_restart_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote", http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"), endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            endpoint = daemon.start()
            token = Path(endpoint.token_path).read_text(encoding="utf-8").strip()
            request = Request(
                f"http://{endpoint.host}:{endpoint.port}/v1/daemon/stop",
                data=b"{}", method="POST", headers={"Authorization": f"Bearer {token}"},
            )
            with urlopen(request, timeout=5):
                pass
            for _ in range(20):
                if daemon._lock_handle is None:
                    break
                threading.Event().wait(0.05)
            self.assertIsNone(daemon._lock_handle)
            self.assertIsNone(daemon._server)
            self.assertIsNone(daemon.service)
            self.assertFalse(Path(settings.endpoint_path).exists())
            restarted = Daemon(settings)
            restarted.start()
            restarted.stop()

    def test_concurrent_stop_calls_are_idempotent_and_release_lock_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            daemon.start()
            errors: list[BaseException] = []

            def stop() -> None:
                try:
                    daemon.stop()
                except BaseException as exc:  # pragma: no cover - assertion below
                    errors.append(exc)

            threads = [threading.Thread(target=stop) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=5)
            self.assertEqual(errors, [])
            self.assertFalse(Path(settings.endpoint_path).exists())
            restarted = Daemon(settings)
            restarted.start()
            restarted.stop()

    def test_stop_waits_for_starting_daemon_before_releasing_lock(self) -> None:
        """A stop racing startup must not strand a serving daemon unlocked."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = Settings(
                db_path=str(root / "state.sqlite"), scripts_dir="scripts/remote",
                http_host="127.0.0.1", http_port=0,
                data_dir=str(root / "data"), token_path=str(root / "data" / "token"),
                endpoint_path=str(root / "data" / "endpoint.json"), daemon_lock_path=str(root / "data" / "daemon.lock"),
            )
            daemon = Daemon(settings)
            entered = threading.Event()
            release = threading.Event()
            started: list[object] = []
            errors: list[BaseException] = []
            real_sqlite = ControlService.sqlite

            def delayed_sqlite(*args: object, **kwargs: object) -> ControlService:
                entered.set()
                if not release.wait(timeout=5):
                    raise AssertionError("test did not release startup")
                return real_sqlite(*args, **kwargs)

            def start() -> None:
                try:
                    started.append(daemon.start())
                except BaseException as exc:  # pragma: no cover - assertion below
                    errors.append(exc)

            stop_finished = threading.Event()
            with patch.object(ControlService, "sqlite", side_effect=delayed_sqlite):
                starter = threading.Thread(target=start)
                starter.start()
                self.assertTrue(entered.wait(timeout=5))

                stopper = threading.Thread(target=lambda: (daemon.stop(), stop_finished.set()))
                stopper.start()
                self.assertFalse(stop_finished.wait(timeout=0.2))

                release.set()
                starter.join(timeout=5)
                stopper.join(timeout=5)

            self.assertFalse(starter.is_alive())
            self.assertFalse(stopper.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(started), 1)
            self.assertIsNone(daemon._lock_handle)
            self.assertIsNone(daemon._server)
            self.assertFalse(Path(settings.endpoint_path).exists())

            # The startup lock remains authoritative until the coordinated
            # stop has completed, so a fresh daemon can start safely now.
            restarted = Daemon(settings)
            restarted.start()
            restarted.stop()


if __name__ == "__main__":
    unittest.main()

"""单机控制面 daemon：单写者锁、loopback HTTP 与可恢复 endpoint。"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import secrets
import stat as stat_module
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from agent_dev_platform.config import Settings, load_settings
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.control_plane.models import Event, Run
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.integrator import Integrator
from agent_dev_platform.execution.providers.base import WorkerProvider
from agent_dev_platform.workspace.git import CheckoutManager, GitRepositoryInspector
from agent_dev_platform.workspace.fs_guard import ensure_local_filesystem


class DaemonLockError(RuntimeError):
    """已有 daemon 持有当前用户级控制面锁。"""


def read_secure_token(path: str | Path, *, allowed_dir: str | Path | None = None) -> str:
    """Read a token only from a private, current-user-owned regular file."""
    raw_path = Path(path).expanduser()
    if not raw_path.is_absolute() or raw_path.is_symlink():
        raise ValueError("daemon token path must be an absolute regular file")
    token_path = raw_path.resolve(strict=False)
    if allowed_dir is not None:
        root = Path(allowed_dir).expanduser().resolve(strict=False)
        if not token_path.is_relative_to(root):
            raise ValueError("daemon token path must remain inside data directory")
    try:
        token_stat = token_path.stat()
        token = token_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError("daemon token file is unavailable") from exc
    if (
        not stat_module.S_ISREG(token_stat.st_mode)
        or token_stat.st_uid != os.getuid()
        or token_stat.st_mode & 0o077
    ):
        raise ValueError("daemon token file must be a current-user-owned 0600 regular file")
    if len(token) < 32:
        raise ValueError("daemon token is invalid")
    return token


@dataclass(frozen=True)
class DaemonEndpoint:
    host: str
    port: int
    token_path: str
    instance_id: str
    epoch: str
    pid: int
    version: str = "0.1.0"
    # Linux process start-time ticks (the 22nd field of /proc/<pid>/stat).
    # This is intentionally persisted alongside the PID: PIDs are reusable,
    # so a live PID alone is not sufficient to authenticate an endpoint.
    pid_start_time: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "token_path": self.token_path,
            "instance_id": self.instance_id,
            "epoch": self.epoch,
            "pid": self.pid,
            "pid_start_time": self.pid_start_time,
            "version": self.version,
        }

    @classmethod
    def from_path(cls, path: str | Path) -> "DaemonEndpoint":
        raw_endpoint_path = Path(path).expanduser()
        if raw_endpoint_path.is_symlink():
            raise ValueError("daemon endpoint path must not be a symlink")
        endpoint_path = raw_endpoint_path.resolve()
        stat = endpoint_path.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077 or not endpoint_path.is_file():
            raise ValueError("daemon endpoint must be a current-user-owned 0600 regular file")
        payload = json.loads(endpoint_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("endpoint discovery must be a JSON object")
        try:
            raw_pid_start_time = payload["pid_start_time"]
        except (KeyError, TypeError, ValueError) as exc:
            # Endpoint files written by older generations do not carry a
            # process identity proof.  Refuse them rather than falling back
            # to an insecure PID-only check.
            raise ValueError("daemon endpoint pid start time is required") from exc
        if not isinstance(raw_pid_start_time, str) or not raw_pid_start_time.isdigit():
            raise ValueError("daemon endpoint pid start time is invalid")
        pid_start_time = raw_pid_start_time
        endpoint = cls(
            host=str(payload["host"]), port=int(payload["port"]),
            token_path=str(payload["token_path"]), instance_id=str(payload["instance_id"]),
            epoch=str(payload["epoch"]), pid=int(payload["pid"]), version=str(payload.get("version", "0.1.0")),
            pid_start_time=pid_start_time,
        )
        raw_token_path = Path(endpoint.token_path).expanduser()
        if raw_token_path.is_symlink():
            raise ValueError("daemon token path must not be a symlink")
        token_path = raw_token_path.resolve()
        if not token_path.is_relative_to(endpoint_path.parent):
            raise ValueError("daemon token path must remain inside endpoint data directory")
        if endpoint.pid <= 0 or not endpoint.instance_id or not endpoint.epoch or not endpoint.pid_start_time:
            raise ValueError("daemon endpoint identity is invalid")
        try:
            os.kill(endpoint.pid, 0)
        except ProcessLookupError as exc:
            raise ValueError("daemon endpoint process is not active") from exc
        except PermissionError as exc:
            raise ValueError("daemon endpoint process cannot be verified") from exc
        try:
            current_start_time = _read_pid_start_time(endpoint.pid)
        except (OSError, ValueError) as exc:
            raise ValueError("daemon endpoint process start time cannot be verified") from exc
        if current_start_time != endpoint.pid_start_time:
            raise ValueError("daemon endpoint process identity does not match")
        return endpoint


def _read_pid_start_time(pid: int) -> str:
    """Read Linux ``/proc/<pid>/stat`` field 22 as an opaque string.

    The command name (field 2) may contain spaces or ``)``; using the final
    closing parenthesis before splitting avoids shifting the field indexes.
    Any missing/malformed value is treated as unverifiable by callers.
    """
    if pid <= 0:
        raise ValueError("pid must be positive")
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    closing = raw.rfind(")")
    if closing < 0:
        raise ValueError("malformed process stat")
    fields = raw[closing + 2 :].split()
    # After removing ``pid (comm)``, index 19 is the original field 22
    # (starttime): index 0 is state (field 3).
    if len(fields) <= 19 or not fields[19].isdigit():
        raise ValueError("malformed process start time")
    return fields[19]


class Daemon:
    def __init__(self, settings: Settings | None = None, *, provider_resolver: Callable[[str], WorkerProvider | None] | None = None) -> None:
        self.settings = settings or load_settings()
        if self.settings.http_host not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("daemon http_host must be a loopback address")
        self.data_dir = Path(self.settings.data_dir).expanduser().resolve(strict=False)
        self._ensure_private_directory(self.data_dir)
        self.filesystem = ensure_local_filesystem(
            self.data_dir,
            label="daemon data directory",
            strict=self.settings.security_mode == "strict-local",
        )
        configured_checkout_root = self.settings.checkout_root
        configured_artifact_root = self.settings.artifact_root
        configured_token_path = self.settings.token_path
        configured_endpoint_path = self.settings.endpoint_path
        configured_lock_path = self.settings.daemon_lock_path
        configured_capability_report_path = self.settings.capability_report_path
        if configured_checkout_root == "~/.agent-dev-platform/checkouts":
            configured_checkout_root = str(self.data_dir / "checkouts")
        if configured_artifact_root == "~/.agent-dev-platform/artifacts":
            configured_artifact_root = str(self.data_dir / "artifacts")
        if configured_token_path == "~/.agent-dev-platform/token":
            configured_token_path = str(self.data_dir / "token")
        if configured_endpoint_path == "~/.agent-dev-platform/endpoint.json":
            configured_endpoint_path = str(self.data_dir / "endpoint.json")
        if configured_lock_path == "~/.agent-dev-platform/daemon.lock":
            configured_lock_path = str(self.data_dir / "daemon.lock")
        if configured_capability_report_path == "~/.agent-dev-platform/codex-capabilities.json":
            configured_capability_report_path = str(self.data_dir / "codex-capabilities.json")
        self.checkout_root = Path(configured_checkout_root).expanduser().resolve(strict=False)
        self.artifact_root = Path(configured_artifact_root).expanduser().resolve(strict=False)
        self._ensure_private_directory(self.checkout_root)
        self._ensure_private_directory(self.artifact_root)
        self.lock_path = Path(configured_lock_path).expanduser().resolve(strict=False)
        self.endpoint_path = Path(configured_endpoint_path).expanduser().resolve(strict=False)
        self.token_path = Path(configured_token_path).expanduser().resolve(strict=False)
        self.capability_report_path = Path(configured_capability_report_path).expanduser().resolve(strict=False)
        for candidate, label in (
            (self.endpoint_path, "endpoint_path"),
            (self.token_path, "token_path"),
            (self.lock_path, "daemon_lock_path"),
            (self.capability_report_path, "capability_report_path"),
        ):
            if not candidate.is_relative_to(self.data_dir):
                raise ValueError(f"{label} must remain inside data_dir")
        self._lock_handle = None
        self._server = None
        self._thread: threading.Thread | None = None
        self._serving_thread: threading.Thread | None = None
        self._maintenance_thread: threading.Thread | None = None
        self._maintenance_stop = threading.Event()
        self._maintenance_integrator: Integrator | None = None
        self.service: ControlService | None = None
        self.endpoint: DaemonEndpoint | None = None
        self.provider_resolver = provider_resolver
        self._lifecycle_lock = threading.RLock()
        self._starting = False
        self._start_owner: int | None = None
        self._start_complete = threading.Event()
        self._start_complete.set()
        self._stop_complete = threading.Event()
        self._stop_complete.set()

    def start(self, *, background: bool = True) -> DaemonEndpoint:
        while True:
            with self._lifecycle_lock:
                if self._starting:
                    if self._start_owner == threading.get_ident():
                        raise RuntimeError("daemon start is reentrant")
                    wait_for_start = self._start_complete
                else:
                    wait_for_start = None
                stopping = not self._stop_complete.is_set()
                if wait_for_start is None and self._lock_handle is not None and not stopping:
                    return self.endpoint  # type: ignore[return-value]
                if wait_for_start is None and not stopping:
                    self._starting = True
                    self._start_owner = threading.get_ident()
                    self._start_complete.clear()
                    break
            if wait_for_start is not None:
                wait_for_start.wait()
                continue
            # Do not wait while holding the lifecycle lock: the stop owner
            # needs it to publish completion and release the process lock.
            if not self._stop_complete.wait(timeout=10):
                raise RuntimeError("daemon stop did not complete before restart")
        handle = None
        try:
            handle = self.lock_path.open("a+", encoding="utf-8")
            os.fchmod(handle.fileno(), 0o600)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException as exc:
            if handle is not None:
                handle.close()
            with self._lifecycle_lock:
                self._starting = False
                self._start_owner = None
                self._start_complete.set()
            if isinstance(exc, BlockingIOError):
                raise DaemonLockError(
                    "another daemon already owns the control-plane lock"
                ) from exc
            raise
        assert handle is not None
        with self._lifecycle_lock:
            self._lock_handle = handle
        try:
            # Once the process lock is ours, an endpoint left by a crashed
            # generation is stale by definition.  Remove it before any bind
            # attempt so a later failed start cannot leave a misleading
            # discovery record.
            self.endpoint_path.unlink(missing_ok=True)
            token = self._ensure_token()
            instance_id = f"daemon-{os.getpid()}-{secrets.token_hex(4)}"
            epoch = secrets.token_hex(16)
            if self.settings.security_mode == "strict-local":
                # Reject an unsafe database mount before SQLite opens WAL or
                # creates any files. This is intentionally before
                # ControlService.sqlite, not merely a post-initialization
                # diagnostic.
                ensure_local_filesystem(self.settings.db_path, label="SQLite database", strict=True)
            self.service = ControlService.sqlite(
                self.settings.db_path,
                self.settings.scripts_dir,
                discovery_options={
                    "allowed_root": self.settings.workspace_root,
                    "max_depth": self.settings.discovery_max_depth,
                    "max_repositories": self.settings.discovery_max_repositories,
                    "max_scan_bytes": self.settings.discovery_max_scan_bytes,
                    "max_directories": self.settings.discovery_max_directories,
                    "max_entries": self.settings.discovery_max_entries,
                },
            )
            self._harden_state_files()
            self.service.trusted_operators = frozenset(self.settings.trusted_operators or ("operator",))
            self.service.provider_max_runtime_seconds = self.settings.provider_max_runtime_seconds
            artifact_store = ArtifactStore(
                self.artifact_root,
                self.service.control_plane_store,
                lock_timeout_seconds=self.settings.artifact_lock_timeout_seconds,
                strict_local=self.settings.security_mode == "strict-local",
            )
            self.service.artifact_store = artifact_store
            self.service.activate_daemon(instance_id, epoch, artifact_store=artifact_store)
            artifact_store.fencing_token = self.service.fencing_token
            # Normal worker_start commands use the same provider and checkout
            # boundaries as crash recovery; keeping both on the daemon avoids
            # a second, less-audited execution path.
            self.service.provider_resolver = self.provider_resolver or self._default_provider_resolver
            self.service.checkout_manager = CheckoutManager(
                self.checkout_root, self.service.control_plane_store, GitRepositoryInspector(strict_local=self.settings.security_mode == "strict-local"), strict_local=self.settings.security_mode == "strict-local"
            )
            # Resume provider executions while their durable identities and
            # leases are still available.  Only failed/unprovable identities
            # enter the stale-recovery path below.
            live_attempt_ids: tuple[str, ...] = ()
            if self.service.coordinator is not None:
                resolver = self.provider_resolver or self._default_provider_resolver
                live_attempt_ids = self.service.coordinator.recover_persisted_providers(resolver)
                # A new daemon generation owns recovery of every non-terminal
                # Run. Resumed attempts are explicitly kept live; all other
                # leases/attempts are fenced before publishing the endpoint.
                for run in self.service.control_plane_store.query(Run):  # type: ignore[union-attr]
                    if not run.is_terminal:
                        self.service.coordinator.recover_run(
                            run.run_id,
                            force_stale=True,
                            live_attempt_ids=live_attempt_ids,
                        )
                # Reconcile the durable half of any Git commit that crossed a
                # daemon crash. This is conservative and only adopts an
                # exact tree/grant match.
                inspector = GitRepositoryInspector()
                integrator = Integrator(
                    self.service.control_plane_store,
                    inspector,
                    CheckoutManager(self.checkout_root, self.service.control_plane_store, inspector, strict_local=self.settings.security_mode == "strict-local"),
                    artifact_store,
                    lock_timeout_seconds=self.settings.integration_lock_timeout_seconds,
                )
                self.service.integrator = integrator
                self._maintenance_integrator = integrator
                try:
                    integrator.reconcile_commits(fencing_token=self.service.fencing_token or 0)
                except Exception as exc:
                    # A damaged checkout remains repairable through the local
                    # API; startup records the blocker instead of hiding the
                    # entire daemon endpoint.
                    try:
                        from agent_dev_platform.control_plane.models import Event
                        self.service.control_plane_store.append_event_fenced(
                            Event(
                                kind="integration.reconciliation",
                                entity_id=f"daemon:{instance_id}",
                                payload={"status": "blocked", "reason": type(exc).__name__},
                            ),
                            fencing_token=self.service.fencing_token or 0,
                        )
                    except Exception:
                        pass
            from agent_dev_platform.http_server import create_authenticated_server
            self._server = create_authenticated_server(
                self.service, self.settings.http_host, self.settings.http_port, token,
                stop_callback=self.stop,
                max_body_bytes=self.settings.http_max_body_bytes,
                max_header_bytes=self.settings.http_max_header_bytes,
                max_concurrency=self.settings.http_max_concurrency,
            )
            host, port = self._server.server_address[:2]
            self.endpoint = DaemonEndpoint(
                host=str(host), port=int(port), token_path=str(self.token_path),
                instance_id=instance_id, epoch=epoch, pid=os.getpid(),
                pid_start_time=_read_pid_start_time(os.getpid()),
            )
            if background:
                self._thread = threading.Thread(target=self._server.serve_forever, name="agent-dev-daemon", daemon=True)
                try:
                    self._thread.start()
                except BaseException:
                    # HTTPServer.shutdown waits for serve_forever to enter its
                    # loop. A Thread.start failure must close the never-served
                    # socket directly and leave outer cleanup no thread/server
                    # that could deadlock or be joined before start.
                    self._thread = None
                    self._server.server_close()
                    self._server = None
                    raise
            else:
                # ``shutdown`` must be called from another thread according
                # to HTTPServer's contract.  Keep foreground serving on this
                # thread and let an external caller invoke stop safely.
                self._serving_thread = threading.current_thread()
            self._maintenance_stop.clear()
            self._maintenance_thread = threading.Thread(
                target=self._maintenance_loop,
                name="agent-dev-maintenance",
                daemon=True,
            )
            try:
                self._maintenance_thread.start()
            except BaseException:
                self._maintenance_thread = None
                raise
            # Endpoint publication is the external readiness boundary. Both
            # the HTTP server and continuous maintenance must be live first.
            self._atomic_write_json(
                self.endpoint_path, self.endpoint.to_dict(), mode=0o600
            )
            with self._lifecycle_lock:
                self._starting = False
                self._start_owner = None
                self._start_complete.set()
            if not background:
                self._server.serve_forever()
            return self.endpoint
        except BaseException:
            # Publish start completion before cleanup so concurrent stop/start
            # callers cannot wait forever. Cleanup itself is serialized by the
            # normal stop path after the STARTING marker is cleared.
            with self._lifecycle_lock:
                self._starting = False
                self._start_owner = None
                self._start_complete.set()
            self.stop()
            raise

    def _default_provider_resolver(self, provider_name: str) -> WorkerProvider | None:
        """Build the bundled Codex provider lazily during recovery only."""
        if provider_name != "codex-app-server" or self.service is None or self.service.control_plane_store is None:
            return None
        from agent_dev_platform.execution.providers.codex_app_server import CodexAppServerProvider, SubprocessCodexTransport
        from agent_dev_platform.execution.providers.codex_capabilities import persist_capability_report, run_preflight
        from agent_dev_platform.execution.artifacts import ArtifactStore

        report = run_preflight(codex_executable="codex", timeout_seconds=5.0)
        try:
            persist_capability_report(report, self.capability_report_path)
        except OSError as exc:
            # Diagnostics must never weaken the live capability gate. Keep the
            # preflight result authoritative and let recovery proceed/fail on
            # that result rather than turning a nonessential cache write into
            # a different execution decision.
            try:
                if self.service is not None and self.service.control_plane_store is not None:
                    self.service.control_plane_store.append_event(
                        Event(
                            kind="provider.capability_report_persist_failed",
                            entity_id="codex-app-server",
                            payload={"error": type(exc).__name__},
                        )
                    )
            except Exception:
                pass
        return CodexAppServerProvider(
            transport_factory=lambda request: SubprocessCodexTransport(
                environment=request.sandbox.environment,
                timeout_seconds=self.settings.codex_transport_timeout_seconds,
                max_line_bytes=self.settings.codex_max_line_bytes,
                max_buffer_bytes=self.settings.codex_max_buffer_bytes,
            ),
            capabilities=report,
            artifact_store=ArtifactStore(
                self.artifact_root,
                self.service.control_plane_store,
                lock_timeout_seconds=self.settings.artifact_lock_timeout_seconds,
                strict_local=self.settings.security_mode == "strict-local",
            ),
        )

    def _maintenance_loop(self) -> None:
        """Continuously drive leases, providers, and commit reconciliation."""
        interval = max(0.05, float(self.settings.maintenance_interval_seconds))
        while not self._maintenance_stop.wait(interval):
            with self._lifecycle_lock:
                service = self.service
                coordinator = service.coordinator if service is not None else None
                integrator = self._maintenance_integrator
                token = service.fencing_token if service is not None else None
            if coordinator is None or token is None:
                continue
            try:
                coordinator.maintenance_tick()
            except Exception as exc:
                try:
                    coordinator.store.append_event_fenced(
                        Event(
                            kind="daemon.maintenance_failed",
                            entity_id=str(os.getpid()),
                            payload={"component": "providers", "reason": type(exc).__name__},
                        ),
                        fencing_token=token,
                    )
                except Exception:
                    pass
            if integrator is not None:
                try:
                    integrator.reconcile_commits(
                        fencing_token=token, bound_only=True
                    )
                except Exception as exc:
                    try:
                        coordinator.store.append_event_fenced(
                            Event(
                                kind="daemon.maintenance_failed",
                                entity_id=str(os.getpid()),
                                payload={"component": "integration", "reason": type(exc).__name__},
                            ),
                            fencing_token=token,
                        )
                    except Exception:
                        pass

    def stop(self) -> bool:
        with self._lifecycle_lock:
            if self._starting:
                if self._start_owner == threading.get_ident():
                    # start() handles its own failure cleanup; a reentrant
                    # stop from that owner must not deadlock on its event.
                    return True
                wait_for_start = self._start_complete
            else:
                wait_for_start = None
            if wait_for_start is not None:
                pass
            elif not self._stop_complete.is_set():
                wait_for_existing = True
                server = thread = service = lock_handle = serving_thread = endpoint_path = None
            elif self._lock_handle is None and self._server is None and self.service is None:
                return True
            else:
                wait_for_existing = False
                self._stop_complete.clear()
                server, thread, service = self._server, self._thread, self.service
                lock_handle = self._lock_handle
                endpoint_path = self.endpoint_path
                self._server = None
                self._thread = None
                serving_thread = self._serving_thread
                self._serving_thread = None
                maintenance_thread = self._maintenance_thread
                self._maintenance_thread = None
                self._maintenance_integrator = None
                self._maintenance_stop.set()
                self.service = None
        if wait_for_start is not None:
            wait_for_start.wait()
            return self.stop()
        if wait_for_existing:
            return self._stop_complete.wait(timeout=10)

        if maintenance_thread is not None and maintenance_thread is not threading.current_thread():
            # Provider adapters are external boundaries and the protocol does
            # not guarantee a timeout. Do not block the caller forever while
            # also never closing SQLite underneath an active maintenance tick.
            # A deferred cleanup keeps ownership and the daemon lock until the
            # tick really exits; HTTP callers receive ``stop_pending``.
            stop_timeout = max(0.05, float(self.settings.maintenance_stop_timeout_seconds))
            maintenance_thread.join(timeout=stop_timeout)
            if maintenance_thread.is_alive():
                try:
                    if service is not None and service.control_plane_store is not None:
                        service.control_plane_store.append_event_fenced(
                            Event(
                                kind="daemon.maintenance_stop_timeout",
                                entity_id=str(os.getpid()),
                                payload={"timeout_seconds": stop_timeout},
                            ),
                            fencing_token=service.fencing_token or 0,
                        )
                except Exception:
                    pass
                # Stop accepting new work while ownership remains held for
                # the active tick. Final request draining and resource close
                # still happen in the deferred cleanup thread.
                if server is not None:
                    try:
                        if thread is not threading.current_thread() and serving_thread is not threading.current_thread():
                            server.shutdown()
                    except Exception:
                        pass
                threading.Thread(
                    target=self._finish_stop_after_maintenance,
                    args=(maintenance_thread, server, thread, service, lock_handle, endpoint_path, serving_thread),
                    name="agent-dev-deferred-stop",
                    daemon=True,
                ).start()
                return False

        self._finish_stop_after_maintenance(
            maintenance_thread, server, thread, service, lock_handle, endpoint_path, serving_thread,
        )
        return True

    def _finish_stop_after_maintenance(
        self,
        maintenance_thread: threading.Thread | None,
        server: Any,
        thread: threading.Thread | None,
        service: ControlService | None,
        lock_handle: Any,
        endpoint_path: Path,
        serving_thread: threading.Thread | None,
    ) -> None:
        if maintenance_thread is not None and maintenance_thread is not threading.current_thread():
            maintenance_thread.join()
        try:
            if server is not None:
                if thread is not None and thread is not threading.current_thread():
                    server.shutdown()
                elif thread is None and serving_thread is not threading.current_thread():
                    server.shutdown()
                drain = getattr(server, "wait_for_request_drain", None)
                if drain is not None:
                    excluded = getattr(server, "_stop_request_thread", None)
                    if not drain(timeout=5.0, exclude=excluded):
                        # A bounded first wait keeps the HTTP stop endpoint
                        # responsive, but releasing the SQLite/daemon lock
                        # while a handler is still using the service would
                        # allow a new generation to overlap the old one.
                        # Record the condition and continue waiting until the
                        # in-flight handlers actually leave.
                        try:
                            if service is not None and service.control_plane_store is not None:
                                from agent_dev_platform.control_plane.models import Event
                                service.control_plane_store.append_event_fenced(
                                    Event(
                                        kind="daemon.request_drain_timeout",
                                        entity_id=str(os.getpid()),
                                        payload={"timeout_seconds": 5},
                                    ),
                                    fencing_token=service.fencing_token or 0,
                                )
                        except Exception:
                            # Cleanup safety is independent of audit logging;
                            # never release resources early because recording
                            # the diagnostic failed.
                            pass
                        drain(timeout=None, exclude=excluded)
                server.server_close()
        finally:
            try:
                if thread is not None:
                    thread.join(timeout=5)
            finally:
                try:
                    if service is not None:
                        if service.coordinator is not None:
                            service.coordinator.close()
                        service.close()
                finally:
                    # The daemon lock proves exclusive ownership while this
                    # cleanup runs, so unlink the endpoint written by this
                    # generation directly.  Endpoint validation performs a
                    # live-PID check and is therefore not suitable during
                    # shutdown (and can otherwise strand the lock on an
                    # exception in the cleanup thread).
                    try:
                        endpoint_path.unlink(missing_ok=True)
                    finally:
                        if lock_handle is not None:
                            try:
                                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                            finally:
                                lock_handle.close()
                        self._lock_handle = None
                        self._stop_complete.set()

    def __enter__(self) -> "Daemon":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def _ensure_token(self) -> str:
        if self.token_path.exists():
            return read_secure_token(self.token_path, allowed_dir=self.data_dir)
        token = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii").rstrip("=")
        self._atomic_write_text(self.token_path, token + "\n", mode=0o600)
        return token

    @staticmethod
    def _ensure_private_directory(path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path, 0o700)
        if path.stat().st_uid != os.getuid():
            raise ValueError("daemon state directory must be owned by the current user")

    def _harden_state_files(self) -> None:
        candidates = [Path(self.settings.db_path).expanduser(), self.capability_report_path]
        for candidate in candidates:
            self._ensure_private_directory(candidate.parent.resolve(strict=False))
            if candidate.exists():
                os.chmod(candidate, 0o600)
            for suffix in ("-wal", "-shm"):
                sidecar = Path(str(candidate) + suffix)
                if sidecar.exists():
                    os.chmod(sidecar, 0o600)

    @staticmethod
    def _atomic_write_text(path: Path, content: str, *, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
        temporary.write_text(content, encoding="utf-8")
        os.chmod(temporary, mode)
        os.replace(temporary, path)

    @classmethod
    def _atomic_write_json(cls, path: Path, payload: dict[str, Any], *, mode: int) -> None:
        cls._atomic_write_text(path, json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n", mode=mode)


__all__ = ["Daemon", "DaemonEndpoint", "DaemonLockError", "read_secure_token"]

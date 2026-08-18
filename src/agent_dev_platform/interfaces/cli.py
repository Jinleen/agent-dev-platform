"""无第三方依赖的控制面 CLI。"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import pwd
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .daemon import Daemon, DaemonEndpoint, read_secure_token
from agent_dev_platform.config import load_settings
from agent_dev_platform.control_plane.models import ApprovalRequest
from agent_dev_platform.control_service import ControlService
from agent_dev_platform.execution.approvals import ApprovalService

READ_COMMANDS = ControlService.READ_ACTIONS
BACKGROUND_START_TIMEOUT_SECONDS = 10.0


def _linux_process_stat(pid: int) -> tuple[str, int, int, str] | None:
    """Return start identity, parent, process group, and state for one PID."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    closing = raw.rfind(")")
    if closing < 0:
        return None
    fields = raw[closing + 2:].split()
    if len(fields) <= 19:
        return None
    try:
        return fields[19], int(fields[1]), int(fields[2]), fields[0]
    except (TypeError, ValueError):
        return None


def _descendant_process_groups(root_pid: int) -> dict[int, str]:
    """Find verified, private process-group leaders below a daemon PID."""
    processes: dict[int, tuple[str, int, int, str]] = {}
    try:
        entries = tuple(Path("/proc").iterdir())
    except OSError:
        return {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        stat = _linux_process_stat(pid)
        if stat is not None:
            processes[pid] = stat
    groups: dict[int, str] = {}
    for pid, (start_time, parent_pid, process_group, state) in processes.items():
        if pid == root_pid or state == "Z" or process_group != pid:
            continue
        seen = {pid}
        ancestor = parent_pid
        while ancestor not in seen and ancestor in processes:
            if ancestor == root_pid:
                groups[pid] = start_time
                break
            seen.add(ancestor)
            ancestor = processes[ancestor][1]
    return groups


def _signal_verified_process_group(
    process_group: int,
    start_time: str,
    signal_number: int,
) -> None:
    stat = _linux_process_stat(process_group)
    if (
        stat is None
        or stat[0] != start_time
        or stat[2] != process_group
        or stat[3] == "Z"
    ):
        return
    try:
        os.killpg(process_group, signal_number)
    except (ProcessLookupError, PermissionError):
        return


def _terminate_background_daemon(
    process: subprocess.Popen[bytes],
    *,
    timeout_seconds: float,
) -> None:
    """Bounded shutdown that also reaps independently grouped Providers."""
    provider_groups = _descendant_process_groups(process.pid)
    for process_group, start_time in provider_groups.items():
        _signal_verified_process_group(process_group, start_time, signal.SIGTERM)
    try:
        process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        provider_groups.update(_descendant_process_groups(process.pid))
    for process_group, start_time in provider_groups.items():
        _signal_verified_process_group(process_group, start_time, signal.SIGKILL)
    if process.poll() is None:
        root_stat = _linux_process_stat(process.pid)
        if root_stat is not None and root_stat[2] == process.pid:
            _signal_verified_process_group(
                process.pid, root_stat[0], signal.SIGKILL
            )
        else:
            process.kill()
        process.wait(timeout=max(0.1, timeout_seconds))


def validate_endpoint(endpoint: DaemonEndpoint) -> DaemonEndpoint:
    """只允许 loopback endpoint，避免 token 被送往远程主机。"""
    if endpoint.host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("daemon endpoint must use loopback host")
    if not 0 < endpoint.port <= 65535:
        raise ValueError("daemon endpoint port is invalid")
    return endpoint


def read_token(endpoint: DaemonEndpoint) -> str:
    endpoint_parent = Path(_endpoint_parent(endpoint)).resolve()
    return read_secure_token(endpoint.token_path, allowed_dir=endpoint_parent)


def _endpoint_parent(endpoint: DaemonEndpoint) -> str:
    return str(Path(endpoint.token_path).expanduser().parent)


def _endpoint(path: str | None = None) -> DaemonEndpoint:
    endpoint_path = Path(path or load_settings().endpoint_path).expanduser()
    return validate_endpoint(DaemonEndpoint.from_path(endpoint_path))


def _confirm_daemon_stopped(
    endpoint: DaemonEndpoint,
    endpoint_path: Path,
    *,
    timeout_seconds: float | None = None,
) -> bool:
    """Confirm a lost stop response only from durable local lifecycle state."""
    if timeout_seconds is None:
        timeout_seconds = max(
            2.0,
            load_settings().maintenance_stop_timeout_seconds + 1.0,
        )
    deadline = time.monotonic() + timeout_seconds
    while True:
        stat = _linux_process_stat(endpoint.pid)
        if stat is not None:
            process_identity_gone = (
                stat[0] != endpoint.pid_start_time or stat[3] == "Z"
            )
        else:
            try:
                os.kill(endpoint.pid, 0)
            except ProcessLookupError:
                process_identity_gone = True
            except (PermissionError, OSError):
                process_identity_gone = False
            else:
                # A live PID whose start identity cannot be inspected is not
                # evidence that the original daemon has exited.
                process_identity_gone = False
        if not endpoint_path.exists() and process_identity_gone:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def request_json(endpoint: DaemonEndpoint, token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    body = None if payload is None else json.dumps(payload, sort_keys=True).encode("utf-8")
    request = Request(
        f"http://{endpoint.host}:{endpoint.port}{path}", data=body, method=method,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(request, timeout=10) as response:
            value = json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError) as exc:
        if isinstance(exc, HTTPError):
            value = json.loads(exc.read().decode("utf-8"))
        else:
            raise RuntimeError(str(exc)) from exc
    if not isinstance(value, dict):
        raise RuntimeError("daemon returned a non-object response")
    return value


def _wait_for_background_daemon(
    process: subprocess.Popen[bytes],
    endpoint_path: Path,
    diagnostics: Any,
    *,
    timeout_seconds: float = BACKGROUND_START_TIMEOUT_SECONDS,
    shutdown_timeout_seconds: float = 2.0,
) -> int:
    """Wait until the spawned daemon publishes an endpoint owned by its PID."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        return_code = process.poll()
        if return_code is not None:
            diagnostics.seek(0)
            detail = diagnostics.read().decode("utf-8", errors="replace").strip()
            print(detail or f"daemon failed to start (exit status {return_code})", file=sys.stderr)
            return 1
        try:
            endpoint = DaemonEndpoint.from_path(endpoint_path)
        except (OSError, ValueError):
            endpoint = None
        if endpoint is not None and endpoint.pid == process.pid:
            try:
                token = read_token(endpoint)
                health = request_json(endpoint, token, "GET", "/v1/health")
            except (OSError, ValueError, RuntimeError):
                health = None
            if isinstance(health, dict) and health.get("status") == "ok":
                print(json.dumps(
                    endpoint.to_dict(), ensure_ascii=False, sort_keys=True
                ))
                return 0
        if time.monotonic() >= deadline:
            _terminate_background_daemon(
                process, timeout_seconds=shutdown_timeout_seconds
            )
            print("daemon did not publish a ready endpoint before the startup timeout", file=sys.stderr)
            return 1
        time.sleep(0.05)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-dev")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("daemon-start")
    start.add_argument("--foreground", action="store_true")
    stop = sub.add_parser("daemon-stop")
    stop.add_argument("--endpoint")
    health = sub.add_parser("health")
    health.add_argument("--endpoint")
    capabilities = sub.add_parser("capabilities")
    capabilities.add_argument("--endpoint")
    status = sub.add_parser("run-status")
    status.add_argument("run_id")
    status.add_argument("--endpoint")
    events = sub.add_parser("events")
    events.add_argument("--endpoint")
    events.add_argument("--page-size", type=int)
    events.add_argument("--cursor")
    items = sub.add_parser("run-items")
    items.add_argument("run_id")
    items.add_argument("--endpoint")
    items.add_argument("--page-size", type=int)
    items.add_argument("--cursor")
    discover = sub.add_parser("workspace-discover")
    discover.add_argument("root")
    discover.add_argument("--endpoint")
    register = sub.add_parser("workspace-register")
    register.add_argument("root")
    register.add_argument("--workspace-id")
    register.add_argument("--workspace-revision", type=int)
    register.add_argument("--name")
    register.add_argument("--endpoint")
    rebind = sub.add_parser("workspace-rebind")
    rebind.add_argument("binding_id")
    rebind.add_argument("repository_path")
    rebind.add_argument("revision", type=int)
    rebind.add_argument("--endpoint")
    freeze = sub.add_parser("run-freeze")
    freeze.add_argument("run_id")
    freeze.add_argument("revision", type=int)
    freeze.add_argument("--endpoint")
    dag = sub.add_parser("dag")
    dag.add_argument("run_id")
    dag.add_argument("--endpoint")
    blockers = sub.add_parser("blockers")
    blockers.add_argument("run_id")
    blockers.add_argument("--endpoint")
    audit = sub.add_parser("resource-audit")
    audit.add_argument("--endpoint")
    env = sub.add_parser("experiment-environment")
    env.add_argument(
        "--toolchain",
        choices=("python", "node", "cargo", "cmake", "qmake", "gcc", "g++", "rustc"),
    )
    env.add_argument("--dependency-lock-digest", default="unknown")
    env.add_argument("--endpoint")
    capsule = sub.add_parser("capsule-refresh")
    capsule.add_argument("root")
    capsule.add_argument("project_id")
    capsule.add_argument("--endpoint")
    export = sub.add_parser("workspace-export")
    export.add_argument("workspace_id")
    export.add_argument("--endpoint")
    imported = sub.add_parser("workspace-import")
    imported.add_argument("package_file")
    imported.add_argument("--repository-path", action="append", default=[])
    imported.add_argument("--workspace-knowledge-root")
    imported.add_argument("--endpoint")
    for command_name in ("run-create", "run-start", "run-pause", "run-resume", "run-cancel", "work-item-retry", "context-compile", "context-get", "worker-start"):
        item = sub.add_parser(command_name)
        item.add_argument("--payload", default="{}")
        item.add_argument("--endpoint")
    command = sub.add_parser("command")
    command.add_argument("action")
    command.add_argument("--payload", default="{}")
    command.add_argument("--endpoint")
    args = parser.parse_args(argv)
    if args.command == "daemon-start":
        if not args.foreground:
            settings = load_settings()
            with tempfile.TemporaryFile(mode="w+b") as diagnostics:
                process = subprocess.Popen(
                    [sys.executable, "-m", "agent_dev_platform.interfaces.cli", "daemon-start", "--foreground"],
                    start_new_session=True,
                    stdout=diagnostics,
                    stderr=subprocess.STDOUT,
                    env=dict(os.environ),
                )
                return _wait_for_background_daemon(
                    process,
                    Path(settings.endpoint_path),
                    diagnostics,
                )
        daemon = Daemon()
        stop_requested = threading.Event()

        def request_stop(_signal: int, _frame: Any) -> None:
            stop_requested.set()

        previous_sigterm = signal.signal(signal.SIGTERM, request_stop)
        previous_sigint = signal.signal(signal.SIGINT, request_stop)
        try:
            endpoint = daemon.start(background=True)
            print(json.dumps(endpoint.to_dict(), ensure_ascii=False, sort_keys=True))
            while (
                daemon._thread is not None
                and daemon._thread.is_alive()
                and not stop_requested.wait(0.2)
            ):
                pass
        finally:
            daemon.stop()
            signal.signal(signal.SIGTERM, previous_sigterm)
            signal.signal(signal.SIGINT, previous_sigint)
        return 0
    if args.command == "daemon-stop":
        endpoint_path = Path(
            getattr(args, "endpoint", None) or load_settings().endpoint_path
        ).expanduser()
        try:
            endpoint = _endpoint(str(endpoint_path))
            token = read_token(endpoint)
            try:
                result = request_json(
                    endpoint, token, "POST", "/v1/daemon/stop", {}
                )
            except (ConnectionError, RuntimeError, http.client.HTTPException):
                if not _confirm_daemon_stopped(endpoint, endpoint_path):
                    return 1
                result = {
                    "ok": True,
                    "result": {
                        "status": "stopped",
                        "confirmed_by": "local_process_identity",
                    },
                }
            if result.get("ok") is False:
                print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                return 1
            if result.get("result", {}).get("status") == "stop_pending":
                if not _confirm_daemon_stopped(endpoint, endpoint_path):
                    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
                    return 1
                result = {
                    "ok": True,
                    "result": {
                        "status": "stopped",
                        "confirmed_by": "local_process_identity",
                    },
                }
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
            if result.get("result", {}).get("status") != "stopped":
                return 1
        except Exception:
            return 1
        return 0
    if args.command == "command" and args.action == "approval_issue":
        payload = json.loads(args.payload)
        if not isinstance(payload, dict):
            raise SystemExit("--payload must be a JSON object")
        if "approved_by" in payload:
            raise SystemExit("approved_by is server-owned; the CLI derives it from the current OS user")
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise SystemExit("approval_issue requires an interactive terminal confirmation")
        try:
            local_principal = pwd.getpwuid(os.getuid()).pw_name
        except (KeyError, OSError) as exc:  # pragma: no cover - Linux is the supported target.
            raise SystemExit("cannot determine the local operator identity") from exc
        settings = load_settings()
        lock_path = Path(settings.daemon_lock_path).expanduser().resolve(strict=False)
        data_dir = Path(settings.data_dir).expanduser().resolve(strict=False)
        if not lock_path.is_relative_to(data_dir):
            raise SystemExit("daemon lock path must remain inside data directory")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_handle = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            lock_handle.close()
            raise SystemExit("approval_issue requires a stopped daemon; use the active daemon command surface") from exc
        try:
            service = ControlService.sqlite(settings.db_path, settings.scripts_dir)
            try:
                request_id = str(payload.get("request_id", ""))
                approved_by = local_principal
                if not request_id:
                    raise SystemExit("approval_issue requires request_id")
                if approved_by not in set(settings.trusted_operators or (local_principal,)):
                    raise SystemExit("current OS user is not a trusted operator")
                try:
                    approval_request = service.control_plane_store.get(  # type: ignore[union-attr]
                        ApprovalRequest, request_id
                    )
                except KeyError as exc:
                    raise SystemExit("approval request was not found") from exc
                print(json.dumps(
                    approval_request.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                ))
                if input(
                    f"Type {request_id} to issue this exact commit grant: "
                ).strip() != request_id:
                    raise SystemExit("approval was not confirmed")
                result = ApprovalService(
                    service.control_plane_store,  # type: ignore[arg-type]
                    trusted_operators=set(settings.trusted_operators or ("operator",)),
                ).issue_grant(request_id, approved_by=approved_by).to_dict()
            finally:
                service.close()
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    endpoint = _endpoint(getattr(args, "endpoint", None))
    token = read_token(endpoint)
    if args.command == "health":
        result = request_json(endpoint, token, "GET", "/v1/health")
    elif args.command == "capabilities":
        result = request_json(endpoint, token, "GET", "/v1/capabilities")
    elif args.command == "run-status":
        result = request_json(endpoint, token, "GET", f"/v1/runs/{args.run_id}")
    elif args.command == "events":
        query = urlencode([
            (name, value)
            for name, value in (
                ("page_size", args.page_size), ("cursor", args.cursor)
            )
            if value is not None
        ])
        result = request_json(
            endpoint, token, "GET", "/v1/events" + (f"?{query}" if query else "")
        )
    elif args.command == "run-items":
        # 查询不携带幂等键，避免服务端重放旧列表。
        payload = {"action": "run_items", "run_id": args.run_id}
        if args.page_size is not None:
            payload["page_size"] = args.page_size
        if args.cursor is not None:
            payload["cursor"] = args.cursor
        result = request_json(endpoint, token, "POST", "/v1/commands", payload)
    elif args.command in {"workspace-discover", "workspace-register", "workspace-rebind", "workspace-export", "workspace-import", "run-freeze", "dag", "blockers", "capsule-refresh", "resource-audit", "experiment-environment"}:
        action_map = {
            "workspace-discover": "workspace_discover", "workspace-register": "workspace_register",
            "workspace-rebind": "workspace_rebind", "workspace-export": "workspace_export", "workspace-import": "workspace_import", "run-freeze": "run_freeze",
            "dag": "dag", "blockers": "blockers", "capsule-refresh": "capsule_refresh", "resource-audit": "resource_audit", "experiment-environment": "experiment_environment",
        }
        payload: dict[str, Any] = {"action": action_map[args.command]}
        if args.command == "workspace-discover":
            payload["root"] = args.root
        elif args.command == "workspace-register":
            payload["root"] = args.root
            if args.workspace_id is not None:
                payload["workspace_id"] = args.workspace_id
            if args.workspace_revision is not None:
                payload["workspace_revision"] = args.workspace_revision
            if args.name is not None:
                payload["name"] = args.name
        elif args.command == "workspace-rebind":
            payload.update(binding_id=args.binding_id, repository_path=args.repository_path, revision=args.revision)
        elif args.command == "workspace-export":
            payload["workspace_id"] = args.workspace_id
        elif args.command == "workspace-import":
            package = json.loads(Path(args.package_file).read_text(encoding="utf-8"))
            if not isinstance(package, dict):
                raise SystemExit("workspace package must be a JSON object")
            payload["package"] = package
            paths: dict[str, str] = {}
            for pair in args.repository_path:
                if "=" not in pair:
                    raise SystemExit("--repository-path uses repository_id=path")
                repository_id, path = pair.split("=", 1)
                paths[repository_id] = path
            if paths:
                payload["repository_paths"] = paths
            if args.workspace_knowledge_root is not None:
                payload["workspace_knowledge_root"] = args.workspace_knowledge_root
        elif args.command == "run-freeze":
            payload.update(run_id=args.run_id, revision=args.revision)
        elif args.command in {"dag", "blockers"}:
            payload["run_id"] = args.run_id
        elif args.command == "experiment-environment":
            if args.toolchain:
                payload["toolchain"] = args.toolchain
            payload["dependency_lock_digest"] = args.dependency_lock_digest
        elif args.command == "resource-audit":
            pass
        else:
            payload.update(root=args.root, project_id=args.project_id)
        if payload["action"] not in READ_COMMANDS:
            payload["command_id"] = "cli-" + hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]
        result = request_json(endpoint, token, "POST", "/v1/commands", payload)
    elif args.command in {"run-create", "run-start", "run-pause", "run-resume", "run-cancel", "work-item-retry", "context-compile", "context-get", "worker-start"}:
        payload = json.loads(args.payload)
        if not isinstance(payload, dict):
            raise SystemExit("--payload must be a JSON object")
        payload["action"] = args.command.replace("-", "_")
        if payload["action"] not in READ_COMMANDS:
            payload.setdefault("command_id", f"cli-{uuid.uuid4().hex}")
        result = request_json(endpoint, token, "POST", "/v1/commands", payload)
    else:
        payload = json.loads(args.payload)
        if not isinstance(payload, dict):
            raise SystemExit("--payload must be a JSON object")
        payload["action"] = args.action
        if args.action not in READ_COMMANDS:
            payload.setdefault("command_id", f"cli-{uuid.uuid4().hex}")
        result = request_json(endpoint, token, "POST", "/v1/commands", payload)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 1 if result.get("ok") is False or "error" in result else 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main", "request_json", "read_token", "validate_endpoint"]

"""本地 Plugin 与受管 Python runtime 的事务式部署入口。"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import platform
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, Sequence


PLUGIN_ID = "agent-dev-platform@agent-dev-platform"
MARKETPLACE_NAME = "agent-dev-platform"
MARKER_NAME = ".agent-dev-platform-install"
SCHEMA_VERSION = 1


class DeploymentError(RuntimeError):
    """可向操作者显示的部署失败。"""


class CommandFailed(DeploymentError):
    """子命令已明确以非零状态结束。"""


@dataclass(frozen=True)
class InstallRecord:
    schema_version: int
    installation_id: str
    version: str
    install_root: str
    data_dir: str
    db_path: str
    endpoint_path: str
    codex_home: str
    runtime_path: str
    previous_runtime_path: str | None

    @classmethod
    def from_path(cls, path: Path) -> "InstallRecord":
        _require_private_file(path)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            record = cls(**value)
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise DeploymentError(f"Invalid install record: {path}") from exc
        if record.schema_version != SCHEMA_VERSION:
            raise DeploymentError(
                f"Unsupported install record schema: {record.schema_version}"
            )
        return record


def _path(value: str) -> Path:
    if "\n" in value or "\r" in value or "\0" in value:
        raise DeploymentError("Deployment paths cannot contain control characters")
    raw = Path(value).expanduser().absolute()
    current = Path(raw.anchor)
    private_boundary = False
    for part in raw.parts[1:]:
        current /= part
        if current.is_symlink():
            raise DeploymentError(f"Refusing symlink path component: {current}")
        if current.exists():
            info = current.stat()
            writable = bool(info.st_mode & 0o022)
            sticky = bool(info.st_mode & stat.S_ISVTX)
            if not private_boundary and writable and not sticky:
                raise DeploymentError(
                    f"Refusing non-sticky writable ancestor: {current}"
                )
            if info.st_uid == os.getuid() and not info.st_mode & 0o077:
                private_boundary = True
    return raw.resolve(strict=False)


def _config_roots(env: Mapping[str, str]) -> tuple[Path, ...]:
    home = env.get("HOME")
    if not home:
        raise DeploymentError("HOME is required")
    roots = [_path(home) / ".config" / "agent-dev-platform"]
    if env.get("XDG_CONFIG_HOME"):
        xdg_root = _path(env["XDG_CONFIG_HOME"]) / "agent-dev-platform"
        if xdg_root not in roots:
            roots.insert(0, xdg_root)
    return tuple(roots)


def _default_install_root(env: Mapping[str, str]) -> Path:
    if env.get("XDG_DATA_HOME"):
        return _path(env["XDG_DATA_HOME"]) / "agent-dev-platform"
    home = env.get("HOME")
    if not home:
        raise DeploymentError("HOME is required when XDG_DATA_HOME is unset")
    return _path(home) / ".local" / "share" / "agent-dev-platform"


def _discover_install_root(env: Mapping[str, str]) -> Path:
    explicit = env.get("AGENT_DEV_INSTALL_ROOT")
    if explicit:
        return _path(explicit)
    for config_root in _config_roots(env):
        pointer = config_root / "install-root"
        if pointer.exists():
            _require_private_file(pointer)
            value = pointer.read_text(encoding="utf-8").rstrip("\n")
            return _path(value)
    return _default_install_root(env)


def _require_secure_directory(path: Path, *, create: bool = False) -> None:
    if path.is_symlink():
        raise DeploymentError(f"Refusing symlink directory: {path}")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise DeploymentError(f"Required directory does not exist: {path}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise DeploymentError(f"Expected directory: {path}")
    if info.st_uid != os.getuid():
        raise DeploymentError(f"Directory is not owned by the current user: {path}")
    if info.st_mode & 0o022:
        raise DeploymentError(f"Directory must not be group/world writable: {path}")


def _require_private_file(path: Path) -> None:
    if path.is_symlink():
        raise DeploymentError(f"Refusing symlink file: {path}")
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise DeploymentError(f"Required file does not exist: {path}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise DeploymentError(f"File is not privately owned: {path}")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise DeploymentError(f"File permissions must be 0600: {path}")


def _validate_managed_target(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink():
        raise DeploymentError(f"Refusing managed symlink: {path}")
    info = path.stat()
    if info.st_uid != os.getuid():
        raise DeploymentError(f"Managed path is not owned by current user: {path}")
    if info.st_mode & 0o022:
        raise DeploymentError(f"Managed path must not be group/world writable: {path}")


def _atomic_write(path: Path, content: str, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    descriptor = os.open(temporary, flags, mode)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, mode)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _run(
    command: Sequence[str],
    *,
    env: Mapping[str, str],
    timeout: float,
    capture: bool = False,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(command),
            env=dict(env),
            text=True,
            capture_output=capture,
            check=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise DeploymentError(
            f"Deployment command timed out after {timeout:g}s: {command[0]}"
        ) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise CommandFailed(
            f"Deployment command failed ({exc.returncode}): {' '.join(command)}{suffix}"
        ) from exc


def _codex_json(
    args: Sequence[str], *, env: Mapping[str, str], timeout: float
) -> dict[str, object]:
    completed = _run(["codex", *args, "--json"], env=env, timeout=timeout, capture=True)
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise DeploymentError(f"Codex returned invalid JSON for {' '.join(args)}") from exc
    if not isinstance(value, dict):
        raise DeploymentError(f"Codex returned a non-object for {' '.join(args)}")
    return value


def _codex_state(env: Mapping[str, str], timeout: float) -> tuple[bool, str | None]:
    plugins = _codex_json(("plugin", "list"), env=env, timeout=timeout)
    installed = any(
        isinstance(item, dict) and item.get("pluginId") == PLUGIN_ID
        for item in plugins.get("installed", [])
    )
    marketplaces = _codex_json(
        ("plugin", "marketplace", "list"), env=env, timeout=timeout
    )
    source: str | None = None
    for item in marketplaces.get("marketplaces", []):
        if not isinstance(item, dict) or item.get("name") != MARKETPLACE_NAME:
            continue
        raw_source = item.get("marketplaceSource")
        if isinstance(raw_source, dict) and isinstance(raw_source.get("source"), str):
            source = raw_source["source"]
        elif isinstance(item.get("root"), str):
            source = item["root"]
    return installed, source


def _remove_registration(
    *,
    env: Mapping[str, str],
    timeout: float,
    state: tuple[bool, str | None] | None = None,
    ignore_missing: bool = False,
) -> None:
    installed, source = state or _codex_state(env, timeout)
    if installed:
        _run(
            ("codex", "plugin", "remove", PLUGIN_ID),
            env=env,
            timeout=timeout,
        )
    if source is not None:
        _run(
            ("codex", "plugin", "marketplace", "remove", MARKETPLACE_NAME),
            env=env,
            timeout=timeout,
        )
    elif not ignore_missing and installed:
        raise DeploymentError("Installed Plugin has no matching Marketplace")


def _add_registration(
    source: str | Path,
    *,
    env: Mapping[str, str],
    timeout: float,
    install_plugin: bool = True,
) -> None:
    _run(
        ("codex", "plugin", "marketplace", "add", str(source), "--json"),
        env=env,
        timeout=timeout,
    )
    if install_plugin:
        _run(
            ("codex", "plugin", "add", PLUGIN_ID, "--json"),
            env=env,
            timeout=timeout,
        )


def _runtime_env(record: InstallRecord, env: Mapping[str, str]) -> dict[str, str]:
    result = dict(env)
    # The bootstrap script temporarily injects the checkout into PYTHONPATH to
    # load this module. Managed commands must prove the installed wheel works.
    result.pop("PYTHONPATH", None)
    result.update({
        "AGENT_DEV_INSTALL_ROOT": record.install_root,
        "AGENT_DEV_DATA_DIR": record.data_dir,
        "AGENT_DEV_DB_PATH": record.db_path,
        "AGENT_DEV_ENDPOINT_PATH": record.endpoint_path,
        "CODEX_HOME": record.codex_home,
    })
    return result


def _record_for(
    install_root: Path,
    source_version: str,
    runtime_path: Path,
    env: Mapping[str, str],
    previous: InstallRecord | None,
) -> InstallRecord:
    home = env.get("HOME")
    if not home:
        raise DeploymentError("HOME is required")
    data_dir = _path(
        env.get("AGENT_DEV_DATA_DIR")
        or (previous.data_dir if previous else str(_path(home) / ".agent-dev-platform"))
    )
    db_path = _path(
        env.get("AGENT_DEV_DB_PATH")
        or (previous.db_path if previous else str(data_dir / "state.sqlite"))
    )
    endpoint_path = _path(
        env.get("AGENT_DEV_ENDPOINT_PATH")
        or (previous.endpoint_path if previous else str(data_dir / "endpoint.json"))
    )
    codex_home = _path(
        env.get("CODEX_HOME")
        or (previous.codex_home if previous else str(_path(home) / ".codex"))
    )
    return InstallRecord(
        schema_version=SCHEMA_VERSION,
        installation_id=(previous.installation_id if previous else secrets.token_hex(16)),
        version=source_version,
        install_root=str(install_root),
        data_dir=str(data_dir),
        db_path=str(db_path),
        endpoint_path=str(endpoint_path),
        codex_home=str(codex_home),
        runtime_path=str(runtime_path),
        previous_runtime_path=(previous.runtime_path if previous else None),
    )


def _require_durable_paths_outside_managed_runtime(record: InstallRecord) -> None:
    install_root = _path(record.install_root)
    managed_roots = tuple(
        install_root / name for name in ("venv", "runtimes", "runtime-scripts")
    )
    durable_paths = {
        "data directory": _path(record.data_dir),
        "database": _path(record.db_path),
        "daemon endpoint": _path(record.endpoint_path),
        "Codex home": _path(record.codex_home),
    }
    for label, path in durable_paths.items():
        if any(path == root or path.is_relative_to(root) for root in managed_roots):
            raise DeploymentError(
                f"Durable {label} overlaps managed runtime: {path}"
            )


def _write_record(record: InstallRecord, env: Mapping[str, str]) -> None:
    root = Path(record.install_root)
    _atomic_write(root / MARKER_NAME, json.dumps(asdict(record), sort_keys=True) + "\n")
    _atomic_write(root / ".agent-dev-data-dir", record.data_dir + "\n")
    _atomic_write(root / ".agent-dev-db-path", record.db_path + "\n")
    _atomic_write(root / ".agent-dev-endpoint-path", record.endpoint_path + "\n")
    _atomic_write(root / ".agent-dev-runtime-path", record.runtime_path + "\n")
    for config_root in _config_roots(env):
        _require_secure_directory(config_root, create=True)
        os.chmod(config_root, 0o700)
        _atomic_write(config_root / "install-root", record.install_root + "\n")


def _load_previous(install_root: Path) -> InstallRecord | None:
    marker = install_root / MARKER_NAME
    if not marker.exists() and not marker.is_symlink():
        return None
    record = InstallRecord.from_path(marker)
    if _path(record.install_root) != install_root:
        raise DeploymentError("Install record does not match its directory")
    allowed_runtime_root = install_root / "runtimes"

    def require_managed_runtime(value: str, label: str) -> None:
        runtime = _path(value)
        if runtime != install_root / "venv" and not runtime.is_relative_to(
            allowed_runtime_root
        ):
            raise DeploymentError(f"{label} is outside the managed root")

    require_managed_runtime(record.runtime_path, "Install record runtime")
    if record.previous_runtime_path is not None:
        require_managed_runtime(record.previous_runtime_path, "Previous runtime")
    return record


def _reconcile_endpoint(endpoint_path: Path):
    """Return a verified live endpoint, or remove a confirmed stale identity."""
    if not endpoint_path.exists() and not endpoint_path.is_symlink():
        return None
    _require_private_file(endpoint_path)
    initial_info = endpoint_path.stat()
    from agent_dev_platform.interfaces.daemon import (
        DaemonEndpoint,
        _read_pid_start_time,
    )

    try:
        return DaemonEndpoint.from_path(endpoint_path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as endpoint_error:
        if platform.system() != "Linux":
            raise DeploymentError(
                "Cannot reconcile daemon process identity on this platform"
            ) from endpoint_error
        try:
            payload = json.loads(endpoint_path.read_text(encoding="utf-8"))
            pid = int(payload["pid"])
            start_time = payload["pid_start_time"]
            if pid <= 0 or not isinstance(start_time, str) or not start_time.isdigit():
                raise ValueError("invalid process identity")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise DeploymentError(
                f"Cannot reconcile invalid daemon endpoint: {endpoint_path}"
            ) from exc
        try:
            current_start_time = _read_pid_start_time(pid)
        except (FileNotFoundError, ProcessLookupError):
            current_start_time = None
        except (OSError, ValueError) as exc:
            raise DeploymentError(
                f"Cannot verify daemon endpoint identity: {endpoint_path}"
            ) from exc
        if current_start_time is not None and current_start_time == start_time:
            raise DeploymentError(
                f"Cannot use active but invalid daemon endpoint: {endpoint_path}"
            ) from endpoint_error
        try:
            current_info = endpoint_path.stat()
        except FileNotFoundError:
            return None
        if (current_info.st_dev, current_info.st_ino) != (
            initial_info.st_dev,
            initial_info.st_ino,
        ):
            raise DeploymentError(
                f"Daemon endpoint changed during reconciliation: {endpoint_path}"
            )
        endpoint_path.unlink()
        directory = os.open(endpoint_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return None


class _DeploymentLock:
    def __init__(self, install_root: Path) -> None:
        self.path = install_root / ".deployment.lock"
        self.stream: object | None = None

    def __enter__(self) -> "_DeploymentLock":
        if self.path.exists() or self.path.is_symlink():
            _require_private_file(self.path)
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(self.path, flags, 0o600)
        os.fchmod(descriptor, 0o600)
        stream = os.fdopen(descriptor, "r+")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            stream.close()
            raise DeploymentError("Another install or uninstall is already running") from exc
        self.stream = stream
        return self

    def __exit__(self, *_args: object) -> None:
        assert self.stream is not None
        self.stream.close()  # type: ignore[union-attr]


def _copy_runtime_files(repo_root: Path, target: Path) -> None:
    bin_dir = target / "bin"
    scripts_dir = target / "runtime-scripts"
    bin_dir.mkdir(mode=0o700, parents=True)
    scripts_dir.mkdir(mode=0o700, parents=True)
    shutil.copy2(repo_root / "scripts" / "agent-dev-wrapper", bin_dir / "agent-dev")
    os.chmod(bin_dir / "agent-dev", 0o755)
    for source in sorted((repo_root / "scripts" / "remote").glob("*.sh")):
        destination = scripts_dir / source.name
        shutil.copy2(source, destination)
        os.chmod(destination, 0o755)


def _copy_build_source(repo_root: Path, target: Path) -> None:
    target.mkdir(mode=0o700)
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(repo_root / name, target / name)
    shutil.copytree(
        repo_root / "src",
        target / "src",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info"),
    )


def _backup_database(record: InstallRecord) -> tuple[Path, Path] | None:
    database = Path(record.db_path)
    if not database.is_file():
        return None
    backup_dir = Path(record.data_dir) / "backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = backup_dir / (
        f"pre-upgrade-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-"
        f"{os.getpid()}-{secrets.token_hex(4)}.sqlite"
    )
    from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore

    store = SQLiteControlPlaneStore(database)
    try:
        store.backup_to(backup)
    finally:
        store.close()
    print(f"Created pre-upgrade backup: {backup}")
    return backup, database


def _restore_database(backup: Path, target: Path) -> None:
    source_connection = sqlite3.connect(backup)
    target_connection = sqlite3.connect(target)
    try:
        source_connection.backup(target_connection)
        target_connection.commit()
    finally:
        target_connection.close()
        source_connection.close()


def _deploy_timeout(env: Mapping[str, str]) -> float:
    try:
        timeout = float(env.get("AGENT_DEV_DEPLOY_TIMEOUT_SECONDS", "300"))
    except ValueError as exc:
        raise DeploymentError(
            "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS must be a finite positive number"
        ) from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise DeploymentError(
            "AGENT_DEV_DEPLOY_TIMEOUT_SECONDS must be a finite positive number"
        )
    return timeout


def _daemon_stop_timeout(env: Mapping[str, str], deploy_timeout: float) -> float:
    """Allow the CLI to finish its bounded deferred-stop confirmation."""
    try:
        maintenance_timeout = float(
            env.get("AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS", "5.0")
        )
    except ValueError as exc:
        raise DeploymentError(
            "AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS must be finite and non-negative"
        ) from exc
    if not math.isfinite(maintenance_timeout) or maintenance_timeout < 0:
        raise DeploymentError(
            "AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS must be finite and non-negative"
        )
    return max(deploy_timeout, maintenance_timeout + 2.0)


def install(repo_root: Path, env: Mapping[str, str]) -> None:
    system = platform.system()
    if system not in {"Linux", "Darwin"}:
        raise DeploymentError(
            "Agent Dev Platform supports Linux; macOS is best-effort"
        )
    if system == "Darwin":
        print("Warning: macOS support is best-effort", file=sys.stderr)
    if sys.version_info < (3, 12):
        raise DeploymentError("Python 3.12 or newer is required")
    if shutil.which("codex", path=env.get("PATH")) is None:
        raise DeploymentError("Codex CLI is required to install the Plugin")
    timeout = _deploy_timeout(env)
    stop_timeout = _daemon_stop_timeout(env, timeout)
    repo_root = repo_root.resolve(strict=True)
    source_version = tomllib.loads(
        (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    install_root = _discover_install_root(env)
    unsafe = {_path("/"), _path(env["HOME"]), _default_install_root(env).parent}
    if install_root in unsafe:
        raise DeploymentError(f"Refusing unsafe install root: {install_root}")
    if install_root.exists():
        _require_secure_directory(install_root)
    else:
        _require_secure_directory(install_root, create=True)
    with _DeploymentLock(install_root):
        previous = _load_previous(install_root)
        unowned_entries = tuple(
            path for path in install_root.iterdir() if path.name != ".deployment.lock"
        )
        if previous is None and unowned_entries:
            raise DeploymentError(
                f"Refusing non-empty unowned install root: {install_root}"
            )
        for relative in (
            ".deployment.lock",
            "venv",
            "runtimes",
            "runtime-scripts",
            "bin",
            "bin/agent-dev",
            MARKER_NAME,
        ):
            _validate_managed_target(install_root / relative)
        token = secrets.token_hex(8)
        candidate_runtime = install_root / "runtimes" / f"runtime-{token}"
        record = _record_for(
            install_root, source_version, candidate_runtime, env, previous
        )
        _require_durable_paths_outside_managed_runtime(record)
        _require_secure_directory(Path(record.data_dir), create=True)
        _require_secure_directory(Path(record.db_path).parent, create=True)
        _require_secure_directory(Path(record.codex_home), create=True)
        runtime_env = _runtime_env(record, env)

        build_source = install_root / f".build-source-{token}"
        runtime_staging = install_root / f".runtime-staging-{token}"
        rollback = install_root / f".rollback-{token}"
        old_running = (
            previous is not None
            and _reconcile_endpoint(Path(previous.endpoint_path)) is not None
        )
        old_plugin = False
        old_marketplace: str | None = None
        old_stopped = False
        switched = False
        runtime_scripts_moved = False
        wrapper_moved = False
        new_runtime_scripts_installed = False
        new_wrapper_installed = False
        registration_changed = False
        start_attempted = False
        start_returned = False
        preserve_candidate_runtime = False
        preserve_recovery = False
        backup_result: tuple[Path, Path] | None = None
        try:
            _copy_build_source(repo_root, build_source)
            candidate_runtime.parent.mkdir(mode=0o700, exist_ok=True)
            _run((sys.executable, "-m", "venv", str(candidate_runtime)), env=runtime_env, timeout=timeout)
            _run(
                (
                    str(candidate_runtime / "bin" / "python"),
                    "-m",
                    "pip",
                    "install",
                    "--upgrade",
                    str(build_source),
                ),
                env=runtime_env,
                timeout=timeout,
            )
            _run(
                (str(candidate_runtime / "bin" / "python"), "-m", "agent_dev_platform.interfaces.cli", "--help"),
                env=runtime_env,
                timeout=timeout,
                capture=True,
            )
            _run(
                (str(candidate_runtime / "bin" / "python"), "-m", "agent_dev_platform.interfaces.mcp_bridge", "--help"),
                env=runtime_env,
                timeout=timeout,
                capture=True,
            )
            _copy_runtime_files(repo_root, runtime_staging)

            if old_running:
                assert previous is not None
                try:
                    _run(
                        (str(install_root / "bin" / "agent-dev"), "daemon-stop"),
                        env=_runtime_env(previous, env),
                        timeout=stop_timeout,
                    )
                except DeploymentError:
                    if _reconcile_endpoint(
                        Path(previous.endpoint_path)
                    ) is not None:
                        raise
                old_stopped = True

            rollback.mkdir(mode=0o700)
            switched = True
            for name in ("runtime-scripts",):
                current = install_root / name
                if current.exists():
                    os.replace(current, rollback / name)
                    runtime_scripts_moved = True
            wrapper = install_root / "bin" / "agent-dev"
            if wrapper.exists():
                (rollback / "bin").mkdir(mode=0o700, exist_ok=True)
                os.replace(wrapper, rollback / "bin" / "agent-dev")
                wrapper_moved = True
            (install_root / "bin").mkdir(mode=0o700, exist_ok=True)
            os.replace(runtime_staging / "bin" / "agent-dev", wrapper)
            new_wrapper_installed = True
            os.replace(runtime_staging / "runtime-scripts", install_root / "runtime-scripts")
            new_runtime_scripts_installed = True
            (runtime_staging / "bin").rmdir()
            runtime_staging.rmdir()
            _write_record(record, env)

            old_plugin, old_marketplace = _codex_state(runtime_env, timeout)
            registration_changed = True
            _remove_registration(
                env=runtime_env,
                timeout=timeout,
                state=(old_plugin, old_marketplace),
                ignore_missing=True,
            )
            _add_registration(repo_root, env=runtime_env, timeout=timeout)
            backup_result = _backup_database(record)
            start_attempted = True
            _run((str(wrapper), "daemon-start"), env=runtime_env, timeout=timeout)
            start_returned = True
            _run((str(wrapper), "health"), env=runtime_env, timeout=timeout)

            preserve_candidate_runtime = True
            try:
                shutil.rmtree(rollback)
            except OSError as cleanup_error:
                print(f"Warning: rollback cleanup failed: {cleanup_error}", file=sys.stderr)
            if previous is not None and previous.previous_runtime_path is not None:
                obsolete = Path(previous.previous_runtime_path)
                if obsolete != Path(record.previous_runtime_path or "") and obsolete.exists():
                    try:
                        _validate_managed_target(obsolete)
                        shutil.rmtree(obsolete)
                    except (DeploymentError, OSError) as cleanup_error:
                        print(f"Warning: old runtime cleanup failed: {cleanup_error}", file=sys.stderr)
            print(f"Installed Agent Dev Platform in {install_root}")
            print(f"Durable state remains in {record.data_dir}")
            print(f"CLI: {wrapper}")
        except BaseException as failure:
            try:
                candidate_endpoint = (
                    _reconcile_endpoint(Path(record.endpoint_path))
                    if start_attempted
                    else None
                )
            except DeploymentError as reconcile_error:
                preserve_candidate_runtime = True
                preserve_recovery = True
                raise DeploymentError(
                    "New daemon start outcome could not be reconciled; recovery "
                    f"files and candidate runtime remain in {rollback}: "
                    f"{reconcile_error}"
                ) from failure
            if candidate_endpoint is not None:
                try:
                    _run(
                        (str(install_root / "bin" / "agent-dev"), "daemon-stop"),
                        env=runtime_env,
                        timeout=stop_timeout,
                    )
                except DeploymentError as stop_error:
                    preserve_candidate_runtime = True
                    preserve_recovery = True
                    raise DeploymentError(
                        "New daemon failed validation and could not be stopped; "
                        f"recovery files remain in {rollback}"
                    ) from stop_error
            elif (
                start_attempted
                and not start_returned
                and not isinstance(failure, CommandFailed)
            ):
                preserve_candidate_runtime = True
                preserve_recovery = True
                raise DeploymentError(
                    "New daemon start outcome is uncertain; recovery files and "
                    f"candidate runtime remain in {rollback}"
                ) from failure
            if registration_changed:
                try:
                    _remove_registration(env=runtime_env, timeout=timeout, ignore_missing=True)
                    if old_marketplace is not None:
                        _add_registration(
                            old_marketplace,
                            env=runtime_env,
                            timeout=timeout,
                            install_plugin=old_plugin,
                        )
                    elif old_plugin:
                        raise DeploymentError("Cannot restore Plugin without its Marketplace")
                except DeploymentError as rollback_error:
                    print(f"Warning: Plugin rollback failed: {rollback_error}", file=sys.stderr)
            file_rollback_error: Exception | None = None
            if switched:
                preserve_recovery = True
                try:
                    current_scripts = install_root / "runtime-scripts"
                    if new_runtime_scripts_installed and current_scripts.exists():
                        shutil.rmtree(current_scripts)
                    saved_scripts = rollback / "runtime-scripts"
                    if runtime_scripts_moved and saved_scripts.exists():
                        os.replace(saved_scripts, current_scripts)
                    wrapper = install_root / "bin" / "agent-dev"
                    if new_wrapper_installed:
                        wrapper.unlink(missing_ok=True)
                    saved_wrapper = rollback / "bin" / "agent-dev"
                    if wrapper_moved and saved_wrapper.exists():
                        os.replace(saved_wrapper, wrapper)
                    if previous is not None:
                        _write_record(previous, env)
                    else:
                        for name in (
                            MARKER_NAME,
                            ".agent-dev-data-dir",
                            ".agent-dev-db-path",
                            ".agent-dev-endpoint-path",
                            ".agent-dev-runtime-path",
                        ):
                            (install_root / name).unlink(missing_ok=True)
                        for config_root in _config_roots(env):
                            pointer = config_root / "install-root"
                            if pointer.exists() and not pointer.is_symlink():
                                if pointer.read_text(encoding="utf-8").rstrip("\n") == str(install_root):
                                    pointer.unlink()
                except Exception as error:
                    file_rollback_error = error
                    print(
                        f"Warning: installation file rollback failed: {error}",
                        file=sys.stderr,
                    )
                else:
                    preserve_recovery = False
            restore_error: Exception | None = None
            if backup_result is not None:
                backup, original_target = backup_result
                try:
                    _restore_database(backup, original_target)
                except Exception as error:
                    restore_error = DeploymentError(
                        f"database restore failed: {error}"
                    )
                    preserve_recovery = True
                    print(
                        f"Warning: database rollback failed: {error}",
                        file=sys.stderr,
                    )
            if (
                old_stopped
                and previous is not None
                and file_rollback_error is None
                and restore_error is None
            ):
                try:
                    _run(
                        (str(install_root / "bin" / "agent-dev"), "daemon-start"),
                        env=_runtime_env(previous, env),
                        timeout=timeout,
                    )
                except DeploymentError as rollback_error:
                    print(f"Warning: daemon rollback failed: {rollback_error}", file=sys.stderr)
            rollback_errors = tuple(
                error
                for error in (file_rollback_error, restore_error)
                if error is not None
            )
            if rollback_errors:
                preserve_candidate_runtime = True
                detail = "; ".join(str(error) for error in rollback_errors)
                raise DeploymentError(
                    f"{failure}; rollback incomplete: {detail}"
                ) from failure
            raise failure
        finally:
            cleanup_paths = [build_source, runtime_staging]
            if not preserve_recovery:
                cleanup_paths.append(rollback)
            if not preserve_candidate_runtime:
                cleanup_paths.append(candidate_runtime)
            for path in cleanup_paths:
                if path.exists():
                    try:
                        shutil.rmtree(path)
                    except OSError as cleanup_error:
                        print(
                            f"Warning: temporary cleanup failed for {path}: "
                            f"{cleanup_error}",
                            file=sys.stderr,
                        )


def uninstall(env: Mapping[str, str]) -> None:
    if shutil.which("codex", path=env.get("PATH")) is None:
        raise DeploymentError(
            "Codex CLI is required before runtime removal so Plugin registration can be cleaned"
        )
    timeout = _deploy_timeout(env)
    stop_timeout = _daemon_stop_timeout(env, timeout)
    install_root = _discover_install_root(env)
    _require_secure_directory(install_root)
    with _DeploymentLock(install_root):
        record = _load_previous(install_root)
        if record is None:
            raise DeploymentError(f"Refusing unowned install root: {install_root}")
        _require_durable_paths_outside_managed_runtime(record)
        runtime_env = _runtime_env(record, env)
        for relative in (
            ".deployment.lock",
            "venv",
            "runtimes",
            "runtime-scripts",
            "bin",
            "bin/agent-dev",
            MARKER_NAME,
        ):
            _validate_managed_target(install_root / relative)
        if _reconcile_endpoint(Path(record.endpoint_path)) is not None:
            wrapper = install_root / "bin" / "agent-dev"
            if not wrapper.is_file():
                raise DeploymentError(
                    f"Cannot stop daemon without installed CLI: {record.endpoint_path}"
                )
            _run(
                (str(wrapper), "daemon-stop"),
                env=runtime_env,
                timeout=stop_timeout,
            )
        _remove_registration(env=runtime_env, timeout=timeout, ignore_missing=True)
        for name in ("venv", "runtimes", "runtime-scripts"):
            target = install_root / name
            if target.exists():
                shutil.rmtree(target)
        (install_root / "bin" / "agent-dev").unlink(missing_ok=True)
        for name in (
            ".agent-dev-data-dir",
            ".agent-dev-db-path",
            ".agent-dev-endpoint-path",
            ".agent-dev-runtime-path",
        ):
            (install_root / name).unlink(missing_ok=True)
        for config_root in _config_roots(env):
            pointer = config_root / "install-root"
            if pointer.exists():
                _require_private_file(pointer)
                if pointer.read_text(encoding="utf-8").rstrip("\n") == str(install_root):
                    pointer.unlink()
        (install_root / MARKER_NAME).unlink(missing_ok=True)
        for directory in (install_root / "bin", install_root):
            try:
                directory.rmdir()
            except OSError:
                pass
    print(f"Removed Agent Dev Platform runtime and Plugin registration from {install_root}")
    print(f"Preserved durable state in {record.data_dir}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-dev-deploy")
    parser.add_argument("action", choices=("install", "uninstall"))
    parser.add_argument("--repo-root", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "install":
            if args.repo_root is None:
                raise DeploymentError("--repo-root is required for install")
            install(args.repo_root, os.environ)
        else:
            uninstall(os.environ)
    except (DeploymentError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

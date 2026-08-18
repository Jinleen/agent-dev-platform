from __future__ import annotations

import os
import pwd
from dataclasses import dataclass
import math
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class Settings:
    db_path: str
    scripts_dir: str
    http_host: str
    http_port: int
    data_dir: str = "~/.agent-dev-platform"
    token_path: str = "~/.agent-dev-platform/token"
    endpoint_path: str = "~/.agent-dev-platform/endpoint.json"
    daemon_lock_path: str = "~/.agent-dev-platform/daemon.lock"
    checkout_root: str = "~/.agent-dev-platform/checkouts"
    artifact_root: str = "~/.agent-dev-platform/artifacts"
    capability_report_path: str = "~/.agent-dev-platform/codex-capabilities.json"
    trusted_operators: tuple[str, ...] = ()
    workspace_root: str | None = None
    discovery_max_depth: int = 32
    discovery_max_repositories: int = 128
    discovery_max_scan_bytes: int = 64 * 1024 * 1024
    discovery_max_directories: int = 10_000
    discovery_max_entries: int = 100_000
    maintenance_interval_seconds: float = 1.0
    maintenance_stop_timeout_seconds: float = 5.0
    integration_lock_timeout_seconds: float = 30.0
    artifact_lock_timeout_seconds: float = 30.0
    codex_transport_timeout_seconds: float = 120.0
    codex_max_line_bytes: int = 1024 * 1024
    codex_max_buffer_bytes: int = 2 * 1024 * 1024
    security_mode: str = "strict-local"
    http_max_body_bytes: int = 1_048_576
    http_max_header_bytes: int = 64 * 1024
    http_max_concurrency: int = 32
    provider_max_runtime_seconds: float = 3600.0

    def __post_init__(self) -> None:
        data_dir_path = Path(self.data_dir).expanduser().resolve(strict=False)
        object.__setattr__(self, "data_dir", str(data_dir_path))
        default_paths = {
            "db_path": "~/.agent-dev-platform/state.sqlite",
            "token_path": "~/.agent-dev-platform/token",
            "endpoint_path": "~/.agent-dev-platform/endpoint.json",
            "daemon_lock_path": "~/.agent-dev-platform/daemon.lock",
            "checkout_root": "~/.agent-dev-platform/checkouts",
            "artifact_root": "~/.agent-dev-platform/artifacts",
            "capability_report_path": "~/.agent-dev-platform/codex-capabilities.json",
        }
        for name, default in default_paths.items():
            if getattr(self, name) == default:
                leaf = Path(default).name
                if name == "db_path":
                    normalized = data_dir_path / "state.sqlite"
                elif name == "checkout_root":
                    normalized = data_dir_path / "checkouts"
                elif name == "artifact_root":
                    normalized = data_dir_path / "artifacts"
                else:
                    normalized = data_dir_path / leaf
                object.__setattr__(self, name, str(normalized))
        # Settings is also a public construction boundary (tests, embedding
        # applications and the daemon all use it directly). Normalize every
        # persisted filesystem path here so direct construction cannot retain
        # a ``~`` or relative path that ``load_settings`` would have removed.
        for name in default_paths:
            raw_value = str(getattr(self, name))
            if name == "db_path" and (raw_value == ":memory:" or raw_value.startswith("file:")):
                continue
            normalized = Path(raw_value).expanduser().resolve(strict=False)
            object.__setattr__(self, name, str(normalized))
        for name in (
            "maintenance_interval_seconds",
            "maintenance_stop_timeout_seconds",
            "integration_lock_timeout_seconds",
            "artifact_lock_timeout_seconds",
            "codex_transport_timeout_seconds",
        ):
            value = float(getattr(self, name))
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive number")
        if self.security_mode not in {"strict-local", "compatible"}:
            raise ValueError("security_mode must be strict-local or compatible")
        if self.http_max_body_bytes <= 0 or self.http_max_header_bytes <= 0 or self.http_max_concurrency <= 0:
            raise ValueError("HTTP safety limits must be positive")
        if self.discovery_max_directories <= 0 or self.discovery_max_entries <= 0:
            raise ValueError("discovery traversal limits must be positive")
        if not math.isfinite(float(self.provider_max_runtime_seconds)) or self.provider_max_runtime_seconds <= 0:
            raise ValueError("provider_max_runtime_seconds must be a finite positive number")
        if self.codex_max_line_bytes <= 0:
            raise ValueError("codex_max_line_bytes must be positive")
        if self.codex_max_buffer_bytes < self.codex_max_line_bytes:
            raise ValueError("codex_max_buffer_bytes must be at least codex_max_line_bytes")


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    values = os.environ if env is None else env
    data_dir = values.get("AGENT_DEV_DATA_DIR", "~/.agent-dev-platform")
    data_dir_path = Path(data_dir).expanduser().resolve(strict=False)
    default_db_path = str(data_dir_path / "state.sqlite")
    default_token_path = str(data_dir_path / "token")
    default_endpoint_path = str(data_dir_path / "endpoint.json")
    default_lock_path = str(data_dir_path / "daemon.lock")
    default_checkout_root = str(data_dir_path / "checkouts")
    default_artifact_root = str(data_dir_path / "artifacts")
    default_capability_report_path = str(data_dir_path / "codex-capabilities.json")
    try:
        default_operator = pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):  # pragma: no cover - Linux is the supported target.
        default_operator = values.get("USER", "operator")
    return Settings(
        db_path=values.get("AGENT_DEV_DB_PATH", default_db_path),
        scripts_dir=values.get("AGENT_DEV_SCRIPTS_DIR", "scripts/remote"),
        http_host=values.get("AGENT_DEV_HTTP_HOST", "127.0.0.1"),
        http_port=int(values.get("AGENT_DEV_HTTP_PORT", "8080")),
        data_dir=str(data_dir_path),
        token_path=values.get("AGENT_DEV_TOKEN_PATH", default_token_path),
        endpoint_path=values.get("AGENT_DEV_ENDPOINT_PATH", default_endpoint_path),
        daemon_lock_path=values.get("AGENT_DEV_DAEMON_LOCK_PATH", default_lock_path),
        checkout_root=values.get("AGENT_DEV_CHECKOUT_ROOT", default_checkout_root),
        artifact_root=values.get("AGENT_DEV_ARTIFACT_ROOT", default_artifact_root),
        capability_report_path=values.get("AGENT_DEV_CAPABILITY_REPORT_PATH", default_capability_report_path),
        trusted_operators=tuple(item.strip() for item in values.get("AGENT_DEV_TRUSTED_OPERATORS", default_operator).split(",") if item.strip()),
        workspace_root=values.get("AGENT_DEV_WORKSPACE_ROOT") or None,
        discovery_max_depth=int(values.get("AGENT_DEV_DISCOVERY_MAX_DEPTH", "32")),
        discovery_max_repositories=int(values.get("AGENT_DEV_DISCOVERY_MAX_REPOSITORIES", "128")),
        discovery_max_scan_bytes=int(values.get("AGENT_DEV_DISCOVERY_MAX_SCAN_BYTES", str(64 * 1024 * 1024))),
        discovery_max_directories=int(values.get("AGENT_DEV_DISCOVERY_MAX_DIRECTORIES", "10000")),
        discovery_max_entries=int(values.get("AGENT_DEV_DISCOVERY_MAX_ENTRIES", "100000")),
        maintenance_interval_seconds=float(values.get("AGENT_DEV_MAINTENANCE_INTERVAL_SECONDS", "1.0")),
        maintenance_stop_timeout_seconds=float(values.get("AGENT_DEV_MAINTENANCE_STOP_TIMEOUT_SECONDS", "5.0")),
        integration_lock_timeout_seconds=float(values.get("AGENT_DEV_INTEGRATION_LOCK_TIMEOUT_SECONDS", "30.0")),
        artifact_lock_timeout_seconds=float(values.get("AGENT_DEV_ARTIFACT_LOCK_TIMEOUT_SECONDS", "30.0")),
        codex_transport_timeout_seconds=float(values.get("AGENT_DEV_CODEX_TRANSPORT_TIMEOUT_SECONDS", "120.0")),
        codex_max_line_bytes=int(values.get("AGENT_DEV_CODEX_MAX_LINE_BYTES", str(1024 * 1024))),
        codex_max_buffer_bytes=int(values.get("AGENT_DEV_CODEX_MAX_BUFFER_BYTES", str(2 * 1024 * 1024))),
        security_mode=values.get("AGENT_DEV_SECURITY_MODE", "strict-local"),
        http_max_body_bytes=int(values.get("AGENT_DEV_HTTP_MAX_BODY_BYTES", str(1_048_576))),
        http_max_header_bytes=int(values.get("AGENT_DEV_HTTP_MAX_HEADER_BYTES", str(64 * 1024))),
        http_max_concurrency=int(values.get("AGENT_DEV_HTTP_MAX_CONCURRENCY", "32")),
        provider_max_runtime_seconds=float(values.get("AGENT_DEV_PROVIDER_MAX_RUNTIME_SECONDS", "3600")),
    )

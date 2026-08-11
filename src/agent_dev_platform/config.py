from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class Settings:
    db_path: str
    scripts_dir: str
    http_host: str
    http_port: int


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    values = os.environ if env is None else env
    return Settings(
        db_path=values.get("AGENT_DEV_DB_PATH", "agent-dev-platform.sqlite"),
        scripts_dir=values.get("AGENT_DEV_SCRIPTS_DIR", "scripts/remote"),
        http_host=values.get("AGENT_DEV_HTTP_HOST", "127.0.0.1"),
        http_port=int(values.get("AGENT_DEV_HTTP_PORT", "8080")),
    )

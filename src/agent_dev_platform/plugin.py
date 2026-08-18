"""Plugin bundle 完整性与版本一致性检查。"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any


class PluginBundleError(ValueError):
    pass


def validate_plugin_bundle(root: str | Path) -> dict[str, Any]:
    base = Path(root).expanduser().resolve(strict=True)
    manifest_path = base / ".codex-plugin" / "plugin.json"
    companion_path = base / ".mcp.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise PluginBundleError("plugin manifest is missing or is a symlink")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginBundleError("plugin manifest is invalid JSON") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("name"), str) or not isinstance(manifest.get("version"), str):
        raise PluginBundleError("plugin name and version are required")
    pyproject_path = base / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            project = tomllib.loads(pyproject_path.read_text(encoding="utf-8")).get("project", {})
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise PluginBundleError("pyproject.toml is invalid") from exc
        if isinstance(project, dict) and str(project.get("version", "")) != manifest["version"]:
            raise PluginBundleError("plugin version does not match project version")
    skill_root = base / str(manifest.get("skills", "skills"))
    if not skill_root.is_dir() or skill_root.is_symlink():
        raise PluginBundleError("plugin skills directory is missing")
    skill_files = sorted(path for path in skill_root.rglob("SKILL.md") if path.is_file() and not path.is_symlink())
    if not skill_files:
        raise PluginBundleError("plugin must include at least one SKILL.md")
    if not companion_path.is_file() or companion_path.is_symlink():
        raise PluginBundleError("plugin MCP companion is missing")
    try:
        companion = json.loads(companion_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PluginBundleError("plugin MCP companion is invalid JSON") from exc
    if not isinstance(companion, dict) or not isinstance(companion.get("mcpServers"), dict):
        raise PluginBundleError("plugin MCP companion must contain mcpServers")
    server = companion["mcpServers"].get("agent-dev-platform")
    required_env_vars = {"AGENT_DEV_DATA_DIR", "AGENT_DEV_ENDPOINT_PATH"}
    if not isinstance(server, dict) or not isinstance(server.get("env_vars"), list) or not required_env_vars.issubset(server["env_vars"]):
        raise PluginBundleError("plugin MCP companion must forward daemon discovery environment")
    if server.get("command") != "./scripts/launch_agent_dev_mcp" or server.get("cwd") != ".":
        raise PluginBundleError("plugin MCP companion must use the bundled portable launcher")
    launcher = base / "scripts" / "launch_agent_dev_mcp"
    if not launcher.is_file() or launcher.is_symlink() or not launcher.stat().st_mode & 0o111:
        raise PluginBundleError("plugin MCP launcher is missing or not executable")
    return {"name": manifest["name"], "version": manifest["version"], "skills": [str(path.relative_to(base)) for path in skill_files], "mcp_servers": sorted(companion["mcpServers"])}


__all__ = ["PluginBundleError", "validate_plugin_bundle"]

"""临时资源与孤立持久 Artifact 的显式审计。"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from agent_dev_platform.control_plane.models import Artifact, Checkout, CheckoutStatus


def audit_resources(*, store: Any, artifact_store: Any, checkout_root: str | Path) -> dict[str, Any]:
    """返回可供 CLI/MCP 展示的审计结果；不执行删除。"""
    artifacts = store.query(Artifact) if callable(getattr(store, "query", None)) else []
    registered = {item.hash for item in artifacts}
    orphan_artifacts: list[dict[str, Any]] = []
    content_root = Path(artifact_store.root) / "sha256"
    if content_root.is_dir():
        for path in sorted(content_root.iterdir(), key=lambda item: item.name):
            if not path.is_file() or path.is_symlink() or len(path.name) != 64:
                continue
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            if digest == path.name and digest not in registered:
                orphan_artifacts.append({"path": str(path), "hash": digest, "size_bytes": path.stat().st_size})
    checkouts = store.query(Checkout) if callable(getattr(store, "query", None)) else []
    known = {str(Path(item.absolute_path).resolve(strict=False)): item for item in checkouts}
    orphan_worktrees: list[dict[str, Any]] = []
    root = Path(checkout_root).expanduser().resolve(strict=False)
    if root.is_dir():
        for path in sorted(root.glob("*/*"), key=lambda item: str(item)):
            if path.is_dir() and str(path.resolve(strict=False)) not in known:
                orphan_worktrees.append({"path": str(path), "reason": "not_registered"})
    stale_checkouts = [item.to_dict() for item in checkouts if item.status in {CheckoutStatus.FAILED, CheckoutStatus.RELEASED, CheckoutStatus.CLEANED}]
    return {"orphan_artifacts": orphan_artifacts, "orphan_worktrees": orphan_worktrees, "stale_checkouts": stale_checkouts, "counts": {"orphan_artifacts": len(orphan_artifacts), "orphan_worktrees": len(orphan_worktrees), "stale_checkouts": len(stale_checkouts)}}


__all__ = ["audit_resources"]

"""本地控制面使用的文件系统安全边界。

网络文件系统上的 ``flock``、SQLite WAL 和原子 rename 语义可能与本地
文件系统不同。这里不试图证明所有挂载都安全，而是对可识别的网络/FUSE
挂载默认 fail closed，并把检测结果暴露给诊断和审计入口。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


UNSAFE_FILESYSTEM_TYPES = frozenset({
    "nfs", "nfs4", "cifs", "smb3", "sshfs", "fuse.sshfs", "fuse", "fuseblk",
    "ceph", "glusterfs", "lustre", "9p", "davfs", "afs",
})


class UnsafeFilesystemError(RuntimeError):
    """路径位于不适合控制面持久化的文件系统。"""


@dataclass(frozen=True)
class FilesystemProbe:
    path: str
    mount_point: str
    filesystem_type: str
    local: bool
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "mount_point": self.mount_point,
            "filesystem_type": self.filesystem_type,
            "local": self.local,
            **({"reason": self.reason} if self.reason else {}),
        }


def _mounts() -> list[tuple[Path, str]]:
    """读取 Linux mountinfo；非 Linux 或不可读时返回空列表。"""
    try:
        raw = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
    except OSError:
        return []
    result: list[tuple[Path, str]] = []
    for line in raw.splitlines():
        try:
            left, right = line.split(" - ", 1)
            fields = left.split()
            mount = fields[4]
            fs_type = right.split()[0].lower()
            # mountinfo escapes spaces as \\040, tabs as \\011.
            mount = mount.replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
            result.append((Path(mount), fs_type))
        except (IndexError, ValueError):
            continue
    return result


def probe_filesystem(path: str | Path) -> FilesystemProbe:
    candidate = Path(path).expanduser().resolve(strict=False)
    best: tuple[Path, str] | None = None
    for mount, fs_type in _mounts():
        try:
            if candidate == mount or candidate.is_relative_to(mount):
                if best is None or len(mount.parts) > len(best[0].parts):
                    best = (mount, fs_type)
        except OSError:
            continue
    if best is None:
        # ``stat -f`` is not portable enough for a hard dependency. Unknown
        # mounts are not automatically rejected; the known-bad set is what
        # prevents accidental NFS/CIFS deployment while preserving tmpfs and
        # overlay-backed test environments.
        return FilesystemProbe(str(candidate), "", "unknown", True, "mount type could not be determined")
    mount, fs_type = best
    unsafe = fs_type in UNSAFE_FILESYSTEM_TYPES or fs_type.startswith("fuse.")
    return FilesystemProbe(
        str(candidate), str(mount), fs_type, not unsafe,
        "network or userspace filesystem" if unsafe else None,
    )


def ensure_local_filesystem(path: str | Path, *, label: str, strict: bool = True) -> FilesystemProbe:
    probe = probe_filesystem(path)
    if strict and not probe.local:
        raise UnsafeFilesystemError(
            f"{label} must use a local filesystem; detected {probe.filesystem_type} at {probe.mount_point}"
        )
    return probe


__all__ = ["FilesystemProbe", "UNSAFE_FILESYSTEM_TYPES", "UnsafeFilesystemError", "ensure_local_filesystem", "probe_filesystem"]

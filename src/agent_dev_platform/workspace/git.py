"""受控 Git 适配器和隔离 Checkout 生命周期管理。

本模块是写入任务进入执行阶段前的安全边界。调用方只能使用这里提供的
固定 Git 操作，不能把任意 shell 命令传给 Worker 或 subprocess。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Sequence

from agent_dev_platform.control_plane.models import (
    Checkout,
    CheckoutStatus,
    Project,
    Repository,
    new_id,
    sanitize_repository_locator,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.workspace.fs_guard import ensure_local_filesystem


class GitAdapterError(RuntimeError):
    """Git 受控操作失败。"""


class GitOperationTimeout(GitAdapterError):
    """Git 子进程在适配器的有界时间内没有结束。"""


class BaselineBlocked(RuntimeError):
    """写入任务没有可证明的干净 Git 基线。"""


class PathSafetyError(ValueError):
    """路径不是声明范围内的安全路径。"""


class CheckoutCleanupBlocked(RuntimeError):
    """Checkout 仍可能被使用，不能强制清理。"""


@dataclass(frozen=True)
class RepositoryState:
    root: Path
    head_sha: str | None
    fingerprint: str
    dirty: bool

    @property
    def has_base_commit(self) -> bool:
        return self.head_sha is not None


class GitRepositoryInspector:
    """只暴露固定、可审计的 Git 操作。"""

    _SHA = re.compile(r"^[0-9a-fA-F]{40,64}$")

    def __init__(self, *, timeout_seconds: float = 30.0, strict_local: bool = True) -> None:
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.strict_local = strict_local

    def _run(
        self,
        arguments: Sequence[str],
        *,
        cwd: Path,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        # 参数必须由本适配器内部构造，永不使用 shell。
        try:
            environment = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
            result = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", *arguments],
                cwd=str(cwd),
                check=False,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                env=environment,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitOperationTimeout(f"git operation timed out after {self.timeout_seconds:.3f}s") from exc
        except OSError as exc:
            raise GitAdapterError(f"git operation failed: {exc}") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            raise GitAdapterError(detail or f"git exited with {result.returncode}")
        return result

    def repository_root(self, path: str | Path) -> Path:
        candidate = Path(path).expanduser().resolve(strict=False)
        if not candidate.exists():
            raise PathSafetyError(f"repository path does not exist: {candidate}")
        probe = candidate if candidate.is_dir() else candidate.parent
        result = self._run(["-C", str(probe), "rev-parse", "--show-toplevel"], cwd=probe)
        root = Path(result.stdout.strip()).resolve(strict=True)
        if not root.is_dir():
            raise GitAdapterError("git repository root is not a directory")
        return root

    def current_sha(self, path: str | Path) -> str:
        root = self.repository_root(path)
        result = self._run(["-C", str(root), "rev-parse", "--verify", "HEAD"], cwd=root, check=False)
        if result.returncode != 0:
            raise BaselineBlocked("repository has no base commit")
        sha = result.stdout.strip()
        if not self._SHA.fullmatch(sha):
            raise GitAdapterError("git returned an invalid HEAD SHA")
        return sha

    def _optional_current_sha(self, root: Path) -> str | None:
        result = self._run(["-C", str(root), "rev-parse", "--verify", "HEAD"], cwd=root, check=False)
        if result.returncode != 0:
            return None
        sha = result.stdout.strip()
        if not self._SHA.fullmatch(sha):
            raise GitAdapterError("git returned an invalid HEAD SHA")
        return sha

    def _history_root_fingerprint(self, root: Path, head_sha: str | None) -> str:
        if head_sha is None:
            roots: list[str] = []
        else:
            result = self._run(
                ["-C", str(root), "rev-list", "--max-parents=0", "HEAD"],
                cwd=root,
                check=True,
            )
            roots = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        # 与 WorkspaceDiscovery.inspect_repository_identity 使用同一规范，
        # 让 U3 注册的 fingerprint 可以直接作为 U4 基线门禁。
        root_commit = roots[-1] if roots else None
        payload = json.dumps(
            {"roots": (root_commit,) if root_commit else ()},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def history_root_fingerprint(self, path: str | Path) -> str:
        root = self.repository_root(path)
        head_sha = self._optional_current_sha(root)
        return self._history_root_fingerprint(root, head_sha)

    def _is_dirty(self, root: Path) -> bool:
        result = self._run(
            ["-C", str(root), "status", "--porcelain=v1", "--untracked-files=all"],
            cwd=root,
        )
        return bool(result.stdout)

    def is_dirty(self, path: str | Path) -> bool:
        root = self.repository_root(path)
        return self._is_dirty(root)

    def inspect(self, path: str | Path) -> RepositoryState:
        root = self.repository_root(path)
        ensure_local_filesystem(root, label="Git repository", strict=self.strict_local)
        head_sha = self._optional_current_sha(root)
        return RepositoryState(
            root=root,
            head_sha=head_sha,
            fingerprint=self._history_root_fingerprint(root, head_sha),
            dirty=self._is_dirty(root),
        )

    def require_clean_baseline(
        self,
        path: str | Path,
        *,
        confirmed_sha: str | None,
        expected_fingerprint: str | None = None,
    ) -> RepositoryState:
        state = self.inspect(path)
        if state.head_sha is None:
            raise BaselineBlocked("repository has no base commit")
        if state.dirty:
            raise BaselineBlocked("repository working tree is dirty")
        if not confirmed_sha:
            raise BaselineBlocked("a confirmed base SHA is required")
        if confirmed_sha != state.head_sha:
            raise BaselineBlocked("confirmed base SHA does not match current HEAD")
        if expected_fingerprint is not None and expected_fingerprint != state.fingerprint:
            raise BaselineBlocked("repository fingerprint does not match confirmed repository")
        return state

    def list_worktrees(self, path: str | Path) -> tuple[Path, ...]:
        root = self.repository_root(path)
        result = self._run(["-C", str(root), "worktree", "list", "--porcelain"], cwd=root)
        paths: list[Path] = []
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                paths.append(Path(line.removeprefix("worktree ")).resolve(strict=False))
        return tuple(paths)

    def remote_hints(self, path: str | Path) -> tuple[str, ...]:
        root = self.repository_root(path)
        result = self._run(["-C", str(root), "remote", "-v"], cwd=root)
        hints: set[str] = set()
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                hint = sanitize_repository_locator(parts[1])
                if hint:
                    hints.add(hint)
        return tuple(sorted(hints))

    def create_worktree(self, source_path: str | Path, checkout_path: str | Path, base_sha: str) -> None:
        source = self.repository_root(source_path)
        destination = Path(checkout_path).expanduser().absolute()
        if destination.exists() or destination.is_symlink():
            raise PathSafetyError(f"checkout path already exists: {destination}")
        if not self._SHA.fullmatch(base_sha):
            raise BaselineBlocked("base SHA is invalid")
        destination.parent.mkdir(parents=True, exist_ok=True)
        self._run(
            ["-C", str(source), "worktree", "add", "--detach", str(destination), base_sha],
            cwd=source,
        )

    def remove_worktree(self, source_path: str | Path, checkout_path: str | Path) -> None:
        source = self.repository_root(source_path)
        destination = Path(checkout_path).expanduser().absolute()
        self._run(
            ["-C", str(source), "worktree", "remove", "--force", str(destination)],
            cwd=source,
        )

    # 受控适配器的显式 source_path 版本。Checkout 只保存可迁移的 Repository ID，
    # 因此调用方必须另行提供当前机器上的已验证 Repository 路径。
    def create_checkout(self, checkout: Checkout, *, source_path: str | Path) -> None:
        self.create_worktree(source_path, checkout.absolute_path, checkout.base_sha)

    def remove_checkout(self, checkout: Checkout, *, source_path: str | Path) -> None:
        self.remove_worktree(source_path, checkout.absolute_path)


class CheckoutManager:
    """把 Git worktree 和持久 Checkout 快照绑定起来。"""

    def __init__(
        self,
        checkout_root: str | Path,
        store: SQLiteControlPlaneStore,
        inspector: GitRepositoryInspector | None = None,
        *,
        strict_local: bool = True,
    ) -> None:
        self.checkout_root = Path(checkout_root).expanduser().resolve(strict=False)
        self.checkout_root.mkdir(parents=True, exist_ok=True)
        ensure_local_filesystem(self.checkout_root, label="checkout root", strict=strict_local)
        self.inspector = inspector or GitRepositoryInspector()
        self.store = store

    def _expected_path(self, checkout: Checkout) -> Path:
        for value, label in (
            (checkout.repository_id, "repository id"),
            (checkout.checkout_id, "checkout id"),
        ):
            if (
                not value
                or value in {".", ".."}
                or Path(value).name != value
                or "/" in value
                or "\\" in value
            ):
                raise PathSafetyError(f"{label} must be a single safe path component")
        expected = self.checkout_root / checkout.repository_id / checkout.checkout_id
        resolved = expected.resolve(strict=False)
        if not resolved.is_relative_to(self.checkout_root):
            raise PathSafetyError("checkout path escapes controlled checkout root")
        return resolved

    def create(
        self,
        repository: Repository,
        *,
        source_path: str | Path,
        project_id: str | None = None,
        work_item_id: str | None = None,
        confirmed_base_sha: str | None,
    ) -> Checkout:
        state = self.inspector.require_clean_baseline(
            source_path,
            confirmed_sha=confirmed_base_sha,
            expected_fingerprint=repository.fingerprint,
        )
        effective_project_id = project_id
        if project_id is not None:
            try:
                project = self.store.get(Project, project_id)
            except KeyError as exc:
                raise PathSafetyError(f"project is not registered: {project_id}") from exc
            if project.repository_id != repository.repository_id:
                raise PathSafetyError("project belongs to a different repository")
        checkout_id = new_id("checkout")
        checkout = Checkout(
            repository_id=repository.repository_id,
            absolute_path=str(self.checkout_root / repository.repository_id / checkout_id),
            base_sha=state.head_sha or "",
            project_id=effective_project_id,
            work_item_id=work_item_id,
            checkout_id=checkout_id,
        )
        destination = self._expected_path(checkout)
        if destination.exists() or destination.is_symlink():
            raise PathSafetyError(f"checkout path already exists: {destination}")
        self.store.save(checkout)
        provisioning = checkout.transition(CheckoutStatus.PROVISIONING)
        if not self.store.compare_and_set(
            Checkout, checkout.checkout_id, checkout.revision, provisioning
        ):
            raise GitAdapterError("checkout changed before provisioning")
        try:
            self.inspector.create_worktree(state.root, destination, state.head_sha or "")
            ready = provisioning.transition(CheckoutStatus.READY)
            self.store.compare_and_set(Checkout, checkout.checkout_id, provisioning.revision, ready)
            return ready
        except Exception:
            # 保留失败快照，既能审计失败，也不会留下可被误用的 READY Checkout。
            failed = provisioning.transition(CheckoutStatus.FAILED)
            self.store.compare_and_set(Checkout, checkout.checkout_id, provisioning.revision, failed)
            if destination.exists() or destination.is_symlink():
                try:
                    self.inspector.remove_worktree(state.root, destination)
                except Exception:
                    shutil.rmtree(destination, ignore_errors=True)
            raise

    def validate_project_root(self, repository_path: str | Path, relative_root: str) -> Path:
        try:
            repo_root = self.inspector.repository_root(repository_path)
            raw = str(relative_root).replace("\\", "/")
            if not raw or raw.startswith("/") or PurePosixPath(raw).parts and ":" in PurePosixPath(raw).parts[0]:
                raise PathSafetyError("project root must be repository-relative")
            candidate = (repo_root / raw).resolve(strict=False)
            if not candidate.is_relative_to(repo_root):
                raise PathSafetyError("project root escapes repository")
            return candidate
        except Exception as exc:
            detail = str(exc)
            if "project root" not in detail:
                detail = f"project root is invalid: {detail}"
            raise PathSafetyError(detail) from exc

    def validate_write_path(self, checkout: Checkout, relative_path: str) -> Path:
        expected = self._expected_path(checkout)
        actual = Path(checkout.absolute_path).expanduser().resolve(strict=False)
        if actual != expected or not actual.is_relative_to(self.checkout_root):
            raise PathSafetyError("checkout path is outside controlled checkout root")
        raw = str(relative_path).replace("\\", "/")
        if not raw or raw.startswith("/") or PurePosixPath(raw).parts and ":" in PurePosixPath(raw).parts[0]:
            raise PathSafetyError("write path must be relative")
        if any(part == ".." for part in PurePosixPath(raw).parts):
            raise PathSafetyError("write path cannot contain parent traversal")
        if checkout.project_id is not None:
            try:
                project = self.store.get(Project, checkout.project_id)
            except KeyError as exc:
                raise PathSafetyError("checkout project is not registered") from exc
            if project.repository_id != checkout.repository_id:
                raise PathSafetyError("checkout project belongs to a different repository")
            project_root = PurePosixPath(project.relative_root)
            write_path = PurePosixPath(raw)
            if project_root != PurePosixPath(".") and not (
                write_path == project_root
                or project_root in write_path.parents
            ):
                raise PathSafetyError("write path escapes project scope")
        candidate = (actual / raw).resolve(strict=False)
        if not candidate.is_relative_to(actual):
            raise PathSafetyError("write path escapes checkout")
        return candidate

    def release(self, checkout: Checkout) -> Checkout:
        current = self.store.get(Checkout, checkout.checkout_id)
        if current.status == CheckoutStatus.RELEASED or current.status == CheckoutStatus.CLEANED:
            return current
        if current.status not in {CheckoutStatus.READY, CheckoutStatus.ACTIVE}:
            raise CheckoutCleanupBlocked(f"checkout is not releasable: {current.status}")
        released = current.transition(CheckoutStatus.RELEASED)
        if not self.store.compare_and_set(Checkout, current.checkout_id, current.revision, released):
            return self.store.get(Checkout, current.checkout_id)
        return released

    def cleanup(self, checkout: Checkout, *, source_path: str | Path) -> Checkout:
        current = self.store.get(Checkout, checkout.checkout_id)
        if current.status == CheckoutStatus.CLEANED:
            return current
        if current.status != CheckoutStatus.RELEASED:
            raise CheckoutCleanupBlocked(
                f"checkout owner is unknown or still active: {current.status}"
            )
        destination = self._expected_path(current)
        if destination.exists() or destination.is_symlink():
            try:
                registered_worktrees = self.inspector.list_worktrees(source_path)
            except Exception as exc:
                raise CheckoutCleanupBlocked(
                    f"cannot verify checkout owner: {exc}"
                ) from exc
            if destination not in registered_worktrees:
                raise CheckoutCleanupBlocked(
                    "checkout path is not registered by the supplied repository"
                )
            self.inspector.remove_worktree(source_path, destination)
        cleaned = current.transition(CheckoutStatus.CLEANED)
        if not self.store.compare_and_set(Checkout, current.checkout_id, current.revision, cleaned):
            return self.store.get(Checkout, current.checkout_id)
        return cleaned


__all__ = [
    "BaselineBlocked",
    "CheckoutCleanupBlocked",
    "CheckoutManager",
    "GitAdapterError",
    "GitOperationTimeout",
    "GitRepositoryInspector",
    "PathSafetyError",
    "RepositoryState",
]

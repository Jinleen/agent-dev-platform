"""Read-only discovery of repositories, projects and Agent source documents."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from agent_dev_platform.control_plane.models import sanitize_repository_locator


_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    "logs",
    "test-results",
    "tmp",
}
_PROJECT_MANIFESTS = {
    "pyproject.toml": "python",
    "package.json": "node",
    "Cargo.toml": "rust",
    "CMakeLists.txt": "cmake",
    "tauri.conf.json": "tauri",
}
_DOCUMENT_KINDS = {
    "AGENTS.md": "agent-instructions",
    "CLAUDE.md": "agent-instructions",
    "CONCEPTS.md": "concepts",
    "STRATEGY.md": "strategy",
}
_SENSITIVE_ROOT_DIRS = {".ssh", ".gnupg", ".aws", ".config", ".docker", "secrets", "credentials"}


@dataclass(frozen=True)
class DiscoveredRepository:
    relative_path: str
    absolute_path: str
    repository_fingerprint: str
    head_sha: str | None
    default_branch: str
    remote_hints: tuple[str, ...] = ()
    kind: str = "repository"
    parent_repository_path: str | None = None


@dataclass(frozen=True)
class DiscoveredProject:
    repository_path: str
    relative_path: str
    name: str
    manifest_kind: str | None
    manifest_path: str | None
    manifest_hash: str | None = None
    manifest_revision: str | None = None


@dataclass(frozen=True)
class DiscoveredDocument:
    repository_path: str
    repository_relative_path: str
    relative_path: str
    kind: str
    content_hash: str
    revision: str
    trust: str


@dataclass(frozen=True)
class DiscoveryResult:
    root: str
    repositories: tuple[DiscoveredRepository, ...]
    projects: tuple[DiscoveredProject, ...]
    documents: tuple[DiscoveredDocument, ...]
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepositoryIdentity:
    fingerprint: str
    head_sha: str | None


class WorkspaceDiscovery:
    def __init__(
        self,
        root: str | Path,
        *,
        max_file_bytes: int = 1_048_576,
        max_depth: int = 32,
        max_repositories: int = 128,
        max_scan_bytes: int = 64 * 1024 * 1024,
        max_directories: int = 10_000,
        max_entries: int = 100_000,
        allowed_root: str | Path | None = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        if not self.root.is_dir():
            raise ValueError(f"workspace root must be a directory: {root}")
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.max_depth = max(0, int(max_depth))
        self.max_repositories = max(1, int(max_repositories))
        self.max_scan_bytes = max(1, int(max_scan_bytes))
        self.max_directories = max(1, int(max_directories))
        self.max_entries = max(1, int(max_entries))
        if allowed_root is not None:
            authorized = Path(allowed_root).expanduser().resolve()
            if not self.root.is_relative_to(authorized):
                raise ValueError("workspace root is outside the authorized discovery root")
        if self.root.name.lower() in _SENSITIVE_ROOT_DIRS:
            raise ValueError("workspace root is a sensitive directory")
        self._scanned_bytes = 0
        self._visited_directories = 0
        self._visited_entries = 0
        self._diagnostics: set[str] = set()

    def discover(self) -> DiscoveryResult:
        self._scanned_bytes = 0
        self._visited_directories = 0
        self._visited_entries = 0
        self._diagnostics.clear()
        repository_paths = self._repository_paths()
        repositories = tuple(
            self._repository(path, self._parent_repository(path, repository_paths))
            for path in repository_paths
        )
        projects = tuple(
            project
            for path in repository_paths
            for project in self._projects(path, self._repository_dirs(path))
        )
        documents, diagnostics = self._documents(repository_paths)
        return DiscoveryResult(
            root=str(self.root),
            repositories=repositories,
            projects=projects,
            documents=documents,
            diagnostics=tuple(sorted(set(diagnostics) | self._diagnostics)),
        )

    def _repository_paths(self) -> tuple[Path, ...]:
        paths: list[Path] = []
        for candidate in chain((self.root,), self._workspace_dirs(self.root)):
            if (
                (candidate / ".git").is_dir() or (candidate / ".git").is_file()
            ) and self._is_git_worktree(candidate):
                paths.append(candidate)
                if len(paths) >= self.max_repositories:
                    break
        return tuple(sorted(set(paths), key=lambda path: self._relative(path)))

    def _workspace_dirs(self, path: Path):
        stack = [path]
        while stack:
            current = stack.pop()
            if not self._enter_directory():
                return
            if current != path:
                yield current
            if len(current.relative_to(path).parts) >= self.max_depth:
                continue
            try:
                children = self._bounded_entries(current)
            except OSError:
                continue
            children = [
                entry
                for entry in children
                if entry.is_dir()
                and not entry.is_symlink()
                and entry.name not in _SKIP_DIRS
            ]
            stack.extend(reversed(children))

    def _repository_dirs(self, repository: Path):
        stack = [repository]
        while stack:
            current = stack.pop()
            if not self._enter_directory():
                return
            if current != repository:
                yield current
            if len(current.relative_to(repository).parts) >= self.max_depth:
                continue
            try:
                children = self._bounded_entries(current)
            except OSError:
                continue
            filtered = []
            for entry in children:
                if not entry.is_dir() or entry.is_symlink() or entry.name in _SKIP_DIRS:
                    continue
                if entry != repository and (
                    (entry / ".git").is_dir() or (entry / ".git").is_file()
                ):
                    continue
                filtered.append(entry)
            stack.extend(reversed(filtered))

    @staticmethod
    def _parent_repository(path: Path, repositories: tuple[Path, ...]) -> Path | None:
        parents = [candidate for candidate in repositories if candidate != path and candidate in path.parents]
        return max(parents, key=lambda candidate: len(candidate.parts), default=None)

    def _repository(self, path: Path, parent: Path | None) -> DiscoveredRepository:
        relative = self._relative(path)
        identity = inspect_repository_identity(path)
        head = identity.head_sha
        branch = self._git(path, "symbolic-ref", "--short", "HEAD") or "main"
        remote_lines = self._git(path, "remote", "-v").splitlines()
        remotes = tuple(
            sorted(
                {
                    sanitize_remote(line.split()[1])
                    for line in remote_lines
                    if len(line.split()) >= 3 and line.split()[-1] == "(fetch)"
                }
                - {""}
            )
        )
        git_marker = path / ".git"
        kind = "nested" if parent else "repository"
        if parent is not None and git_marker.is_file() and self._is_submodule(path, parent):
            kind = "submodule"
        return DiscoveredRepository(
            relative_path=relative,
            absolute_path=str(path),
            repository_fingerprint=identity.fingerprint,
            head_sha=head,
            default_branch=branch,
            remote_hints=remotes,
            kind=kind,
            parent_repository_path=self._relative(parent) if parent else None,
        )

    def _projects(
        self, repository: Path, repository_dirs: tuple[Path, ...]
    ) -> tuple[DiscoveredProject, ...]:
        repo_relative = self._relative(repository)
        root_manifest = self._manifest(repository)
        found: dict[str, DiscoveredProject] = {
            ".": DiscoveredProject(
                repo_relative,
                ".",
                self._manifest_name(root_manifest[0], repository.name)
                if root_manifest
                else repository.name,
                root_manifest[1] if root_manifest else None,
                self._relative(root_manifest[0]) if root_manifest else None,
                *(
                    self._manifest_identity(root_manifest[0])
                    if root_manifest
                    else (None, None)
                ),
            )
        }
        for path in repository_dirs:
            manifest = self._manifest(path)
            if manifest is None:
                continue
            manifest_path, kind = manifest
            relative = path.relative_to(repository).as_posix()
            manifest_hash, manifest_revision = self._manifest_identity(manifest_path)
            found[relative] = DiscoveredProject(
                repository_path=repo_relative,
                relative_path=relative,
                name=self._manifest_name(manifest_path, path.name),
                manifest_kind=kind,
                manifest_path=self._relative(manifest_path),
                manifest_hash=manifest_hash,
                manifest_revision=manifest_revision,
            )
        return tuple(sorted(found.values(), key=lambda item: item.relative_path))

    @staticmethod
    def _manifest(path: Path) -> tuple[Path, str] | None:
        for manifest, kind in _PROJECT_MANIFESTS.items():
            candidate = path / manifest
            if candidate.is_file() and not candidate.is_symlink():
                return candidate, kind
        return None

    @staticmethod
    def _manifest_name(manifest_path: Path, fallback: str) -> str:
        if manifest_path.name != "package.json":
            return fallback
        try:
            return str(json.loads(manifest_path.read_text(encoding="utf-8")).get("name") or fallback)
        except (OSError, json.JSONDecodeError):
            return fallback

    def _documents(
        self,
        repositories: tuple[Path, ...],
    ):
        documents: list[DiscoveredDocument] = []
        diagnostics: list[str] = []
        for repository in repositories:
            for path in self._repository_files(
                repository, self._repository_dirs(repository)
            ):
                try:
                    file_size = path.stat().st_size
                except OSError:
                    diagnostics.append(
                        f"skipped unreadable document: {self._relative(path)}"
                    )
                    continue
                self._scanned_bytes += file_size
                if self._scanned_bytes > self.max_scan_bytes:
                    diagnostics.append("discovery scan byte budget exhausted")
                    return (
                        tuple(sorted({item.relative_path: item for item in documents}.values(), key=lambda item: item.relative_path)),
                        tuple(sorted(set(diagnostics))),
                    )
                kind = _DOCUMENT_KINDS.get(path.name)
                if kind is None:
                    repo_relative = path.relative_to(repository).as_posix()
                    if not (
                        repo_relative.startswith("docs/")
                        and path.suffix.lower() in {".md", ".markdown"}
                    ):
                        continue
                    kind = self._document_kind(path)
                    if kind is None:
                        continue
                try:
                    if file_size > self.max_file_bytes:
                        diagnostics.append(
                            f"skipped oversized document: {self._relative(path)}"
                        )
                        continue
                    with path.open("rb") as stream:
                        content_hash = hashlib.file_digest(
                            stream, "sha256"
                        ).hexdigest()
                    revision = content_hash
                except OSError:
                    diagnostics.append(
                        f"skipped unreadable document: {self._relative(path)}"
                    )
                    continue
                documents.append(
                    DiscoveredDocument(
                        repository_path=self._relative(repository),
                        repository_relative_path=path.relative_to(repository).as_posix(),
                        relative_path=self._relative(path),
                        kind=kind,
                        content_hash=content_hash,
                        revision=revision,
                        trust=(
                            "trusted"
                            if path.name in {"AGENTS.md", "CLAUDE.md"}
                            else "unknown"
                        ),
                    )
                )
        return (
            tuple(
                sorted(
                    {item.relative_path: item for item in documents}.values(),
                    key=lambda item: item.relative_path,
                )
            ),
            tuple(sorted(diagnostics)),
        )

    def _enter_directory(self) -> bool:
        if self._visited_directories >= self.max_directories:
            self._diagnostics.add("discovery directory budget exhausted")
            return False
        self._visited_directories += 1
        return True

    def _bounded_entries(self, directory: Path) -> list[Path]:
        entries: list[Path] = []
        for entry in directory.iterdir():
            if self._visited_entries >= self.max_entries:
                self._diagnostics.add("discovery entry budget exhausted")
                break
            self._visited_entries += 1
            entries.append(entry)
        return sorted(entries, key=lambda item: item.name)

    def _is_submodule(self, path: Path, parent: Path) -> bool:
        parent_relative = path.relative_to(parent).as_posix()
        output = self._git(parent, "ls-files", "--stage", "--", parent_relative)
        return any(line.startswith("160000 ") for line in output.splitlines())

    def _is_git_worktree(self, path: Path) -> bool:
        top_level = self._git(path, "rev-parse", "--show-toplevel")
        return bool(top_level) and Path(top_level).resolve() == path.resolve()

    @staticmethod
    def _manifest_identity(path: Path) -> tuple[str | None, str | None]:
        try:
            with path.open("rb") as stream:
                content_hash = hashlib.file_digest(
                    stream, "sha256"
                ).hexdigest()
        except OSError:
            return None, None
        return content_hash, content_hash

    def _repository_files(
        self, repository: Path, repository_dirs
    ):
        for directory in chain((repository,), repository_dirs):
            try:
                entries = self._bounded_entries(directory)
            except OSError:
                continue
            for entry in entries:
                if entry.is_file() and not entry.is_symlink():
                    yield entry

    @staticmethod
    def _document_kind(path: Path) -> str | None:
        lowered = path.name.lower()
        directory_names = {part.lower() for part in path.parts[:-1]}
        if "plans" in directory_names:
            return "plan"
        if "solutions" in directory_names:
            return "learning"
        if "architecture" in directory_names or "architectures" in directory_names:
            return "architecture"
        if "plan" in lowered:
            return "plan"
        if "architect" in lowered or "design" in lowered:
            return "architecture"
        if "concept" in lowered or "solution" in lowered:
            return "learning"
        return None

    def _relative(self, path: Path | None) -> str:
        if path is None:
            return "."
        relative = path.relative_to(self.root).as_posix()
        return relative or "."

    @staticmethod
    def _git(path: Path, *args: str) -> str:
        try:
            result = subprocess.run(
                ["git", "-C", str(path), *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""


def sanitize_remote(value: str) -> str:
    return sanitize_repository_locator(value)


def inspect_repository_identity(path: str | Path) -> RepositoryIdentity:
    resolved = Path(path).expanduser().resolve()
    top_level = WorkspaceDiscovery._git(resolved, "rev-parse", "--show-toplevel")
    if not top_level or Path(top_level).resolve() != resolved:
        raise ValueError("rebind path is not a Git repository")
    head = WorkspaceDiscovery._git(resolved, "rev-parse", "HEAD") or None
    if head is None:
        return RepositoryIdentity(
            fingerprint=hashlib.sha256(
                json.dumps(
                    {"unborn_path": str(resolved)},
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
            ).hexdigest(),
            head_sha=None,
        )
    root = WorkspaceDiscovery._git(
        resolved, "rev-list", "--max-parents=0", "HEAD"
    ).splitlines()
    roots = (root[-1].strip(),) if root and root[-1].strip() else ()
    if not roots:
        raise ValueError("repository root commit cannot be inspected")
    fingerprint = hashlib.sha256(
        json.dumps({"roots": roots}, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return RepositoryIdentity(fingerprint=fingerprint, head_sha=head)


__all__ = [
    "DiscoveredDocument",
    "DiscoveredProject",
    "DiscoveredRepository",
    "DiscoveryResult",
    "RepositoryIdentity",
    "WorkspaceDiscovery",
    "inspect_repository_identity",
    "sanitize_remote",
]

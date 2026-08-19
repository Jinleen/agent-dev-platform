"""Stable workspace registration and explicit path rebind operations."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

from agent_dev_platform.control_plane.models import (
    Project,
    ProjectBinding,
    Repository,
    Workspace,
)
from agent_dev_platform.control_plane.sqlite_store import (
    SQLiteControlPlaneStore,
    SnapshotConflict,
)

from .discovery import DiscoveryResult, inspect_repository_identity, sanitize_remote


PORTABLE_SCHEMA_VERSION = 1
_SENSITIVE_MARKERS = (
    "token",
    "password",
    "passwd",
    "secret",
    "credential",
    "api_key",
    "apikey",
    "authorization",
    "private_key",
    "access_key",
)


@dataclass(frozen=True)
class RegisteredWorkspace:
    workspace: Workspace
    repositories: tuple[Repository, ...]
    projects: tuple[Project, ...]
    bindings: tuple[ProjectBinding, ...]


@dataclass(frozen=True)
class PortableBindingRecord:
    binding_id: str
    workspace_id: str
    project_id: str
    repository_id: str
    repository_fingerprint: str
    revision: int

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> PortableBindingRecord:
        fingerprint = value.get("repository_fingerprint")
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("portable binding fingerprint is required")
        return cls(
            binding_id=str(value["binding_id"]),
            workspace_id=str(value["workspace_id"]),
            project_id=str(value["project_id"]),
            repository_id=str(value["repository_id"]),
            repository_fingerprint=fingerprint,
            revision=int(value.get("revision", 0)),
        )


@dataclass(frozen=True)
class ImportedWorkspace:
    workspace: Workspace
    repositories: tuple[Repository, ...]
    projects: tuple[Project, ...]
    binding_records: tuple[PortableBindingRecord, ...]


class WorkspaceRegistry:
    def __init__(self, store: SQLiteControlPlaneStore) -> None:
        self.store = store

    def register(
        self,
        result: DiscoveryResult,
        *,
        workspace_id: str | None = None,
        name: str | None = None,
    ) -> RegisteredWorkspace:
        workspace = Workspace(
            name=name or Path(result.root).name,
            knowledge_root=str(Path(result.root).resolve()),
            **({"workspace_id": workspace_id} if workspace_id else {}),
        )
        existing_workspace = self._get_optional(Workspace, workspace.workspace_id)
        if existing_workspace is not None:
            workspace = existing_workspace

        repositories: list[Repository] = []
        projects: list[Project] = []
        bindings: list[ProjectBinding] = []
        discovered_by_path = {item.relative_path: item for item in result.repositories}
        existing_bindings = self.store.query(
            ProjectBinding, filters={"workspace_id": workspace.workspace_id}
        )
        bound_repository_ids: dict[str, set[str]] = {}
        for binding in existing_bindings:
            bound_repository_ids.setdefault(binding.absolute_path, set()).add(
                binding.repository_id
            )
        repo_id_by_path: dict[str, str] = {}
        for path, discovered in discovered_by_path.items():
            absolute_path = str(Path(discovered.absolute_path).resolve())
            exact_ids = bound_repository_ids.get(absolute_path, set())
            if len(exact_ids) > 1:
                raise ValueError(
                    f"repository path has conflicting bindings: {absolute_path}"
                )
            if exact_ids:
                repo_id_by_path[path] = next(iter(exact_ids))
                continue
            repository_id = self._repository_id(discovered)
            if self._get_optional(Repository, repository_id) is None:
                stale_matches = sorted(
                    {
                        binding.binding_id
                        for binding in existing_bindings
                        if binding.repository_fingerprint
                        == discovered.repository_fingerprint
                        and not self._binding_still_matches_repository(binding)
                    }
                )
                if stale_matches:
                    raise ValueError(
                        "repository may have moved or been renamed; use explicit rebind: "
                        + ", ".join(stale_matches)
                    )
            repo_id_by_path[path] = repository_id

        with self.store.transaction():
            self._insert_or_validate(workspace)
            for discovered in result.repositories:
                repository_id = repo_id_by_path[discovered.relative_path]
                locator = (
                    discovered.remote_hints[0]
                    if discovered.remote_hints
                    else "local:unresolved"
                )
                repository = Repository(
                    name=(
                        Path(discovered.relative_path).name
                        if discovered.relative_path != "."
                        else Path(result.root).name
                    ),
                    locator=locator,
                    repository_id=repository_id,
                    base_sha=discovered.head_sha,
                    default_branch=discovered.default_branch,
                    fingerprint=discovered.repository_fingerprint,
                )
                existing_repository = self._get_optional(
                    Repository, repository.repository_id
                )
                if existing_repository is None:
                    self.store.save(repository)
                elif existing_repository.fingerprint != repository.fingerprint:
                    raise ValueError(
                        "stable identity collision: Repository "
                        f"{repository.repository_id}"
                    )
                else:
                    repository = existing_repository
                if (
                    repository.name != (
                        Path(discovered.relative_path).name
                        if discovered.relative_path != "."
                        else Path(result.root).name
                    )
                    or repository.base_sha != discovered.head_sha
                    or repository.default_branch != discovered.default_branch
                    or repository.locator != locator
                ):
                    refreshed = replace(
                        repository,
                        name=(
                            Path(discovered.relative_path).name
                            if discovered.relative_path != "."
                            else Path(result.root).name
                        ),
                        base_sha=discovered.head_sha,
                        default_branch=discovered.default_branch,
                        locator=locator,
                        revision=repository.revision + 1,
                    )
                    if not self.store.compare_and_set(
                        Repository,
                        repository.repository_id,
                        repository.revision,
                        refreshed,
                    ):
                        raise RuntimeError(
                            f"repository changed concurrently: {repository.repository_id}"
                        )
                    repository = refreshed
                repositories.append(repository)

            for discovered in result.projects:
                repository_id = repo_id_by_path[discovered.repository_path]
                project = Project(
                    repository_id=repository_id,
                    name=discovered.name,
                    relative_root=discovered.relative_path,
                    project_id=self._stable_id(
                        "project", f"{repository_id}\0{discovered.relative_path}"
                    ),
                    knowledge_root=str((Path(result.root) / discovered.repository_path / discovered.relative_path).resolve()),
                )
                existing_project = self._get_optional(Project, project.project_id)
                if existing_project is not None and existing_project.name != project.name:
                    refreshed_project = replace(
                        existing_project,
                        name=project.name,
                        revision=existing_project.revision + 1,
                    )
                    if not self.store.compare_and_set(
                        Project,
                        project.project_id,
                        existing_project.revision,
                        refreshed_project,
                    ):
                        raise RuntimeError(
                            f"project changed concurrently: {project.project_id}"
                        )
                    project = refreshed_project
                elif existing_project is not None:
                    project = existing_project
                else:
                    project = self._insert_or_validate(project)
                projects.append(project)
                repository_path = Path(result.root) / discovered.repository_path
                binding = ProjectBinding(
                    workspace_id=workspace.workspace_id,
                    project_id=project.project_id,
                    repository_id=repository_id,
                    absolute_path=str(repository_path.resolve()),
                    repository_fingerprint=discovered_by_path[
                        discovered.repository_path
                    ].repository_fingerprint,
                    binding_id=self._stable_id(
                        "binding", f"{workspace.workspace_id}\0{project.project_id}"
                    ),
                )
                existing_binding = self._get_optional(
                    ProjectBinding, binding.binding_id
                )
                if existing_binding is None:
                    self.store.save(binding)
                elif existing_binding.absolute_path != binding.absolute_path:
                    raise ValueError(
                        "repository path changed; use explicit rebind before registration: "
                        f"{existing_binding.binding_id}"
                    )
                else:
                    binding = existing_binding
                bindings.append(binding)

            # Workspace owns the aggregate membership projection as well as
            # the individually persisted Repository/Project/Binding rows.
            # Update it with one CAS at the end of registration so concurrent
            # registrations cannot silently pass a revision pre-check while
            # losing membership changes.
            repository_map = {item.repository_id: item for item in workspace.repositories}
            repository_map.update({item.repository_id: item for item in repositories})
            project_map = {item.project_id: item for item in workspace.projects}
            project_map.update({item.project_id: item for item in projects})
            binding_map = {item.binding_id: item for item in workspace.bindings}
            binding_map.update({item.binding_id: item for item in bindings})
            merged = replace(
                workspace,
                repositories=tuple(sorted(repository_map.values(), key=lambda item: item.repository_id)),
                projects=tuple(sorted(project_map.values(), key=lambda item: item.project_id)),
                bindings=tuple(sorted(binding_map.values(), key=lambda item: item.binding_id)),
            )
            if merged.repositories != workspace.repositories or merged.projects != workspace.projects or merged.bindings != workspace.bindings:
                updated_workspace = replace(merged, revision=workspace.revision + 1)
                if not self.store.compare_and_set(Workspace, workspace.workspace_id, workspace.revision, updated_workspace):
                    raise SnapshotConflict(f"workspace changed concurrently: {workspace.workspace_id}")
                workspace = updated_workspace

        return RegisteredWorkspace(
            workspace,
            tuple(sorted(repositories, key=lambda item: item.repository_id)),
            tuple(sorted(projects, key=lambda item: item.project_id)),
            tuple(sorted(bindings, key=lambda item: item.binding_id)),
        )

    def rebind(self, binding: ProjectBinding, repository_path: str | Path) -> ProjectBinding:
        authoritative = self.store.get(ProjectBinding, binding.binding_id)
        if authoritative != binding:
            raise ValueError("binding does not match authoritative snapshot")
        return self._rebind_checked(authoritative, repository_path)

    def _rebind_checked(
        self, binding: ProjectBinding, repository_path: str | Path
    ) -> ProjectBinding:
        resolved = self._validate_rebind(binding, repository_path)
        with self.store.transaction():
            return self._commit_rebind(binding, resolved)

    def _validate_rebind(
        self, binding: ProjectBinding, repository_path: str | Path
    ) -> Path:
        resolved = Path(repository_path).expanduser().resolve()
        if not resolved.is_dir():
            raise ValueError(f"repository path must be a directory: {repository_path}")
        repository = self.store.get(Repository, binding.repository_id)
        identity = inspect_repository_identity(resolved)
        if repository.base_sha is None or identity.head_sha is None:
            raise ValueError("repository identity cannot be verified without a base commit")
        expected = binding.repository_fingerprint
        if not expected or not repository.fingerprint or identity.fingerprint != expected:
            raise ValueError("repository fingerprint does not match binding")
        project = self.store.get(Project, binding.project_id)
        project_root = (resolved / project.relative_root).resolve()
        if not project_root.is_relative_to(resolved):
            raise ValueError("project root escapes repository")
        if not project_root.is_dir():
            raise ValueError("project root does not exist")
        return resolved

    def _commit_rebind(
        self, binding: ProjectBinding, resolved: Path
    ) -> ProjectBinding:
        project = self.store.get(Project, binding.project_id)
        project_root = (resolved / project.relative_root).resolve()
        if project.knowledge_root != str(project_root):
            updated_project = replace(
                project,
                knowledge_root=str(project_root),
                revision=project.revision + 1,
            )
            if not self.store.compare_and_set(
                Project,
                project.project_id,
                project.revision,
                updated_project,
            ):
                raise SnapshotConflict(f"project changed concurrently: {project.project_id}")
        if binding.absolute_path == str(resolved):
            return binding
        updated_binding = binding.rebind(str(resolved))
        if not self.store.compare_and_set(
            ProjectBinding,
            binding.binding_id,
            binding.revision,
            updated_binding,
        ):
            raise SnapshotConflict(f"binding changed concurrently: {binding.binding_id}")
        return updated_binding

    def export_workspace(self, workspace_id: str) -> dict[str, Any]:
        workspace = self.store.get(Workspace, workspace_id)
        bindings = self.store.query(
            ProjectBinding, filters={"workspace_id": workspace_id}
        )
        project_ids = {binding.project_id for binding in bindings}
        repository_ids = {binding.repository_id for binding in bindings}
        projects = [
            project
            for project in self.store.query(Project)
            if project.project_id in project_ids
        ]
        repositories = [
            repository
            for repository in self.store.query(Repository)
            if repository.repository_id in repository_ids
        ]
        package = {
            "schema_version": PORTABLE_SCHEMA_VERSION,
            "workspace": _portable_entity(workspace.to_dict()),
            "repositories": [
                _portable_entity(repository.to_dict()) for repository in repositories
            ],
            "projects": [_portable_entity(project.to_dict()) for project in projects],
            "bindings": [
                {
                    "binding_id": binding.binding_id,
                    "workspace_id": binding.workspace_id,
                    "project_id": binding.project_id,
                    "repository_id": binding.repository_id,
                    "repository_fingerprint": binding.repository_fingerprint,
                    "revision": binding.revision,
                }
                for binding in bindings
            ],
        }
        for repository in package["repositories"]:
            repository["locator"] = _portable_locator(str(repository["locator"]))
        _validate_portable(package)
        return package

    def import_workspace(self, package: Mapping[str, Any]) -> ImportedWorkspace:
        _validate_portable(package)
        if package.get("schema_version") != PORTABLE_SCHEMA_VERSION:
            raise ValueError("unsupported portable workspace schema")
        workspace_payload = _require_mapping(package.get("workspace"), "workspace")
        workspace = Workspace(
            name=str(workspace_payload["name"]),
            workspace_id=str(workspace_payload["workspace_id"]),
            revision=int(workspace_payload.get("revision", 0)),
        )
        repositories = tuple(
            Repository(
                name=str(item["name"]),
                locator=_portable_locator(str(item["locator"])),
                repository_id=str(item["repository_id"]),
                default_branch=str(item.get("default_branch", "main")),
                base_sha=item.get("base_sha"),
                fingerprint=item.get("fingerprint"),
                revision=int(item.get("revision", 0)),
            )
            for raw in package.get("repositories", ())
            for item in (_require_mapping(raw, "repository"),)
        )
        projects = tuple(
            Project(
                repository_id=str(item["repository_id"]),
                name=str(item["name"]),
                relative_root=str(item["relative_root"]),
                project_id=str(item["project_id"]),
                revision=int(item.get("revision", 0)),
                knowledge_root=None,
            )
            for raw in package.get("projects", ())
            for item in (_require_mapping(raw, "project"),)
        )
        bindings = tuple(
            _require_mapping(raw, "binding") for raw in package.get("bindings", ())
        )
        _validate_import_graph(workspace, repositories, projects, bindings)
        with self.store.transaction():
            workspace = self._insert_or_validate(workspace)
            repositories = tuple(
                self._insert_or_validate(repository) for repository in repositories
            )
            projects = tuple(
                self._insert_or_validate(project) for project in projects
            )
        return ImportedWorkspace(
            workspace,
            repositories,
            projects,
            tuple(PortableBindingRecord.from_mapping(binding) for binding in bindings),
        )

    def rebind_imported(
        self,
        imported: ImportedWorkspace,
        repository_paths: Mapping[str, str | Path],
        *,
        workspace_knowledge_root: str | Path | None = None,
    ) -> RegisteredWorkspace:
        resolved_knowledge_root: Path | None = None
        if workspace_knowledge_root is not None:
            if (
                isinstance(workspace_knowledge_root, str)
                and not workspace_knowledge_root.strip()
            ):
                raise ValueError("workspace knowledge root must be a non-root directory")
            resolved_knowledge_root = Path(
                workspace_knowledge_root
            ).expanduser().resolve()
            if (
                resolved_knowledge_root == Path(resolved_knowledge_root.anchor)
                or not resolved_knowledge_root.is_dir()
            ):
                raise ValueError("workspace knowledge root must be a non-root directory")
        prepared: list[tuple[ProjectBinding, ProjectBinding | None, Path]] = []
        for record in imported.binding_records:
            repository_id = record.repository_id
            try:
                repository_path = repository_paths[repository_id]
            except KeyError as exc:
                raise ValueError(
                    f"missing rebind path for repository: {repository_id}"
                ) from exc
            binding = ProjectBinding(
                workspace_id=record.workspace_id,
                project_id=record.project_id,
                repository_id=repository_id,
                absolute_path=str(Path(repository_path).expanduser().resolve()),
                repository_fingerprint=self.store.get(
                    Repository, repository_id
                ).fingerprint,
                binding_id=record.binding_id,
                revision=record.revision,
            )
            existing = self._get_optional(ProjectBinding, binding.binding_id)
            if existing is not None and (
                existing.workspace_id,
                existing.project_id,
                existing.repository_id,
                existing.repository_fingerprint,
            ) != (
                binding.workspace_id,
                binding.project_id,
                binding.repository_id,
                binding.repository_fingerprint,
            ):
                raise ValueError(
                    f"stable identity collision: ProjectBinding {binding.binding_id}"
                )
            candidate = existing or binding
            prepared.append(
                (binding, existing, self._validate_rebind(candidate, repository_path))
            )

        bindings: list[ProjectBinding] = []
        with self.store.transaction():
            for binding, existing, resolved in prepared:
                if existing is None:
                    self.store.save(binding)
                    existing = binding
                bindings.append(self._commit_rebind(existing, resolved))
            workspace = self.store.get(Workspace, imported.workspace.workspace_id)
            if resolved_knowledge_root is not None:
                if workspace.knowledge_root != str(resolved_knowledge_root):
                    updated_workspace = replace(
                        workspace,
                        knowledge_root=str(resolved_knowledge_root),
                        revision=workspace.revision + 1,
                    )
                    if not self.store.compare_and_set(
                        Workspace,
                        workspace.workspace_id,
                        workspace.revision,
                        updated_workspace,
                    ):
                        raise SnapshotConflict(
                            f"workspace changed concurrently: {workspace.workspace_id}"
                        )
                    workspace = updated_workspace
            projects = tuple(
                self.store.get(Project, project.project_id)
                for project in imported.projects
            )
        return RegisteredWorkspace(
            workspace,
            imported.repositories,
            projects,
            tuple(bindings),
        )

    def _insert_or_validate(self, snapshot):
        entity_type = type(snapshot)
        id_name = {
            Workspace: "workspace_id",
            Repository: "repository_id",
            Project: "project_id",
        }[entity_type]
        entity_id = getattr(snapshot, id_name)
        existing = self._get_optional(entity_type, entity_id)
        if existing is None:
            try:
                self.store.save(snapshot)
            except SnapshotConflict:
                existing = self.store.get(entity_type, entity_id)
            else:
                return snapshot
        if _semantic(existing) != _semantic(snapshot):
            raise ValueError(f"stable identity collision: {entity_type.__name__} {entity_id}")
        return existing

    def _get_optional(self, entity_type, entity_id):
        try:
            return self.store.get(entity_type, entity_id)
        except KeyError:
            return None

    @staticmethod
    def _binding_still_matches_repository(binding: ProjectBinding) -> bool:
        try:
            identity = inspect_repository_identity(binding.absolute_path)
        except (OSError, ValueError):
            return False
        return bool(
            binding.repository_fingerprint
            and identity.fingerprint == binding.repository_fingerprint
        )

    @staticmethod
    def _stable_id(prefix: str, value: str) -> str:
        return f"{prefix}_{hashlib.sha256(value.encode()).hexdigest()[:16]}"

    @classmethod
    def _repository_id(cls, discovered) -> str:
        """Disambiguate pathless local repositories without weakening rebind checks.

        Git has no repository UUID. A workspace-relative discovery path separates
        otherwise byte-identical repositories; remotes remain locator hints and do
        not merge repositories automatically. The binding fingerprint deliberately
        remains path-independent so an explicit rebind can move or rename the
        repository without changing its persisted identity.
        """

        identity = f"{discovered.repository_fingerprint}\0{discovered.relative_path}"
        return cls._stable_id("repo", identity)

def _semantic(snapshot: Any) -> dict[str, Any]:
    value = snapshot.to_dict()
    ignored = {"created_at", "bound_at", "revision"}
    if isinstance(snapshot, Repository):
        ignored.update({"base_sha", "default_branch", "locator"})
    for key in ignored:
        value.pop(key, None)
    return value


def _portable_entity(value: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(value)
    for key in ("repositories", "projects", "bindings", "created_at", "bound_at", "knowledge_root"):
        result.pop(key, None)
    return result


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"portable {name} must be an object")
    return value


def _validate_import_graph(
    workspace: Workspace,
    repositories: tuple[Repository, ...],
    projects: tuple[Project, ...],
    bindings: tuple[Mapping[str, Any], ...],
) -> None:
    repository_by_id = _unique_by_id(
        repositories, "repository_id", "repository"
    )
    project_by_id = _unique_by_id(projects, "project_id", "project")
    binding_ids: set[str] = set()
    bound_projects: set[str] = set()
    for project in projects:
        if project.repository_id not in repository_by_id:
            raise ValueError(
                f"portable project references unknown repository: {project.project_id}"
            )
    for binding in bindings:
        binding_id = str(binding.get("binding_id", ""))
        workspace_id = str(binding.get("workspace_id", ""))
        project_id = str(binding.get("project_id", ""))
        repository_id = str(binding.get("repository_id", ""))
        if not all((binding_id, workspace_id, project_id, repository_id)):
            raise ValueError("portable binding identity is incomplete")
        if binding_id in binding_ids or project_id in bound_projects:
            raise ValueError(f"portable package contains duplicate binding: {binding_id}")
        binding_ids.add(binding_id)
        bound_projects.add(project_id)
        project = project_by_id.get(project_id)
        if workspace_id != workspace.workspace_id or project is None:
            raise ValueError(f"portable binding references unknown entity: {binding_id}")
        if repository_id not in repository_by_id or project.repository_id != repository_id:
            raise ValueError(
                f"portable binding repository does not match project: {binding_id}"
            )
        fingerprint = binding.get("repository_fingerprint")
        repository = repository_by_id[repository_id]
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError(
                f"portable binding fingerprint is required: {binding_id}"
            )
        if fingerprint != repository.fingerprint:
            raise ValueError(
                f"portable binding fingerprint does not match repository: {binding_id}"
            )


def _unique_by_id(items, id_attribute: str, name: str) -> dict[str, Any]:
    indexed = {str(getattr(item, id_attribute)): item for item in items}
    if len(indexed) != len(items):
        raise ValueError(f"portable package contains duplicate {name} ids")
    return indexed


def _validate_portable(value: Any, *, path: str = "package") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if normalized in {"absolute_path", "db_path"} or any(
                marker in normalized for marker in _SENSITIVE_MARKERS
            ):
                raise ValueError(f"portable package contains forbidden field: {path}.{key}")
            _validate_portable(item, path=f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _validate_portable(item, path=f"{path}[{index}]")
    elif isinstance(value, str):
        is_windows = len(value) >= 3 and value[1] == ":" and value[2] in {"/", "\\"}
        if value.startswith(("/", "file://", "~/", "\\\\")) or is_windows:
            raise ValueError(f"portable package contains machine path: {path}")


def _portable_locator(value: str) -> str:
    sanitized = sanitize_remote(value)
    if not sanitized:
        raise ValueError("portable repository locator is unsafe")
    return sanitized


__all__ = [
    "ImportedWorkspace",
    "PortableBindingRecord",
    "RegisteredWorkspace",
    "WorkspaceRegistry",
]

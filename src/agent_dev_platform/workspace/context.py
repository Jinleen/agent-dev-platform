"""Project capsules and deterministic, source-aware context compilation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from agent_dev_platform.control_plane.models import (
    Artifact,
    ContextBundle,
    ContextSource,
    InstructionManifest,
    ProjectCapsuleSnapshot,
    TaskContract,
    TrustLevel,
)
from agent_dev_platform.control_plane.sqlite_store import (
    SQLiteControlPlaneStore,
    SnapshotConflict,
)

from .discovery import DiscoveredDocument


class ContextConflict(ValueError):
    """Context inputs contain a hard policy conflict."""


@dataclass(frozen=True)
class ProjectCapsule:
    project_id: str
    repository_id: str
    relative_root: str
    repository_path: str
    source_documents: tuple[DiscoveredDocument, ...]
    revision: str = "1"
    build_commands: tuple[str, ...] = ()
    test_commands: tuple[str, ...] = ()
    manifest_kind: str | None = None
    manifest_path: str | None = None
    manifest_hash: str | None = None
    manifest_revision: str | None = None
    constraints: Mapping[str, Any] | None = None
    known_gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.project_id or not self.repository_id or not self.relative_root:
            raise ValueError("project capsule identity is required")
        if not self.repository_path:
            raise ValueError("project capsule repository_path is required")
        object.__setattr__(self, "source_documents", tuple(self.source_documents))
        object.__setattr__(self, "build_commands", tuple(self.build_commands))
        object.__setattr__(self, "test_commands", tuple(self.test_commands))
        object.__setattr__(self, "known_gaps", tuple(self.known_gaps))
        constraints = dict(self.constraints or {})
        if "allowed_write_scopes" in constraints:
            constraints["allowed_write_scopes"] = _validated_scopes(
                constraints["allowed_write_scopes"], "project:capsule"
            )
        object.__setattr__(self, "constraints", MappingProxyType(constraints))

    def for_project(self) -> ProjectCapsule:
        """Keep repository-root and target-project facts; exclude sibling project facts."""

        selected = tuple(
            document
            for document in self.source_documents
            if document.repository_path == self.repository_path
            and _document_applies(document, self.relative_root)
        )
        return replace(self, source_documents=selected)

    @classmethod
    def refresh(
        cls,
        *,
        project_id: str,
        repository_id: str,
        repository_root: str | Path,
        relative_root: str,
        documents: Sequence[DiscoveredDocument],
        repository_path: str,
        manifest_kind: str | None = None,
        manifest_path: str | None = None,
        manifest_hash: str | None = None,
        manifest_revision: str | None = None,
    ) -> ProjectCapsule:
        repository = Path(repository_root).expanduser().resolve()
        root = (repository / relative_root).resolve()
        if not root.is_relative_to(repository):
            raise ValueError("project root escapes repository")
        project_documents = tuple(
            document
            for document in documents
            if document.repository_path == repository_path
            and _document_applies(document, relative_root)
        )
        build_commands: tuple[str, ...] = ()
        test_commands: tuple[str, ...] = ()
        known_gaps: list[str] = []
        if (root / "CMakeLists.txt").is_file():
            build_commands = ("cmake --build build",)
            test_commands = ("ctest --test-dir build",)
        elif (root / "package.json").is_file():
            build_commands = ("npm run build",)
            test_commands = ("npm test",)
        elif (root / "pyproject.toml").is_file():
            build_commands = ("python -m build",)
            test_commands = ("python -m unittest discover -s tests -v",)
        project_instructions = (
            "AGENTS.md"
            if relative_root == "."
            else f"{relative_root.rstrip('/')}/AGENTS.md"
        )
        if not any(
            document.repository_relative_path == project_instructions
            for document in project_documents
        ):
            known_gaps.append("project-specific agent instructions not found")
        revision = manifest_revision or hashlib.sha256(
            json.dumps(
                [document.content_hash for document in project_documents],
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]
        return cls(
            project_id=project_id,
            repository_id=repository_id,
            relative_root=relative_root,
            source_documents=project_documents,
            repository_path=repository_path,
            revision=revision,
            build_commands=build_commands,
            test_commands=test_commands,
            manifest_kind=manifest_kind,
            manifest_path=manifest_path,
            manifest_hash=manifest_hash,
            manifest_revision=manifest_revision,
            known_gaps=tuple(known_gaps),
        )

    @property
    def digest(self) -> str:
        return _digest(self.to_portable())

    def to_portable(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "repository_id": self.repository_id,
            "relative_root": self.relative_root,
            "repository_path": self.repository_path,
            "revision": self.revision,
            "source_documents": [
                {
                    "repository_relative_path": document.repository_relative_path,
                    "kind": document.kind,
                    "content_hash": document.content_hash,
                    "revision": document.revision,
                    "trust": document.trust,
                }
                for document in self.source_documents
            ],
            "build_commands": self.build_commands,
            "test_commands": self.test_commands,
            "manifest_kind": self.manifest_kind,
            "manifest_path": self.manifest_path,
            "manifest_hash": self.manifest_hash,
            "manifest_revision": self.manifest_revision,
            "constraints": dict(self.constraints or {}),
            "known_gaps": self.known_gaps,
        }


class ContextCompiler:
    def __init__(self, store: SQLiteControlPlaneStore | None = None) -> None:
        self.store = store

    def compile(
        self,
        *,
        project_id: str,
        global_policies: Sequence[Mapping[str, Any]],
        workspace_contract: Mapping[str, Any],
        repository_constraints: Mapping[str, Any],
        capsule: ProjectCapsule,
        task_contract: TaskContract,
        dependency_artifacts: Sequence[Artifact] = (),
    ) -> ContextBundle:
        capsule = capsule.for_project()
        if capsule.project_id != project_id:
            raise ValueError("capsule belongs to a different project")
        if task_contract.project_id != project_id:
            raise ValueError("task contract belongs to a different project")
        if task_contract.repository_id != capsule.repository_id:
            raise ValueError("task contract belongs to a different repository")

        self._check_conflicts(
            global_policies,
            workspace_contract,
            repository_constraints,
            capsule.constraints or {},
            task_contract,
        )
        persisted_capsule: ProjectCapsuleSnapshot | None = None
        if self.store is not None:
            persisted_capsule = self._persist_capsule(capsule)
        sources: list[ContextSource] = []
        for index, policy in enumerate(global_policies):
            sources.append(
                self._source(f"policy:{index}", policy, scope="global")
            )
        sources.append(
            self._source("workspace:contract", workspace_contract, scope="workspace")
        )
        sources.append(
            self._source(
                "repository:constraints",
                repository_constraints,
                scope="repository",
            )
        )
        sources.append(
            self._source(
                f"project:capsule:{project_id}",
                capsule.to_portable(),
                scope="project",
                revision=capsule.revision,
                trust=_capsule_trust(capsule),
            )
        )
        sources.append(
            self._source(
                f"task:contract:{task_contract.contract_id}",
                task_contract.to_dict(),
                scope="task",
                revision=str(task_contract.revision),
            )
        )
        for artifact in dependency_artifacts:
            sources.append(
                self._source(
                    f"artifact:{artifact.artifact_id}",
                    artifact.to_dict(),
                    scope="dependency",
                    revision=artifact.hash,
                )
            )

        manifest_entries = tuple(
            document.repository_relative_path
            for document in capsule.source_documents
            if document.kind == "agent-instructions"
        )
        if not manifest_entries:
            manifest_entries = ("project-capsule",)
        manifest_hash = _digest(
            {
                "entries": manifest_entries,
                "revision": capsule.revision,
                "documents": [
                    {
                        "path": document.repository_relative_path,
                        "hash": document.content_hash,
                        "revision": document.revision,
                    }
                    for document in capsule.source_documents
                    if document.kind == "agent-instructions"
                ],
            }
        )
        manifest = InstructionManifest(
            entries=manifest_entries,
            manifest_id=f"manifest_{manifest_hash[:16]}",
            revision=capsule.revision,
            manifest_hash=manifest_hash,
            source_hashes={
                document.repository_relative_path: document.content_hash
                for document in capsule.source_documents
                if document.kind == "agent-instructions"
            },
        )
        manifest = self._existing_manifest(manifest)
        bundle_digest = _digest(
            {
                "sources": [source.to_dict() for source in sources],
                "instruction_manifest": {
                    "entries": manifest.entries,
                    "manifest_id": manifest.manifest_id,
                    "revision": manifest.revision,
                    "manifest_hash": manifest.manifest_hash,
                    "source_hashes": dict(manifest.source_hashes),
                },
                "artifacts": [artifact.hash for artifact in dependency_artifacts],
            }
        )
        bundle = ContextBundle(
            sources=tuple(sources),
            instruction_manifest=manifest,
            input_artifacts=tuple(dependency_artifacts),
            bundle_id=f"bundle_{bundle_digest[:16]}",
            capsule_project_id=capsule.project_id,
            capsule_revision=capsule.revision,
            capsule_digest=capsule.digest,
            task_contract_id=task_contract.contract_id,
            task_contract_revision=task_contract.revision,
        )
        bundle.validate()
        return self._persist(bundle)

    def _persist_capsule(self, capsule: ProjectCapsule) -> ProjectCapsuleSnapshot:
        snapshot = ProjectCapsuleSnapshot(
            project_id=capsule.project_id,
            repository_id=capsule.repository_id,
            revision=capsule.revision,
            digest=capsule.digest,
            payload=capsule.to_portable(),
            capsule_id=f"capsule_{capsule.project_id}_{capsule.revision}_{capsule.digest[:12]}",
        )
        try:
            self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Project"] ).Project, capsule.project_id)  # type: ignore[union-attr]
            self.store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Repository"] ).Repository, capsule.repository_id)  # type: ignore[union-attr]
            existing = self.store.get(ProjectCapsuleSnapshot, snapshot.capsule_id)  # type: ignore[union-attr]
        except KeyError as exc:
            # Context compilation is also used by isolated unit tests and
            # planning-only flows before registration.  In that phase the
            # bundle still carries the immutable digest reference; durable
            # capsule projection starts once Project/Repository are registered.
            if "ProjectCapsuleSnapshot" not in str(exc):
                return snapshot
            self.store.save(snapshot)  # type: ignore[union-attr]
            return snapshot
        if existing.digest != snapshot.digest or existing.payload != snapshot.payload:
            raise SnapshotConflict(f"ProjectCapsule identity collision: {snapshot.capsule_id}")
        return existing

    def _existing_manifest(
        self, manifest: InstructionManifest
    ) -> InstructionManifest:
        if self.store is None:
            return manifest
        try:
            existing = self.store.get(InstructionManifest, manifest.manifest_id)
        except KeyError:
            return manifest
        if (
            existing.entries,
            existing.revision,
            existing.manifest_hash,
            dict(existing.source_hashes),
        ) != (
            manifest.entries,
            manifest.revision,
            manifest.manifest_hash,
            dict(manifest.source_hashes),
        ):
            raise SnapshotConflict(
                f"InstructionManifest identity collision: {manifest.manifest_id}"
            )
        return existing

    def _persist(self, bundle: ContextBundle) -> ContextBundle:
        if self.store is None:
            return bundle
        with self.store.transaction():
            try:
                self.store.save(bundle.instruction_manifest)
            except SnapshotConflict:
                existing = self.store.get(
                    InstructionManifest, bundle.instruction_manifest.manifest_id
                )
                if existing != bundle.instruction_manifest:
                    raise
            for artifact in bundle.input_artifacts:
                try:
                    self.store.save(artifact)
                except SnapshotConflict:
                    existing_artifact = self.store.get(Artifact, artifact.artifact_id)
                    if existing_artifact != artifact:
                        raise
            try:
                self.store.save(bundle)
            except SnapshotConflict:
                existing = self.store.get(ContextBundle, bundle.bundle_id)
                if (
                    existing.sources,
                    existing.instruction_manifest,
                    existing.input_artifacts,
                    existing.revision,
                ) != (
                    bundle.sources,
                    bundle.instruction_manifest,
                    bundle.input_artifacts,
                    bundle.revision,
                ):
                    raise
                return existing
        return bundle

    @staticmethod
    def _source(
        source_id: str,
        value: Any,
        *,
        scope: str,
        revision: str = "1",
        trust: TrustLevel = TrustLevel.TRUSTED,
    ) -> ContextSource:
        content = _jsonable(value)
        return ContextSource(
            source_id=source_id,
            revision=revision,
            hash=_digest(content),
            trust=trust,
            scope=scope,
            content=content,
        )

    @staticmethod
    def _check_conflicts(
        global_policies: Sequence[Mapping[str, Any]],
        workspace_contract: Mapping[str, Any],
        repository_constraints: Mapping[str, Any],
        capsule_constraints: Mapping[str, Any],
        task_contract: TaskContract,
    ) -> None:
        network_constraints = [
            (f"policy:{index}", policy["allow_network"])
            for index, policy in enumerate(global_policies)
            if "allow_network" in policy
        ]
        network_constraints.extend(
            (
                source,
                constraints["allow_network"],
            )
            for source, constraints in (
                ("repository:constraints", repository_constraints),
                ("project:capsule", capsule_constraints),
            )
            if "allow_network" in constraints
        )
        forbidden_by = [
            source for source, allow_network in network_constraints if allow_network is False
        ]
        if workspace_contract.get("requires_network") is True and forbidden_by:
            raise ContextConflict(
                "workspace:contract requires network but "
                + ", ".join(forbidden_by)
                + " forbids it"
            )
        write_constraints = [
            (
                f"policy:{index}",
                _validated_scopes(
                    policy["allowed_write_scopes"], f"policy:{index}"
                ),
            )
            for index, policy in enumerate(global_policies)
            if "allowed_write_scopes" in policy
        ]
        write_constraints.extend(
            (
                source,
                _validated_scopes(constraints["allowed_write_scopes"], source),
            )
            for source, constraints in (
                ("workspace:contract", workspace_contract),
                ("repository:constraints", repository_constraints),
                ("project:capsule", capsule_constraints),
            )
            if "allowed_write_scopes" in constraints
        )
        blocked_by = [
            source
            for source, allowed_scopes in write_constraints
            if not all(
                any(
                    TaskContract.scope_contains(parent, scope)
                    for parent in allowed_scopes
                )
                for scope in task_contract.allowed_write_scopes
            )
        ]
        if blocked_by:
            raise ContextConflict(
                "task:contract allowed_write_scopes exceed " + ", ".join(blocked_by)
            )


def _document_applies(document: DiscoveredDocument, project_root: str) -> bool:
    normalized = PurePosixPath(document.repository_relative_path).as_posix()
    if "/" not in normalized:
        return True
    if project_root == ".":
        return True
    if normalized == project_root or normalized.startswith(project_root + "/"):
        return True
    if document.kind != "agent-instructions":
        return False
    document_root = PurePosixPath(normalized).parent
    return document_root in PurePosixPath(project_root).parents


def _validated_scopes(value: Any, source: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, (tuple, list)) or not value:
        raise ContextConflict(f"{source} allowed_write_scopes must be a non-empty list")
    try:
        return TaskContract.normalize_write_scopes(value)
    except (TypeError, ValueError) as exc:
        raise ContextConflict(f"{source} {exc}") from exc


def _capsule_trust(capsule: ProjectCapsule) -> TrustLevel:
    trusts = {TrustLevel(document.trust) for document in capsule.source_documents}
    if TrustLevel.UNTRUSTED in trusts:
        return TrustLevel.UNTRUSTED
    if TrustLevel.UNKNOWN in trusts:
        return TrustLevel.UNKNOWN
    return TrustLevel.TRUSTED


def _jsonable(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_jsonable(item) for item in value]
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


__all__ = ["ContextCompiler", "ContextConflict", "ProjectCapsule"]

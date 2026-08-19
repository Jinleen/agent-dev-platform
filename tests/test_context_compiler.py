import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from agent_dev_platform.control_plane.models import (
    Artifact,
    ContextBundle,
    InstructionManifest,
    Project,
    ProjectCapsuleSnapshot,
    Repository,
    TaskContract,
    TrustLevel,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.workspace.context import ContextCompiler, ContextConflict, ProjectCapsule
from agent_dev_platform.workspace.discovery import DiscoveredDocument


class ContextCompilerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = SQLiteControlPlaneStore(Path(self.temp_dir.name) / "state.sqlite")
        self.store.initialize()
        self.addCleanup(self.store.close)

    def test_compiles_minimal_ordered_context_and_persists_immutable_bundle(self) -> None:
        capsule = self._capsule()
        dependency = Artifact(kind="input", hash="dependency-hash", uri="content://dependency")
        contract = self._contract()
        compiler = ContextCompiler(self.store)

        first = compiler.compile(
            project_id="project_qml",
            global_policies=({"approval": "required"},),
            workspace_contract={"comparison": "qml-vs-tauri"},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=capsule,
            task_contract=contract,
            dependency_artifacts=(dependency,),
        )
        second = compiler.compile(
            project_id="project_qml",
            global_policies=({"approval": "required"},),
            workspace_contract={"comparison": "qml-vs-tauri"},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=capsule,
            task_contract=contract,
            dependency_artifacts=(dependency,),
        )

        self.assertEqual(first.bundle_id, second.bundle_id)
        self.assertEqual(
            [source.scope for source in first.sources],
            ["global", "workspace", "repository", "project", "task", "dependency"],
        )
        self.assertFalse(any("tauri" in source.source_id for source in first.sources))
        self.assertEqual(first.instruction_manifest.entries, ("AGENTS.md", "apps/qml/AGENTS.md"))
        self.assertEqual(self.store.get(ContextBundle, first.bundle_id), first)
        self.assertEqual(
            self.store.get(InstructionManifest, first.instruction_manifest.manifest_id),
            first.instruction_manifest,
        )

    def test_registered_context_persists_capsule_snapshot_and_reference(self) -> None:
        self.store.save(Repository(name="repo", locator="git@example.com:team/repo.git", repository_id="repo_qml"))
        self.store.save(Project(repository_id="repo_qml", name="qml", relative_root=".", project_id="project_qml"))
        capsule = replace(self._capsule(), repository_id="repo_qml")
        bundle = ContextCompiler(self.store).compile(
            project_id="project_qml", global_policies=({},), workspace_contract={},
            repository_constraints={"allowed_write_scopes": (".",)}, capsule=capsule,
            task_contract=replace(self._contract(), repository_id="repo_qml"),
        )
        self.assertEqual(bundle.capsule_project_id, "project_qml")
        capsules = self.store.query(ProjectCapsuleSnapshot, filters={"project_id": "project_qml"})
        self.assertEqual(len(capsules), 1)
        self.assertEqual(capsules[0].digest, bundle.capsule_digest)

    def test_rejects_more_than_the_persisted_artifact_limit(self) -> None:
        artifacts = tuple(
            Artifact(
                artifact_id=f"artifact-{index}",
                kind="input",
                hash=f"hash-{index}",
                uri=f"content://artifact-{index}",
            )
            for index in range(65)
        )

        with self.assertRaisesRegex(ValueError, "at most 64"):
            ContextCompiler().compile(
                project_id="project_qml",
                global_policies=(),
                workspace_contract={},
                repository_constraints={},
                capsule=self._capsule(),
                task_contract=self._contract(),
                dependency_artifacts=artifacts,
            )

    def test_capsule_rehydrates_only_from_matching_persisted_snapshot(self) -> None:
        capsule = self._capsule()
        snapshot = ProjectCapsuleSnapshot(
            project_id=capsule.project_id,
            repository_id=capsule.repository_id,
            revision=capsule.revision,
            digest=capsule.digest,
            payload=capsule.to_portable(),
            capsule_id="capsule-qml",
        )

        restored = ProjectCapsule.from_snapshot(snapshot)

        self.assertEqual(restored.to_portable(), capsule.to_portable())
        self.assertEqual(restored.digest, snapshot.digest)

        with self.assertRaisesRegex(ValueError, "digest"):
            ProjectCapsule.from_snapshot(replace(snapshot, digest="forged"))

    def test_project_capsule_requires_repository_provenance(self) -> None:
        with self.assertRaisesRegex(ValueError, "repository_path"):
            ProjectCapsule(
                project_id="project_qml",
                repository_id="repo_qml",
                relative_root=".",
                repository_path="",
                source_documents=(
                    DiscoveredDocument(
                        "tauri",
                        "AGENTS.md",
                        "tauri/AGENTS.md",
                        "agent-instructions",
                        "tauri",
                        "1",
                        "untrusted",
                    ),
                ),
            )

    def test_source_change_creates_new_bundle_without_reinterpreting_old_bundle(self) -> None:
        compiler = ContextCompiler(self.store)
        first = compiler.compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=self._capsule(source_hash="old"),
            task_contract=self._contract(),
        )
        changed = compiler.compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=self._capsule(source_hash="new"),
            task_contract=self._contract(),
        )

        self.assertNotEqual(first.bundle_id, changed.bundle_id)
        self.assertEqual(self.store.get(ContextBundle, first.bundle_id), first)
        self.assertEqual(len(self.store.query(ContextBundle)), 2)

    def test_project_source_uses_the_most_conservative_document_trust(self) -> None:
        capsule = self._capsule()
        capsule = replace(
            capsule,
            source_documents=capsule.source_documents
            + (
                DiscoveredDocument(
                    "mono",
                    "apps/qml/docs/design.md",
                    "mono/apps/qml/docs/design.md",
                    "architecture",
                    "design",
                    "1",
                    "unknown",
                ),
            ),
        )

        bundle = ContextCompiler().compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=capsule,
            task_contract=self._contract(),
        )

        project_source = next(source for source in bundle.sources if source.scope == "project")
        self.assertEqual(project_source.trust, TrustLevel.UNKNOWN)

    def test_bundle_and_source_metadata_round_trip_after_store_restart(self) -> None:
        compiler = ContextCompiler(self.store)
        bundle = compiler.compile(
            project_id="project_qml",
            global_policies=({"approval": "required"},),
            workspace_contract={"comparison": "qml-vs-tauri"},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=self._capsule(),
            task_contract=self._contract(),
        )
        self.store.close()

        reopened = SQLiteControlPlaneStore(Path(self.temp_dir.name) / "state.sqlite")
        reopened.initialize()
        self.addCleanup(reopened.close)
        restored = reopened.get(ContextBundle, bundle.bundle_id)

        self.assertEqual(restored, bundle)
        self.assertEqual(restored.sources[0].scope, "global")
        self.assertEqual(dict(restored.sources[0].content), {"approval": "required"})

    def test_capsule_refresh_extracts_project_commands_and_tracks_missing_agent_docs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "mono"
            project = root / "apps" / "qml"
            project.mkdir(parents=True)
            (root / "AGENTS.md").write_text("root rules\n", encoding="utf-8")
            (project / "CMakeLists.txt").write_text("project(qml)\n", encoding="utf-8")
            documents = (
                DiscoveredDocument(".", "AGENTS.md", "AGENTS.md", "agent-instructions", "root", "1", "trusted"),
            )

            capsule = ProjectCapsule.refresh(
                project_id="project_qml",
                repository_id="repo_mono",
                repository_root=root,
                repository_path=".",
                relative_root="apps/qml",
                documents=documents,
            )

            self.assertEqual(capsule.build_commands, ("cmake --build build",))
            self.assertEqual(capsule.test_commands, ("ctest --test-dir build",))
            self.assertIn("project-specific agent instructions not found", capsule.known_gaps)
            self.assertEqual(capsule.source_documents[0].repository_relative_path, "AGENTS.md")

    def test_capsule_refresh_rejects_project_root_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp) / "repository"
            outside = Path(tmp) / "outside"
            repository.mkdir()
            outside.mkdir()
            (repository / "project").symlink_to(outside, target_is_directory=True)

            with self.assertRaisesRegex(ValueError, "escapes repository"):
                ProjectCapsule.refresh(
                    project_id="project_escape",
                    repository_id="repo_1",
                    repository_root=repository,
                    repository_path=".",
                    relative_root="project",
                    documents=(),
                )

    def test_capsule_refresh_filters_workspace_documents_by_repository(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repository = Path(tmp) / "qml"
            repository.mkdir()
            documents = (
                DiscoveredDocument("qml", "AGENTS.md", "qml/AGENTS.md", "agent-instructions", "qml", "qml", "trusted"),
                DiscoveredDocument("tauri", "AGENTS.md", "tauri/AGENTS.md", "agent-instructions", "tauri", "tauri", "trusted"),
            )

            capsule = ProjectCapsule.refresh(
                project_id="project_qml",
                repository_id="repo_qml",
                repository_root=repository,
                repository_path="qml",
                relative_root=".",
                documents=documents,
            )

            self.assertEqual(
                [document.repository_path for document in capsule.source_documents],
                ["qml"],
            )

    def test_project_capsule_for_project_keeps_only_its_repository_documents(self) -> None:
        capsule = ProjectCapsule(
            project_id="project_qml",
            repository_id="repo_qml",
            relative_root=".",
            repository_path="qml",
            source_documents=(
                DiscoveredDocument("qml", "AGENTS.md", "qml/AGENTS.md", "agent-instructions", "qml", "1", "trusted"),
                DiscoveredDocument("tauri", "AGENTS.md", "tauri/AGENTS.md", "agent-instructions", "tauri", "1", "trusted"),
            ),
        )

        selected = capsule.for_project()

        self.assertEqual(
            [document.relative_path for document in selected.source_documents],
            ["qml/AGENTS.md"],
        )

    def test_instruction_manifest_contains_only_agent_instruction_documents(self) -> None:
        capsule = ProjectCapsule(
            project_id="project_qml",
            repository_id="repo_mono",
            relative_root="apps/qml",
            repository_path="mono",
            source_documents=(
                DiscoveredDocument("mono", "AGENTS.md", "mono/AGENTS.md", "agent-instructions", "rules", "rules", "trusted"),
                DiscoveredDocument("mono", "docs/plan.md", "mono/docs/plan.md", "plan", "plan", "plan", "unknown"),
            ),
        )

        bundle = ContextCompiler(self.store).compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=capsule,
            task_contract=self._contract(),
        )

        self.assertEqual(bundle.instruction_manifest.entries, ("AGENTS.md",))

    def test_nested_project_inherits_parent_agent_instructions_without_sibling_docs(self) -> None:
        capsule = ProjectCapsule(
            project_id="project_qml",
            repository_id="repo_mono",
            relative_root="apps/qml",
            repository_path="mono",
            source_documents=(
                DiscoveredDocument("mono", "AGENTS.md", "mono/AGENTS.md", "agent-instructions", "root", "1", "trusted"),
                DiscoveredDocument("mono", "apps/AGENTS.md", "mono/apps/AGENTS.md", "agent-instructions", "apps", "1", "trusted"),
                DiscoveredDocument("mono", "apps/design.md", "mono/apps/design.md", "architecture", "parent-design", "1", "unknown"),
                DiscoveredDocument("mono", "apps/qml/AGENTS.md", "mono/apps/qml/AGENTS.md", "agent-instructions", "qml", "1", "trusted"),
                DiscoveredDocument("mono", "apps/tauri/AGENTS.md", "mono/apps/tauri/AGENTS.md", "agent-instructions", "tauri", "1", "trusted"),
            ),
        )

        selected = capsule.for_project()

        self.assertEqual(
            [document.repository_relative_path for document in selected.source_documents],
            ["AGENTS.md", "apps/AGENTS.md", "apps/qml/AGENTS.md"],
        )

    def test_global_and_project_safety_constraints_take_the_stricter_value(self) -> None:
        compiler = ContextCompiler(self.store)
        with self.assertRaisesRegex(ContextConflict, "policy:0"):
            compiler.compile(
                project_id="project_qml",
                global_policies=({"allow_network": False},),
                workspace_contract={"requires_network": True},
                repository_constraints={"allowed_write_scopes": ("apps/qml",)},
                capsule=self._capsule(),
                task_contract=self._contract(),
            )
        narrowed = ProjectCapsule(
            project_id="project_qml",
            repository_id="repo_mono",
            relative_root="apps/qml",
            repository_path="mono",
            source_documents=(),
            constraints={"allowed_write_scopes": ("apps/qml/src",)},
        )
        with self.assertRaisesRegex(ContextConflict, "allowed_write_scopes"):
            compiler.compile(
                project_id="project_qml",
                global_policies=({},),
                workspace_contract={},
                repository_constraints={"allowed_write_scopes": ("apps/qml",)},
                capsule=narrowed,
                task_contract=self._contract(),
            )
        with self.assertRaisesRegex(ContextConflict, "workspace:contract"):
            compiler.compile(
                project_id="project_qml",
                global_policies=({},),
                workspace_contract={"allowed_write_scopes": ("apps/qml/src",)},
                repository_constraints={"allowed_write_scopes": ("apps/qml",)},
                capsule=self._capsule(),
                task_contract=self._contract(),
            )
        with self.assertRaisesRegex(ContextConflict, "policy:0"):
            compiler.compile(
                project_id="project_qml",
                global_policies=(
                    {"allowed_write_scopes": ("apps/qml/src",)},
                ),
                workspace_contract={},
                repository_constraints={"allowed_write_scopes": ("apps/qml",)},
                capsule=self._capsule(),
                task_contract=self._contract(),
            )
        self.assertEqual(self.store.query(ContextBundle), [])

    def test_rejects_cross_project_identity_mismatches_without_persisting_context(self) -> None:
        compiler = ContextCompiler(self.store)
        cases = (
            (
                "capsule project",
                replace(self._capsule(), project_id="project_tauri"),
                self._contract(),
                "capsule belongs to a different project",
            ),
            (
                "task project",
                self._capsule(),
                replace(self._contract(), project_id="project_tauri"),
                "task contract belongs to a different project",
            ),
            (
                "task repository",
                self._capsule(),
                replace(self._contract(), repository_id="repo_other"),
                "task contract belongs to a different repository",
            ),
        )

        for name, capsule, contract, message in cases:
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, message):
                compiler.compile(
                    project_id="project_qml",
                    global_policies=({},),
                    workspace_contract={},
                    repository_constraints={
                        "allowed_write_scopes": ("apps/qml",)
                    },
                    capsule=capsule,
                    task_contract=contract,
                )

        self.assertEqual(self.store.query(InstructionManifest), [])
        self.assertEqual(self.store.query(ContextBundle), [])

    def test_manifest_identity_changes_when_capsule_revision_changes(self) -> None:
        compiler = ContextCompiler(self.store)
        first = compiler.compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=self._capsule(),
            task_contract=self._contract(),
        )
        revised = replace(self._capsule(), revision="2")
        second = compiler.compile(
            project_id="project_qml",
            global_policies=({},),
            workspace_contract={},
            repository_constraints={"allowed_write_scopes": ("apps/qml",)},
            capsule=revised,
            task_contract=self._contract(),
        )

        self.assertNotEqual(first.instruction_manifest.manifest_id, second.instruction_manifest.manifest_id)

    def test_reports_required_operation_and_write_scope_conflicts_with_sources(self) -> None:
        compiler = ContextCompiler(self.store)
        with self.assertRaises(ContextConflict) as network:
            compiler.compile(
                project_id="project_qml",
                global_policies=({},),
                workspace_contract={"requires_network": True},
                repository_constraints={"allow_network": False, "allowed_write_scopes": ("apps/qml",)},
                capsule=self._capsule(),
                task_contract=self._contract(),
            )
        self.assertIn("workspace:contract", str(network.exception))
        self.assertIn("repository:constraints", str(network.exception))

        outside = TaskContract(
            repository_id="repo_mono",
            project_id="project_qml",
            base_revision="base",
            dependencies=(),
            allowed_write_scopes=("shared",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
            contract_id="contract_outside",
        )
        with self.assertRaisesRegex(ContextConflict, "allowed_write_scopes"):
            compiler.compile(
                project_id="project_qml",
                global_policies=({},),
                workspace_contract={},
                repository_constraints={"allowed_write_scopes": ("apps/qml",)},
                capsule=self._capsule(),
                task_contract=outside,
            )

    def test_rejects_unsafe_policy_write_scopes(self) -> None:
        compiler = ContextCompiler(self.store)
        cases = (
            ("policy:0", ({"allowed_write_scopes": ("../outside",)},), {}, {}),
            (
                "workspace:contract",
                ({},),
                {"allowed_write_scopes": ("/tmp",)},
                {},
            ),
            (
                "repository:constraints",
                ({},),
                {},
                {"allowed_write_scopes": ("C:\\work",)},
            ),
        )

        for source, policies, workspace, repository in cases:
            with self.subTest(source=source), self.assertRaisesRegex(
                ContextConflict, source
            ):
                compiler.compile(
                    project_id="project_qml",
                    global_policies=policies,
                    workspace_contract=workspace,
                    repository_constraints=repository,
                    capsule=self._capsule(),
                    task_contract=self._contract(),
                )

    @staticmethod
    def _capsule(source_hash: str = "hash") -> ProjectCapsule:
        return ProjectCapsule(
            project_id="project_qml",
            repository_id="repo_mono",
            relative_root="apps/qml",
            repository_path="mono",
            source_documents=(
                DiscoveredDocument("mono", "AGENTS.md", "mono/AGENTS.md", "agent-instructions", source_hash, "1", "trusted"),
                DiscoveredDocument("mono", "apps/qml/AGENTS.md", "mono/apps/qml/AGENTS.md", "agent-instructions", "qml", "1", "trusted"),
                DiscoveredDocument("mono", "apps/tauri/AGENTS.md", "mono/apps/tauri/AGENTS.md", "agent-instructions", "tauri", "1", "trusted"),
            ),
            build_commands=("cmake --build build",),
            test_commands=("ctest --test-dir build",),
            constraints={"allow_network": False},
        )

    @staticmethod
    def _contract() -> TaskContract:
        return TaskContract(
            repository_id="repo_mono",
            project_id="project_qml",
            base_revision="base",
            dependencies=(),
            allowed_write_scopes=("apps/qml",),
            acceptance_criteria=("pass",),
            output_contract={"format": "patch"},
            contract_id="contract_qml",
        )


if __name__ == "__main__":
    unittest.main()

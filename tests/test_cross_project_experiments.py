import tempfile
import unittest
from pathlib import Path

from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore
from agent_dev_platform.control_plane.models import IntegrationResult, IntegrationStatus, Project, Repository
from agent_dev_platform.execution.artifacts import ArtifactStore
from agent_dev_platform.execution.experiments import (
    CrossProjectExperiment, ExperimentMetric, ExperimentProvenance, ExperimentRegistry,
)


class CrossProjectExperimentTests(unittest.TestCase):
    def test_report_keeps_project_versions_environment_metrics_and_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            artifacts = ArtifactStore(Path(tmp) / "artifacts", store)
            store.save(Repository(name="qml-repo", locator="git@example.com:org/qml.git", repository_id="repo_qml"))
            store.save(Repository(name="tauri-repo", locator="git@example.com:org/tauri.git", repository_id="repo_tauri"))
            store.save(Project(repository_id="repo_qml", name="qml", relative_root=".", project_id="qml"))
            store.save(Project(repository_id="repo_tauri", name="tauri", relative_root=".", project_id="tauri"))
            store.save(IntegrationResult(integration_result_id="int_qml", repository_id="repo_qml", tree_hash="tree-qml", commit_sha="sha-qml", status=IntegrationStatus.COMMITTED))
            store.save(IntegrationResult(integration_result_id="int_tauri", repository_id="repo_tauri", tree_hash="tree-tauri", commit_sha="sha-tauri", status=IntegrationStatus.COMMITTED))
            raw = artifacts.put_bytes(kind="benchmark-raw", content=b"raw", producer_attempt_id="attempt", metadata={"artifact_role": "raw_measurement"})
            report = artifacts.put_bytes(kind="benchmark-report", content=b"report", producer_attempt_id="attempt", metadata={"artifact_role": "normalized_report"})
            provenance = ExperimentProvenance(
                build_command="python bench.py", toolchain="gcc-14", dependency_lock_digest="lock-digest",
                runtime_version="python-3.14", os="linux", kernel="6.1", cpu="x86_64", gpu="none",
                benchmark_parameters={"duration_s": 10}, warmup_iterations=2, repetitions=5,
                raw_measurement_artifact_id=raw.artifact_id, normalized_report_artifact_id=report.artifact_id,
            )
            registry = ExperimentRegistry(store)
            result = registry.record(CrossProjectExperiment(
                name="qml-tauri-performance", environment={"os": "linux", "cpu": "x"},
                projects=(
                    ExperimentMetric("qml", "repo_qml", "sha-qml", {"p95_ms": 10.0}, (raw.artifact_id, report.artifact_id), provenance),
                    ExperimentMetric("tauri", "repo_tauri", "sha-tauri", {"p95_ms": 8.0}, (raw.artifact_id, report.artifact_id), provenance),
                ),
            ))
            self.assertEqual(len(result.projects), 2)
            self.assertEqual(store.get(type(result), result.experiment_id), result)
            self.assertEqual(result.metric_names, ("p95_ms",))

    def test_duplicate_project_or_inconsistent_metrics_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            registry = ExperimentRegistry(store)
            with self.assertRaises(ValueError):
                registry.record(CrossProjectExperiment(
                    name="bad", environment={}, projects=(
                        ExperimentMetric("same", "r1", "s1", {"x": 1}),
                        ExperimentMetric("same", "r2", "s2", {"x": 1}),
                    ),
                ))

    def test_missing_provenance_or_raw_measurement_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = SQLiteControlPlaneStore(Path(tmp) / "state.sqlite")
            store.initialize()
            self.addCleanup(store.close)
            store.save(Repository(name="a", locator="git@example.com:org/a.git", repository_id="ra"))
            store.save(Repository(name="b", locator="git@example.com:org/b.git", repository_id="rb"))
            store.save(Project(repository_id="ra", name="a", relative_root=".", project_id="a"))
            store.save(Project(repository_id="rb", name="b", relative_root=".", project_id="b"))
            store.save(IntegrationResult(integration_result_id="ia", repository_id="ra", tree_hash="ta", commit_sha="sa", status=IntegrationStatus.COMMITTED))
            store.save(IntegrationResult(integration_result_id="ib", repository_id="rb", tree_hash="tb", commit_sha="sb", status=IntegrationStatus.COMMITTED))
            with self.assertRaises(ValueError):
                ExperimentRegistry(store).record(CrossProjectExperiment(
                    name="bad-provenance", environment={"os": "linux"}, projects=(
                        ExperimentMetric("a", "ra", "sa", {"x": 1}), ExperimentMetric("b", "rb", "sb", {"x": 2}),
                    ),
                ))


if __name__ == "__main__":
    unittest.main()

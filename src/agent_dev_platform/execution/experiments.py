"""跨项目可比较实验结果。"""

from __future__ import annotations

import json
import platform
import os
import subprocess
import sys
import shlex
from datetime import datetime, timezone

from agent_dev_platform.control_plane.models import (
    Artifact, CrossProjectExperiment, ExperimentMetric, ExperimentProvenance, IntegrationResult, IntegrationStatus,
    Project, Repository,
)
from agent_dev_platform.control_plane.sqlite_store import SQLiteControlPlaneStore


class ExperimentValidationError(ValueError):
    pass


class ExperimentRegistry:
    def __init__(self, store: SQLiteControlPlaneStore) -> None:
        self.store = store

    def record(self, experiment: CrossProjectExperiment) -> CrossProjectExperiment:
        if len(experiment.projects) < 2:
            raise ExperimentValidationError("experiment requires at least two projects")
        seen_repositories: set[str] = set()
        for metric in experiment.projects:
            try:
                project = self.store.get(Project, metric.project_id)
            except KeyError as exc:
                raise ExperimentValidationError(f"project is not registered: {metric.project_id}") from exc
            if project.repository_id != metric.repository_id:
                raise ExperimentValidationError("experiment metric repository does not match project")
            try:
                self.store.get(Repository, metric.repository_id)
            except KeyError as exc:
                raise ExperimentValidationError(f"repository is not registered: {metric.repository_id}") from exc
            integrations = [
                item for item in self.store.query(IntegrationResult)
                if item.repository_id == metric.repository_id and item.commit_sha == metric.integrated_sha
                and item.status is IntegrationStatus.COMMITTED
            ]
            if not integrations:
                raise ExperimentValidationError("experiment metric must reference a committed integration SHA")
            for artifact_id in metric.artifact_ids:
                try:
                    self.store.get(Artifact, artifact_id)
                except KeyError as exc:
                    raise ExperimentValidationError(f"experiment artifact is not registered: {artifact_id}") from exc
            provenance = metric.provenance
            if provenance is None:
                raise ExperimentValidationError("experiment metric requires provenance")
            raw = self.store.get(Artifact, provenance.raw_measurement_artifact_id)
            report = self.store.get(Artifact, provenance.normalized_report_artifact_id)
            if raw.kind != "benchmark-raw" or report.kind != "benchmark-report":
                raise ExperimentValidationError("experiment provenance artifacts have invalid roles")
            if provenance.raw_measurement_artifact_id not in metric.artifact_ids or provenance.normalized_report_artifact_id not in metric.artifact_ids:
                raise ExperimentValidationError("experiment metric must reference both provenance artifacts")
            seen_repositories.add(metric.repository_id)
        if len(seen_repositories) < 2:
            raise ExperimentValidationError("experiment must compare at least two repositories")
        return self.store.save(experiment)


def collect_benchmark_environment(*, command: str | None = None, dependency_lock_digest: str = "unknown") -> dict[str, str]:
    """Collect a deterministic, non-secret environment snapshot for benchmarks."""
    cpu = platform.processor() or platform.machine() or "unknown"
    toolchain = "unknown"
    if command:
        try:
            argv = shlex.split(command)
            allowed = {"python", "python3", "node", "cargo", "cmake", "qmake", "gcc", "g++", "rustc"}
            if not argv or Path(argv[0]).name not in allowed or len(argv) > 4:
                raise ValueError("benchmark toolchain command is not allowlisted")
            probe = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False, env={"PATH": os.environ.get("PATH", "")})
            toolchain = (probe.stdout or probe.stderr).strip().splitlines()[0][:200] if (probe.stdout or probe.stderr).strip() else "unknown"
        except (OSError, ValueError, subprocess.TimeoutExpired):
            toolchain = "unavailable"
    return {
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "os": platform.system().lower() or "unknown",
        "kernel": platform.release() or "unknown",
        "cpu": cpu[:200],
        "python": sys.version.split()[0],
        "toolchain": toolchain,
        "dependency_lock_digest": dependency_lock_digest,
    }


def environment_artifact_payload(environment: dict[str, str]) -> bytes:
    return json.dumps(environment, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


__all__ = ["CrossProjectExperiment", "ExperimentMetric", "ExperimentRegistry", "ExperimentValidationError", "collect_benchmark_environment", "environment_artifact_payload"]

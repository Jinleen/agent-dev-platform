"""受控 Patch 集成边界。"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

from agent_dev_platform.control_plane.models import (
    ApprovalGrant, Artifact, Attempt, AttemptStatus, Checkout, CheckoutStatus, Handoff,
    HandoffStatus, IntegrationResult, IntegrationStatus, TaskContract, WorkItem, Event,
    WorkItemStatus, utc_now,
    new_id,
)
from agent_dev_platform.control_plane.base_resolution import (
    MaterializedBaseResolutionError,
    resolve_materialized_base_sha,
)
from agent_dev_platform.execution.approvals import ApprovalService
from agent_dev_platform.control_plane.sqlite_store import FencingConflict, SQLiteControlPlaneStore
from agent_dev_platform.workspace.artifacts import ArtifactIntegrityError, ArtifactStore
from agent_dev_platform.workspace.git import (
    CheckoutManager,
    GitAdapterError,
    GitOperationTimeout,
    GitRepositoryInspector,
)
from agent_dev_platform.workspace.locks import FileLockTimeout, bounded_flock


class IntegrationFailure(RuntimeError):
    def __init__(self, code: str, message: str, *, result: IntegrationResult | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.result = result


GIT_COMMAND_TIMEOUT_SECONDS = 30.0
REPOSITORY_LOCK_TIMEOUT_SECONDS = 30.0


class GitCommandTimeout(IntegrationFailure):
    def __init__(self, command: Sequence[str]) -> None:
        super().__init__("git_timeout", f"git command timed out: {' '.join(command)}")


class RepositoryLockTimeout(IntegrationFailure):
    """Repository integration lock could not be acquired within the SLA."""

    def __init__(self, resource: str, timeout_seconds: float) -> None:
        super().__init__(
            "repository_lock_timeout",
            f"repository integration lock timed out after {timeout_seconds:.3f}s: {resource}",
        )


@dataclass(frozen=True)
class IntegrationRequest:
    repository_id: str
    contract: TaskContract
    attempt_id: str
    artifact: Artifact
    checkout: Checkout
    source_path: Path
    fencing_token: int
    dependency_artifacts: tuple[Artifact, ...] = ()


@dataclass(frozen=True)
class CommitRequest:
    integration: IntegrationResult
    contract: TaskContract
    principal: str
    grant_id: str
    parameters: dict[str, object]
    scope: tuple[str, ...]
    verification_evidence_digest: str
    message: str
    fencing_token: int


class Integrator:
    def __init__(
        self,
        store: SQLiteControlPlaneStore,
        inspector: GitRepositoryInspector,
        checkouts: CheckoutManager,
        artifacts: ArtifactStore,
        *,
        lock_timeout_seconds: float = REPOSITORY_LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.store = store
        self.inspector = inspector
        self.checkouts = checkouts
        self.artifacts = artifacts
        if lock_timeout_seconds <= 0:
            raise ValueError("lock_timeout_seconds must be positive")
        self.lock_timeout_seconds = float(lock_timeout_seconds)
        self._reconciliation_after_id: str | None = None

    def integrate(self, request: IntegrationRequest) -> IntegrationResult:
        applied = False
        try:
            with self._repository_lock(request.checkout):
                self._validate_request(request)
                patch = self.artifacts.get(request.artifact)
                self._validate_dependencies(request, request.dependency_artifacts)
                changed_paths = self._patch_paths(patch)
                self._validate_scopes(changed_paths, request.contract.allowed_write_scopes)
                # The Worker produced the immutable patch from this controlled
                # checkout. Rebuild the integration input from the frozen base
                # before applying that Artifact, so uncommitted Worker files
                # cannot become an implicit second input channel.
                self._restore_frozen_base_strict(request.checkout.absolute_path)
                self._apply_patch(request.checkout.absolute_path, patch)
                applied = True
                tree_hash = self._tree_hash(request.checkout.absolute_path)
                result = IntegrationResult(
                    integration_result_id=new_id("integration"), repository_id=request.repository_id,
                    tree_hash=tree_hash, base_sha=self._resolve_base_sha(request.contract),
                    source_contract_id=request.contract.contract_id, checkout_id=request.checkout.checkout_id,
                    source_attempt_id=request.attempt_id, changed_paths=changed_paths,
                    status=IntegrationStatus.APPLIED,
                )
                try:
                    self.store.save_new_fenced(result, fencing_token=request.fencing_token)
                except Exception:
                    self._restore_best_effort(request.checkout.absolute_path)
                    applied = False
                    raise IntegrationFailure("persistence_failed", "integration result could not be persisted")
                return result
        except GitCommandTimeout as exc:
            if applied:
                self._restore_best_effort(request.checkout.absolute_path)
            result = self._record_failure(request, "git_timeout")
            raise IntegrationFailure("git_timeout", str(exc), result=result) from exc
        except IntegrationFailure as exc:
            if applied:
                self._restore_best_effort(request.checkout.absolute_path)
            if exc.result is None:
                result = self._record_failure(request, exc.code)
                raise IntegrationFailure(exc.code, str(exc), result=result) from exc
            raise
        except FencingConflict as exc:
            result = self._record_failure(request, "stale_fencing")
            raise IntegrationFailure("stale_fencing", str(exc), result=result) from exc
        except ArtifactIntegrityError as exc:
            result = self._record_failure(request, "artifact_integrity")
            raise IntegrationFailure("artifact_integrity", str(exc), result=result) from exc
        except GitOperationTimeout as exc:
            if applied:
                self._restore_best_effort(request.checkout.absolute_path)
            result = self._record_failure(request, "git_timeout")
            raise IntegrationFailure("git_timeout", str(exc), result=result) from exc
        except (GitAdapterError, subprocess.SubprocessError, OSError) as exc:
            if applied:
                self._restore_best_effort(request.checkout.absolute_path)
            result = self._record_failure(request, "patch_apply_failed")
            raise IntegrationFailure("patch_apply_failed", str(exc), result=result) from exc
        except (KeyError, ValueError, TypeError) as exc:
            result = self._record_failure(request, "request_invalid")
            raise IntegrationFailure("request_invalid", str(exc), result=result) from exc

    def _validate_request(self, request: IntegrationRequest) -> None:
        if request.contract.repository_id != request.repository_id:
            raise IntegrationFailure("repository_mismatch", "contract repository mismatch")
        if request.artifact.producer_attempt_id != request.attempt_id:
            raise IntegrationFailure("producer_mismatch", "artifact producer attempt mismatch")
        persisted_checkout = self.store.get(Checkout, request.checkout.checkout_id)
        if persisted_checkout != request.checkout:
            raise IntegrationFailure("checkout_changed", "checkout snapshot changed")
        if persisted_checkout.repository_id != request.repository_id:
            raise IntegrationFailure("repository_mismatch", "checkout repository mismatch")
        if persisted_checkout.project_id != request.contract.project_id:
            raise IntegrationFailure("project_mismatch", "checkout project mismatch")
        try:
            attempt_item = self.store.get(Attempt, request.attempt_id)
        except KeyError as exc:
            raise IntegrationFailure("attempt_not_found", "attempt is not persisted") from exc
        if persisted_checkout.work_item_id != attempt_item.work_item_id:
            raise IntegrationFailure("work_item_mismatch", "checkout work item mismatch")
        if persisted_checkout.status not in {CheckoutStatus.READY, CheckoutStatus.ACTIVE}:
            raise IntegrationFailure("checkout_not_active", "checkout is not ready for integration")
        expected_path = self.checkouts._expected_path(persisted_checkout)  # type: ignore[attr-defined]
        actual_path = Path(persisted_checkout.absolute_path).resolve(strict=False)
        if actual_path != expected_path or not actual_path.is_relative_to(self.checkouts.checkout_root):
            raise IntegrationFailure("checkout_scope", "checkout is outside the controlled root")
        source_root = self.inspector.repository_root(request.source_path)
        from agent_dev_platform.control_plane.models import Repository
        repository = self.store.get(Repository, request.repository_id)
        if repository.fingerprint and self.inspector.history_root_fingerprint(source_root) != repository.fingerprint:
            raise IntegrationFailure("repository_mismatch", "source repository fingerprint mismatch")
        registered = self.inspector.list_worktrees(source_root)
        if actual_path not in registered:
            raise IntegrationFailure("checkout_scope", "checkout is not registered by the source repository")
        try:
            attempt = self.store.get(Attempt, request.attempt_id)
            item = self.store.get(WorkItem, attempt.work_item_id)
            contract = self.store.get(TaskContract, item.task_contract_id)
        except KeyError as exc:
            raise IntegrationFailure("attempt_not_found", "attempt/work item contract is not persisted") from exc
        if attempt.status is not AttemptStatus.OUTPUT_ACCEPTED:
            raise IntegrationFailure("attempt_not_ready", "attempt output is not accepted")
        if item.status not in {WorkItemStatus.AWAITING_VERIFICATION, WorkItemStatus.READY_FOR_INTEGRATION}:
            raise IntegrationFailure("work_item_not_ready", "work item is not awaiting integration")
        if contract.contract_id != request.contract.contract_id or contract.repository_id != request.repository_id:
            raise IntegrationFailure("contract_mismatch", "attempt contract does not match request")
        handoffs = self.store.query(Handoff, filters={"attempt_id": request.attempt_id})
        if not handoffs or handoffs[-1].status is not HandoffStatus.READY_FOR_INTEGRATION:
            raise IntegrationFailure("handoff_not_ready", "attempt has no integrable handoff")
        handoff = handoffs[-1]
        expected_base = self._resolve_base_sha(contract)
        if request.checkout.base_sha != expected_base:
            raise IntegrationFailure("base_mismatch", "checkout base SHA does not match contract base source")
        if handoff.base_sha != expected_base:
            raise IntegrationFailure("handoff_base_mismatch", "handoff base SHA mismatch")
        if not any(a.artifact_id == request.artifact.artifact_id and a.hash == request.artifact.hash for a in handoff.artifacts):
            raise IntegrationFailure("handoff_artifact_mismatch", "handoff does not reference requested artifact")
        if not any(a.artifact_id == request.artifact.artifact_id and a.hash == request.artifact.hash for a in attempt.output_artifacts):
            raise IntegrationFailure("attempt_artifact_mismatch", "attempt output does not reference requested artifact")
        if request.artifact.base_sha != expected_base:
            raise IntegrationFailure("base_mismatch", "artifact base SHA mismatch")
        current = self._current_sha(request.checkout.absolute_path)
        if current != expected_base:
            raise IntegrationFailure("base_mismatch", "integration checkout is not at contract base SHA")
        try:
            self.store._assert_fencing_token(request.fencing_token)  # type: ignore[attr-defined]
        except FencingConflict as exc:
            raise IntegrationFailure("stale_fencing", str(exc)) from exc

    def _resolve_base_sha(self, contract: TaskContract) -> str:
        try:
            return resolve_materialized_base_sha(self.store, contract)
        except MaterializedBaseResolutionError as exc:
            raise IntegrationFailure(exc.code, str(exc)) from exc

    def _validate_dependencies(self, request: IntegrationRequest, dependencies: Sequence[Artifact]) -> None:
        for dependency in dependencies:
            if dependency.kind == "integration-base":
                self._validate_integration_base_dependency(request, dependency)
            else:
                self.artifacts.get(dependency)
        expected = tuple(request.contract.dependencies or ())
        if not expected:
            if dependencies:
                raise IntegrationFailure("unexpected_dependency_artifact", "request supplied artifacts for a contract without dependencies")
            return
        supplied: dict[str, Artifact] = {}
        for artifact in dependencies:
            metadata = dict(artifact.metadata)
            dependency_id = metadata.get("dependency_id") or metadata.get("source_contract_id")
            if not isinstance(dependency_id, str) or not dependency_id:
                raise IntegrationFailure("dependency_provenance_missing", "dependency artifact has no source contract")
            if dependency_id in supplied:
                existing = supplied[dependency_id]
                if existing.kind == "integration-base" and artifact.kind != "integration-base":
                    supplied[dependency_id] = artifact
                    continue
                if artifact.kind == "integration-base" and existing.kind != "integration-base":
                    continue
                raise IntegrationFailure("duplicate_dependency_artifact", "duplicate dependency artifact")
            supplied[dependency_id] = artifact
        if set(supplied) != set(expected):
            raise IntegrationFailure("dependency_mismatch", "dependency artifacts do not match task contract dependencies")

    def _validate_integration_base_dependency(
        self, request: IntegrationRequest, dependency: Artifact
    ) -> None:
        contract = request.contract
        dependency_id = contract._base_source_dependency_id()
        if not dependency_id:
            raise IntegrationFailure(
                "unexpected_dependency_artifact",
                "integration base requires a contract base source",
            )
        commit_sha = self._resolve_base_sha(contract)
        metadata = dependency.metadata
        if (
            dependency.uri != f"integration://{dependency_id}"
            or dependency.hash != commit_sha
            or dependency.base_sha != commit_sha
            or metadata.get("dependency_id") != dependency_id
            or metadata.get("repository_id") != contract.repository_id
            or metadata.get("commit_sha") != commit_sha
        ):
            raise IntegrationFailure(
                "dependency_provenance_mismatch",
                "integration base does not match the committed dependency",
            )

    @staticmethod
    def _patch_paths(patch: bytes) -> tuple[str, ...]:
        parsed = Integrator._run_git(
            ["git", "apply", "--numstat", "-z", "-"], input=patch
        )
        if parsed.returncode != 0:
            raise IntegrationFailure("invalid_patch", "patch paths could not be parsed")
        paths: list[str] = []
        for record in parsed.stdout.split(b"\0"):
            if not record:
                continue
            fields = record.split(b"\t", 2)
            if len(fields) != 3:
                raise IntegrationFailure("invalid_patch", "patch path record is invalid")
            try:
                paths.append(fields[2].decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise IntegrationFailure(
                    "invalid_patch", "patch path must be valid UTF-8"
                ) from exc
        text = patch.decode("utf-8", "replace")
        for line in text.splitlines():
            if not line.startswith(("rename from ", "copy from ")):
                continue
            raw_path = line.split(" ", 2)[2]
            try:
                source_path = ast.literal_eval(raw_path) if raw_path.startswith('"') else raw_path
            except (SyntaxError, ValueError) as exc:
                raise IntegrationFailure("invalid_patch", "patch source path is invalid") from exc
            if not isinstance(source_path, str):
                raise IntegrationFailure("invalid_patch", "patch source path is invalid")
            paths.append(source_path)
        if not paths:
            raise IntegrationFailure("invalid_patch", "patch contains no supported file paths")
        for path in paths:
            if (
                path == "/dev/null"
                or not path
                or path.startswith("/")
                or ".." in Path(path).parts
            ):
                raise IntegrationFailure("scope_violation", "patch path escapes repository")
        return tuple(dict.fromkeys(paths))

    @staticmethod
    def _validate_scopes(paths: Sequence[str], scopes: Sequence[str]) -> None:
        normalized = tuple(str(scope).strip("/") or "." for scope in scopes)
        for path in paths:
            if not any(scope == "." or path == scope or path.startswith(scope + "/") for scope in normalized):
                raise IntegrationFailure("scope_violation", f"patch path is outside write scope: {path}")

    @staticmethod
    def _apply_patch(checkout_path: str, patch: bytes) -> None:
        check = Integrator._run_git(
            ["git", "-C", checkout_path, "apply", "--check", "--3way", "--whitespace=nowarn", "-"],
            input=patch,
        )
        if check.returncode != 0:
            detail = (check.stderr or check.stdout).decode("utf-8", "replace").strip()
            raise IntegrationFailure("conflict", detail or "git apply check failed")
        result = Integrator._run_git(
            ["git", "-C", checkout_path, "apply", "--index", "--3way", "--whitespace=nowarn", "-"],
            input=patch,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).decode("utf-8", "replace").strip()
            Integrator._restore_best_effort(checkout_path)
            raise IntegrationFailure("conflict", detail or "git apply failed")

    @staticmethod
    def _restore_commands(checkout_path: str) -> tuple[list[str], ...]:
        return (
            ["git", "-C", checkout_path, "reset", "--hard", "HEAD"],
            ["git", "-C", checkout_path, "clean", "-ffdx"],
        )

    @staticmethod
    def _restore_frozen_base_strict(checkout_path: str) -> None:
        """Rebuild the sole integration input from HEAD or fail closed."""
        for command in Integrator._restore_commands(checkout_path):
            completed = Integrator._run_git(command, text=True)
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip()
                raise IntegrationFailure(
                    "checkout_restore_failed",
                    detail or f"checkout restore failed: {' '.join(command)}",
                )

    @staticmethod
    def _restore_best_effort(checkout_path: str) -> None:
        """Try to clean up after an existing primary integration failure."""
        for command in Integrator._restore_commands(checkout_path):
            try:
                Integrator._run_git(command)
            except Exception:
                continue

    def _tree_hash(self, checkout_path: str) -> str:
        result = Integrator._run_git(["git", "-C", checkout_path, "write-tree"], text=True)
        if result.returncode != 0:
            raise GitAdapterError(result.stderr.strip() or "git write-tree failed")
        tree = result.stdout.strip()
        if not tree:
            raise GitAdapterError("git returned an empty tree hash")
        return tree

    @contextlib.contextmanager
    def _repository_lock(self, checkout: Checkout):
        # Derive the lock only from the controlled checkout root and validated
        # stable IDs; never create a directory based on an untrusted path.
        lock_path = self.checkouts._expected_path(checkout).parent / ".integration.lock"  # type: ignore[attr-defined]
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as handle:
            try:
                with bounded_flock(
                    handle.fileno(),
                    timeout_seconds=self.lock_timeout_seconds,
                    resource=str(lock_path),
                ):
                    yield
            except FileLockTimeout as exc:
                raise RepositoryLockTimeout(str(exc), self.lock_timeout_seconds) from exc

    def _record_failure(self, request: IntegrationRequest, code: str) -> IntegrationResult | None:
        status = IntegrationStatus.CONFLICT if code == "conflict" else IntegrationStatus.REJECTED
        try:
            try:
                base_sha = self._resolve_base_sha(request.contract)
            except IntegrationFailure:
                base_sha = request.contract.base_revision
            result = IntegrationResult(
                integration_result_id=new_id("integration"), repository_id=request.repository_id,
                tree_hash="unavailable", base_sha=base_sha,
                source_contract_id=request.contract.contract_id, checkout_id=request.checkout.checkout_id,
                source_attempt_id=request.attempt_id, status=status, reason_code=code,
            )
            self.store.save_new_fenced(result, fencing_token=request.fencing_token)
            return result
        except Exception:
            return None

    def await_approval(
        self,
        integration: IntegrationResult,
        *,
        verification_evidence: Artifact,
        fencing_token: int,
    ) -> IntegrationResult:
        persisted = self.store.get(IntegrationResult, integration.integration_result_id)
        if persisted != integration or integration.status is not IntegrationStatus.APPLIED:
            raise IntegrationFailure("integration_not_awaiting_approval", "integration result is not applied")
        if verification_evidence.kind != "verification-report" or not verification_evidence.hash:
            raise IntegrationFailure("invalid_verification_evidence", "verification evidence must be a report artifact")
        self.artifacts.get(verification_evidence)
        updated = replace(integration, status=IntegrationStatus.AWAITING_APPROVAL,
                          verification_evidence_digest=verification_evidence.hash,
                          revision=integration.revision + 1)
        try:
            self.store.save_fenced(
                updated,
                expected_revision=integration.revision,
                fencing_token=fencing_token,
            )
        except FencingConflict as exc:
            raise IntegrationFailure("integration_changed", "integration result changed before approval wait") from exc
        return updated

    def commit(self, request: CommitRequest, approvals: ApprovalService) -> IntegrationResult:
        integration = request.integration
        persisted = self.store.get(IntegrationResult, integration.integration_result_id)
        if persisted != integration:
            raise IntegrationFailure("integration_changed", "integration result snapshot is stale or forged")
        if integration.status is not IntegrationStatus.AWAITING_APPROVAL:
            raise IntegrationFailure("integration_not_commit_ready", "integration result is not awaiting commit")
        if integration.source_contract_id != request.contract.contract_id or integration.repository_id != request.contract.repository_id:
            raise IntegrationFailure("contract_mismatch", "integration result does not match commit contract")
        if not integration.checkout_id:
            raise IntegrationFailure("missing_checkout", "integration result has no checkout")
        checkout = self.store.get(Checkout, integration.checkout_id)
        with self._repository_lock(checkout):
            expected_base = self._resolve_base_sha(request.contract)
            if integration.verification_evidence_digest and request.verification_evidence_digest != integration.verification_evidence_digest:
                raise IntegrationFailure("verification_evidence_mismatch", "commit evidence does not match integration result")
            evidence_candidates = self.store.query(Artifact, filters={"hash": request.verification_evidence_digest})
            if not evidence_candidates:
                raise IntegrationFailure("verification_evidence_missing", "commit verification evidence is not persisted")
            evidence = evidence_candidates[-1]
            if evidence.kind != "verification-report" or evidence.metadata.get("passed") is not True:
                raise IntegrationFailure("verification_evidence_invalid", "commit verification evidence is not a passed report")
            try:
                report = json.loads(self.artifacts.get(evidence).decode("utf-8"))
            except (ArtifactIntegrityError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise IntegrationFailure("verification_evidence_invalid", str(exc)) from exc
            if not self._report_passed(report):
                raise IntegrationFailure("verification_evidence_invalid", "verification report contains blockers")
            if integration.base_sha != expected_base:
                raise IntegrationFailure("base_mismatch", "integration result base SHA does not match contract")
            if request.parameters.get("message") != request.message:
                raise IntegrationFailure("commit_parameters_mismatch", "commit message is not bound to approval parameters")
            self.store._assert_fencing_token(request.fencing_token)  # type: ignore[attr-defined]
            current_tree = self._tree_hash(checkout.absolute_path)
            if current_tree != integration.tree_hash:
                raise IntegrationFailure("integration_changed", "integration checkout tree changed after verification")
            approvals.authorize(
                request.grant_id, action="commit",
                resource=f"repo:{request.contract.repository_id}", digest=integration.tree_hash,
                parameters=request.parameters, scope=request.scope, principal=request.principal,
                task_contract_revision=request.contract.revision, repository_id=request.contract.repository_id,
                base_sha=expected_base, verification_evidence_digest=request.verification_evidence_digest,
            ) or (_ for _ in ()).throw(IntegrationFailure("approval_denied", "approval grant does not exactly match commit"))
            grant = self.store.get(ApprovalGrant, request.grant_id)
            bound = replace(
                integration,
                approval_grant_id=grant.grant_id,
                approval_principal=grant.principal,
                approval_resource=grant.resource,
                approval_parameters=grant.parameters,
                approval_scope=grant.scope,
                revision=integration.revision + 1,
            )
            if integration.approval_grant_id is not None:
                if (
                    integration.approval_grant_id != grant.grant_id
                    or integration.approval_principal != grant.principal
                    or integration.approval_resource != grant.resource
                    or integration.approval_parameters != grant.parameters
                    or integration.approval_scope != grant.scope
                ):
                    raise IntegrationFailure("approval_binding_mismatch", "integration approval binding does not match grant")
                bound = integration
            elif bound != integration:
                try:
                    self.store.save_fenced(bound, expected_revision=integration.revision, fencing_token=request.fencing_token)
                except FencingConflict as exc:
                    raise IntegrationFailure("integration_changed", "integration approval binding changed concurrently") from exc
                integration = bound
            committed = None
            head_tree = self._head_tree_hash(checkout.absolute_path)
            if head_tree == integration.tree_hash:
                # Crash-recovery path: the Git commit may have succeeded before
                # the durable grant consumption/CAS. Do not create a duplicate
                # commit; finish the durable transition idempotently. Matching a
                # tree alone is insufficient: the recovered commit must be
                # directly based on the exact contract base.
                head_parent = self._head_parent_sha(checkout.absolute_path)
                if head_parent != expected_base:
                    raise IntegrationFailure(
                        "git_state_unexpected",
                        "recovery commit parent does not match integration base",
                    )
                try:
                    committed = replace(
                        integration,
                        status=IntegrationStatus.COMMITTED,
                        commit_sha=self._current_sha(checkout.absolute_path),
                        commit_message=request.message,
                        revision=integration.revision + 1,
                    )
                    self.store.consume_approval_and_update_integration(
                        grant, committed, expected_integration_revision=integration.revision,
                        fencing_token=request.fencing_token,
                    )
                except Exception as exc:
                    self.store.append_event(Event(
                        kind="integration.commit_recovery_finalize_failed",
                        entity_id=integration.integration_result_id,
                        payload={"reason": type(exc).__name__, "commit_sha": committed.commit_sha if committed is not None and committed.commit_sha else ""},
                    ))
                    raise IntegrationFailure("commit_finalize_failed", str(exc)) from exc
                return committed
            completed = self._run_git(
                ["git", "-C", checkout.absolute_path, "commit", "-m", request.message],
                text=True,
            )
            if completed.returncode != 0:
                raise IntegrationFailure("commit_failed", completed.stderr.strip() or "git commit failed")
            committed = replace(integration, status=IntegrationStatus.COMMITTED, commit_sha=self._current_sha(checkout.absolute_path), commit_message=request.message, revision=integration.revision + 1)
            try:
                self.store.consume_approval_and_update_integration(
                    grant, committed, expected_integration_revision=integration.revision,
                    fencing_token=request.fencing_token,
                )
            except Exception as exc:
                # The Git commit is already durable.  Do not reset it here:
                # doing so can erase the only evidence available after a
                # process crash.  The daemon's reconciliation pass can now
                # safely finish the SQLite half against the exact tree/grant.
                self.store.append_event(Event(
                    kind="integration.commit_finalize_failed",
                    entity_id=integration.integration_result_id,
                    payload={"reason": type(exc).__name__, "commit_sha": committed.commit_sha or ""},
                ))
                raise IntegrationFailure("commit_finalize_failed", str(exc)) from exc
            return committed

    def reconcile_commits(
        self, *, fencing_token: int, page_size: int = 100,
        bound_only: bool = False,
    ) -> tuple[dict[str, str], ...]:
        """Reconcile Git commits that may have crossed the SQLite boundary.

        This is deliberately conservative: a matching integration tree may be
        finalized only when an exact active commit grant is present.  Any
        unexpected checkout HEAD is recorded as a conflict and never silently
        adopted as a successful integration.
        """
        if page_size <= 0 or page_size > 200:
            raise ValueError("reconciliation page_size must be between 1 and 200")
        self.store._assert_fencing_token(fencing_token)  # type: ignore[attr-defined]
        outcomes: list[dict[str, str]] = []
        page = self.store.query_page(
            IntegrationResult,
            page_size=page_size,
            after_entity_id=self._reconciliation_after_id,
            filters={"status": IntegrationStatus.AWAITING_APPROVAL},
        )
        selected = page[:page_size]
        self._reconciliation_after_id = (
            selected[-1].integration_result_id
            if len(page) > page_size and selected
            else None
        )
        for integration in selected:
            # A normal awaiting-approval result has not crossed the Git/SQLite
            # commit boundary and needs no polling. Only a durably bound Grant
            # proves commit was authorized before a possible crash.
            if bound_only and integration.approval_grant_id is None:
                continue
            try:
                outcome = self._reconcile_commit(integration, fencing_token=fencing_token)
            except Exception as exc:
                outcome = {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": type(exc).__name__}
            outcomes.append(outcome)
            self._record_reconciliation_event(outcome)
        return tuple(outcomes)

    def _reconcile_commit(self, integration: IntegrationResult, *, fencing_token: int) -> dict[str, str]:
        if not integration.checkout_id:
            return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "missing_checkout"}
        checkout = self.store.get(Checkout, integration.checkout_id)
        # Keep the Git observation, grant validation and SQLite finalize under
        # one repository lock. The caller isolates every record, including a
        # lock acquisition failure or an unexpected damaged-checkout error.
        with self._repository_lock(checkout):
            head_tree = self._head_tree_hash(checkout.absolute_path)
            head_sha = self._current_sha(checkout.absolute_path)
            if head_tree == integration.tree_hash:
                head_parent = self._head_parent_sha(checkout.absolute_path)
                if head_parent != integration.base_sha:
                    conflict = replace(
                        integration,
                        status=IntegrationStatus.CONFLICT,
                        reason_code="git_parent_mismatch",
                        revision=integration.revision + 1,
                    )
                    try:
                        self.store.save_fenced(
                            conflict,
                            expected_revision=integration.revision,
                            fencing_token=fencing_token,
                        )
                    except FencingConflict:
                        return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "integration_changed"}
                    return {"integration_result_id": integration.integration_result_id, "status": "conflict", "reason": "git_parent_mismatch"}
                grants = [
                    grant for grant in self.store.query(ApprovalGrant)
                    if grant.status.value == "active"
                    and grant.action == "commit"
                    and grant.repository_id == integration.repository_id
                    and grant.integration_tree_hash == integration.tree_hash
                    and grant.base_sha == (integration.base_sha or "")
                    and grant.verification_evidence_digest == (integration.verification_evidence_digest or "")
                    and grant.expires_at > utc_now()
                ]
                if integration.approval_grant_id:
                    grants = [grant for grant in grants if grant.grant_id == integration.approval_grant_id]
                if integration.approval_principal:
                    grants = [grant for grant in grants if grant.principal == integration.approval_principal]
                if integration.approval_resource:
                    grants = [grant for grant in grants if grant.resource == integration.approval_resource]
                if integration.approval_parameters is not None:
                    grants = [grant for grant in grants if grant.parameters == integration.approval_parameters]
                if integration.approval_scope:
                    grants = [grant for grant in grants if grant.scope == integration.approval_scope]
                if integration.source_contract_id:
                    try:
                        contract = self.store.get(TaskContract, integration.source_contract_id)
                    except KeyError:
                        contract = None
                    if contract is not None:
                        grants = [grant for grant in grants if grant.task_contract_revision == contract.revision]
                if not grants or (integration.approval_grant_id is None and len(grants) != 1):
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "matching_grant_missing"}
                grant = grants[0]
                evidence_candidates = self.store.query(Artifact, filters={"hash": integration.verification_evidence_digest or ""})
                if not evidence_candidates:
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "verification_evidence_missing"}
                evidence = evidence_candidates[-1]
                if evidence.kind != "verification-report" or evidence.metadata.get("passed") is not True:
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "verification_evidence_invalid"}
                try:
                    report = json.loads(self.artifacts.get(evidence).decode("utf-8"))
                except (ArtifactIntegrityError, json.JSONDecodeError, UnicodeDecodeError):
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "verification_evidence_invalid"}
                if not self._report_passed(report):
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "verification_evidence_invalid"}
                committed = replace(
                    integration, status=IntegrationStatus.COMMITTED,
                    commit_sha=head_sha,
                    commit_message=str(dict(grant.parameters).get("message", "recovered commit")),
                    revision=integration.revision + 1,
                )
                try:
                    self.store.consume_approval_and_update_integration(
                        grant, committed, expected_integration_revision=integration.revision,
                        fencing_token=fencing_token,
                    )
                except Exception:
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "sqlite_finalize_failed"}
                return {"integration_result_id": integration.integration_result_id, "status": "committed", "commit_sha": head_sha}
            base_tree = ""
            if integration.base_sha:
                result = self._run_git(["git", "-C", checkout.absolute_path, "rev-parse", f"{integration.base_sha}^{{tree}}"], text=True)
                base_tree = result.stdout.strip()
            if head_tree not in {base_tree, ""}:
                conflict = replace(integration, status=IntegrationStatus.CONFLICT, reason_code="git_state_unexpected", revision=integration.revision + 1)
                try:
                    self.store.save_fenced(conflict, expected_revision=integration.revision, fencing_token=fencing_token)
                except FencingConflict:
                    return {"integration_result_id": integration.integration_result_id, "status": "blocked", "reason": "integration_changed"}
                return {"integration_result_id": integration.integration_result_id, "status": "conflict", "reason": "git_state_unexpected"}
            return {"integration_result_id": integration.integration_result_id, "status": "pending", "reason": "commit_not_present"}

    def _record_reconciliation_event(self, outcome: dict[str, str]) -> None:
        self.store.append_event(
            Event(
                kind="integration.reconciliation",
                entity_id=outcome["integration_result_id"],
                payload=dict(outcome),
            )
        )

    @staticmethod
    def _report_passed(report: object) -> bool:
        if not isinstance(report, dict):
            return False
        blockers = report.get("blockers")
        checks = report.get("completion_checks", ())
        return not blockers and isinstance(checks, (list, tuple)) and not any(
            isinstance(item, dict) and item.get("passed") is False for item in checks
        )

    @staticmethod
    def _head_tree_hash(checkout_path: str) -> str:
        result = Integrator._run_git(
            ["git", "-C", checkout_path, "rev-parse", "HEAD^{tree}"],
            text=True,
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    @staticmethod
    def _current_sha(checkout_path: str) -> str:
        result = Integrator._run_git(
            ["git", "-C", checkout_path, "rev-parse", "--verify", "HEAD"],
            text=True,
        )
        if result.returncode != 0:
            raise GitAdapterError(result.stderr.strip() or "git HEAD is unavailable")
        sha = result.stdout.strip()
        if not sha:
            raise GitAdapterError("git returned an empty HEAD SHA")
        return sha

    @staticmethod
    def _head_parent_sha(checkout_path: str) -> str:
        result = Integrator._run_git(
            ["git", "-C", checkout_path, "rev-parse", "HEAD^"],
            text=True,
        )
        if result.returncode != 0:
            raise GitAdapterError(result.stderr.strip() or "git HEAD has no parent")
        parent = result.stdout.strip()
        if not parent:
            raise GitAdapterError("git HEAD has no parent")
        return parent

    @staticmethod
    def _run_git(command: Sequence[str], **kwargs):
        # Never inherit repository/user hooks or global Git configuration.
        # Hooks can execute arbitrary local programs and can otherwise turn a
        # bounded integration call into an unbounded side effect.
        env = dict(kwargs.pop("env", {}) or {})
        base_env = {"PATH": os.environ.get("PATH", "")}
        base_env.update(env)
        base_env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": os.devnull})
        kwargs["env"] = base_env
        kwargs.setdefault("cwd", None)
        try:
            return subprocess.run(
                list(command), capture_output=True, check=False,
                timeout=GIT_COMMAND_TIMEOUT_SECONDS, **kwargs,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitCommandTimeout(command) from exc



__all__ = [
    "GitCommandTimeout",
    "IntegrationFailure",
    "IntegrationRequest",
    "Integrator",
    "RepositoryLockTimeout",
]

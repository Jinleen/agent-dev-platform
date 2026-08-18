from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import hashlib
import json
import base64
import binascii
import time
from pathlib import Path
from typing import Any, ClassVar, Mapping, Callable

from agent_dev_platform.agents.stubs import PlannerAgentStub, ReviewerAgentStub, TesterAgentStub
from agent_dev_platform.control_plane.sqlite_store import (
    FencingConflict,
    IdempotentCommandInProgress,
    IdempotencyConflict,
    LeaseConflict,
    SnapshotConflict,
    SQLiteControlPlaneStore,
)
from agent_dev_platform.control_plane.coordinator import (
    Coordinator,
    ProviderStartFailure,
    ProviderStartRecoveryStatus,
)
from agent_dev_platform.control_plane.scheduler import Scheduler
from agent_dev_platform.control_plane.models import (
    Attempt, AttemptStatus, Artifact, Checkout, ContextBundle, ContextSource, Event, Handoff,
    InstructionManifest, ProjectBinding, ProjectCapsuleSnapshot,
    ProviderExecutionIdentity, Run, TaskContract, WorkItem, WorkItemStatus, Workspace,
)
from agent_dev_platform.workspace.discovery import WorkspaceDiscovery
from agent_dev_platform.workspace.registry import WorkspaceRegistry
from agent_dev_platform.workspace.context import (
    MAX_CONTEXT_ARTIFACTS as CONTEXT_ARTIFACT_LIMIT,
)
from agent_dev_platform.control_plane.store import ControlPlaneStore
from agent_dev_platform.integrations.feishu import MemoryFeishuClient
from agent_dev_platform.models import Project, TestResult, TestResultStatus
from agent_dev_platform.execution.approvals import ApprovalService
from agent_dev_platform.execution.providers.base import WorkerProvider, WorkerRequest, WorkerSandbox
from agent_dev_platform.orchestrator import AgentOrchestrator, CreateTaskRequest
from agent_dev_platform.remote_runner import RemoteRunnerProtocol
from agent_dev_platform.sqlite_store import SQLiteStore
from agent_dev_platform.store import InMemoryStore


class CommandError(ValueError):
    """稳定的本地命令校验错误。"""

    code = "invalid_command"


class UnsupportedCommand(CommandError):
    code = "unsupported_action"


class CommandIdRequired(CommandError):
    code = "command_id_required"


class RevisionConflict(CommandError):
    code = "revision_conflict"


class StateConflict(CommandError):
    code = "state_conflict"


class CommandNotFound(KeyError):
    """命令引用的持久实体不存在。"""


@dataclass
class ControlService:
    orchestrator: AgentOrchestrator
    feishu: MemoryFeishuClient
    control_plane_store: ControlPlaneStore | None = None
    coordinator: Coordinator | None = None
    fencing_token: int | None = None
    trusted_operators: frozenset[str] = frozenset({"operator"})
    discovery_options: dict[str, Any] | None = None
    provider_resolver: Callable[[str], WorkerProvider | None] | None = None
    checkout_manager: Any = None
    provider_max_runtime_seconds: float = 3600.0
    artifact_store: Any = None

    READ_ACTIONS: ClassVar[frozenset[str]] = frozenset({"health", "capabilities", "events", "run_status", "workspace_discover", "workspace_export", "context_get", "run_items", "artifacts", "handoffs", "dag", "blockers", "resource_audit", "experiment_environment"})
    MUTATING_ACTIONS: ClassVar[frozenset[str]] = frozenset({
        "workspace_register", "run_create", "run_start", "run_pause", "run_resume",
        "run_cancel", "run_freeze", "run_stage_complete", "work_item_retry", "approval_request", "workspace_rebind", "workspace_import", "capsule_refresh", "context_compile", "worker_start", "experiment_record", "learning_create", "learning_approve", "learning_materialize",
    })
    CACHEABLE_READ_ACTIONS: ClassVar[frozenset[str]] = frozenset({"health", "events"})
    MAX_CONTEXT_ARTIFACTS: ClassVar[int] = CONTEXT_ARTIFACT_LIMIT

    def activate_daemon(self, instance_id: str, epoch: str, *, artifact_store: Any = None) -> int:
        if self.control_plane_store is None or not hasattr(self.control_plane_store, "activate_daemon"):
            return 0
        token = self.control_plane_store.activate_daemon(instance_id, epoch)  # type: ignore[attr-defined]
        self.fencing_token = token
        self.coordinator = Coordinator(
            self.control_plane_store,
            Scheduler(self.control_plane_store),
            fencing_token=token,
            daemon_epoch=epoch,
            artifact_store=artifact_store,
            max_provider_runtime_seconds=float(getattr(self, "provider_max_runtime_seconds", 3600.0)),
        )
        self.artifact_store = artifact_store
        return token

    @classmethod
    def in_memory(cls, scripts_dir: str | Path) -> ControlService:
        return cls.from_store(InMemoryStore(), scripts_dir)

    @classmethod
    def sqlite(cls, db_path: str | Path, scripts_dir: str | Path, *, discovery_options: dict[str, Any] | None = None) -> ControlService:
        store = SQLiteStore(db_path)
        control_plane_store: SQLiteControlPlaneStore | None = None
        try:
            store.initialize()
            control_plane_store = SQLiteControlPlaneStore(db_path)
            control_plane_store.initialize()
        except BaseException:
            if control_plane_store is not None:
                control_plane_store.close()
            store.close()
            raise
        return cls.from_store(store, scripts_dir, control_plane_store=control_plane_store, discovery_options=discovery_options)

    @classmethod
    def from_store(
        cls,
        store: Any,
        scripts_dir: str | Path,
        *,
        control_plane_store: ControlPlaneStore | None = None,
        discovery_options: dict[str, Any] | None = None,
    ) -> ControlService:
        feishu = MemoryFeishuClient()
        orchestrator = AgentOrchestrator(
            store=store,
            feishu=feishu,
            runner_protocol=RemoteRunnerProtocol(scripts_dir),
            planner=PlannerAgentStub(),
            tester=TesterAgentStub(),
            reviewer=ReviewerAgentStub(),
        )
        return cls(
            orchestrator=orchestrator,
            feishu=feishu,
            control_plane_store=control_plane_store,
            discovery_options=dict(discovery_options or {}),
        )

    def execute_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise CommandError("command payload must be a JSON object")
        action = str(payload.get("action", "")).strip()
        if not action:
            raise CommandError("action is required")
        store = self.control_plane_store
        if store is None:
            raise CommandError("control-plane commands require SQLite daemon mode")
        if action not in self.READ_ACTIONS and action not in self.MUTATING_ACTIONS:
            raise UnsupportedCommand(f"unsupported command: {action}")
        command_id = str(payload.get("command_id", ""))
        if action in self.MUTATING_ACTIONS and not command_id:
            raise CommandIdRequired("command_id is required for mutating commands")
        if command_id and (action in self.MUTATING_ACTIONS or action in self.CACHEABLE_READ_ACTIONS):
            digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            if action == "worker_start":
                intent = {
                    "action": action,
                    "run_id": str(self._required(payload, "run_id")),
                    "work_item_id": str(self._required(payload, "work_item_id")),
                    "provider": str(payload.get("provider", "codex-app-server")),
                    "fencing_token": self.fencing_token,
                }
                try:
                    return store.execute_staged_idempotent_value(  # type: ignore[attr-defined]
                        command_id,
                        digest,
                        intent,
                        lambda: self._execute_command_once(payload),
                    )
                except ProviderStartFailure as exc:
                    if exc.confirmed:
                        store.fail_staged_idempotent_value(  # type: ignore[attr-defined]
                            command_id, digest,
                        )
                    raise
                except IdempotentCommandInProgress as pending:
                    return self._recover_worker_start_command(
                        command_id, digest, pending.intent, payload
                    )
            return store.execute_idempotent_value(command_id, digest, lambda: self._execute_command_once(payload))  # type: ignore[attr-defined]
        return self._execute_command_once(payload)

    def _recover_worker_start_command(
        self,
        command_id: str,
        payload_digest: str,
        intent: Mapping[str, Any],
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Finalize a pending start only from an already-owned provider handle."""

        store = self.control_plane_store
        coordinator = self.coordinator
        if store is None or coordinator is None:
            raise StateConflict("worker_start command is pending daemon recovery")
        if str(intent.get("action")) != "worker_start":
            raise StateConflict("pending command is not a worker_start intent")
        run_id = str(intent.get("run_id") or "")
        work_item_id = str(intent.get("work_item_id") or "")
        if not run_id or not work_item_id:
            raise StateConflict("worker_start intent is incomplete")
        item = store.get(WorkItem, work_item_id)
        if item.run_id != run_id:
            raise StateConflict("worker_start intent no longer matches its run")
        cleanup_status = coordinator.reconcile_provider_start_cleanup(work_item_id)
        if cleanup_status is ProviderStartRecoveryStatus.CLEANUP_PENDING:
            raise StateConflict("worker_start command awaits provider cleanup")
        if cleanup_status is ProviderStartRecoveryStatus.CLEANED:
            return self._retry_staged_worker_start_after_cleanup(
                command_id, payload_digest, work_item_id, payload,
            )
        lease = store.active_lease(work_item_id)  # type: ignore[attr-defined]
        if lease is None:
            raise StateConflict("worker_start command awaits lease reconciliation")
        attempt = store.get(Attempt, lease.attempt_id)
        handle = coordinator.active_provider_handle(attempt.attempt_id)
        if attempt.status is not AttemptStatus.RUNNING:
            raise StateConflict("worker_start command awaits attempt reconciliation")
        if handle is None:
            raise StateConflict("worker_start command awaits provider reconciliation")
        identities = store.query(  # type: ignore[attr-defined]
            ProviderExecutionIdentity, filters={"attempt_id": attempt.attempt_id}
        )
        identity = next(
            (
                candidate
                for candidate in identities
                if candidate.provider_state in {"running", "started"}
                and candidate.fencing_token == self.fencing_token
            ),
            None,
        )
        if (
            identity is None
            or identity.provider_name != handle.provider_name
            or identity.opaque_id != handle.opaque_id
            or handle.fencing_token != self.fencing_token
        ):
            raise StateConflict("worker_start provider ownership is not durable")
        checkouts = store.query(Checkout, filters={"work_item_id": work_item_id})  # type: ignore[attr-defined]
        checkout_root = str(identity.metadata.get("checkout_root") or "")
        checkout = next(
            (
                candidate
                for candidate in reversed(checkouts)
                if not checkout_root or candidate.absolute_path == checkout_root
            ),
            None,
        )
        if checkout is None:
            raise StateConflict("worker_start command awaits checkout reconciliation")
        result = self._worker_start_result(attempt, lease, checkout, handle)
        return store.complete_staged_idempotent_value(  # type: ignore[attr-defined]
            command_id, payload_digest, result
        )

    @staticmethod
    def _plain_json(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): ControlService._plain_json(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [ControlService._plain_json(item) for item in value]
        return value

    def _worker_start_result(
        self, attempt: Attempt, lease: Any, checkout: Checkout, handle: Any
    ) -> dict[str, Any]:
        return {
            "attempt": attempt.to_dict(),
            "lease": lease.to_dict(),
            "checkout": checkout.to_dict(),
            "provider": {
                "attempt_id": handle.attempt_id,
                "provider_name": handle.provider_name,
                "opaque_id": handle.opaque_id,
                "fencing_token": handle.fencing_token,
                "metadata": self._plain_json(handle.metadata),
            },
        }

    def _cleanup_failed_worker_checkout(
        self, work_item_id: str, payload: Mapping[str, Any]
    ) -> bool:
        """Release every non-terminal checkout before retrying a failed start."""

        store = self.control_plane_store
        manager = self.checkout_manager
        if store is None or manager is None:
            return False
        source_path = str(payload.get("source_path") or "")
        if not source_path:
            return False
        checkouts = store.query(Checkout, filters={"work_item_id": work_item_id})  # type: ignore[attr-defined]
        for checkout in reversed(checkouts):
            if checkout.is_terminal:
                continue
            try:
                current = manager.release(checkout)
                manager.cleanup(current, source_path=source_path)
            except Exception:
                return False
        return True

    def _retry_staged_worker_start_after_cleanup(
        self,
        command_id: str,
        payload_digest: str,
        work_item_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        store = self.control_plane_store
        if store is None:
            raise StateConflict("worker_start command is pending daemon recovery")
        if not self._cleanup_failed_worker_checkout(work_item_id, payload):
            raise StateConflict("worker_start command awaits checkout cleanup")
        store.fail_staged_idempotent_value(command_id, payload_digest)  # type: ignore[attr-defined]
        return self.execute_command(dict(payload))

    @staticmethod
    def _required(payload: Mapping[str, Any], key: str) -> Any:
        if key not in payload or payload[key] is None or (isinstance(payload[key], str) and not payload[key].strip()):
            raise CommandError(f"missing field: {key}")
        return payload[key]

    @staticmethod
    def _reject_server_owned_fields(value: Mapping[str, Any], fields: set[str], entity: str) -> None:
        present = sorted(field for field in fields if field in value)
        if present:
            raise CommandError(f"{entity} contains server-owned fields: {', '.join(present)}")

    def _check_revision(self, entity_type: type[Any], entity_id: str, expected: Any) -> Any:
        try:
            expected_revision = int(expected)
        except (TypeError, ValueError) as exc:
            raise CommandError("revision must be a non-negative integer") from exc
        if expected_revision < 0:
            raise CommandError("revision must be a non-negative integer")
        try:
            current = self.control_plane_store.get(entity_type, entity_id)  # type: ignore[union-attr]
        except KeyError as exc:
            raise CommandNotFound(str(exc)) from exc
        if int(getattr(current, "revision", -1)) != expected_revision:
            raise RevisionConflict(
                f"{entity_type.__name__} revision is {getattr(current, 'revision', None)}, expected {expected_revision}"
            )
        return current

    @staticmethod
    def _require_status(snapshot: Any, expected: str, action: str) -> None:
        actual = getattr(getattr(snapshot, "status", None), "value", getattr(snapshot, "status", None))
        if actual != expected:
            raise StateConflict(f"{action} requires status {expected}, current status is {actual}")

    @staticmethod
    def _page(payload: Mapping[str, Any], *, action: str, items: list[Any], key: str, scope: Mapping[str, Any] | None = None) -> dict[str, Any]:
        def value(item: Any) -> Any:
            return item.get(key) if isinstance(item, Mapping) else getattr(item, key)

        def serialize(item: Any) -> Any:
            return dict(item) if isinstance(item, Mapping) else item.to_dict()

        try:
            page_size = int(payload.get("page_size", 50))
        except (TypeError, ValueError) as exc:
            raise CommandError("page_size must be a positive integer") from exc
        if page_size <= 0 or page_size > 200:
            raise CommandError("page_size must be between 1 and 200")
        expected_scope = {"action": action, **dict(scope or {})}
        cursor = payload.get("cursor")
        start = 0
        if cursor:
            if not isinstance(cursor, str):
                raise CommandError("invalid cursor")
            try:
                padded = cursor + "=" * (-len(cursor) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            except (ValueError, UnicodeError, json.JSONDecodeError, binascii.Error) as exc:
                raise CommandError("invalid cursor") from exc
            if not isinstance(decoded, dict) or decoded.get("scope") != expected_scope or not isinstance(decoded.get("after"), str) or not isinstance(decoded.get("issued_at"), int) or time.time() - decoded["issued_at"] > 900:
                raise CommandError("invalid cursor")
            identifiers = [str(value(item)) for item in items]
            if decoded["after"] not in identifiers:
                raise CommandError("invalid cursor")
            start = identifiers.index(decoded["after"]) + 1
        selected = items[start:start + page_size]
        next_cursor = None
        if start + page_size < len(items) and selected:
            encoded = {"scope": expected_scope, "after": str(value(selected[-1])), "issued_at": int(time.time())}
            next_cursor = base64.urlsafe_b64encode(json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        return {"items": [serialize(item) for item in selected], "next_cursor": next_cursor}

    @staticmethod
    def _page_cursor(payload: Mapping[str, Any], *, action: str, scope: Mapping[str, Any] | None = None) -> tuple[int, str | None]:
        try:
            page_size = int(payload.get("page_size", 50))
        except (TypeError, ValueError) as exc:
            raise CommandError("page_size must be a positive integer") from exc
        if page_size <= 0 or page_size > 200:
            raise CommandError("page_size must be between 1 and 200")
        cursor = payload.get("cursor")
        if cursor is None:
            return page_size, None
        if not isinstance(cursor, str) or not cursor:
            raise CommandError("invalid cursor")
        try:
            padded = cursor + "=" * (-len(cursor) % 4)
            decoded = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        except (ValueError, UnicodeError, json.JSONDecodeError, binascii.Error) as exc:
            raise CommandError("invalid cursor") from exc
        expected_scope = {"action": action, **dict(scope or {})}
        if not isinstance(decoded, dict) or decoded.get("scope") != expected_scope or not isinstance(decoded.get("after"), str) or not isinstance(decoded.get("issued_at"), int) or time.time() - decoded["issued_at"] > 900:
            raise CommandError("invalid cursor")
        return page_size, decoded["after"]

    @staticmethod
    def _next_page_cursor(*, action: str, scope: Mapping[str, Any] | None, after: str | None, has_more: bool) -> str | None:
        if not has_more or after is None:
            return None
        encoded = {"scope": {"action": action, **dict(scope or {})}, "after": after, "issued_at": int(time.time())}
        return base64.urlsafe_b64encode(json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")

    def _execute_command_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action", "")).strip()
        store = self.control_plane_store
        if action == "health":
            return self.health()
        if action == "capabilities":
            return self.capabilities()
        if action == "events":
            page_size, after = self._page_cursor(payload, action=action, scope={})
            try:
                events = store.events_page(page_size=page_size, after_event_id=after)  # type: ignore[attr-defined]
            except KeyError as exc:
                raise CommandError("invalid cursor") from exc
            selected = events[:page_size]
            next_cursor = self._next_page_cursor(action=action, scope={}, after=selected[-1].event_id if selected else None, has_more=len(events) > page_size)
            return {"events": [event.to_dict() for event in selected], "next_cursor": next_cursor}
        if action == "run_items":
            run_id = str(self._required(payload, "run_id"))
            try:
                store.get(Run, run_id)
            except KeyError as exc:
                raise CommandNotFound(str(exc)) from exc
            scope = {"run_id": run_id}
            page_size, after = self._page_cursor(
                payload, action=action, scope=scope
            )
            if after is not None:
                try:
                    anchor = store.get(WorkItem, after)
                except KeyError as exc:
                    raise CommandError("invalid cursor") from exc
                if anchor.run_id != run_id:
                    raise CommandError("invalid cursor")
            items = store.query_page(  # type: ignore[attr-defined]
                WorkItem,
                page_size=page_size,
                after_entity_id=after,
                filters={"run_id": run_id},
            )
            selected = items[:page_size]
            return {
                "items": [item.to_dict() for item in selected],
                "next_cursor": self._next_page_cursor(
                    action=action,
                    scope=scope,
                    after=selected[-1].work_item_id if selected else None,
                    has_more=len(items) > page_size,
                ),
            }
        if action in {"dag", "blockers"}:
            run_id = str(self._required(payload, "run_id"))
            try:
                store.get(Run, run_id)
            except KeyError as exc:
                raise CommandNotFound(str(exc)) from exc
            items = store.query(WorkItem, filters={"run_id": run_id})
            item_by_id = {item.work_item_id: item for item in items}
            nodes = []
            for item in items:
                dependencies = []
                for dependency_id in item.dependencies:
                    dependency = item_by_id.get(dependency_id)
                    if dependency is None:
                        raise StateConflict(f"work item dependency is outside run: {dependency_id}")
                    dependencies.append({"work_item_id": dependency_id, "status": dependency.status.value})
                node = {"work_item_id": item.work_item_id, "title": item.title, "status": item.status.value, "dependencies": dependencies}
                if action == "dag" or item.status in {WorkItemStatus.BLOCKED, WorkItemStatus.PENDING, WorkItemStatus.RETRYABLE}:
                    nodes.append(node)
            page = self._page(payload, action=action, items=nodes, key="work_item_id", scope={"run_id": run_id})
            return {action: page["items"], "next_cursor": page["next_cursor"]}
        if action == "artifacts":
            from agent_dev_platform.control_plane.models import Artifact
            page_size, after = self._page_cursor(payload, action=action, scope={})
            artifacts = store.query_page(Artifact, page_size=page_size, after_entity_id=after)  # type: ignore[attr-defined]
            selected = artifacts[:page_size]
            next_cursor = self._next_page_cursor(action=action, scope={}, after=selected[-1].artifact_id if selected else None, has_more=len(artifacts) > page_size)
            return {"artifacts": [artifact.to_dict() for artifact in selected], "next_cursor": next_cursor}
        if action == "resource_audit":
            from agent_dev_platform.workspace.audit import audit_resources
            from agent_dev_platform.config import load_settings
            settings = load_settings()
            artifact_store = self.artifact_store
            if artifact_store is None:
                from agent_dev_platform.workspace.artifacts import ArtifactStore
                artifact_store = ArtifactStore(settings.artifact_root, store, strict_local=False)
            checkout_root = getattr(self.checkout_manager, "checkout_root", settings.checkout_root)
            return audit_resources(store=store, artifact_store=artifact_store, checkout_root=checkout_root)
        if action == "handoffs":
            attempt_id = payload.get("attempt_id")
            if attempt_id:
                try:
                    store.get(Attempt, str(attempt_id))
                except KeyError as exc:
                    raise CommandNotFound(str(exc)) from exc
            filters = {"attempt_id": str(attempt_id)} if attempt_id else {}
            scope = {"attempt_id": str(attempt_id) if attempt_id else None}
            page_size, after = self._page_cursor(
                payload, action=action, scope=scope
            )
            if after is not None:
                try:
                    anchor = store.get(Handoff, after)
                except KeyError as exc:
                    raise CommandError("invalid cursor") from exc
                if attempt_id and anchor.attempt_id != str(attempt_id):
                    raise CommandError("invalid cursor")
            handoffs = store.query_page(  # type: ignore[attr-defined]
                Handoff,
                page_size=page_size,
                after_entity_id=after,
                filters=filters,
            )
            selected = handoffs[:page_size]
            return {
                "handoffs": [handoff.to_dict() for handoff in selected],
                "next_cursor": self._next_page_cursor(
                    action=action,
                    scope=scope,
                    after=selected[-1].handoff_id if selected else None,
                    has_more=len(handoffs) > page_size,
                ),
            }
        if action == "run_status":
            run_id = str(self._required(payload, "run_id"))
            try:
                return store.get(Run, run_id).to_dict()
            except KeyError as exc:
                raise CommandNotFound(str(exc)) from exc
        if action == "workspace_discover":
            result = WorkspaceDiscovery(str(self._required(payload, "root")), **(self.discovery_options or {})).discover()
            return {
                "root": result.root,
                "repositories": [item.__dict__ for item in result.repositories],
                "projects": [item.__dict__ for item in result.projects],
                "documents": [item.__dict__ for item in result.documents],
                "diagnostics": list(result.diagnostics),
            }
        if action == "workspace_register":
            workspace_id = payload.get("workspace_id")
            if workspace_id is not None:
                try:
                    existing = store.get(Workspace, str(workspace_id))
                except KeyError:
                    existing = None
                if existing is not None:
                    if "workspace_revision" not in payload:
                        raise CommandError("workspace_revision is required for an existing workspace")
                    self._check_revision(Workspace, str(workspace_id), payload["workspace_revision"])
            result = WorkspaceDiscovery(str(self._required(payload, "root")), **(self.discovery_options or {})).discover()
            registered = WorkspaceRegistry(store).register(result, workspace_id=payload.get("workspace_id"), name=payload.get("name"))
            return {"workspace": registered.workspace.to_dict(), "repositories": [item.to_dict() for item in registered.repositories], "projects": [item.to_dict() for item in registered.projects], "bindings": [item.to_dict() for item in registered.bindings]}
        if action == "workspace_export":
            package = WorkspaceRegistry(store).export_workspace(str(self._required(payload, "workspace_id")))
            return {"package": package}
        if action == "workspace_import":
            package = self._required(payload, "package")
            if not isinstance(package, Mapping):
                raise CommandError("package must be an object")
            registry = WorkspaceRegistry(store)
            imported = registry.import_workspace(package)
            raw_paths = payload.get("repository_paths") or {}
            if not isinstance(raw_paths, Mapping):
                raise CommandError("repository_paths must be an object")
            if raw_paths:
                workspace_knowledge_root = payload.get("workspace_knowledge_root")
                if (
                    workspace_knowledge_root is not None
                    and (
                        not isinstance(workspace_knowledge_root, str)
                        or not workspace_knowledge_root.strip()
                    )
                ):
                    raise CommandError("workspace_knowledge_root must be a path string")
                registered = registry.rebind_imported(
                    imported,
                    {str(k): str(v) for k, v in raw_paths.items()},
                    workspace_knowledge_root=workspace_knowledge_root,
                )
                bindings = [item.to_dict() for item in registered.bindings]
                workspace = registered.workspace
                repositories = registered.repositories
                projects = registered.projects
            else:
                if payload.get("workspace_knowledge_root") is not None:
                    raise CommandError(
                        "workspace_knowledge_root requires repository_paths"
                    )
                bindings = []
                workspace = imported.workspace
                repositories = imported.repositories
                projects = imported.projects
            return {"workspace": workspace.to_dict(), "repositories": [item.to_dict() for item in repositories], "projects": [item.to_dict() for item in projects], "bindings": bindings, "rebind_required": not bool(raw_paths)}
        if action == "workspace_rebind":
            binding_id = str(self._required(payload, "binding_id"))
            if "revision" not in payload:
                raise CommandError("revision is required")
            try:
                binding = store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["ProjectBinding"]).ProjectBinding, binding_id)
            except KeyError as exc:
                raise CommandNotFound(str(exc)) from exc
            if binding.revision != int(payload["revision"]):
                raise RevisionConflict(f"ProjectBinding revision is {binding.revision}, expected {payload['revision']}")
            updated = WorkspaceRegistry(store).rebind(binding, str(self._required(payload, "repository_path")))
            return updated.to_dict()
        if action == "capsule_refresh":
            from agent_dev_platform.workspace.context import ProjectCapsule
            discovery = WorkspaceDiscovery(str(self._required(payload, "root")), **(self.discovery_options or {})).discover()
            project_id = str(self._required(payload, "project_id"))
            project = store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Project"]).Project, project_id)
            discovered = next((item for item in discovery.projects if item.relative_path == project.relative_root), None)
            if discovered is None:
                raise CommandNotFound(f"project not found in discovery: {project_id}")
            repository = next(item for item in discovery.repositories if item.relative_path == discovered.repository_path)
            capsule = ProjectCapsule.refresh(project_id=project_id, repository_id=project.repository_id, repository_root=repository.absolute_path, relative_root=project.relative_root, documents=discovery.documents, repository_path=discovered.repository_path, manifest_kind=discovered.manifest_kind, manifest_path=discovered.manifest_path, manifest_hash=discovered.manifest_hash, manifest_revision=discovered.manifest_revision)
            snapshot = ProjectCapsuleSnapshot(
                project_id=capsule.project_id,
                repository_id=capsule.repository_id,
                revision=capsule.revision,
                digest=capsule.digest,
                payload=capsule.to_portable(),
                capsule_id=f"capsule_{capsule.project_id}_{capsule.revision}_{capsule.digest[:12]}",
            )
            try:
                persisted = store.get(ProjectCapsuleSnapshot, snapshot.capsule_id)
            except KeyError:
                persisted = store.save(snapshot)
            return {"capsule": persisted.to_dict(), "portable": capsule.to_portable()}
        if action == "context_compile":
            return self._compile_context(payload)
        if action == "context_get":
            return self._get_context(payload)
        if action == "worker_start":
            return self._start_worker(payload)
        if action == "experiment_environment":
            from agent_dev_platform.execution.experiments import (
                ExperimentValidationError,
                collect_benchmark_environment,
            )
            if "command" in payload:
                raise CommandError(
                    "free-form command is not supported; use a toolchain identifier"
                )
            toolchain = payload.get("toolchain")
            if toolchain is not None and not isinstance(toolchain, str):
                raise CommandError("toolchain must be a string identifier")
            try:
                return collect_benchmark_environment(
                    toolchain=toolchain,
                    dependency_lock_digest=str(
                        payload.get("dependency_lock_digest", "unknown")
                    ),
                )
            except ExperimentValidationError as exc:
                raise CommandError(str(exc)) from exc
        if action == "experiment_record":
            from agent_dev_platform.execution.experiments import ExperimentRegistry
            from agent_dev_platform.control_plane.models import CrossProjectExperiment, ExperimentMetric, ExperimentProvenance
            raw_projects = payload.get("projects")
            if not isinstance(raw_projects, list):
                raise CommandError("projects must be an array")
            projects = []
            for raw in raw_projects:
                if not isinstance(raw, Mapping):
                    raise CommandError("experiment project must be an object")
                provenance = raw.get("provenance")
                projects.append(ExperimentMetric(project_id=str(raw["project_id"]), repository_id=str(raw["repository_id"]), integrated_sha=str(raw["integrated_sha"]), metrics=dict(raw["metrics"]), artifact_ids=tuple(raw.get("artifact_ids", ())), provenance=ExperimentProvenance(**dict(provenance)) if isinstance(provenance, Mapping) else None))
            return ExperimentRegistry(store).record(CrossProjectExperiment(name=str(payload["name"]), environment=dict(payload.get("environment") or {}), projects=tuple(projects))).to_dict()
        if action in {"learning_create", "learning_approve", "learning_materialize"}:
            from agent_dev_platform.execution.learning import LearningProposalService
            from agent_dev_platform.control_plane.models import LearningProposal
            service = LearningProposalService(store)
            if action == "learning_create":
                return service.create(LearningProposal(title=str(payload["title"]), content=str(payload["content"]), owner_scope=str(payload["owner_scope"]), owner_id=str(payload["owner_id"]), source_ids=tuple(payload.get("source_ids", ())), target_path=payload.get("target_path"))).to_dict()
            if action == "learning_approve":
                return service.approve(str(payload["proposal_id"]), work_item_id=str(payload["work_item_id"])).to_dict()
            return service.materialize(str(payload["proposal_id"]), target_scope=str(payload["target_scope"]), work_item_id=str(payload["work_item_id"])).to_dict()
        if action == "run_create":
            if self.coordinator is None:
                raise ValueError("daemon fencing is not active")
            run_id = str(payload.get("run_id") or "")
            workspace_id = str(self._required(payload, "workspace_id"))
            try:
                store.get(Workspace, workspace_id)
            except KeyError as exc:
                raise CommandNotFound(str(exc)) from exc
            run = Run(workspace_id=workspace_id, title=str(self._required(payload, "title")), **({"run_id": run_id} if run_id else {}))
            raw_contracts = payload.get("contracts", ())
            raw_items = payload.get("items", ())
            if not isinstance(raw_contracts, (list, tuple)) or not isinstance(raw_items, (list, tuple)):
                raise CommandError("contracts and items must be arrays")
            contracts_list: list[TaskContract] = []
            for raw_contract in raw_contracts:
                if not isinstance(raw_contract, Mapping):
                    raise CommandError("each contract must be an object")
                self._reject_server_owned_fields(raw_contract, {"revision", "created_at"}, "task contract")
                contracts_list.append(TaskContract(**dict(raw_contract)))
            items_list: list[WorkItem] = []
            for raw_item in raw_items:
                if not isinstance(raw_item, Mapping):
                    raise CommandError("each work item must be an object")
                self._reject_server_owned_fields(raw_item, {"status", "revision", "created_at", "updated_at", "run_id"}, "work item")
                items_list.append(WorkItem(**dict(raw_item)))
            contracts = tuple(contracts_list)
            items = tuple(items_list)
            created = self.coordinator.create_run(run, contracts, items)
            return created.to_dict()
        if action in {"run_freeze", "run_start", "run_pause", "run_resume", "run_cancel"}:
            if self.coordinator is None:
                raise ValueError("daemon fencing is not active")
            run_id = str(payload["run_id"])
            current = self._check_revision(Run, run_id, payload.get("revision"))
            required = {"run_start": "ready", "run_pause": "running", "run_resume": "paused"}.get(action)
            if required:
                self._require_status(current, required, action)
            elif action == "run_cancel" and getattr(current, "is_terminal", False):
                raise StateConflict(f"{action} cannot target a terminal run")
            method = {"run_freeze": "freeze_run", "run_start": "start_run", "run_pause": "pause", "run_resume": "resume", "run_cancel": "cancel"}[action]
            return getattr(self.coordinator, method)(run_id).to_dict()
        if action == "run_stage_complete":
            if self.coordinator is None:
                raise ValueError("daemon fencing is not active")
            run_id = str(self._required(payload, "run_id"))
            current = self._check_revision(Run, run_id, payload.get("revision"))
            return self.coordinator.complete_workflow_stage(run_id, str(self._required(payload, "stage"))).to_dict()
        if action == "work_item_retry":
            if self.coordinator is None:
                raise ValueError("daemon fencing is not active")
            work_item_id = str(self._required(payload, "work_item_id"))
            current = self._check_revision(WorkItem, work_item_id, payload.get("revision"))
            self._require_status(current, "retryable", action)
            return self.coordinator.retry(work_item_id).to_dict()
        if action == "approval_request":
            from agent_dev_platform.control_plane.models import ApprovalRequest
            request = ApprovalRequest(
                principal=str(self._required(payload, "principal")), action=str(self._required(payload, "approval_action")),
                resource=str(self._required(payload, "resource")), task_contract_revision=int(self._required(payload, "task_contract_revision")),
                repository_id=str(self._required(payload, "repository_id")), base_sha=str(self._required(payload, "base_sha")),
                patch_hash=payload.get("patch_hash"), integration_tree_hash=payload.get("integration_tree_hash"),
                verification_evidence_digest=str(self._required(payload, "verification_evidence_digest")),
                parameters=dict(payload.get("parameters") or {}), scope=tuple(payload.get("scope") or ()),
            )
            return ApprovalService(store, trusted_operators=set(self.trusted_operators)).create_request(request).to_dict()
        if action == "approval_issue":
            # Grant issuance is deliberately not available through the
            # bearer-token HTTP/MCP command surface.  The CLI uses the local
            # trusted confirmation path below, preventing a copied token from
            # being equivalent to operator confirmation.
            raise UnsupportedCommand("approval_issue requires the trusted local CLI path")
        raise UnsupportedCommand(f"unsupported command: {action}")

    @staticmethod
    def _context_bundle_from_payload(raw: Mapping[str, Any]) -> ContextBundle:
        def timestamp(value: Mapping[str, Any]) -> dict[str, Any]:
            copied = dict(value)
            if isinstance(copied.get("created_at"), str):
                copied["created_at"] = datetime.fromisoformat(copied["created_at"])
            if isinstance(copied.get("updated_at"), str):
                copied["updated_at"] = datetime.fromisoformat(copied["updated_at"])
            return copied
        def artifact(value: Mapping[str, Any]) -> Artifact:
            return Artifact(**timestamp(value))
        def source(value: Mapping[str, Any]) -> ContextSource:
            return ContextSource(**dict(value))
        manifest_raw = raw.get("instruction_manifest")
        manifest = InstructionManifest(**timestamp(manifest_raw)) if isinstance(manifest_raw, Mapping) else None
        kwargs: dict[str, Any] = {}
        if raw.get("bundle_id"):
            kwargs["bundle_id"] = str(raw["bundle_id"])
        bundle = ContextBundle(
            sources=tuple(source(value) for value in raw.get("sources", ()) if isinstance(value, Mapping)),
            instruction_manifest=manifest,
            input_artifacts=tuple(artifact(value) for value in raw.get("input_artifacts", ()) if isinstance(value, Mapping)),
            revision=int(raw.get("revision", 1)),
            capsule_project_id=raw.get("capsule_project_id"),
            capsule_revision=raw.get("capsule_revision"),
            capsule_digest=raw.get("capsule_digest"), created_at=datetime.fromisoformat(raw["created_at"]) if isinstance(raw.get("created_at"), str) else datetime.now().astimezone(), **kwargs,
        )
        bundle.validate()
        return bundle

    def _load_canonical_context_bundle(
        self, payload: Mapping[str, Any], contract: TaskContract
    ) -> ContextBundle:
        """Load only a daemon-materialized context snapshot for execution.

        The command surface accepts an identity reference, never caller-owned
        ContextSource/InstructionManifest/Artifact content.  Those values are
        authoritative only after ContextCompiler has persisted the immutable
        bundle and its provenance records.
        """
        store = self.control_plane_store
        assert store is not None
        raw_id = payload.get("context_bundle_id")
        raw_legacy = payload.get("context_bundle")
        if isinstance(raw_legacy, Mapping) and any(
            key not in {"bundle_id", "revision"} for key in raw_legacy
        ):
            raise CommandError(
                "context_bundle content is not accepted; provide context_bundle_id and context_bundle_revision"
            )
        if raw_id is not None and raw_legacy is not None and not isinstance(raw_legacy, Mapping):
            raise CommandError("context_bundle must be an identity object when provided")
        if raw_id is None and isinstance(raw_legacy, Mapping):
            # A narrow compatibility form is safe: it carries identity only.
            raw_id = raw_legacy.get("bundle_id")
            if "revision" in raw_legacy and payload.get("context_bundle_revision") is None:
                payload = {**payload, "context_bundle_revision": raw_legacy.get("revision")}
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise CommandError("context_bundle_id is required; context_bundle content is not accepted")
        try:
            bundle = store.get(ContextBundle, raw_id)
        except KeyError as exc:
            raise CommandNotFound(f"ContextBundle not found: {raw_id}") from exc
        if "context_bundle_revision" not in payload:
            raise CommandError("context_bundle_revision is required")
        try:
            expected_revision = int(payload["context_bundle_revision"])
        except (TypeError, ValueError) as exc:
            raise CommandError("context_bundle_revision must be a positive integer") from exc
        if expected_revision <= 0 or bundle.revision != expected_revision:
            raise RevisionConflict(
                f"ContextBundle revision is {bundle.revision}, expected {expected_revision}"
            )
        if bundle.task_contract_id != contract.contract_id or bundle.task_contract_revision != contract.revision:
            raise StateConflict("context bundle is not bound to the current task contract revision")
        if bundle.capsule_project_id != contract.project_id:
            raise StateConflict("context bundle capsule is not bound to the current project")
        if not bundle.capsule_revision or not bundle.capsule_digest:
            raise StateConflict("context bundle capsule provenance is incomplete")
        capsules = store.query_page(  # type: ignore[attr-defined]
            ProjectCapsuleSnapshot,
            page_size=1,
            filters={
                "project_id": contract.project_id,
                "repository_id": contract.repository_id,
                "revision": bundle.capsule_revision,
                "digest": bundle.capsule_digest,
            },
        )
        if len(capsules) != 1:
            raise StateConflict("context bundle capsule snapshot is not persisted")
        try:
            persisted_manifest = store.get(InstructionManifest, bundle.instruction_manifest.manifest_id)
        except KeyError as exc:
            raise StateConflict("context bundle instruction manifest is not persisted") from exc
        if persisted_manifest != bundle.instruction_manifest:
            raise StateConflict("context bundle instruction manifest provenance drifted")
        if len(bundle.input_artifacts) > self.MAX_CONTEXT_ARTIFACTS:
            raise StateConflict("context bundle exceeds the artifact reference limit")
        for artifact in bundle.input_artifacts:
            try:
                persisted_artifact = store.get(Artifact, artifact.artifact_id)
            except KeyError as exc:
                raise StateConflict("context bundle artifact provenance is not persisted") from exc
            if persisted_artifact != artifact:
                raise StateConflict("context bundle artifact provenance drifted")
            self._validate_artifact_provenance(artifact, contract)
        bundle.validate()
        return bundle

    def _context_contract(
        self, payload: Mapping[str, Any]
    ) -> tuple[Run, WorkItem, TaskContract]:
        store = self.control_plane_store
        assert store is not None
        run_id = str(self._required(payload, "run_id"))
        work_item_id = str(self._required(payload, "work_item_id"))
        try:
            run = store.get(Run, run_id)
            item = store.get(WorkItem, work_item_id)
            contract = store.get(TaskContract, item.task_contract_id)
        except KeyError as exc:
            raise CommandNotFound(str(exc)) from exc
        if item.run_id != run.run_id:
            raise StateConflict("work item does not belong to run")
        bindings = store.query_page(  # type: ignore[attr-defined]
            ProjectBinding,
            page_size=1,
            filters={
                "workspace_id": run.workspace_id,
                "project_id": contract.project_id,
                "repository_id": contract.repository_id,
            },
        )
        if len(bindings) != 1:
            raise StateConflict(
                "task contract project is not uniquely bound to the run workspace"
            )
        return run, item, contract

    def _compile_context(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        from agent_dev_platform.workspace.context import ContextCompiler, ProjectCapsule

        store = self.control_plane_store
        assert store is not None
        self._reject_server_owned_fields(
            payload,
            {
                "global_policies",
                "workspace_contract",
                "repository_constraints",
                "capsule",
                "task_contract",
                "dependency_artifacts",
                "sources",
                "instruction_manifest",
            },
            "context compile",
        )
        run, _, contract = self._context_contract(payload)
        capsule_id = str(self._required(payload, "capsule_id"))
        try:
            snapshot = store.get(ProjectCapsuleSnapshot, capsule_id)
        except KeyError as exc:
            raise CommandNotFound(f"ProjectCapsuleSnapshot not found: {capsule_id}") from exc
        if "capsule_revision" not in payload:
            raise CommandError("capsule_revision is required")
        if str(payload["capsule_revision"]) != snapshot.revision:
            raise RevisionConflict(
                f"capsule_revision is {snapshot.revision}, expected {payload['capsule_revision']}"
            )
        if (
            snapshot.project_id != contract.project_id
            or snapshot.repository_id != contract.repository_id
        ):
            raise StateConflict("project capsule does not belong to the task contract")
        try:
            workspace = store.get(Workspace, run.workspace_id)
        except KeyError as exc:
            raise CommandNotFound(str(exc)) from exc
        artifacts = self._canonical_artifact_refs(
            payload.get("artifact_refs", ()), contract
        )
        try:
            capsule = ProjectCapsule.from_snapshot(snapshot)
            bundle = ContextCompiler(store).compile(
                project_id=contract.project_id,
                global_policies=(),
                workspace_contract={
                    "workspace_id": workspace.workspace_id,
                    "workspace_revision": workspace.revision,
                    "project_id": contract.project_id,
                    "repository_id": contract.repository_id,
                },
                repository_constraints={
                    "repository_id": contract.repository_id,
                    "allowed_write_scopes": contract.allowed_write_scopes,
                },
                capsule=capsule,
                task_contract=contract,
                dependency_artifacts=artifacts,
                capsule_snapshot=snapshot,
            )
        except ValueError as exc:
            raise StateConflict(f"canonical context inputs are invalid: {exc}") from exc
        return {
            "context_bundle": bundle.to_dict(),
            "reference": {"bundle_id": bundle.bundle_id, "revision": bundle.revision},
        }

    def _get_context(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        _, _, contract = self._context_contract(payload)
        bundle = self._load_canonical_context_bundle(payload, contract)
        return {
            "context_bundle": bundle.to_dict(),
            "reference": {"bundle_id": bundle.bundle_id, "revision": bundle.revision},
        }

    def _canonical_artifact_refs(
        self, raw_refs: Any, contract: TaskContract
    ) -> tuple[Artifact, ...]:
        store = self.control_plane_store
        assert store is not None
        if isinstance(raw_refs, (str, bytes)) or not isinstance(
            raw_refs, (tuple, list)
        ):
            raise CommandError("artifact_refs must be an array")
        if len(raw_refs) > self.MAX_CONTEXT_ARTIFACTS:
            raise CommandError(
                f"artifact_refs accepts at most {self.MAX_CONTEXT_ARTIFACTS} entries"
            )
        artifacts: list[Artifact] = []
        seen: set[str] = set()
        for raw_ref in raw_refs:
            if not isinstance(raw_ref, Mapping):
                raise CommandError("artifact reference must be an object")
            unexpected = set(raw_ref) - {"artifact_id", "hash"}
            if unexpected:
                raise CommandError(
                    "artifact reference accepts only artifact_id and hash"
                )
            artifact_id = str(self._required(raw_ref, "artifact_id"))
            expected_hash = str(self._required(raw_ref, "hash"))
            if artifact_id in seen:
                raise CommandError("artifact_refs contains a duplicate artifact_id")
            seen.add(artifact_id)
            try:
                artifact = store.get(Artifact, artifact_id)
            except KeyError as exc:
                raise CommandNotFound(f"Artifact not found: {artifact_id}") from exc
            if artifact.hash != expected_hash:
                raise RevisionConflict(
                    f"artifact hash is {artifact.hash}, expected {expected_hash}"
                )
            self._validate_artifact_provenance(artifact, contract)
            artifacts.append(artifact)
        return tuple(artifacts)

    def _validate_artifact_provenance(
        self, artifact: Artifact, contract: TaskContract
    ) -> None:
        store = self.control_plane_store
        assert store is not None
        if (
            contract.base_revision
            and artifact.base_sha
            and artifact.base_sha != contract.base_revision
        ):
            raise StateConflict("artifact base does not match task contract")
        repository_id = artifact.metadata.get("repository_id")
        if repository_id is not None and repository_id != contract.repository_id:
            raise StateConflict("artifact belongs to a different repository")
        dependency_id = artifact.metadata.get("dependency_id")
        if dependency_id is not None and dependency_id not in contract.dependencies:
            raise StateConflict("artifact dependency is not declared by task contract")
        if not artifact.producer_attempt_id:
            return
        try:
            attempt = store.get(Attempt, artifact.producer_attempt_id)
        except KeyError as exc:
            raise StateConflict("artifact producer attempt is not persisted") from exc
        if (
            attempt.status != AttemptStatus.OUTPUT_ACCEPTED
            or artifact not in attempt.output_artifacts
        ):
            raise StateConflict("artifact producer provenance is not accepted")

    def _start_worker(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self.coordinator is None or self.checkout_manager is None or self.provider_resolver is None:
            raise CommandError("worker execution is not configured on this daemon")
        run_id = str(self._required(payload, "run_id"))
        work_item_id = str(self._required(payload, "work_item_id"))
        provider_name = str(payload.get("provider", "codex-app-server"))
        source_path = str(self._required(payload, "source_path"))
        run = self.control_plane_store.get(Run, run_id)  # type: ignore[union-attr]
        if run.status.value != "running":
            raise StateConflict("worker_start requires a running run")
        item = self.control_plane_store.get(WorkItem, work_item_id)  # type: ignore[union-attr]
        if item.run_id != run_id:
            raise CommandError("work item does not belong to run")
        contract = self.control_plane_store.get(TaskContract, item.task_contract_id)  # type: ignore[union-attr]
        repository = self.control_plane_store.get(__import__("agent_dev_platform.control_plane.models", fromlist=["Repository"]).Repository, contract.repository_id)  # type: ignore[union-attr]
        bundle = self._load_canonical_context_bundle(payload, contract)
        try:
            materialized_base_sha = self.coordinator.materialized_base_sha(contract)
        except ValueError as exc:
            raise StateConflict(str(exc)) from exc
        if contract.base_source is not None:
            dependency_artifact = Artifact(
                kind="integration-base",
                hash=materialized_base_sha,
                uri=f"integration://{contract._base_source_dependency_id()}",
                base_sha=materialized_base_sha,
                metadata={
                    "dependency_id": contract._base_source_dependency_id(),
                    "repository_id": contract.repository_id,
                    "commit_sha": materialized_base_sha,
                },
            )
            derived_artifacts = tuple(bundle.input_artifacts) + (dependency_artifact,)
            derived_id = "bundle_" + hashlib.sha256(
                json.dumps(
                    {
                        "parent": bundle.bundle_id,
                        "artifacts": [artifact.to_dict() for artifact in derived_artifacts],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()[:16]
            bundle = replace(bundle, input_artifacts=derived_artifacts, bundle_id=derived_id, revision=1)
        leases = self.coordinator.claim(run_id, {work_item_id: bundle}, holder=f"daemon:{run_id}")
        if not leases:
            raise StateConflict("work item is not ready or is already leased")
        lease = leases[0]
        checkout = None
        try:
            checkout = self.checkout_manager.create(repository, source_path=source_path, project_id=contract.project_id, work_item_id=work_item_id, confirmed_base_sha=materialized_base_sha)
            checkout_root = checkout.absolute_path
            writable_roots = tuple(str(Path(checkout_root) / scope) for scope in contract.allowed_write_scopes)
            request = WorkerRequest(
                attempt_id=lease.attempt_id, work_item_id=work_item_id, base_sha=materialized_base_sha,
                context_bundle=bundle, output_schema=contract.output_contract if isinstance(contract.output_contract, Mapping) else {"format": str(contract.output_contract)},
                sandbox=WorkerSandbox(checkout_root=checkout_root, read_roots=(checkout_root,), writable_roots=writable_roots),
                instruction_manifest=bundle.instruction_manifest, fencing_token=self.fencing_token or 0,
            )
            provider = self.provider_resolver(provider_name)
            if provider is None:
                raise CommandError(f"provider is unavailable: {provider_name}")
            handle = self.coordinator.start_attempt_with_provider(lease.attempt_id, request, provider)
            return self._worker_start_result(
                self.control_plane_store.get(Attempt, lease.attempt_id),  # type: ignore[union-attr]
                lease,
                checkout,
                handle,
            )
        except Exception as exc:
            cleanup_confirmed = not isinstance(exc, ProviderStartFailure) or exc.confirmed
            if cleanup_confirmed:
                try:
                    self.coordinator.scheduler.expire_leases(
                        fencing_token=self.fencing_token or 0,
                        attempt_ids={lease.attempt_id}, force=True,
                    )
                except Exception:
                    pass
                if checkout is not None and self.checkout_manager is not None:
                    try:
                        released = self.checkout_manager.release(checkout)
                        self.checkout_manager.cleanup(released, source_path=source_path)
                    except Exception:
                        # The failed Checkout snapshot remains auditable; cleanup
                        # is retried by the normal maintenance/explicit cleanup
                        # path rather than masking the provider error.
                        pass
            raise

    def close(self) -> None:
        try:
            if self.coordinator is not None:
                self.coordinator.close()
            if self.control_plane_store is not None:
                close_control_plane = getattr(self.control_plane_store, "close", None)
                if close_control_plane is not None:
                    close_control_plane()
        finally:
            close_legacy = getattr(self.orchestrator.store, "close", None)
            if close_legacy is not None:
                close_legacy()

    def health(self) -> dict[str, Any]:
        return {"status": "ok", "component": "control-service"}

    def capabilities(self) -> dict[str, Any]:
        return {
            "schema_version": "control-plane-capabilities/v1",
            "actions": {
                **{action: {"read_only": True, "supports_cursor": action in {"events", "run_items", "artifacts", "handoffs", "dag", "blockers"}} for action in sorted(self.READ_ACTIONS)},
                **{action: {"read_only": False, "requires_command_id": True} for action in sorted(self.MUTATING_ACTIONS)},
            },
            "cursor": {"page_size_min": 1, "page_size_max": 200, "ttl_seconds": 900, "sort": "stable_entity_id"},
            "limits": {"context_artifact_refs_max": self.MAX_CONTEXT_ARTIFACTS},
            "authorization": {"loopback": True, "bearer_token": True, "mcp_grant_issuance": False},
        }

    def register_project(self, project: Project) -> dict[str, Any]:
        return self.orchestrator.register_project(project).to_dict()

    def create_project(self, payload: dict[str, Any]) -> dict[str, Any]:
        project = Project(
            project_id=payload["project_id"],
            name=payload["name"],
            repo_url=payload["repo_url"],
            default_branch=payload.get("default_branch", "main"),
        )
        return self.register_project(project)

    def create_task(self, payload: dict[str, Any]) -> dict[str, Any]:
        task = self.orchestrator.create_task(
            CreateTaskRequest(
                project_id=payload["project_id"],
                title=payload["title"],
                description=payload["description"],
                requester_id=payload["requester_id"],
                chat_id=payload["chat_id"],
            )
        )
        return task.to_dict()

    def get_task(self, task_id: str) -> dict[str, Any]:
        return self.orchestrator.store.get_task(task_id).to_dict()

    def create_test_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        job = self.orchestrator.create_test_job(
            task_id=payload["task_id"],
            branch=payload["branch"],
            commit_sha=payload["commit_sha"],
        )
        return job.to_dict()

    def receive_test_callback(self, job_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        task = self.orchestrator.receive_test_result(
            result=TestResult(
                job_id=job_id,
                status=TestResultStatus(payload["status"]),
                summary=payload["summary"],
                junit_path=payload.get("junit_path"),
                report_path=payload.get("report_path"),
                log_path=payload.get("log_path"),
                failures=payload.get("failures", []),
            ),
            chat_id=payload["chat_id"],
        )
        return task.to_dict()

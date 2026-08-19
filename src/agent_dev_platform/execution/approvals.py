"""Digest-bound local approval service.

Approval is a domain authorization record, not a remote capability.  The
service deliberately exposes no push/PR/issue/merge implementation.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence

from agent_dev_platform.control_plane.models import ApprovalGrant, ApprovalRequest, utc_now
from agent_dev_platform.control_plane.sqlite_store import FencingConflict, SQLiteControlPlaneStore


class ApprovalDenied(PermissionError):
    """The requested action is not authorized by an exact active grant."""


class UnsupportedAction(NotImplementedError):
    """The first local release does not implement this external action."""


class ApprovalService:
    UNSUPPORTED = frozenset({"push", "pr", "issue", "merge"})

    def __init__(self, store: SQLiteControlPlaneStore, *, trusted_operators: set[str] | frozenset[str]) -> None:
        self.store = store
        self.trusted_operators = frozenset(trusted_operators)

    def create_request(self, request: ApprovalRequest) -> ApprovalRequest:
        self._ensure_supported_action(request.action)
        return self.store.save(request)

    def issue_grant(self, request_id: str, *, approved_by: str) -> ApprovalGrant:
        if approved_by not in self.trusted_operators:
            raise ApprovalDenied("only a trusted operator may issue an approval grant")
        request = self.store.get(ApprovalRequest, request_id)
        self._ensure_supported_action(request.action)
        if request.expires_at <= utc_now():
            raise ApprovalDenied("approval request is expired")
        grant = ApprovalGrant.from_request(request)
        from agent_dev_platform.control_plane.models import Event
        with self.store.transaction():
            self.store.save(grant)
            self.store.append_event(Event(kind="approval.grant_issued", entity_id=grant.grant_id, revision=grant.revision, payload={"request_id": request_id, "approved_by": approved_by}))
        return grant

    def authorize(
        self,
        grant_id: str,
        *,
        action: str,
        resource: str,
        digest: str,
        parameters: Mapping[str, Any],
        scope: Sequence[str],
        principal: str,
        task_contract_revision: int,
        repository_id: str,
        base_sha: str,
        verification_evidence_digest: str,
        now: datetime | None = None,
    ) -> bool:
        try:
            grant = self.store.get(ApprovalGrant, grant_id)
        except KeyError:
            return False
        try:
            return self._authorize_grant(
                grant,
                action=action,
                resource=resource,
                digest=digest,
                parameters=parameters,
                scope=scope,
                principal=principal,
                task_contract_revision=task_contract_revision,
                repository_id=repository_id,
                base_sha=base_sha,
                verification_evidence_digest=verification_evidence_digest,
                now=now,
            )
        except ValueError:
            return False

    @staticmethod
    def _authorize_grant(
        grant: ApprovalGrant,
        *,
        action: str,
        resource: str,
        digest: str,
        parameters: Mapping[str, Any],
        scope: Sequence[str],
        principal: str,
        task_contract_revision: int,
        repository_id: str,
        base_sha: str,
        verification_evidence_digest: str,
        now: datetime | None = None,
    ) -> bool:
        return grant.authorize(
            action=action,
            resource=resource,
            digest=digest,
            parameters=parameters,
            scope=scope,
            principal=principal,
            task_contract_revision=task_contract_revision,
            repository_id=repository_id,
            base_sha=base_sha,
            verification_evidence_digest=verification_evidence_digest,
            now=now or utc_now(),
        )

    def consume_authorized(self, grant_id: str, *, fencing_token: int, **kwargs: Any) -> ApprovalGrant:
        grant = self.store.get(ApprovalGrant, grant_id)
        try:
            authorized = self._authorize_grant(grant, **kwargs)
        except ValueError:
            authorized = False
        if not authorized:
            raise ApprovalDenied("approval grant does not exactly match the requested action")
        try:
            return self.store.consume_approval(grant, fencing_token=fencing_token)
        except (FencingConflict, ValueError) as exc:
            raise ApprovalDenied("approval grant was consumed, expired, or fenced") from exc

    def _ensure_supported_action(self, action: str) -> None:
        if action in self.UNSUPPORTED:
            raise UnsupportedAction(f"action is supported-but-not-implemented: {action}")


__all__ = ["ApprovalDenied", "ApprovalService", "UnsupportedAction"]

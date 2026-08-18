"""Canonical materialization of a TaskContract execution base."""

from __future__ import annotations

from typing import Any

from .models import IntegrationResult, IntegrationStatus, TaskContract


class MaterializedBaseResolutionError(ValueError):
    """A contract base could not be proven unique and committed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def resolve_materialized_base_sha(store: Any, contract: TaskContract) -> str:
    """Return the one committed SHA bound to *contract* and its repository."""

    if contract.base_revision:
        return contract.base_revision
    source = contract.base_source
    if isinstance(source, IntegrationResult):
        candidates = (source,) if source.repository_id == contract.repository_id else ()
    elif isinstance(source, str) and source.startswith("integration:"):
        dependency_id = source.removeprefix("integration:")
        candidates = tuple(
            result
            for result in store.query(
                IntegrationResult,
                filters={"repository_id": contract.repository_id},
            )
            if result.integration_result_id == dependency_id
            or result.source_contract_id == dependency_id
        )
    else:
        candidates = ()
    if not candidates:
        raise MaterializedBaseResolutionError(
            "missing_base",
            "contract has no integration base in its repository",
        )
    committed = tuple(
        result
        for result in candidates
        if result.status is IntegrationStatus.COMMITTED and result.commit_sha
    )
    if not committed:
        raise MaterializedBaseResolutionError(
            "base_not_committed",
            "dependency integration has no committed SHA",
        )
    if len(committed) != 1:
        raise MaterializedBaseResolutionError(
            "base_ambiguous",
            "dependency integration base is ambiguous",
        )
    return str(committed[0].commit_sha)


__all__ = [
    "MaterializedBaseResolutionError",
    "resolve_materialized_base_sha",
]

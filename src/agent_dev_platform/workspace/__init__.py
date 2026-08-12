"""Workspace discovery, registration and context compilation."""

from .context import ContextCompiler, ContextConflict, ProjectCapsule
from .discovery import (
    DiscoveredDocument,
    DiscoveredProject,
    DiscoveredRepository,
    DiscoveryResult,
    WorkspaceDiscovery,
)
from .registry import WorkspaceRegistry

__all__ = [
    "ContextCompiler",
    "ContextConflict",
    "DiscoveredDocument",
    "DiscoveredProject",
    "DiscoveredRepository",
    "DiscoveryResult",
    "ProjectCapsule",
    "WorkspaceDiscovery",
    "WorkspaceRegistry",
]

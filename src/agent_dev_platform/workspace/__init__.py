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
from .artifacts import ArtifactIntegrityError, ArtifactStore
from .git import (
    BaselineBlocked,
    CheckoutCleanupBlocked,
    CheckoutManager,
    GitAdapterError,
    GitOperationTimeout,
    GitRepositoryInspector,
    PathSafetyError,
    RepositoryState,
)
from .locks import FileLockTimeout, bounded_flock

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
    "ArtifactIntegrityError",
    "ArtifactStore",
    "BaselineBlocked",
    "CheckoutCleanupBlocked",
    "CheckoutManager",
    "GitAdapterError",
    "GitOperationTimeout",
    "GitRepositoryInspector",
    "PathSafetyError",
    "RepositoryState",
    "FileLockTimeout",
    "bounded_flock",
]

"""Release scope checks and release/worktree garbage collection."""

from .hosts.t3 import legacy_module
from .scope_guard import (
    CandidateAudit,
    CoverageConflict,
    PendingRelease,
    ReleaseApproval,
    ScopeDecision,
    check_release_scope,
)

_GC_EXPORTS = {
    "WorktreeReferences",
    "discover_active_processes",
    "discover_worktree_references",
    "gc_releases",
    "gc_worktrees",
    "read_launch_agent_paths",
    "run_gc",
}


def __getattr__(name: str):
    if name in _GC_EXPORTS:
        from . import gc

        return getattr(gc, name)
    try:
        return legacy_module(name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


__all__ = [
    "CandidateAudit",
    "CoverageConflict",
    "PendingRelease",
    "ReleaseApproval",
    "ScopeDecision",
    "WorktreeReferences",
    "check_release_scope",
    "discover_active_processes",
    "discover_worktree_references",
    "gc_releases",
    "gc_worktrees",
    "read_launch_agent_paths",
    "run_gc",
]

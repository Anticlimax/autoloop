"""Retain a conflicted candidate and bound a single resolution to Git's conflict paths."""

from pathlib import Path

from ..merge.worktree import WorktreeManager, _git
from ..review_policy._scope import out_of_scope


def changed_paths(repo, base, head):
    return tuple(filter(None, _git(
        repo, "diff", "--name-only", "--no-renames", "-z", base, head
    ).stdout.split("\0")))


def merge_conflicts(repo, baseline, head):
    merged = _git(repo, "merge-tree", "--write-tree", "--name-only", "-z", baseline, head, check=False)
    tree, *paths = merged.stdout.split("\0\0", 1)[0].split("\0")
    if merged.returncode != 1 or not 1 <= len(paths) <= 3:
        return None
    for path in paths:
        blob = _git(repo, "cat-file", "blob", f"{tree}:{path}", check=False)
        if blob.returncode or not all(marker in blob.stdout for marker in ("<<<<<<< ", "\n=======", "\n>>>>>>> ")):
            return None
    return {"tree": tree, "paths": paths}


def resolution_for(row, job, receipt):
    """Only resume the original clean task worktree, for a small text conflict."""
    path = job.get("worktree")
    if not path or not job.get("base") or not job["profile"].get("model"):
        return None
    repo, worktree = Path(row["repo_path"]), Path(path).resolve()
    manager = WorktreeManager(repo, default_branch=row["default_branch"])
    head, baseline = receipt["head"], receipt["baseline"]
    if worktree == manager.repo or not any(
        Path(item["worktree"]).resolve() == worktree and item.get("HEAD") == head
        and item.get("branch") not in manager.protected_refs and "prunable" not in item
        for item in manager._worktrees()
    ):
        return None
    if _git(worktree, "status", "--porcelain", "--untracked-files=all").stdout:
        return None
    if not (conflicts := merge_conflicts(repo, baseline, head)):
        return None
    paths = changed_paths(repo, job["base"], head)
    if out_of_scope(conflicts["paths"], paths):
        return None
    return {
        **receipt, **conflicts, "write_paths": paths, "original_conflict": receipt,
        "original_run": job.get("run"), "original_attempt": job.get("key"),
    }


def resolution_valid(repo, head, resolution):
    for parent in (resolution["head"], resolution["baseline"]):
        if _git(repo, "merge-base", "--is-ancestor", parent, head, check=False).returncode:
            return False
    if out_of_scope(changed_paths(repo, resolution["tree"], head), resolution["paths"]):
        return False
    for path in resolution["paths"]:
        blob = _git(repo, "cat-file", "blob", f"{head}:{path}", check=False)
        if blob.returncode or any(line.startswith(("<<<<<<< ", "=======", ">>>>>>> "))
                                  for line in blob.stdout.splitlines()):
            return False
    return True

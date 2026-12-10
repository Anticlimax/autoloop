"""Read the Git facts used to admit a dispatch while the ledger write lock is held."""

import os
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..planner.recon import git


class DispatchBlocked(RuntimeError):
    """Admission or recovery could not establish a safe dispatch."""

    def __init__(
        self,
        *args: object,
        reason: str = "dispatch_rejected",
        blockers: tuple[str, ...] = (),
    ):
        super().__init__(*args)
        self.reason = reason
        self.blockers = blockers


@dataclass(frozen=True, slots=True)
class ActiveWorktree:
    """An active checkout reported by an operator/host outside this ledger.

    An empty scope attests to a read-only assignment. None is an unknown scope.
    A ledger task ID, when available, correlates the observation to its slot.
    """

    path: Path
    write_scope: tuple[str, ...] | None = None
    task_id: str | None = None


def _path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or any(char in value for char in "*?[]\\:`\x00")
    ):
        raise DispatchBlocked(
            f"invalid repository-relative path: {value!r}", reason="parse_error"
        )
    return path


def read_paths(values: object) -> tuple[str, ...]:
    if not isinstance(values, list) or any(
        not isinstance(value, str) for value in values
    ):
        raise DispatchBlocked(
            "expected an array of repository paths or commit references",
            reason="parse_error",
        )
    return tuple(values)


def checkout_root(path: Path) -> Path:
    return Path(
        os.fsdecode(git(path, "rev-parse", "--show-toplevel").rstrip(b"\n"))
    ).resolve()


def repository_identity(path: Path) -> Path:
    raw = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(os.fsdecode(raw.rstrip(b"\n"))).resolve()


def registered_worktrees(repo: Path) -> set[Path]:
    fields = git(repo, "worktree", "list", "--porcelain", "-z").split(b"\0")
    return {
        Path(os.fsdecode(field.removeprefix(b"worktree "))).resolve()
        for field in fields
        if field.startswith(b"worktree ")
    }


def validate_baseline(
    repo: Path, branch: str, base: str, prerequisites: Iterable[str]
) -> None:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base):
        raise DispatchBlocked("verified baseline must be a full commit SHA")
    ref = branch if branch.startswith("refs/heads/") else f"refs/heads/{branch}"
    actual = git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").decode().strip()
    if actual != base:
        raise DispatchBlocked(f"verified baseline differs from {ref}")
    for requirement in prerequisites:
        try:
            if requirement.startswith("commit:"):
                commit = requirement.removeprefix("commit:")
                if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit):
                    raise DispatchBlocked(
                        f"invalid prerequisite commit: {commit!r}", reason="parse_error"
                    )
                git(repo, "merge-base", "--is-ancestor", commit, base)
            else:
                git(repo, "cat-file", "-e", f"{base}:{_path(requirement)}")
        except subprocess.CalledProcessError as exc:
            raise DispatchBlocked(
                f"prerequisite absent from verified baseline: {requirement}",
                reason="prereq_missing",
            ) from exc


def changed_paths(tree: Path, base: str | None) -> set[PurePosixPath]:
    """Union each layer independently, including both sides of a rename."""
    diff = (
        "diff",
        "--name-only",
        "--no-renames",
        "--no-ext-diff",
        "--ignore-submodules=none",
        "-z",
    )
    head = git(tree, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    outputs = [
        git(tree, *diff, "--cached", head, "--"),
        git(tree, *diff, "--"),
        git(tree, "ls-files", "--others", "--exclude-standard", "-z"),
    ]
    if base is not None:
        common = git(tree, "merge-base", base, head).decode().strip()
        outputs.append(git(tree, *diff, common, head, "--"))
    return {
        PurePosixPath(os.fsdecode(path))
        for output in outputs
        for path in output.split(b"\0")
        if path
    }


def _check_overlap(
    candidate: set[PurePosixPath], observed: Iterable[PurePosixPath]
) -> None:
    for path in sorted(observed):
        folded = PurePosixPath(str(path).casefold())
        if not candidate or any(
            wanted == folded or wanted in folded.parents or folded in wanted.parents
            for wanted in candidate
        ):
            raise DispatchBlocked(
                f"write scope conflicts with {path}", reason="write_scope_conflict", blockers=(str(path),)
            )


def check_conflicts(
    repo: Path,
    base: str,
    candidate: tuple[str, ...],
    scopes: Iterable[tuple[str, ...] | None],
    worktrees: set[Path],
    *,
    unassigned: set[Path] | None = None,
) -> None:
    wanted = {PurePosixPath(str(_path(path)).casefold()) for path in candidate}
    observed = changed_paths(repo, None)
    other_checkouts = unassigned or set()
    identity = repository_identity(repo)
    for worktree in sorted(worktrees | other_checkouts):
        try:
            foreign = (
                checkout_root(worktree) != worktree
                or repository_identity(worktree) != identity
            )
            changes = () if foreign else changed_paths(worktree, None if worktree in other_checkouts else base)
        except (OSError, subprocess.SubprocessError) as exc:
            if not worktree.exists():
                raise DispatchBlocked(
                    "could not verify repository or active worktree",
                    reason="stale_worktree_lock",
                ) from exc
            raise
        if foreign:
            raise DispatchBlocked(
                f"checkout does not belong to the dispatch repository: {worktree}",
                reason="worktree_identity_mismatch",
            )
        try:
            _check_overlap(wanted, changes)
        except DispatchBlocked as exc:
            exc.blockers = (f"{worktree.name}/{exc.blockers[0]}",)
            raise
    for scope in scopes:
        if not wanted or scope is None:
            raise DispatchBlocked(
                "an occupied slot has an exclusive or unknown write scope",
                reason="missing_write_scope_on_blocker"
                if scope is None
                else "missing_write_scope",
            )
        observed.update(_path(path) for path in scope)
    _check_overlap(wanted, observed)

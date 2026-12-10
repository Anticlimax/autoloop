"""Check an exact release against a caller-supplied environment snapshot."""

import os
import re
import subprocess
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path

_FULL_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


@dataclass(frozen=True)
class PendingRelease:
    target_environment: str
    deployed_base_sha: str
    candidate_sha: str


@dataclass(frozen=True)
class ReleaseApproval:
    """Caller-attested scope derived from valid approve_target_release records.

    Each key is an approved commit in this exact candidate's Git range, and
    each value contains literal, repository-relative Git file paths.
    """

    target_environment: str
    candidate_sha: str
    allowed_paths_by_commit: Mapping[str, Collection[str]]


@dataclass(frozen=True)
class CandidateAudit:
    candidate_sha: str
    commits: tuple[str, ...]
    changed_paths: tuple[str, ...]
    unapproved_commits: tuple[str, ...]
    unapproved_paths_by_commit: tuple[tuple[str, tuple[str, ...]], ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class CoverageConflict:
    first_candidate_sha: str
    second_candidate_sha: str
    missing_from_first: tuple[str, ...]
    missing_from_second: tuple[str, ...]


@dataclass(frozen=True)
class ScopeDecision:
    problems: tuple[str, ...] = ()
    audits: tuple[CandidateAudit, ...] = ()
    coverage_conflicts: tuple[CoverageConflict, ...] = ()

    @property
    def allowed(self) -> bool:
        return bool(self.audits) and not (
            self.problems
            or self.coverage_conflicts
            or any(
                audit.problems
                or audit.unapproved_commits
                or audit.unapproved_paths_by_commit
                for audit in self.audits
            )
        )


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and _FULL_SHA.fullmatch(value) is not None


def _is_git_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and "\0" not in value
        and all(part not in ("", ".", "..") for part in value.split("/"))
    )


def _validate_snapshot(
    environment: str,
    base: str,
    candidate: str,
    pending: Sequence[PendingRelease],
    approvals: Sequence[ReleaseApproval],
) -> tuple[str, ...]:
    if not isinstance(environment, str) or not environment.strip():
        return ("missing target environment",)
    if not _is_sha(base) or not _is_sha(candidate):
        return ("deployed base and candidate must be full Git commit SHAs",)
    if not isinstance(pending, Sequence) or not pending:
        return ("missing complete pending candidate inventory",)
    if not isinstance(approvals, Sequence) or isinstance(approvals, (str, bytes)):
        return ("missing release approvals",)

    pending_shas: set[str] = set()
    for entry in pending:
        if (
            not isinstance(entry, PendingRelease)
            or entry.target_environment != environment
        ):
            return ("pending candidate inventory must be for the target environment",)
        if not _is_sha(entry.candidate_sha) or not _is_sha(entry.deployed_base_sha):
            return ("pending entries require full candidate and base SHAs",)
        if entry.candidate_sha in pending_shas:
            return (f"duplicate pending candidate {entry.candidate_sha}",)
        pending_shas.add(entry.candidate_sha)
    if candidate not in pending_shas:
        return (
            f"selected candidate {candidate} is missing from the pending inventory",
        )

    approval_shas: set[str] = set()
    for approval in approvals:
        if (
            not isinstance(approval, ReleaseApproval)
            or approval.target_environment != environment
        ):
            return ("release approvals must be for the target environment",)
        if not _is_sha(approval.candidate_sha):
            return ("release approval requires a full candidate SHA",)
        if approval.candidate_sha in approval_shas:
            return (
                f"duplicate scope for exact release approval {approval.candidate_sha}",
            )
        approval_shas.add(approval.candidate_sha)
    return ()


class _GitHistory:
    def __init__(self, repo: Path | str) -> None:
        self.repo = Path(repo).resolve(strict=True)
        self.env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        }
        self.env["GIT_CONFIG_GLOBAL"] = os.devnull
        self.env["GIT_CONFIG_NOSYSTEM"] = "1"
        self.env["GIT_GRAFT_FILE"] = os.devnull
        self.env["GIT_OPTIONAL_LOCKS"] = "0"
        self.paths_by_commit: dict[str, frozenset[str]] = {}
        if self._git("rev-parse", "--is-shallow-repository").strip() != "false":
            raise ValueError("complete Git history is required")

    def _git(self, *args: str) -> str:
        result = subprocess.run(
            [
                "git",
                "--no-replace-objects",
                "--no-lazy-fetch",
                "-C",
                str(self.repo),
                *args,
            ],
            env=self.env,
            capture_output=True,
            timeout=60,
            check=True,
        )
        return result.stdout.decode("utf-8", errors="surrogateescape")

    def _verify_commit(self, sha: str) -> None:
        if self._git("rev-parse", "--verify", f"{sha}^{{commit}}").strip() != sha:
            raise ValueError(f"expected an exact commit object for {sha}")

    def changes(self, base: str, candidate: str) -> dict[str, frozenset[str]]:
        self._verify_commit(base)
        self._verify_commit(candidate)
        try:
            self._git("merge-base", "--is-ancestor", base, candidate)
        except subprocess.CalledProcessError as exc:
            if exc.returncode != 1:
                raise
            raise ValueError(
                f"{candidate} does not descend from deployed base {base}"
            ) from exc

        changes = {}
        for line in self._git(
            "rev-list", "--parents", f"{base}..{candidate}", "--"
        ).splitlines():
            commit, *parents = line.split()
            if commit not in self.paths_by_commit:
                paths: set[str] = set()
                # Inspect every parent, including a deployed base that is a non-first parent.
                comparisons = [(parent, commit) for parent in parents] or [(commit,)]
                for refs in comparisons:
                    raw_paths = self._git(
                        "diff-tree",
                        "--root",
                        "--no-commit-id",
                        "--name-only",
                        "-r",
                        "-z",
                        "--no-renames",
                        "--no-ext-diff",
                        "--no-textconv",
                        "--ignore-submodules=none",
                        "--no-relative",
                        *refs,
                        "--",
                    )
                    paths.update(raw_paths.split("\0")[:-1])
                self.paths_by_commit[commit] = frozenset(paths)
            changes[commit] = self.paths_by_commit[commit]
        return changes


def _audit_candidate(
    candidate: str,
    changes: Mapping[str, frozenset[str]],
    approval: ReleaseApproval | None,
) -> CandidateAudit:
    problems = []
    scopes: Mapping[str, Collection[str]] = {}
    if approval is None:
        problems.append("missing valid release approval for the exact candidate")
    elif not isinstance(approval.allowed_paths_by_commit, Mapping):
        problems.append("missing approved file scopes")
    else:
        scopes = approval.allowed_paths_by_commit
        if any(not _is_sha(commit) for commit in scopes):
            problems.append("approved scope keys must be full Git commit SHAs")
        elif extra_commits := scopes.keys() - changes.keys():
            problems.append(
                f"approved commits absent from Git range: {', '.join(sorted(extra_commits))}"
            )
    if not changes:
        problems.append("candidate has no commits beyond the deployed base")

    missing_commits = []
    outside_paths = []
    for commit, paths in sorted(changes.items()):
        allowed = scopes.get(commit)
        if commit not in scopes:
            missing_commits.append(commit)
        if (
            not isinstance(allowed, Collection)
            or isinstance(allowed, (str, bytes, Mapping))
            or not allowed
            or not all(_is_git_path(path) for path in allowed)
        ):
            if commit in scopes:
                problems.append(f"missing or invalid approved paths for {commit}")
            allowed = ()
        extras = paths.difference(allowed)
        if extras:
            outside_paths.append((commit, tuple(sorted(extras))))

    return CandidateAudit(
        candidate_sha=candidate,
        commits=tuple(sorted(changes)),
        changed_paths=tuple(sorted(set().union(*changes.values()))),
        unapproved_commits=tuple(missing_commits),
        unapproved_paths_by_commit=tuple(outside_paths),
        problems=tuple(problems),
    )


def _coverage_conflicts(
    audits: Sequence[CandidateAudit],
) -> tuple[CoverageConflict, ...]:
    conflicts = []
    for first, second in combinations(audits, 2):
        first_commits = set(first.commits)
        second_commits = set(second.commits)
        first_approved = first_commits.difference(first.unapproved_commits)
        second_approved = second_commits.difference(second.unapproved_commits)
        missing_from_first = second_approved.difference(first_commits)
        missing_from_second = first_approved.difference(second_commits)
        if missing_from_first or missing_from_second:
            conflicts.append(
                CoverageConflict(
                    first.candidate_sha,
                    second.candidate_sha,
                    tuple(sorted(missing_from_first)),
                    tuple(sorted(missing_from_second)),
                )
            )
    return tuple(conflicts)


def check_release_scope(
    repo: Path | str,
    *,
    target_environment: str,
    deployed_base_sha: str,
    candidate_sha: str,
    pending_candidates: Sequence[PendingRelease],
    approvals: Sequence[ReleaseApproval],
) -> ScopeDecision:
    """Check one exact candidate and all active peers in the target environment.

    The caller supplies a trusted, complete snapshot including the candidate
    itself. It verifies approval validity, serializes release decisions, and
    rechecks the environment and inventory before using a decision. Supply one
    approval scope per candidate. Keep every active peer in the inventory
    until the authoritative source formally supersedes or revokes it. A
    recombined candidate needs its own exact approval, including its new
    commits. Pairwise omissions require recombination on the deployed base.
    """
    problems = list(
        _validate_snapshot(
            target_environment,
            deployed_base_sha,
            candidate_sha,
            pending_candidates,
            approvals,
        )
    )
    if problems:
        return ScopeDecision(tuple(problems))
    if not isinstance(repo, (Path, str)) or not repo:
        return ScopeDecision(("missing Git repository",))
    approvals_by_candidate = {
        approval.candidate_sha: approval for approval in approvals
    }
    audits = []
    try:
        history = _GitHistory(repo)
        for pending in pending_candidates:
            sha = pending.candidate_sha
            if pending.deployed_base_sha != deployed_base_sha:
                problems.append(
                    f"pending candidate {sha} uses base {pending.deployed_base_sha}"
                    f", expected deployed base {deployed_base_sha}; recombine on the deployed base"
                )
                continue
            try:
                changes = history.changes(deployed_base_sha, sha)
            except ValueError as exc:
                problems.append(str(exc))
                continue
            audits.append(
                _audit_candidate(sha, changes, approvals_by_candidate.get(sha))
            )
    except ValueError as exc:
        problems.append(str(exc))
    except (OSError, subprocess.SubprocessError):
        problems.append("could not inspect exact local Git release history")

    conflicts = _coverage_conflicts(audits)
    if conflicts:
        problems.append(
            "pending candidates omit approved commits; recombine on the deployed base"
            " and obtain approval for the new exact candidate"
        )
    return ScopeDecision(tuple(problems), tuple(audits), conflicts)

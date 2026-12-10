"""Validate detached candidates before advancing the local integration ref."""

import hashlib
import json
import os
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import BinaryIO, NotRequired, TypedDict
from uuid import uuid4

from ..db.ledger import InvalidTransition, Ledger, _check_version, _set_state, _task
from ..models import DependencyType, TaskSnapshot, TaskState, VerificationTier
from ..planner.delivery_contract import outstanding
from ..planner.target_availability import integration_binding
from .worktree import (
    INTEGRATION_BRANCH,
    INTEGRATION_REF,
    DetachedCheckoutError,
    WorktreeManager,
    _git,
)

_EVIDENCE_KIND = "refinery"
PytestPartition = tuple[str, tuple[str, ...]]
CandidateSuite = tuple[
    tuple[tuple[str, ...], ...], str, tuple[PytestPartition | None, ...]
]
_BLOCKING_TYPES = (
    DependencyType.HARD_BLOCKS,
    DependencyType.CONTRACT_THEN_PARALLEL,
    DependencyType.PARENT_ROLLUP,
)


@dataclass(frozen=True, slots=True)
class MergeResult:
    evidence_id: str
    status: str
    verified_base: str
    head_commit: str
    candidate_sha: str | None
    worktree: Path
    log_path: Path
    suite_name: str | None = None
    failed_index: int | None = None


class _Attempt(TypedDict):
    status: str
    repo: str
    verified_base: str
    head_commit: str
    candidate_sha: str | None
    worktree: str
    review_evidence_id: str
    task_version: int
    verification_tier: str
    git_tree_sha: str | None
    env_fingerprint: str | None
    suite_name: str | None
    reused_receipt_id: str | None
    availability: NotRequired[dict]
    failed_index: NotRequired[int]
    checkout_failure: NotRequired[dict[str, str]]


def tree_sha(path: Path, commit: str) -> str:
    return _git(path, "rev-parse", "--verify", f"{commit}^{{tree}}").stdout.strip()


def suite_identity(name: str, assertions: object) -> str:
    encoded = json.dumps(assertions, sort_keys=True, separators=(",", ":")).encode()
    return f"{name}:{hashlib.sha256(encoded).hexdigest()}"


def pytest_invocation(argv: tuple[str, ...]) -> bool:
    return bool(argv) and (
        (len(argv) == 1 and Path(argv[0]).name == "pytest")
        or (
            len(argv) == 3
            and argv[1:] == ("-m", "pytest")
            and Path(argv[0]).name.startswith("python")
        )
    )


def pytest_partition(argv: tuple[str, ...]) -> PytestPartition | None:
    prefix = 3 if argv[1:3] == ("-m", "pytest") else 1
    if pytest_invocation(argv[:prefix]) and argv[prefix : prefix + 1] == ("-m",):
        marker = argv[prefix + 1 : prefix + 2]
        if marker in (("not slow",), ("slow",)):
            return marker[0], (*argv[:prefix], *argv[prefix + 2 :])
    return None


def pytest_coverage_gaps(
    partitions: Sequence[PytestPartition | None], empty: set[int]
) -> list[int]:
    """Allow an empty selection only when the paired phase ran tests."""
    gaps = []
    for index in sorted(empty):
        partition = partitions[index]
        assert partition is not None
        marker, command = partition
        if marker == "not slow":
            paired = index + 1
            expected = "slow"
        else:
            paired = index - 1
            expected = "not slow"
        if (
            not 0 <= paired < len(partitions)
            or partitions[paired] != (expected, command)
            or paired in empty
        ):
            gaps.append(index)
    return gaps


def impact_paths(
    path: Path, pairs: Sequence[tuple[str, str]], write_scope: Sequence[str]
) -> frozenset[Path]:
    changed = set(write_scope)
    for before, after in pairs:
        changed.update(
            _git(
                path, "diff", "--name-only", "--no-renames", "-z", before, after, "--"
            ).stdout.split("\0")
        )
    return frozenset(Path(item) for item in changed if item)


def pytest_suites(
    argv: tuple[str, ...],
    checkout: Path,
    affected: frozenset[Path],
    tier: VerificationTier,
    *,
    include_slow: bool = False,
) -> tuple[tuple[str, ...], ...]:
    if tier == VerificationTier.T0 and not include_slow:
        return ()
    available = sorted(
        Path(item)
        for item in _git(checkout, "ls-files", "-z", "--", "tests").stdout.split("\0")
        if item and Path(item).name.startswith("test_") and item.endswith(".py")
    )
    selected: set[Path] = set()
    for path in affected:
        if path.parts[:1] == ("docs",) or path.suffix in (".md", ".rst"):
            continue
        matching = {
            test
            for test in available
            if test.is_relative_to(path) or test.stem == f"test_{path.stem}"
        }
        if not matching or path.name in ("__init__.py", "conftest.py"):
            selected = set(available)
            break
        selected.update(matching)
    targets = tuple(test.as_posix() for test in sorted(selected))
    # Pytest's configured collection remains the fallback for shared or unknown impact.
    fast = (*argv, "-m", "not slow", *targets)
    if tier == VerificationTier.T2 or include_slow:
        return fast, (*argv, "-m", "slow", *targets)
    return (fast,)


def _record(log: BinaryIO, label: str, data: object) -> None:
    log.write(f"\n{label} {json.dumps(data, ensure_ascii=True)}\n".encode())
    log.flush()
    os.fsync(log.fileno())


def _log_git(log: BinaryIO, result: subprocess.CompletedProcess[str]) -> None:
    _record(
        log,
        "git",
        {
            "argv": result.args,
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        },
    )


def _run_assertion(argv, checkout, log, timeout):
    return subprocess.run(argv, cwd=checkout, stdin=subprocess.DEVNULL, stdout=log,
                          stderr=subprocess.STDOUT, timeout=timeout, check=False).returncode


class Refinery:
    """Submit one reviewed head at a time under the repository lock.

    The caller supplies trusted, impact-scoped assertion argv. Assertions run in
    the candidate checkout under the caller's OS identity.
    """

    def __init__(
        self, ledger: Ledger, worktrees: WorktreeManager, evidence_dir: Path | str,
        *, run_assertion: Callable[[tuple[str, ...], Path, BinaryIO, float], int] = _run_assertion,
    ):
        self.ledger = ledger
        self.worktrees = worktrees
        self.evidence_dir = Path(evidence_dir).resolve()
        self.run_assertion = run_assertion

    def merge(
        self,
        task_id: str,
        *,
        expected_version: int,
        head_commit: str,
        review_evidence_id: str,
        assertions: Sequence[Sequence[str]],
        timeout: float = 300,
        env_fingerprint: str | None = None,
        include_slow: bool = False,
        candidate_suite: Callable[[Path, str, str, str], CandidateSuite] | None = None,
        required_tree: str | None = None,
        required_base_ancestor: str | None = None,
    ) -> MergeResult:
        commands = tuple(tuple(command) for command in assertions)
        if (
            not commands
            or any(not command or isinstance(command, str) for command in assertions)
            or any(
                not command[0] or any("\0" in arg for arg in command)
                for command in commands
            )
            or not 0 < timeout < float("inf")
        ):
            raise ValueError("expected assertion argv and a positive finite timeout")
        with self.worktrees.lock():
            self._recover()
            head = self.worktrees.resolve_commit(head_commit)
            base = self.worktrees.verified_base()
            attempt_id = uuid4().hex
            attempt_dir = self.evidence_dir / attempt_id
            attempt_dir.mkdir(parents=True, mode=0o700)
            path = attempt_dir / "candidate"
            log_path = attempt_dir / "assertions.log"
            details: _Attempt = {
                "status": "pending",
                "repo": str(self.worktrees.common_dir),
                "verified_base": base,
                "head_commit": head,
                "candidate_sha": None,
                "worktree": str(path),
                "review_evidence_id": review_evidence_id,
                "task_version": expected_version + 1,
                "verification_tier": "",
                "git_tree_sha": None,
                "env_fingerprint": env_fingerprint,
                "suite_name": None,
                "reused_receipt_id": None,
            }
            with log_path.open("xb") as log:
                task = self._start(
                    task_id, expected_version, attempt_id, log_path, details
                )
                _record(log, "attempt", details)
                checkout_error = None
                try:
                    if required_base_ancestor and not self.worktrees.is_ancestor(required_base_ancestor, base):
                        status = "baseline_rewound"
                    else:
                        status = self._validate(
                            path,
                            base,
                            head,
                            commands,
                            timeout,
                            details,
                            log,
                            task,
                            include_slow,
                            candidate_suite,
                            required_tree,
                        )
                except DetachedCheckoutError as exc:
                    checkout_error = exc
                    status = "checkout_failed"
                    details["checkout_failure"] = {
                        "phase": exc.phase, "reason": str(exc), "evidence": str(exc.evidence),
                    }
                    _record(log, "checkout_failure", details["checkout_failure"])
                # Persist the exact tested commit before crossing into Git.
                with self.ledger._write() as db:
                    self._save(db, attempt_id, details, passed=False)
                # Exit the SQLite transaction before releasing the Git ref lock.
                with ExitStack() as ref_guard, self.ledger._write() as db:
                    integration = None
                    if _task(db, task.id) != task:
                        status = "stale_task"
                    elif status == "verified":
                        status = self._advance(attempt_id, details, log)
                        if status == "promoted":
                            integration = ref_guard.enter_context(
                                self.worktrees._hold_verified_base()
                            )
                            candidate = details["candidate_sha"]
                            assert candidate is not None
                            status = self._promotion_status(candidate, integration)
                            _record(log, "integration_at_finalize", integration)
                    _record(log, "result", status)
                    self._finish(db, task, attempt_id, details, status, integration)
                self._cleanup_candidate(path, log)
                if checkout_error is not None:
                    # The host's existing infrastructure-error path retains the
                    # original delivery and receipts for a same-candidate recheck.
                    raise checkout_error
            return MergeResult(
                attempt_id, status, base, head, details["candidate_sha"], path, log_path,
                details["suite_name"], details.get("failed_index"),
            )

    def _cleanup_candidate(self, path: Path, log: BinaryIO) -> None:
        try:
            self.worktrees._remove_temporary(path)
        except (OSError, subprocess.SubprocessError) as exc:
            _record(log, "worktree_cleanup_failed", str(exc))

    def _start(
        self, task_id: str, version: int, attempt_id: str, log: Path, details: _Attempt
    ) -> TaskSnapshot:
        with self.ledger._write() as db:
            task = _task(db, task_id)
            _check_version(task, version)
            if task.state != TaskState.IN_REVIEW:
                raise InvalidTransition("Refinery requires an InReview task")
            project = db.execute(
                "SELECT repo_path, integration_branch, default_branch, paused FROM projects "
                "WHERE id = ?",
                (task.project_id,),
            ).fetchone()
            if (
                project["paused"]
                or project["integration_branch"] != INTEGRATION_BRANCH
                or project["default_branch"] == INTEGRATION_BRANCH
                or self.worktrees._common_dir(Path(project["repo_path"]))
                != self.worktrees.common_dir
            ):
                raise ValueError(
                    "task project does not allow integration in this repository"
                )
            details["verification_tier"] = task.verification_tier.value
            review = db.execute(
                """
                SELECT 1 FROM evidences e WHERE e.id = ? AND e.task_id = ?
                AND e.spec_version = ? AND e.commit_sha = ? AND e.passed = 1 AND (
                    e.kind = 'independent_review' OR (? = 'T0' AND e.kind = 'verification_waiver'
                        AND EXISTS (
                            SELECT 1 FROM runs r WHERE r.id = e.run_id
                            AND r.role IN ('builder', 'fix') AND r.dispatch_state = 'completed'
                            AND r.observation_status = 'verified' AND r.is_drill = 0
                            AND r.head_commit = e.commit_sha
                        ))
                )
                """,
                (
                    details["review_evidence_id"],
                    task.id,
                    task.spec_version,
                    details["head_commit"],
                    task.verification_tier,
                ),
            ).fetchone()
            if review is None:
                raise ValueError(
                    "expected passing independent review for this exact head and spec"
                )
            _set_state(db, task, TaskState.MERGING)
            merging = _task(db, task.id)
            db.execute(
                """
                INSERT INTO evidences (id, task_id, spec_version, kind, commit_sha,
                                       artifact_path, passed, summary)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    attempt_id,
                    task.id,
                    task.spec_version,
                    _EVIDENCE_KIND,
                    details["head_commit"],
                    str(log),
                    json.dumps(details),
                ),
            )
            return merging

    def _validate(
        self,
        path: Path,
        base: str,
        head: str,
        commands: tuple[tuple[str, ...], ...],
        timeout: float,
        details: _Attempt,
        log: BinaryIO,
        task: TaskSnapshot,
        include_slow: bool,
        candidate_suite: Callable[[Path, str, str, str], CandidateSuite] | None,
        required_tree: str | None,
    ) -> str:
        try:
            self.worktrees._add_detached(path, base)
            merged = _git(
                path,
                "merge",
                "--no-ff",
                "--no-edit",
                "--no-gpg-sign",
                head,
                check=False,
            )
            _log_git(log, merged)
            if merged.returncode:
                unmerged = _git(path, "ls-files", "--unmerged")
                _log_git(log, unmerged)
                return "conflict" if unmerged.stdout else "merge_failed"
            candidate = _git(path, "rev-parse", "--verify", "HEAD").stdout.strip()
            details["candidate_sha"] = candidate
            _record(log, "candidate_sha", candidate)
            if not self._candidate_intact(path, candidate, log):
                return "candidate_changed"
            if candidate_suite is not None:
                commands, suite_name, partitions = candidate_suite(
                    path, base, head, candidate
                )
            else:
                with self.ledger._write() as db:
                    scope = json.loads(
                        db.execute(
                            "SELECT write_scope_json FROM tasks WHERE id = ?",
                            (task.id,),
                        ).fetchone()[0]
                    )
                if any(pytest_invocation(argv) for argv in commands):
                    affected = impact_paths(
                        path, ((base, candidate), (head, candidate)), scope
                    )
                    commands = tuple(
                        command
                        for argv in commands
                        for command in (
                            pytest_suites(
                                argv,
                                path,
                                affected,
                                task.verification_tier,
                                include_slow=include_slow,
                            )
                            if pytest_invocation(argv)
                            else (argv,)
                        )
                    )
                suite_name = suite_identity("refinery", commands)
                partitions = tuple(pytest_partition(argv) for argv in commands)
            details["git_tree_sha"] = tree_sha(path, candidate)
            if required_tree and details["git_tree_sha"] != required_tree:
                return "profile_tree_changed"
            details["suite_name"] = suite_name
            _record(
                log,
                "verification",
                {
                    "git_tree_sha": details["git_tree_sha"],
                    "env_fingerprint": details["env_fingerprint"],
                    "suite_name": suite_name,
                },
            )
            fingerprint = details["env_fingerprint"]
            if fingerprint:
                receipt = self.ledger.verification_receipt(
                    details["git_tree_sha"], fingerprint, suite_name
                )
                if receipt is not None:
                    details["reused_receipt_id"] = receipt.id
                    _record(log, "reused_receipt_id", receipt.id)
                    return "verified"
            started = monotonic()
            empty: set[int] = set()
            for index, (argv, partition) in enumerate(
                zip(commands, partitions, strict=True)
            ):
                _record(log, "assertion", {"argv": argv, "timeout": timeout})
                code = self.run_assertion(argv, path, log, timeout)
                _record(log, "assertion_returncode", code)
                if partition and code == 5:
                    empty.add(index)
                elif partition and code not in (0, 1):
                    return "execution_error"
                elif code:
                    if not self._candidate_intact(path, candidate, log):
                        return "candidate_changed"
                    details["failed_index"] = index
                    return "assertion_failed"
                if not self._candidate_intact(path, candidate, log):
                    return "candidate_changed"
            if gaps := pytest_coverage_gaps(partitions, empty):
                _record(log, "coverage_missing", [commands[index] for index in gaps])
                return "coverage_missing"
            if fingerprint and commands:
                elapsed = monotonic() - started
                receipt = self.ledger.record_verification_pass(
                    details["git_tree_sha"],
                    fingerprint,
                    suite_name,
                    elapsed,
                    evidence_path=log.name,
                )
                _record(log, "verification_receipt_id", receipt.id)
            return "verified"
        except (OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, subprocess.CalledProcessError):
                _log_git(
                    log,
                    subprocess.CompletedProcess(
                        exc.cmd,
                        exc.returncode,
                        exc.stdout,
                        exc.stderr,
                    ),
                )
            _record(log, "execution_error", str(exc))
            return "execution_error"

    @staticmethod
    def _candidate_intact(path: Path, candidate: str, log: BinaryIO) -> bool:
        head = _git(path, "rev-parse", "--verify", "HEAD").stdout.strip()
        status = _git(
            path,
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=no",
            "--ignore-submodules=none",
        )
        if head != candidate or status.stdout:
            _record(log, "candidate_changed", {"head": head, "status": status.stdout})
            return False
        return True

    @staticmethod
    def _receipt_ref(attempt_id: str) -> str:
        return f"refs/autoloop/refinery/applied/{attempt_id}"

    def _advance(self, attempt_id: str, details: _Attempt, log: BinaryIO) -> str:
        if self.worktrees.integration_checked_out():
            _record(log, "update_ref_skipped", "integration is checked out")
            return "integration_checked_out"
        candidate = details["candidate_sha"]
        assert candidate is not None
        base = details["verified_base"]
        receipt = self._receipt_ref(attempt_id)
        # The receipt and old-value CAS commit in one Git ref transaction. The
        # receipt distinguishes our write from an outside writer choosing the same SHA.
        result = _git(
            self.worktrees.repo,
            "update-ref",
            "--no-deref",
            "--stdin",
            check=False,
            input_text=f"update {INTEGRATION_REF} {candidate} {base}\ncreate {receipt} {candidate}\n",
        )
        _log_git(log, result)
        return "promoted" if result.returncode == 0 else "cas_failed"

    def _promotion_status(self, candidate: str, integration: str) -> str:
        return (
            "promoted"
            if self.worktrees.is_ancestor(candidate, integration)
            and tree_sha(self.worktrees.repo, candidate)
            == tree_sha(self.worktrees.repo, integration)
            else "baseline_diverged"
        )

    @staticmethod
    def _save(
        db: sqlite3.Connection, attempt: str, details: _Attempt, *, passed: bool
    ) -> None:
        db.execute(
            "UPDATE evidences SET commit_sha = ?, passed = ?, summary = ? WHERE id = ?",
            (
                details["candidate_sha"] or details["head_commit"],
                passed,
                json.dumps(details),
                attempt,
            ),
        )

    def _finish(
        self,
        db: sqlite3.Connection,
        task: TaskSnapshot,
        attempt: str,
        details: _Attempt,
        status: str,
        integration: str | None,
    ) -> None:
        promoted = status == "promoted"
        details["status"] = status
        current = _task(db, task.id)
        if current == task and promoted:
            binding = integration_binding(db, task.id, self.ledger._clock())
            if binding is not None:
                details["availability"] = binding
        self._save(db, attempt, details, passed=promoted)
        if current == task:
            _set_state(db, task, TaskState.DONE if promoted else TaskState.IN_PROGRESS)
            if promoted:
                assert integration is not None
                self._unlock(db, task, integration)

    def _unlock(
        self, db: sqlite3.Connection, task: TaskSnapshot, integration: str
    ) -> None:
        # Other prerequisite formats and cross-project routing belong to the scheduler.
        dependents = db.execute(
            f"""
            SELECT t.id FROM tasks t JOIN task_dependencies d ON d.task_id = t.id
            WHERE d.blocker_task_id = ? AND d.relation_type IN (?, ?, ?)
              AND t.project_id = ? AND t.state = ?
              AND json_type(t.prerequisites_json) = 'array'
              AND json_array_length(t.prerequisites_json) = 0
              AND NOT EXISTS ({outstanding()})
            """,
            (task.id, *_BLOCKING_TYPES, task.project_id, TaskState.TODO),
        ).fetchall()
        for row in dependents:
            blockers = db.execute(
                """
                SELECT b.id, b.state, b.project_id, e.commit_sha FROM task_dependencies d
                JOIN tasks b ON b.id = d.blocker_task_id
                LEFT JOIN evidences e ON e.task_id = b.id AND e.spec_version = b.spec_version
                    AND e.kind = ? AND e.passed = 1
                WHERE d.task_id = ? AND d.relation_type IN (?, ?, ?)
                """,
                (_EVIDENCE_KIND, row["id"], *_BLOCKING_TYPES),
            ).fetchall()
            seen = {blocker["id"] for blocker in blockers}
            integrated = {
                blocker["id"]
                for blocker in blockers
                if blocker["state"] == TaskState.DONE
                and blocker["project_id"] == task.project_id
                and blocker["commit_sha"] is not None
                and self.worktrees.is_ancestor(blocker["commit_sha"], integration)
            }
            if seen == integrated:
                _set_state(db, _task(db, row["id"]), TaskState.READY)

    def recover(self) -> None:
        """Reconcile attempts interrupted before the final ledger commit."""
        with self.worktrees.lock():
            self._recover()

    def _recover(self) -> None:
        recovered_logs = []
        with ExitStack() as ref_guard, self.ledger._write() as db:
            pending = db.execute(
                """
                SELECT id, task_id, spec_version, summary, artifact_path FROM evidences
                WHERE kind = ? AND json_extract(summary, '$.status') = 'pending'
                  AND json_extract(summary, '$.repo') = ?
                """,
                (_EVIDENCE_KIND, str(self.worktrees.common_dir)),
            ).fetchall()
            integration = None
            for row in pending:
                details: _Attempt = json.loads(row["summary"])
                candidate = details["candidate_sha"]
                current = _task(db, row["task_id"])
                task = TaskSnapshot(
                    current.id,
                    current.project_id,
                    TaskState.MERGING,
                    row["spec_version"],
                    details["task_version"],
                    VerificationTier(details.get("verification_tier", "T1")),
                )
                receipt = _git(
                    self.worktrees.repo,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    self._receipt_ref(row["id"]),
                    check=False,
                )
                status = "interrupted"
                if receipt.returncode not in (0, 1):
                    receipt.check_returncode()
                if receipt.returncode == 0 and receipt.stdout.strip() != candidate:
                    status = "receipt_mismatch"
                elif candidate is not None and receipt.returncode == 0:
                    if integration is None:
                        integration = ref_guard.enter_context(
                            self.worktrees._hold_verified_base()
                        )
                    status = self._promotion_status(candidate, integration)
                    if status == "promoted" and current != task:
                        status = "promoted_stale_task"
                log_path = Path(row["artifact_path"])
                with log_path.open("ab") as log:
                    if integration is not None and receipt.returncode == 0:
                        _record(log, "integration_at_recovery", integration)
                    _record(log, "recovery", status)
                self._finish(db, task, row["id"], details, status, integration)
                if (
                    log_path.name == "assertions.log"
                    and log_path.parent.name == row["id"]
                    and log_path.with_name("candidate") == Path(details["worktree"])
                ):
                    recovered_logs.append(log_path)
        for log_path in recovered_logs:
            with log_path.open("ab") as log:
                self._cleanup_candidate(log_path.with_name("candidate"), log)

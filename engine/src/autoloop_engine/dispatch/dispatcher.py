"""Reserve a repository slot, then launch by durable run identity."""

import json
import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from ..db.ledger import Ledger, _check_version, _json, _set_state, _task, _timestamp
from ..execution_profiles import REGISTERED_CHECKS
from ..memory.signals import FrictionKind, record_friction
from ..models import (
    DispatchState,
    JSONObject,
    RoleProfile,
    TaskSnapshot,
    TaskState,
    WorkerRole,
)
from ..planner.replan import Planner, _row, _task_policy, _unblocked
from ..planner.replan import _run as _verified_planner_run
from ..planner.write_scope import WORKSPACE_OCCUPIED, task_write_scope, wait_for_scope
from .conflict_gate import (
    ActiveWorktree,
    DispatchBlocked,
    check_conflicts,
    checkout_root,
    read_paths,
    registered_worktrees,
    repository_identity,
    validate_baseline,
)

INFLIGHT = (
    DispatchState.INTENT_WRITTEN,
    DispatchState.SPAWNED,
    DispatchState.RUNNING,
    DispatchState.FROZEN_UNRECONCILED,
)
REVIEW_REJECTIONS = frozenset(("assertion_failed", "verifier_rejected"))
# A planner revision can revoke a run's authority before its process stops.
# It still occupies the repository until physical reconciliation records ended_at.
OCCUPIED = """
    (dispatch_state IN (?, ?, ?, ?)
    OR (dispatch_state = 'superseded' AND ended_at IS NULL))
"""


class StaleDispatch(DispatchBlocked):
    """A run's epoch or task spec has been fenced out."""


class HostUnavailable(RuntimeError):
    """The host cannot establish the launch or observation outcome."""


@dataclass(frozen=True, slots=True)
class Launch:
    run_id: str
    epoch: int
    task_id: str
    spec_version: int
    repository: Path
    base_commit: str | None
    runner_type: str
    requested: RoleProfile
    is_drill: bool

    @property
    def environment(self) -> dict[str, str]:
        return {"AUTOLOOP_RUN_ID": self.run_id, "AUTOLOOP_EPOCH": str(self.epoch)}

    @property
    def worktree_label(self) -> str:
        return f"autoloop-{self.run_id}"


@dataclass(frozen=True, slots=True)
class HostExecution:
    handle: str
    worktree: Path
    pid: int | None = None

    def __post_init__(self) -> None:
        if not self.handle or not self.worktree.is_absolute():
            raise ValueError(
                "an execution needs a host handle and absolute worktree path"
            )
        if self.pid is not None and self.pid <= 0:
            raise ValueError("an execution PID must be positive")


@dataclass(frozen=True, slots=True)
class Completion:
    succeeded: bool
    summary: JSONObject
    head_commit: str | None = None
    log_path: str | None = None

    def __post_init__(self) -> None:
        if self.head_commit is not None and not re.fullmatch(
            r"(?:[0-9a-f]{40}|[0-9a-f]{64})", self.head_commit
        ):
            raise ValueError("completion head must be a full Git commit SHA")


class HostState(StrEnum):
    NOT_STARTED = "not_started"
    LIVE = "live"
    FINISHED = "finished"
    STOPPED = "stopped"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Observation:
    state: HostState
    execution: HostExecution | None = None
    completion: Completion | None = None

    def __post_init__(self) -> None:
        if (
            self.state in {HostState.LIVE, HostState.FINISHED}
            and self.execution is None
        ):
            raise ValueError("observed execution must include its handle and worktree")
        if (self.state == HostState.FINISHED) != (self.completion is not None):
            raise ValueError("a finished execution must include its durable receipt")


class DispatchHost(Protocol):
    """Trusted runner boundary. Calls must be bounded and may not reenter the ledger.

    Observe by the exact launch identity (run ID, epoch and worktree label).
    Consult process, checkout and host receipts. A missing row, process or
    checkout alone is UNKNOWN. NOT_STARTED proves there is no execution or
    pending request; STOPPED proves an old execution cannot resume or write.
    """

    def observe(self, launch: Launch) -> Observation: ...

    def start(self, launch: Launch) -> HostExecution:
        """Start idempotently by run ID, using its environment and worktree label."""
        ...


def _run(db: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    row = db.execute(
        """
        SELECT runs.*, tasks.spec_version AS current_spec, projects.repo_path,
               (SELECT max(history.fencing_epoch) FROM runs AS history
                WHERE history.task_id = runs.task_id) AS current_epoch
        FROM runs JOIN tasks ON tasks.id = runs.task_id
        JOIN projects ON projects.id = tasks.project_id WHERE runs.id = ?
        """,
        (run_id,),
    ).fetchone()
    if row is None:
        raise KeyError(run_id)
    return row


def _check_epoch(row: sqlite3.Row, epoch: int) -> None:
    if (
        type(epoch) is not int
        or row["fencing_epoch"] != epoch
        or row["current_epoch"] != epoch
        or row["spec_version"] != row["current_spec"]
        or row["dispatch_state"] == DispatchState.SUPERSEDED
    ):
        raise StaleDispatch(f"run {row['id']} has a stale epoch or task spec")


def _reservation(row: sqlite3.Row) -> dict:
    value = json.loads(row["allowed_policy_json"])
    return value if isinstance(value, dict) else {}


def _launch(row: sqlite3.Row) -> Launch:
    reservation = _reservation(row)
    return Launch(
        row["id"],
        row["fencing_epoch"],
        row["task_id"],
        row["spec_version"],
        Path(reservation.get("dispatch_checkout", row["repo_path"])).resolve(),
        row["base_commit"],
        row["runner_type"],
        RoleProfile(
            WorkerRole(row["role"]),
            row["requested_provider"],
            row["requested_model"],
            row["requested_effort"],
        ),
        bool(row["is_drill"]),
    )


def _has_launch_evidence(row: sqlite3.Row) -> bool:
    return any(
        row[field] is not None
        for field in ("host_handle", "worktree_path", "pid", "started_at")
    )


def _attach(
    db: sqlite3.Connection, row: sqlite3.Row, execution: HostExecution, now: str
) -> None:
    if (
        (row["host_handle"] is not None and row["host_handle"] != execution.handle)
        or (
            row["worktree_path"] is not None
            and Path(row["worktree_path"]).resolve() != execution.worktree.resolve()
        )
        or (
            row["pid"] is not None
            and execution.pid is not None
            and row["pid"] != execution.pid
        )
    ):
        raise DispatchBlocked(
            "host observation differs from the recorded execution identity"
        )
    db.execute(
        """
        UPDATE runs SET dispatch_state = ?, host_handle = ?, pid = coalesce(?, pid),
                        worktree_path = ?, started_at = coalesce(started_at, ?)
        WHERE id = ?
        """,
        (
            DispatchState.RUNNING
            if row["dispatch_state"] == DispatchState.RUNNING
            or row["heartbeat_at"] is not None
            else DispatchState.SPAWNED,
            execution.handle,
            execution.pid,
            str(execution.worktree.resolve()),
            now,
            row["id"],
        ),
    )


def _complete(
    db: sqlite3.Connection, row: sqlite3.Row, receipt: Completion, now: str
) -> None:
    state = DispatchState.COMPLETED if receipt.succeeded else DispatchState.FAILED
    summary = _json(receipt.summary)
    prior = row["dispatch_state"]
    if prior in {DispatchState.COMPLETED, DispatchState.FAILED}:
        if (prior, row["summary_json"], row["head_commit"], row["log_path"]) != (
            state,
            summary,
            receipt.head_commit,
            receipt.log_path,
        ):
            raise DispatchBlocked("conflicting completion for the same run")
        return
    if prior not in {DispatchState.SPAWNED, DispatchState.RUNNING}:
        raise DispatchBlocked("completion requires a reconciled execution")
    db.execute(
        """
        UPDATE runs SET dispatch_state = ?, ended_at = ?, summary_json = ?,
                        head_commit = ?, log_path = ? WHERE id = ?
        """,
        (state, now, summary, receipt.head_commit, receipt.log_path, row["id"]),
    )


@contextmanager
def _admission_git():
    try:
        yield
    except (OSError, subprocess.SubprocessError) as exc:
        raise DispatchBlocked("could not verify repository or active worktree") from exc


class Dispatcher:
    """A dispatcher and its recovery share one repository-aware SQLite ledger.

    Supply external active checkouts from a trusted runtime inventory if work
    outside this ledger can share its repositories. The callback is read under
    the same write lock as slot admission.
    """

    def __init__(
        self,
        ledger: Ledger,
        host: DispatchHost,
        *,
        active_worktrees: Callable[[Path], Iterable[ActiveWorktree]] | None = None,
    ):
        self.ledger = ledger
        self.host = host
        self._active_worktrees = active_worktrees

    def _now(self) -> str:
        return _timestamp(self.ledger._clock())

    def _observe(self, launch: Launch) -> Observation:
        try:
            return self.host.observe(launch)
        except HostUnavailable:
            return Observation(HostState.UNKNOWN)

    def reserve(
        self,
        task_id: str,
        *,
        expected_version: int,
        verified_base: str,
        requested: RoleProfile,
        runner_type: str,
        is_drill: bool = False,
    ) -> Launch:
        """Commit Phase A and occupy the slot before contacting the launcher."""
        with self.ledger._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            plan = _row(db, task_id)
            policy = _task_policy(plan)
            if task.state != TaskState.READY and not (
                task.state == TaskState.BLOCKED and policy.get("spec_drift")
            ):
                raise DispatchBlocked("task is not eligible for a new execution claim")
            launch = self._reserve(
                db, task, verified_base, requested, runner_type, is_drill
            )
            if "spec_drift" in policy:
                del policy["spec_drift"]
                db.execute(
                    "UPDATE tasks SET policy_override_json = ? WHERE id = ?",
                    (_json(policy), task_id),
                )
            _set_state(db, task, TaskState.IN_PROGRESS)
            return launch

    def reserve_rate_limit_retry(
        self,
        task_id: str,
        *,
        expected_version: int,
        verified_base: str,
        requested: RoleProfile,
        runner_type: str,
        failed_run_id: str,
    ) -> Launch | None:
        """Retry a transient builder failure once without changing the task clock."""
        with self.ledger._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            run = _run(db, failed_run_id)
            _check_epoch(run, run["fencing_epoch"])
            settings = _reservation(run)
            summary = json.loads(run["summary_json"])
            if (
                task.state != TaskState.IN_PROGRESS
                or run["task_id"] != task.id
                or run["role"] != WorkerRole.BUILDER
                or run["dispatch_state"] != DispatchState.FAILED
                or run["ended_at"] is None
                or run["head_commit"] is not None
                or summary.get("route_status") != "rate_limited"
                or summary.get("provider_rate_limit") is not True
                or settings.get("rate_limit_retry")
            ):
                return None
            launch = self._reserve(db, task, verified_base, requested, runner_type, False)
            intent = _reservation(_run(db, launch.run_id))
            intent["rate_limit_retry"] = run["id"]
            for key in ("repair_head", "repair_feedback"):
                if key in settings:
                    intent[key] = settings[key]
            db.execute(
                "UPDATE runs SET allowed_policy_json = ? WHERE id = ?",
                (_json(intent), launch.run_id),
            )
            return launch

    def reserve_review_repair(
        self,
        task_id: str,
        *,
        expected_version: int,
        verified_base: str,
        requested: RoleProfile,
        runner_type: str,
        rejection_run_id: str,
    ) -> Launch | None:
        with self.ledger._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            run = _run(db, rejection_run_id)
            _check_epoch(run, run["fencing_epoch"])
            rejection = db.execute(
                "SELECT commit_sha, summary FROM evidences WHERE id = ? AND task_id = ? "
                "AND spec_version = ? AND kind = 'independent_review_rejection'",
                (f"rejection-{run['id']}", task.id, task.spec_version),
            ).fetchone()
            if task.state != TaskState.IN_PROGRESS or rejection is None:
                raise DispatchBlocked("repair requires a current independent rejection")
            conflicts = self._review_conflicts(db, task)
            if len(conflicts) >= self._review_rejection_limit(db, task.project_id):
                self._diagnose_review_rejections(db, task, run, conflicts)
                return None
            launch = self._reserve(
                db, task, verified_base, requested, runner_type, False
            )
            intent = json.loads(_run(db, launch.run_id)["allowed_policy_json"])
            intent["repair_head"] = rejection["commit_sha"]
            intent["repair_feedback"] = json.loads(rejection["summary"])
            db.execute(
                "UPDATE runs SET allowed_policy_json = ? WHERE id = ?",
                (_json(intent), launch.run_id),
            )
            return launch

    def apply_review_rejection(
        self,
        task_id: str,
        run_id: str,
        *,
        expected_version: int,
    ) -> TaskSnapshot:
        """Count a validated business rejection once and commit its disposition with it."""
        with self.ledger._write() as db:
            task = _task(db, task_id)
            if db.execute(
                "SELECT 1 FROM evidences WHERE id = ? AND task_id = ? AND spec_version = ? "
                "AND kind = 'independent_review_rejection'",
                (f"rejection-{run_id}", task.id, task.spec_version),
            ).fetchone():
                return task
            _check_version(task, expected_version)
            run = _run(db, run_id)
            _check_epoch(run, run["fencing_epoch"])
            summary = json.loads(run["summary_json"])
            reason = summary.get("review_rejection")
            failed_assertions = summary.get("failed_assertions", [])
            if (
                task.state != TaskState.IN_REVIEW
                or run["task_id"] != task.id
                or run["role"] != WorkerRole.VERIFIER
                or run["dispatch_state"] != DispatchState.FAILED
                or run["observation_status"] != "verified"
                or run["is_drill"]
                or run["head_commit"] != run["base_commit"]
                or not isinstance(reason, str)
                or reason not in REVIEW_REJECTIONS
                or not isinstance(failed_assertions, list)
                or any(not isinstance(check, str) for check in failed_assertions)
            ):
                raise DispatchBlocked(
                    "rejection requires the current attested verifier"
                )
            limit = self._review_rejection_limit(db, task.project_id)
            db.execute(
                """
                INSERT INTO evidences
                    (id, task_id, run_id, spec_version, kind, commit_sha, artifact_path,
                     passed, summary)
                VALUES (?, ?, ?, ?, 'independent_review_rejection', ?, ?, 0, ?)
                """,
                (
                    f"rejection-{run_id}",
                    task.id,
                    run_id,
                    task.spec_version,
                    run["base_commit"],
                    run["log_path"],
                    _json(
                        {
                            "reason": reason,
                            "failed_assertions": failed_assertions,
                            **({"user_outcome_evidence": summary["user_outcome_evidence"]}
                               if "user_outcome_evidence" in summary else {}),
                        }
                    ),
                ),
            )
            record_friction(
                db, task_id=task.id, spec_version=task.spec_version,
                kind=FrictionKind.INDEPENDENT_REVIEW_REJECTION, source=run_id,
                details={"reason": reason, "failed_checks": len(failed_assertions)},
                created_at=_timestamp(self.ledger._clock()),
            )
            conflicts = self._review_conflicts(db, task)
            if len(conflicts) >= limit:
                self._diagnose_review_rejections(db, task, run, conflicts)
            else:
                _set_state(db, task, TaskState.IN_PROGRESS)
            return _task(db, task.id)

    @staticmethod
    def _review_rejection_limit(db, project_id):
        project = db.execute(
            "SELECT policy_json FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        limit = json.loads(project["policy_json"]).get("verification_rejection_limit", 2)
        if type(limit) is not int or limit < 1:
            raise DispatchBlocked("verification_rejection_limit must be a positive integer")
        return min(limit, 2)

    def recover_legacy_review_gate(self, task_id: str, *, expected_version: int) -> None:
        """Redirect pending technical gates left by an earlier daemon."""
        with self.ledger._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            if task.state != TaskState.WAITING_HUMAN:
                return
            gate = db.execute(
                """
                SELECT g.id, e.run_id FROM decision_gates g
                JOIN evidences e ON e.task_id = g.task_id AND e.spec_version = g.spec_version
                  AND e.kind = 'independent_review_rejection' AND g.id = 'verification-' || e.run_id
                  AND e.commit_sha = g.exact_commit_sha
                WHERE g.task_id = ? AND g.spec_version = ? AND g.status IN ('open', 'approved')
                  AND g.gate_type = 'decision' AND g.action_kind = 'approve_decision'
                  AND g.target_env = 'local' AND json_extract(g.scope_json, '$.review_run') = e.run_id
                """,
                (task.id, task.spec_version),
            ).fetchone()
            if gate is None:
                return
            run = _run(db, gate["run_id"])
            _check_epoch(run, run["fencing_epoch"])
            conflicts = self._review_conflicts(db, task)
            if not conflicts or conflicts[-1]["run_id"] != run["id"]:
                return
            self._diagnose_review_rejections(db, task, run, conflicts)
            db.execute(
                "UPDATE decision_gates SET status = 'expired' WHERE id = ?", (gate["id"],)
            )

    @staticmethod
    def _review_conflicts(db, task):
        conflicts = []
        for outcome in db.execute(
            """
            SELECT e.id, e.kind, e.run_id, e.commit_sha, e.artifact_path, e.summary
            FROM evidences e JOIN runs r ON r.id = e.run_id
            WHERE e.task_id = ? AND e.spec_version = ? AND r.is_drill = 0
              AND r.role = 'verifier'
              AND e.kind IN ('independent_review', 'independent_review_rejection')
            ORDER BY r.fencing_epoch DESC
            """,
            (task.id, task.spec_version),
        ):
            if outcome["kind"] == "independent_review":
                break
            conflicts.append(
                {
                    "evidence_id": outcome["id"],
                    "run_id": outcome["run_id"],
                    "candidate": outcome["commit_sha"],
                    "artifact_path": outcome["artifact_path"],
                    **json.loads(outcome["summary"]),
                }
            )
        return conflicts[::-1]

    def _diagnose_review_rejections(self, db, task, run, conflicts) -> None:
        from ..web_api.recovery import queue_diagnosis

        row = _row(db, task.id)
        policy = _task_policy(row)
        start = policy.get("start_request") or {}
        builder = db.execute(
            "SELECT * FROM runs WHERE id = ? AND task_id = ? AND spec_version = ?",
            (_reservation(run).get("builder"), task.id, task.spec_version),
        ).fetchone()
        profile = start.get("profile") or {
            field: (builder or run)[f"requested_{field}"]
            for field in ("provider", "model", "effort")
        }
        reason = f"独立复验连续驳回 {len(conflicts)} 轮，已保留候选并转入恢复诊断。"
        queue_diagnosis(
            self.ledger,
            db,
            row,
            policy,
            {"profile": profile, "fallback": start.get("fallback"),
             "head": run["base_commit"], "reason": reason},
            review_conflicts=conflicts,
        )
        policy["execution_blocker"] = reason
        db.execute(
            "UPDATE tasks SET policy_override_json = ? WHERE id = ?",
            (_json(policy), task.id),
        )
        _set_state(db, task, TaskState.BLOCKED)

    def _reserve(
        self,
        db: sqlite3.Connection,
        task: TaskSnapshot,
        base: str,
        requested: RoleProfile,
        runner_type: str,
        is_drill: bool,
    ) -> Launch:
        if runner_type == "local":
            raise DispatchBlocked("local task runner has been retired")
        project = db.execute(
            "SELECT * FROM projects WHERE id = ?", (task.project_id,)
        ).fetchone()
        from ..daemon.execution_mode import dispatch_paused

        plan = _row(db, task.id)
        policy = _task_policy(plan)
        if project["paused"] or (task.state in (TaskState.READY, TaskState.BLOCKED)
                                and dispatch_paused(project["policy_json"], policy)):
            raise DispatchBlocked("project is paused", reason="dispatch_paused")
        repo = Path(project["repo_path"]).resolve()
        if (
            plan["archetype"] == "human"
            or policy.get("humanGateActions")
            or policy.get("plan_children")
        ):
            raise DispatchBlocked("task requires a human action or plan rollup")
        scope = read_paths(json.loads(plan["write_scope_json"]))
        prerequisites = read_paths(json.loads(plan["prerequisites_json"]))
        _unblocked(db, task.id)
        with _admission_git():
            if checkout_root(repo) != repo:
                raise DispatchBlocked("registered repository must be a checkout root")
            validate_baseline(repo, project["integration_branch"], base, prerequisites)
            amendment_base = Planner(self.ledger, repo)._check_amendment_dependencies(
                db, plan, policy
            )
            if amendment_base is not None and amendment_base[1] != base:
                raise DispatchBlocked("amendments were checked on a different baseline")
            identity = repository_identity(repo)
            self._check_slots(db, repo, identity, base, task.id, scope, read_only=requested == REGISTERED_CHECKS)
            validate_baseline(repo, project["integration_branch"], base, ())
        epoch = db.execute(
            "SELECT coalesce(max(fencing_epoch), 0) + 1 FROM runs WHERE task_id = ?",
            (task.id,),
        ).fetchone()[0]
        launch = Launch(
            uuid4().hex,
            epoch,
            task.id,
            task.spec_version,
            repo,
            base,
            runner_type,
            requested,
            is_drill,
        )
        db.execute(
            """
            INSERT INTO runs (id, task_id, spec_version, fencing_epoch, is_drill, role,
                              runner_type, dispatch_state, base_commit, requested_provider,
                              requested_model, requested_effort, allowed_policy_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                launch.run_id,
                task.id,
                task.spec_version,
                epoch,
                is_drill,
                requested.role,
                runner_type,
                DispatchState.INTENT_WRITTEN,
                base,
                requested.provider,
                requested.model,
                requested.effort,
                json.dumps(
                    {
                        "dispatch_write_scope": scope,
                        "dispatch_checkout": str(repo),
                        "dispatch_repository": str(identity),
                    }
                ),
            ),
        )
        return launch

    def _check_slots(
        self,
        db: sqlite3.Connection,
        repo: Path,
        identity: Path,
        base: str,
        task_id: str,
        scope: tuple[str, ...],
        *, read_only: bool = False,
    ) -> None:
        registered = registered_worktrees(repo)
        projects = {
            project["id"]: project["max_concurrent"]
            for project in db.execute(
                "SELECT id, max_concurrent, repo_path FROM projects"
            )
            if Path(project["repo_path"]).resolve() in registered
        }
        limits = list(projects.values())
        occupants: set[str] = set()
        scopes: list[tuple[str, ...] | None] = []
        paths: set[Path] = set()
        unassigned: set[Path] = set()
        unknown_scopes: set[str] = set()
        # INFLIGHT is a fixed enum tuple. Frozen runs retain their reservations.
        candidates = db.execute(
            f"""
            SELECT runs.id, runs.task_id, runs.worktree_path, runs.allowed_policy_json,
                   tasks.project_id, tasks.write_scope_json, projects.max_concurrent
            FROM runs JOIN tasks ON tasks.id = runs.task_id
            JOIN projects ON projects.id = tasks.project_id
            WHERE {OCCUPIED}
            """,
            INFLIGHT,
        )
        for run in candidates:
            policy = _reservation(run)
            if run["project_id"] not in projects and policy.get(
                "dispatch_repository"
            ) != str(identity):
                continue
            limits.append(run["max_concurrent"])
            occupants.add(run["task_id"])
            reserved = read_paths(policy.get("dispatch_write_scope", []))
            current = read_paths(json.loads(run["write_scope_json"]))
            scopes.append((*reserved, *current) if reserved and current else None)
            if not reserved or not current:
                unknown_scopes.add(run["task_id"])
            if run["worktree_path"]:
                paths.add(Path(run["worktree_path"]).resolve())
            else:
                observed = self._observe(_launch(_run(db, run["id"])))
                if observed.execution is not None:
                    paths.add(observed.execution.worktree.resolve())
                elif observed.state not in {HostState.NOT_STARTED, HostState.STOPPED}:
                    raise DispatchBlocked(
                        "cannot account for an occupied run's worktree",
                        reason="worktree_liveness_unverified",
                        blockers=(run["task_id"],),
                    )
        target = _row(db, task_id)
        target_group = _task_policy(target).get("serial_group")
        for workspace in db.execute(
            f"""SELECT t.* FROM tasks t
                WHERE json_extract(t.policy_override_json,'$.workspace_run.status')
                IN ({','.join('?' for _ in WORKSPACE_OCCUPIED)})""", WORKSPACE_OCCUPIED,
        ):
            if workspace["project_id"] not in projects:
                continue
            occupants.add(workspace["id"])
            policy = _task_policy(workspace)
            job = policy["workspace_run"]
            if worktree := job.get("worktree") or job.get("check_worktree"):
                paths.add(Path(worktree).resolve())
            if wait := wait_for_scope(target_group, () if read_only else scope or None,
                                      [(policy.get("serial_group"), task_write_scope(workspace, policy))]):
                raise DispatchBlocked("workspace session holds a conflicting write reservation",
                                      reason={
                                          "serial_group": "serial_group",
                                          "scope_overlap": "write_scope_conflict",
                                      }.get(wait, "missing_write_scope_on_blocker"),
                                      blockers=(workspace["id"],))
        if self._active_worktrees is not None:
            for active in self._active_worktrees(repo):
                path = active.path.resolve()
                if active.task_id is not None:
                    occupants.add(active.task_id)
                    scopes.append(active.write_scope)
                    if active.write_scope is None:
                        unknown_scopes.add(active.task_id)
                elif active.write_scope is None:
                    if path not in paths:
                        unassigned.add(path)
                    continue
                else:
                    scopes.append(active.write_scope)
                paths.add(path)
        if task_id in occupants:
            raise DispatchBlocked(
                "task already occupies a repository slot",
                reason="task_already_reserved",
                blockers=(task_id,),
            )
        if len(occupants) >= min(limits):
            raise DispatchBlocked(
                "repository concurrency limit reached",
                reason="repository_capacity",
                blockers=tuple(sorted(occupants)),
            )
        if read_only:
            return
        try:
            check_conflicts(repo, base, scope, scopes, paths, unassigned=unassigned - paths)
        except DispatchBlocked as exc:
            if exc.reason == "missing_write_scope_on_blocker":
                exc.blockers = tuple(sorted(unknown_scopes))
            raise

    def spawn(self, run_id: str, epoch: int) -> DispatchState:
        """Run Phase B against the authoritative host, including safe retries."""
        from .recovery import reconcile_run

        return reconcile_run(self, run_id, epoch=epoch)

    def takeover(
        self, run_id: str, epoch: int, *, expected_version: int, verified_base: str
    ) -> Launch:
        """Fence an explicitly replaced run after the host proves it cannot still write."""
        with self.ledger._write() as db:
            row = _run(db, run_id)
            _check_epoch(row, epoch)
            task = _task(db, row["task_id"])
            _check_version(task, expected_version)
            if (
                row["dispatch_state"] not in INFLIGHT
                or task.state != TaskState.IN_PROGRESS
            ):
                raise DispatchBlocked(
                    "takeover requires an in-flight run on an InProgress task"
                )
            launch = _launch(row)
            observed = self._observe(launch)
            if observed.state != HostState.STOPPED and not (
                observed.state == HostState.NOT_STARTED
                and not _has_launch_evidence(row)
            ):
                raise DispatchBlocked(
                    "takeover requires proof the previous execution cannot write"
                )
            db.execute(
                "UPDATE runs SET dispatch_state = ?, ended_at = ? WHERE id = ?",
                (DispatchState.SUPERSEDED, self._now(), run_id),
            )
            return self._reserve(
                db,
                task,
                verified_base,
                launch.requested,
                launch.runner_type,
                launch.is_drill,
            )

    def mark_running(self, run_id: str, epoch: int) -> None:
        with self.ledger._write() as db:
            row = _run(db, run_id)
            _check_epoch(row, epoch)
            if row["dispatch_state"] not in {
                DispatchState.SPAWNED,
                DispatchState.RUNNING,
            }:
                raise DispatchBlocked("running update requires a spawned execution")
            db.execute(
                "UPDATE runs SET dispatch_state = ?, heartbeat_at = ? WHERE id = ?",
                (DispatchState.RUNNING, self._now(), run_id),
            )

    def record_completion(self, run_id: str, epoch: int, receipt: Completion) -> None:
        with self.ledger._write() as db:
            row = _run(db, run_id)
            _check_epoch(row, epoch)
            _complete(db, row, receipt, self._now())

    def advance_to_review(
        self, run_id: str, epoch: int, *, expected_version: int
    ) -> TaskSnapshot:
        """Advance an InProgress task on behalf of its current successful run."""
        with self.ledger._write() as db:
            row = _run(db, run_id)
            _check_epoch(row, epoch)
            task = _task(db, row["task_id"])
            _check_version(task, expected_version)
            if (
                row["dispatch_state"] != DispatchState.COMPLETED
                or task.state != TaskState.IN_PROGRESS
            ):
                raise DispatchBlocked(
                    "review requires a completed run on an InProgress task"
                )
            plan = _row(db, task.id)
            _verified_planner_run(db, plan, run_id, epoch)
            if (
                row["role"] not in {WorkerRole.BUILDER, WorkerRole.FIX}
                or row["head_commit"] is None
                or _task_policy(plan).get("plan_children")
            ):
                raise DispatchBlocked(
                    "review requires a completed builder or fix result"
                )
            _unblocked(db, task.id)
            _set_state(db, task, TaskState.IN_REVIEW)
            return _task(db, task.id)

"""Drive the ledger's lifecycle from local wakeups and bounded fallback polls."""

import json
import logging
import sqlite3
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from uuid import uuid4

from pydantic import ValidationError

from ..db.ledger import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    VersionConflict,
    _json,
    _set_state,
    _task,
    _timestamp,
)
from ..dispatch.conflict_gate import (
    DispatchBlocked,
    read_paths,
    validate_baseline,
)
from ..merge.refinery import (
    Refinery,
    pytest_partition,
)
from ..merge.worktree import WorktreeManager
from ..models import (
    RoleProfile,
    TaskState,
    WorkerRole,
)
from ..planner.delivery_contract import manual_closeout_sql
from ..planner.replan import Planner, _unblocked
from ..planner.validator import Criterion
from .execution_mode import (
    dispatch_paused,
    uses_workspace,
    workspace_request,
)
from .inbox import DecisionInbox
from .queued_starts import (
    content_key,
    migrate_authorized_queue,
)

_LOG = logging.getLogger(__name__)
_BLOCKERS = "('hard_blocks','contract_then_parallel','parent_rollup')"


def verification_pytest_partition(check: Criterion):
    if check.target in ("autoloop:pytest-fast", "autoloop:pytest-slow"):
        return pytest_partition(check.argv)
    return None


@dataclass(frozen=True)
class Schedule:
    builder: RoleProfile
    verifier: RoleProfile
    assertions: tuple[tuple[str, ...], ...]
    optional_assertions: tuple[tuple[str, ...], ...] = ()

    def __post_init__(self):
        if (
            self.builder.role != WorkerRole.BUILDER
            or self.verifier.role != WorkerRole.VERIFIER
        ):
            raise ValueError("distinct builder and verifier roles are required")


class Daemon:
    def __init__(
        self,
        ledger: Ledger,
        project_id: str,
        runtime,
        schedule: Schedule,
        state: Path,
        *,
        send: Callable[[tuple[dict, ...]], dict[str, str]] | None = None,
        half_hour_batches: bool = False,
    ):
        self.ledger = ledger
        self.project_id = project_id
        self.runtime = runtime if isinstance(runtime, dict) else getattr(runtime, "settings", {})
        self.schedule = schedule
        with closing(ledger._connect()) as db:
            project = db.execute(
                "SELECT * FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
        if project is None:
            raise ValueError("configure an existing project first")
        self.worktrees = WorktreeManager(
            project["repo_path"],
            default_branch=project["default_branch"],
            protected_paths=(state,),
        )
        self.refinery = Refinery(ledger, self.worktrees, state / "merge")
        self.planner = Planner(ledger, self.worktrees.repo)
        self.inbox = DecisionInbox(ledger)
        self.send = send
        self.half_hour_batches = half_hour_batches
        self.started = False

    def startup(self) -> dict:
        self.refinery.recover()
        self.started = True
        return {}

    def tick(self) -> bool:
        if not self.started:
            self.startup()
        else:
            self.refinery.recover()
        migrated = migrate_authorized_queue(self.ledger, self.project_id, self.runtime)
        with closing(self.ledger._connect()) as db:
            project = db.execute(
                "SELECT paused,policy_json FROM projects WHERE id=?", (self.project_id,)
            ).fetchone()
            rows = db.execute(
                """
                SELECT * FROM tasks WHERE project_id=?
                  AND json_extract(policy_override_json,'$.workspace_run') IS NULL
                  AND (archetype IS NOT NULL OR json_extract(policy_override_json,'$.plan_children') IS NOT NULL)
                  AND state IN ('Ready','InProgress','InReview','Todo','Blocked')
                ORDER BY priority,rowid
                """,
                (self.project_id,),
            ).fetchall()
        if not project["paused"]:
            for task in rows:
                try:
                    self._advance(task, project["policy_json"])
                except (
                    DispatchBlocked, InvalidTransition, ApprovalDenied, VersionConflict,
                    OSError, SubprocessError, ValidationError, ValueError,
                ) as exc:
                    _LOG.debug("task %s waiting (%s)", task["id"], type(exc).__name__)
            self._clean()
        if self.send is not None:
            try:
                self.inbox.deliver(
                    self.project_id, "local", self.send, half_hour_batches=self.half_hour_batches
                )
            except OSError:
                _LOG.warning("delivery batch requires receipt read-back")
        with closing(self.ledger._connect()) as db:
            versions = dict(db.execute(
                "SELECT id, version FROM tasks WHERE project_id=?", (self.project_id,)
            ))
        return bool(migrated) or any(task["version"] != versions.get(task["id"]) for task in rows)

    def _enqueue_plan_session(self, task, policy):
        """Claim a confirmed plan step for the same tool-enabled runner as a board start."""
        if task["archetype"] == "human" or policy.get("humanGateActions"):
            raise DispatchBlocked("task requires a human action")
        with self.worktrees.lock(), self.worktrees._hold_verified_base() as base:
            with self.ledger._write() as db:
                current = _task(db, task["id"])
                if current.version != task["version"]:
                    return
                _unblocked(db, task["id"])
                project = db.execute(
                    "SELECT paused,policy_json,integration_branch FROM projects WHERE id=?",
                    (task["project_id"],),
                ).fetchone()
                if project["paused"] or dispatch_paused(project["policy_json"], policy):
                    return
                validate_baseline(self.worktrees.repo, project["integration_branch"], base,
                                  read_paths(json.loads(task["prerequisites_json"])))
                amendment = self.planner._check_amendment_dependencies(db, task, policy)
                if amendment is not None and amendment[1] != base:
                    raise VersionConflict("plan dependencies changed during admission")
                start = policy.get("start_request")
                if not start and (activation := policy.get("confirmed_execution")):
                    from ..web_api.starts import project_pickup_request

                    start = project_pickup_request(
                        db, task, policy, activation, self.runtime, project["policy_json"], self.ledger._clock(),
                    )
                    if not start:
                        return
                    start["scope"] = "task"  # The confirmed plan authorizes its exact member.
                    policy["start_request"] = start
                if not start:
                    profile = self.schedule.builder
                    start = policy["start_request"] = {
                        "key": uuid4().hex, "scope": "task", "agent": "default",
                        "authorized_at": _timestamp(self.ledger._clock()), "content": content_key(task),
                        "profile": {"provider": profile.provider, "model": profile.model, "effort": profile.effort},
                    }
                start["status"] = "queued"
                job = workspace_request(task, task["project_id"], start["key"], start["profile"])
                if start.get("fallback"):
                    job["fallback"] = start["fallback"]
                job.update(planned=True, base=base)
                policy["workspace_run"] = job
                policy.pop("spec_drift", None)
                db.execute("""UPDATE tasks SET state='Ready', policy_override_json=?,updated_at=?,
                              version=version+1 WHERE id=?""",
                           (_json(policy), _timestamp(self.ledger._clock()), task["id"]))

    def _advance(self, task: sqlite3.Row, project_policy: str) -> None:
        policy = json.loads(task["policy_override_json"])
        if (policy.get("board_reopen_requires_start")
                or policy.get("automation_hold")
                or (policy.get("lane") in ("external_wait", "roadmap")
                    and (policy.get("manual_gate") or policy.get("deferred_scope")
                         or task["archetype"] == "human"))
                or dispatch_paused(project_policy, policy)):
            return
        if policy.get("plan_children") and task["state"] == TaskState.IN_REVIEW:
            # A previously verified aggregate can still be finalized from its receipt.
            self._advance_parent(task)
            return
        if (not uses_workspace(self.runtime, policy, project_policy)
                or (policy.get("start_request") or {}).get("status") == "unavailable"):
            return
        if task["state"] == TaskState.TODO:
            self._unlock(task)
        elif policy.get("plan_children"):
            self._advance_parent(task)
        elif task["archetype"] and (task["state"] == TaskState.READY
                                   or task["state"] == TaskState.BLOCKED and policy.get("spec_drift")):
            self._enqueue_plan_session(task, policy)

    def _advance_parent(self, task) -> None:
        if task["state"] == TaskState.IN_REVIEW:
            with self.worktrees.lock(), self.worktrees._hold_verified_base() as tip:
                self._finish_parent(task["id"], task["version"], tip)
        elif task["state"] == TaskState.IN_PROGRESS:
            self._begin_parent_review(task)

    def _begin_parent_review(self, task) -> None:
        with self.worktrees.lock(), self.worktrees._hold_verified_base() as tip:
            with self.ledger._write() as db:
                current = _task(db, task["id"])
                if current.version != task["version"]:
                    return
                _unblocked(db, current.id)
                children = db.execute(
                    """
                    SELECT t.* FROM tasks t JOIN task_dependencies d ON t.id = d.blocker_task_id
                    WHERE d.task_id = ? AND d.relation_type = 'parent_rollup'
                    """,
                    (current.id,),
                ).fetchall()
                if not children or any(
                    child["state"] != TaskState.DONE for child in children
                ):
                    return
                for child in children:
                    if child["archetype"] != "human":
                        self._bind_child_merge(db, child, tip)
                policy = json.loads(task["policy_override_json"])
                if not (json.loads(task["acceptance_criteria_json"]) or policy.get("observations")):
                    return
                activation = policy.get("confirmed_execution")
                if not activation:
                    # Confirmations written before the parent stored its authorization
                    # can reuse the same scope already retained by every executing child.
                    child_activations = [
                        json.loads(child["policy_override_json"]).get("confirmed_execution")
                        for child in children if child["archetype"] != "human"
                    ]
                    if (child_activations and child_activations[0]
                            and all(value == child_activations[0] for value in child_activations)):
                        activation = child_activations[0]
                if activation:
                    from ..web_api.starts import project_pickup_request

                    project = db.execute(
                        "SELECT policy_json FROM projects WHERE id=?", (task["project_id"],)
                    ).fetchone()
                    start = project_pickup_request(
                        db, task, policy, activation, self.runtime, project["policy_json"], self.ledger._clock(),
                    )
                    if start is None:
                        return
                    start["scope"] = "task"
                    policy["confirmed_execution"] = activation
                    policy["start_request"] = start
                    job = workspace_request(task, task["project_id"], start["key"], start["profile"])
                else:
                    profile = self.schedule.builder
                    job = workspace_request(task, task["project_id"], uuid4().hex, {
                        "provider": profile.provider, "model": profile.model, "effort": profile.effort,
                    })
                job.update(planned=True, base=tip, integration_check=True)
                policy["workspace_run"] = job
                policy["intent"] = "verify"
                # The children own implementation. This session verifies the integrated tree.
                # Existing browser/readback parents keep their observation contract.
                if not policy.get("observations"):
                    policy["execution_mode"] = "regression"
                db.execute(
                    """UPDATE tasks SET policy_override_json=?,write_scope_json='[]',
                       version=version+1 WHERE id=?""",
                    (_json(policy), task["id"]),
                )

    def _bind_child_merge(self, db, child, tip: str) -> None:
        policy = json.loads(child["policy_override_json"])
        receipt = policy.get("workspace_run", {})
        if (policy.get("deliverable") == "readback" and receipt.get("status") == "done"
                and receipt.get("observations") and all(item["passed"] for item in receipt["observations"])
                and self.worktrees.is_ancestor(receipt["base"], tip)):
            return
        # The daemon uses Refinery for CAS. Bind its promoted receipt to the
        # verified builder the Planner checks, using the original review link.
        db.execute(
            """
            INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary)
            SELECT 'planner-' || e.id, e.task_id, b.id, e.spec_version,
                   'planner_merge', e.commit_sha, 1, 'Refinery receipt ' || e.id
            FROM evidences e
            JOIN evidences review ON review.id = json_extract(e.summary, '$.review_evidence_id')
              AND review.task_id = e.task_id AND review.spec_version = e.spec_version
              AND review.passed = 1
            LEFT JOIN runs v ON review.kind = 'independent_review'
              AND v.id = review.run_id AND v.task_id = e.task_id
              AND v.spec_version = e.spec_version AND v.role = 'verifier'
              AND v.dispatch_state = 'completed' AND v.is_drill = 0
              AND v.observation_status = 'verified' AND v.head_commit = review.commit_sha
            JOIN runs b ON b.id = CASE
                  WHEN review.kind = 'verification_waiver' AND ? = 'T0' THEN review.run_id
                  ELSE json_extract(v.allowed_policy_json, '$.builder') END
              AND b.task_id = e.task_id AND b.spec_version = e.spec_version
              AND b.head_commit = review.commit_sha
            WHERE e.task_id = ? AND e.spec_version = ? AND e.kind = 'refinery'
              AND e.passed = 1 AND json_extract(e.summary, '$.status') = 'promoted'
              AND json_extract(e.summary, '$.candidate_sha') = e.commit_sha
            ON CONFLICT (id) DO NOTHING
            """,
            (child["verification_tier"], child["id"], child["spec_version"]),
        )
        self.planner._check_merge_evidence(db, child, tip)

    def _finish_parent(self, task_id: str, version: int, tip: str) -> None:
        with self.ledger._write() as db:
            current = _task(db, task_id)
            if current.version != version or current.state != TaskState.IN_REVIEW:
                return
            evidence = db.execute(
                """
                SELECT e.commit_sha FROM evidences e JOIN runs r ON r.id = e.run_id
                WHERE e.task_id = ? AND e.spec_version = ? AND e.kind = 'parent_verification'
                  AND e.passed = 1 AND r.dispatch_state = 'completed'
                  AND r.fencing_epoch = (SELECT max(fencing_epoch) FROM runs WHERE task_id = e.task_id)
                """,
                (current.id, current.spec_version),
            ).fetchone()
            if evidence is None or not self.worktrees.is_ancestor(
                evidence["commit_sha"], tip
            ):
                return
            # All changes are already integrated; only the aggregate ledger
            # state advances. Never create or promote a second Git candidate.
            _set_state(db, current, TaskState.MERGING)
            _set_state(db, _task(db, current.id), TaskState.DONE)

    def _unlock(self, task) -> None:
        if not task["archetype"]:
            return
        tip = self.worktrees.verified_base()
        requirements = json.loads(task["prerequisites_json"])
        if not isinstance(requirements, list) or not all(
            isinstance(path, str) for path in requirements
        ):
            return
        validate_baseline(
            self.worktrees.repo, "autoloop/integration", tip, requirements
        )
        with self.ledger._write() as db:
            current = _task(db, task["id"])
            if current.version != task["version"]:
                return
            _unblocked(db, current.id)
            blockers = db.execute(
                f"""
                SELECT b.id, b.project_id, b.state, e.commit_sha,
                    ({manual_closeout_sql('b')}) IS NOT NULL AS manual_delivery,
                    json_extract(b.policy_override_json,'$.workspace_run.status') = 'done' AND (
                        json_extract(b.policy_override_json,'$.deliverable')
                            IN ('text','file','browser','computer','readback')
                        OR json_extract(b.policy_override_json,'$.execution_mode') = 'regression'
                    ) AS delivered FROM task_dependencies d
                JOIN tasks b ON b.id = d.blocker_task_id
                LEFT JOIN evidences e ON e.task_id = b.id AND e.spec_version = b.spec_version
                    AND e.kind IN ('refinery', 'parent_verification', 'registered_validation') AND e.passed = 1
                WHERE d.task_id = ? AND d.relation_type IN {_BLOCKERS}
            """,
                (current.id,),
            ).fetchall()
            integrated = {
                row["id"]
                for row in blockers
                if row["project_id"] == self.project_id
                and row["state"] == TaskState.DONE
                and (row["manual_delivery"] or row["delivered"]
                     or row["commit_sha"] and self.worktrees.is_ancestor(row["commit_sha"], tip))
            }
            if integrated == {row["id"] for row in blockers}:
                _set_state(db, current, TaskState.READY)

    def _clean(self) -> None:
        with closing(self.ledger._connect()) as db:
            attempts = db.execute(
                """
                SELECT e.id, e.summary FROM evidences e JOIN tasks t ON t.id = e.task_id
                WHERE t.project_id = ? AND t.state = 'Done' AND e.spec_version = t.spec_version
                    AND e.kind = 'refinery' AND e.passed = 1
            """,
                (self.project_id,),
            ).fetchall()
        for attempt in attempts:
            path = self.refinery.evidence_dir / attempt["id"] / "candidate"
            if (
                path == Path(json.loads(attempt["summary"])["worktree"])
                and path.exists()
            ):
                try:
                    self.worktrees.cleanup(path, is_active=lambda _: False)
                except (OSError, SubprocessError):
                    _LOG.warning("retained completed candidate worktree")

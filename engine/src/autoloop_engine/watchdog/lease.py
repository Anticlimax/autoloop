"""Derive execution liveness from host proof and fenced ledger reservations."""

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from ..db.ledger import _set_state, _task, _timestamp
from ..dispatch.conflict_gate import DispatchBlocked
from ..dispatch.dispatcher import (
    INFLIGHT,
    OCCUPIED,
    Dispatcher,
    HostState,
    Observation,
    _attach,
    _launch,
    _run,
)
from ..models import DispatchState, TaskState


class LeaseView(StrEnum):
    LIVE = "live_running"
    ROLLUP = "waiting_rollup"
    STALLED = "stalled_no_worker"
    RESERVED = "reserved_or_unverified"


def _age(reference: str, now: datetime) -> timedelta | None:
    try:
        return now - datetime.fromisoformat(reference)
    except (TypeError, ValueError):
        return None


def expired(reference: str, now: datetime, ttl: timedelta) -> bool:
    age = _age(reference, now)
    return age is not None and age >= ttl


@dataclass(frozen=True)
class Lease:
    observation: HostState
    heartbeat: str | None
    reference: str

    def view(self, now: datetime, ttl: timedelta) -> LeaseView:
        if self.observation == HostState.LIVE and self.heartbeat:
            age = _age(self.heartbeat, now)
            if age is not None and timedelta(0) <= age < ttl:
                return LeaseView.LIVE
        if self.observation == HostState.STOPPED and expired(self.reference, now, ttl):
            return LeaseView.STALLED
        return LeaseView.RESERVED


def _observe(dispatcher: Dispatcher, run: sqlite3.Row) -> Observation:
    # The daemon's recovery adapter can present a finished parent review as LIVE
    # while its receipt is pending. Liveness uses the raw host observation.
    try:
        return Dispatcher._observe(dispatcher, _launch(run))
    except (OSError, TypeError, ValueError):
        return Observation(HostState.UNKNOWN)


def _renew(db, run, observed, stamp) -> bool:
    if run["dispatch_state"] not in INFLIGHT or (
        run["fencing_epoch"] != run["current_epoch"]
        or run["spec_version"] != run["current_spec"]
    ):
        return False
    try:
        _attach(db, run, observed.execution, stamp)
    except DispatchBlocked:
        return False
    db.execute("UPDATE runs SET heartbeat_at = ? WHERE id = ?", (stamp, run["id"]))
    return True


def reconcile_leases(
    db,
    dispatcher: Dispatcher,
    project_id: str,
    now: datetime,
    ttl: timedelta,
    first_seen: dict,
    external_tasks: set[str] | None,
) -> tuple[dict[str, LeaseView], list[dict], set[str]]:
    """Observe and update under the same write lock as reserve, spawn and fencing."""
    stamp = _timestamp(now)
    seen = {}
    queue = {}
    events = []
    reservations = set()
    rollups = set()
    pending_rollups = set()
    for row in db.execute(
        """
        SELECT d.task_id, b.state FROM task_dependencies d
        JOIN tasks t ON t.id = d.task_id JOIN tasks b ON b.id = d.blocker_task_id
        WHERE t.project_id = ? AND d.relation_type = 'parent_rollup'
        """,
        (project_id,),
    ):
        rollups.add(row["task_id"])
        if row["state"] != TaskState.DONE:
            pending_rollups.add(row["task_id"])

    occupied = defaultdict(list)
    for row in db.execute(
        f"""
        SELECT runs.id, runs.task_id FROM runs JOIN tasks ON tasks.id = runs.task_id
        WHERE tasks.project_id = ? AND {OCCUPIED} ORDER BY runs.fencing_epoch DESC
        """,
        (project_id, *INFLIGHT),
    ):
        occupied[row["task_id"]].append(row["id"])
    terminal = {
        row["task_id"]: row
        for row in db.execute(
            """
            SELECT r.task_id, r.dispatch_state, r.ended_at FROM runs r
            JOIN tasks t ON t.id = r.task_id
            WHERE t.project_id = ? AND r.spec_version = t.spec_version AND r.is_drill = 0
              AND r.fencing_epoch = (SELECT max(x.fencing_epoch) FROM runs x
                                     WHERE x.task_id = r.task_id AND x.is_drill = 0)
            """,
            (project_id,),
        )
    }
    tasks = db.execute(
        "SELECT id, version, state, policy_override_json FROM tasks WHERE project_id = ?",
        (project_id,),
    )
    for task in tasks:
        task_id = task["id"]
        latest = terminal.get(task_id)
        policy = json.loads(task["policy_override_json"])
        plans_children = isinstance(policy, dict) and policy.get("plan_children")
        external_hold = external_tasks is None or task_id in external_tasks
        workspace = policy.get("workspace_run", {}) if isinstance(policy, dict) else {}
        owns_workspace = workspace.get("status") in ("starting", "running", "waiting", "checking", "stopping")
        # The T3 broker owns this lease and its transitions. A real native run
        # is reconciled below, but a T3 attempt must never become a native ghost.
        holds = external_hold or owns_workspace
        live = False
        released = False
        for run_id in occupied[task_id]:
            run = _run(db, run_id)
            observed = _observe(dispatcher, run)
            if observed.state == HostState.LIVE:
                if _renew(db, run, observed, stamp) and not run["is_drill"]:
                    live |= (
                        Lease(HostState.LIVE, stamp, stamp).view(now, ttl)
                        == LeaseView.LIVE
                    )
                holds = True
                continue
            # A pending intent may still be launched by recovery. A disappeared
            # launch with prior evidence also lacks positive proof of its exit.
            if observed.state != HostState.STOPPED or run["is_drill"] or external_hold:
                holds = True
                continue
            key = f"run:{run_id}"
            seen[key] = first_seen.get(key, stamp)
            reference = run["heartbeat_at"] or run["started_at"] or seen[key]
            lease = Lease(observed.state, run["heartbeat_at"], reference)
            if lease.view(now, ttl) != LeaseView.STALLED:
                holds = True
                continue
            if observed.execution is not None and (
                run["host_handle"] not in (None, observed.execution.handle)
                or run["pid"] not in (None, observed.execution.pid)
                or run["worktree_path"]
                not in (None, str(observed.execution.worktree.resolve()))
            ):
                holds = True
                continue
            db.execute(
                "UPDATE runs SET dispatch_state = ?, ended_at = ? WHERE id = ?",
                (DispatchState.SUPERSEDED, stamp, run_id),
            )
            released = True
            events.append(
                {
                    "event": "lease_released",
                    "reason": "lease_expired_ghost",
                    "task_id": task_id,
                    "run_id": run_id,
                    "fencing_epoch": run["fencing_epoch"],
                }
            )

        if holds:
            reservations.add(task_id)
            queue[task_id] = LeaseView.LIVE if live else LeaseView.RESERVED
        elif task["state"] != TaskState.IN_PROGRESS:
            continue
        elif task_id in pending_rollups:
            queue[task_id] = LeaseView.ROLLUP
        elif latest and latest["dispatch_state"] in (
            DispatchState.COMPLETED,
            DispatchState.FAILED,
        ):
            continue  # A receipt awaits consumption, with no live worker.
        elif task_id not in rollups and not plans_children:
            # Every engine launch has a durable intent. A runless legacy row
            # gets a grace period measured from the first observation.
            key = f"task:{task_id}:{task['version']}"
            seen[key] = first_seen.get(key, stamp)
            reference = (
                latest["ended_at"] if latest and latest["ended_at"] else seen[key]
            )
            if released or expired(reference, now, ttl):
                _set_state(db, _task(db, task_id), TaskState.BLOCKED)
                queue[task_id] = LeaseView.STALLED
                events.append(
                    {
                        "event": LeaseView.STALLED,
                        "reason": "lease_expired_ghost",
                        "task_id": task_id,
                    }
                )

    first_seen.clear()
    first_seen.update(seen)
    return queue, events, reservations

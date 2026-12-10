"""Durable per-project patrol state, deferrals and zero-concurrency alerts."""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from subprocess import SubprocessError

from ..db.activity import record_dispatch_wait
from ..db.ledger import _json, _set_state, _task, _timestamp
from ..dispatch.conflict_gate import DispatchBlocked, registered_worktrees
from ..dispatch.dispatcher import INFLIGHT, OCCUPIED, Dispatcher
from ..models import TaskState
from ..planner.delivery_contract import BLOCKING
from ..planner.target_availability import waiting_for_target
from .lease import LeaseView, expired, reconcile_leases

_LOG = logging.getLogger(__name__)
_DEFERRABLE = frozenset(
    {
        "prereq_missing",
        "stale_worktree_lock",
        "missing_write_scope_on_blocker",
        "repository_capacity",
        "serial_group",
        "write_scope_conflict",
    }
)
_TRIPPABLE = frozenset(
    {
        "credentials_missing",
        "environment_unavailable",
        "parse_error",
        "rate_limited",
    }
)


@dataclass(frozen=True)
class Reason:
    code: str
    blockers: tuple[str, ...] = ()
    cause: tuple = ()

    def payload(self) -> dict:
        return {"reason": self.code, "blockers": list(self.blockers)}

    @classmethod
    def from_error(
        cls, code: str, error: Exception, blockers: tuple[str, ...] = ()
    ) -> "Reason":
        # A public reason can cover several failures. Compare the failure
        # site and typed status without persisting exception messages or argv.
        cause = error.__cause__ or error
        trace = cause.__traceback__
        while trace is not None and trace.tb_next is not None:
            trace = trace.tb_next
        site = ()
        if trace is not None:
            frame = trace.tb_frame
            site = (
                frame.f_globals.get("__name__"),
                frame.f_code.co_qualname,
                trace.tb_lineno,
            )
        return cls(
            code,
            blockers,
            (
                type(cause).__name__,
                *site,
                getattr(cause, "errno", None),
                getattr(cause, "returncode", None),
            ),
        )


@dataclass(frozen=True)
class Scan:
    number: int
    deferred_tasks: frozenset[str]


def _epoch(state: dict, signature: str | None) -> int:
    if signature is None or signature != state.get("signature"):
        state["state_epoch"] = state.get("state_epoch", 0) + 1
        state["signature"] = signature
        state["defer"] = {}
    return state["state_epoch"]


def _deferred(state: dict, task_id: str, now: datetime) -> Reason | None:
    entry = state.get("defer", {}).get(task_id)
    if (
        entry
        and entry["epoch"] == state["state_epoch"]
        and not expired(entry["since"], now, timedelta(seconds=30))
    ):
        return Reason(entry["reason"], tuple(entry["blockers"]))
    state.get("defer", {}).pop(task_id, None)
    return None


def _same_cause(
    previous: dict | None, reason: Reason, version: int, head: list
) -> bool:
    return previous is not None and (
        previous["reason"],
        previous["blockers"],
        previous["cause"],
        previous["version"],
        previous["head"],
    ) == (reason.code, list(reason.blockers), list(reason.cause), version, head)


def _starving(state: dict, ready: bool, live: int, now: datetime) -> bool:
    if not ready or live:
        state.pop("zero_since", None)
        return False
    start = state.setdefault("zero_since", _timestamp(now))
    last = state.get("last_alert")
    return expired(start, now, timedelta(minutes=1)) and (
        last is None or expired(last, now, timedelta(minutes=15))
    )


class StarvationWatchdog:
    def __init__(self, dispatcher: Dispatcher, project_id: str, worktrees):
        self.dispatcher = dispatcher
        self.ledger = dispatcher.ledger
        self.project_id = project_id
        self.worktrees = worktrees
        self.lease_ttl = timedelta(minutes=2)

    def _repo_facts(self) -> tuple | None:
        try:
            return (
                self.worktrees.verified_base(),
                sorted(
                    (str(p), p.exists())
                    for p in registered_worktrees(self.worktrees.repo)
                ),
            )
        except (OSError, SubprocessError, ValueError):
            return None

    def _inventory(self) -> list | None:
        inventory = self.dispatcher._active_worktrees
        if inventory is None:
            return []
        try:
            return list(inventory(self.worktrees.repo))
        except (DispatchBlocked, OSError, SubprocessError, ValueError):
            return None

    def _signature(self, db, facts, inventory) -> str | None:
        if facts is None or inventory is None:
            return None
        tasks = list(
            db.execute(
                "SELECT * FROM tasks WHERE project_id = ? ORDER BY id",
                (self.project_id,),
            )
        )
        dependencies = list(
            db.execute(
                f"""
            SELECT d.*, b.state, b.version,
                   CASE WHEN d.relation_type IN ({BLOCKING}) THEN {waiting_for_target('b')} ELSE 0 END
            FROM task_dependencies d
            JOIN tasks t ON t.id = d.task_id JOIN tasks b ON b.id = d.blocker_task_id
            WHERE t.project_id = ? ORDER BY d.task_id, d.blocker_task_id, d.relation_type
            """,
                (self.project_id,),
            )
        )
        occupied = list(
            db.execute(
                f"""
            SELECT runs.id, runs.worktree_path FROM runs JOIN tasks ON tasks.id = runs.task_id
            WHERE project_id = ? AND {OCCUPIED} ORDER BY runs.id
            """,
                (self.project_id, *INFLIGHT),
            )
        )
        external = sorted(
            (
                str(tree.path),
                tree.task_id or "",
                tree.write_scope is None,
                tree.write_scope or (),
            )
            for tree in inventory
        )
        payload = [
            facts,
            external,
            *([tuple(r) for r in rows] for rows in (tasks, dependencies, occupied)),
        ]
        return hashlib.sha256(_json(payload).encode()).hexdigest()

    def _read(self, db) -> dict:
        row = db.execute(
            "SELECT payload FROM watchdog_state WHERE project_id = ?",
            (self.project_id,),
        ).fetchone()
        return json.loads(row[0]) if row else {}

    def _save(self, db, state: dict) -> None:
        db.execute(
            """
            INSERT INTO watchdog_state VALUES (?, ?)
            ON CONFLICT(project_id) DO UPDATE SET payload = excluded.payload
            """,
            (self.project_id, _json(state)),
        )

    def _event(self, db, now, event) -> None:
        db.execute(
            "INSERT INTO watchdog_events (project_id, occurred_at, payload) VALUES (?, ?, ?)",
            (self.project_id, _timestamp(now), _json(event)),
        )

    def _paused(self, db) -> bool:
        return bool(
            db.execute(
                "SELECT paused FROM projects WHERE id = ?", (self.project_id,)
            ).fetchone()[0]
        )

    def _reconcile(self, db, now, state, inventory):
        external = (
            None
            if inventory is None
            else {tree.task_id for tree in inventory if tree.task_id}
        )
        views, events, reservations = reconcile_leases(
            db,
            self.dispatcher,
            self.project_id,
            now,
            self.lease_ttl,
            state.setdefault("first_seen", {}),
            external,
        )
        blocked = {
            r[0]
            for r in db.execute(
                "SELECT id FROM tasks WHERE project_id = ? AND state = 'Blocked'",
                (self.project_id,),
            )
        }
        state["leases"] = {
            **{
                key: value
                for key, value in state.get("leases", {}).items()
                if value == LeaseView.STALLED and key in blocked
            },
            **views,
        }
        for event in events:
            self._event(db, now, event)
        return views, reservations

    def begin(self) -> Scan:
        with self.ledger._write() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS watchdog_state (
                    project_id TEXT PRIMARY KEY REFERENCES projects(id),
                    payload TEXT NOT NULL CHECK (json_valid(payload))
                ) STRICT
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS watchdog_events (
                    id INTEGER PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id),
                    occurred_at TEXT NOT NULL,
                    payload TEXT NOT NULL CHECK (json_valid(payload))
                ) STRICT
            """)
            state = self._read(db)
            if not self._paused(db):
                inventory = self._inventory()
                views, _ = self._reconcile(db, self.ledger._clock(), state, inventory)
                if LeaseView.LIVE in views.values():
                    state.pop("zero_since", None)
                signature = self._signature(db, self._repo_facts(), inventory)
            else:
                signature = None
            state["scan_epoch"] = _epoch(state, signature)
            state["scan"] = state.get("scan", 0) + 1
            self._save(db, state)
            return Scan(state["scan"], frozenset(state["defer"]))

    def deferred(self, scan: Scan, task_id: str) -> Reason | None:
        if task_id not in scan.deferred_tasks:
            return None
        with self.ledger._write() as db:
            state = self._read(db)
            if scan.number != state["scan"] or task_id not in state["defer"]:
                return None
            # An earlier claim or an external Git/ledger event may arrive during
            # this same pass, so validate again immediately before skipping.
            _epoch(state, self._signature(db, self._repo_facts(), self._inventory()))
            reason = _deferred(state, task_id, self.ledger._clock())
            self._save(db, state)
            return reason

    def finish(
        self, scan: Scan, results: dict[str, tuple[int, Reason]], *, paused: bool
    ) -> None:
        alert = None
        with self.ledger._write() as db:
            state = self._read(db)
            if scan.number != state["scan"]:
                return
            now = self.ledger._clock()
            paused = paused or self._paused(db)
            if paused:
                state.pop("zero_since", None)
                state["progress"] = {}
                state.pop("waiting", None)
                self._save(db, state)
                return
            inventory = self._inventory()
            facts = self._repo_facts()
            views, reservations = self._reconcile(db, now, state, inventory)
            _epoch(state, self._signature(db, facts, inventory))
            stable = state["state_epoch"] == state["scan_epoch"]
            reasons = {}
            progress = {}
            ready = []
            for row in db.execute(
                "SELECT id, version, spec_version, state, priority FROM tasks WHERE project_id = ? ORDER BY id",
                (self.project_id,),
            ).fetchall():
                task_id = row["id"]
                observed = results.get(task_id)
                reason = (
                    observed[1] if observed and observed[0] == row["version"] else None
                )
                tripped = False
                if reason:
                    reasons[task_id] = reason.payload()
                    if reason.code in ("write_scope_conflict", "serial_group", "repository_capacity") and row["state"] == TaskState.READY:
                        record_dispatch_wait(db, row, "native", reason.code, _timestamp(now))
                    if task_id not in reservations:
                        tripped = self._count(db, now, state, progress, row, reason)
                    if (
                        stable
                        and row["state"] == TaskState.READY
                        and reason.code in _DEFERRABLE
                    ):
                        state["defer"].setdefault(
                            task_id,
                            {
                                **reason.payload(),
                                "since": _timestamp(now),
                                "epoch": state["state_epoch"],
                            },
                        )
                if row["state"] == TaskState.READY and not tripped:
                    ready.append(
                        {
                            "task_id": task_id,
                            **(
                                reasons.get(task_id)
                                or Reason("scheduling_state_changed").payload()
                            ),
                        }
                    )
            state["progress"] = progress
            state["waiting"] = {
                task_id: {
                    "version": version, "code": reason.code,
                    **({"blockers": list(reason.blockers)} if reason.code == "write_scope_conflict" else {}),
                }
                for task_id, (version, reason) in results.items()
            }
            _epoch(state, self._signature(db, facts, inventory))
            running = sum(view == LeaseView.LIVE for view in views.values())
            if _starving(state, bool(ready), running, now):
                ready_ids = {row["task_id"] for row in ready}
                related = {
                    key: value
                    for key, value in reasons.items()
                    if key not in ready_ids and value["reason"] in _TRIPPABLE
                }
                related.update(
                    {
                        key: Reason("lease_expired_ghost").payload()
                        for key, view in state["leases"].items()
                        if view == LeaseView.STALLED
                    }
                )
                alert = {
                    "event": "scheduler_starvation",
                    "severity": "P1",
                    "project_id": self.project_id,
                    "state_epoch": state["state_epoch"],
                    "live_running": running,
                    "zero_since": state["zero_since"],
                    "ready": ready,
                    "related": [
                        {"task_id": key, **related[key]} for key in sorted(related)
                    ],
                }
                state["last_alert"] = _timestamp(now)
                self._event(db, now, alert)
            self._save(db, state)
        if alert is not None:
            _LOG.critical("%s", _json(alert))

    def _count(self, db, now, state, progress, row, reason):
        if reason.code not in _TRIPPABLE or row["state"] not in (
            TaskState.READY,
            TaskState.IN_PROGRESS,
        ):
            return False
        task_id = row["id"]
        head = [
            r[0]
            for r in db.execute(
                "SELECT DISTINCT head_commit FROM runs WHERE task_id = ? AND head_commit IS NOT NULL ORDER BY 1",
                (task_id,),
            )
        ]
        previous = state.get("progress", {}).get(task_id)
        if _same_cause(previous, reason, row["version"], head):
            _set_state(db, _task(db, task_id), TaskState.BLOCKED)
            self._event(
                db,
                now,
                {
                    "event": "scheduler_circuit_open",
                    "task_id": task_id,
                    **reason.payload(),
                    "rounds": 2,
                },
            )
            return True
        progress[task_id] = {
            **reason.payload(),
            "cause": list(reason.cause),
            "version": row["version"],
            "head": head,
        }
        return False

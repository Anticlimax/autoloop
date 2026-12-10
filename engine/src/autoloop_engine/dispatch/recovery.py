"""Reconcile durable dispatch intents with the runner before attempting a launch."""

import sqlite3
from contextlib import closing

from ..db.ledger import _task
from ..models import DispatchState, TaskState
from .conflict_gate import DispatchBlocked
from .dispatcher import (
    INFLIGHT,
    OCCUPIED,
    Dispatcher,
    HostState,
    HostUnavailable,
    _attach,
    _check_epoch,
    _complete,
    _has_launch_evidence,
    _launch,
    _run,
)


def _freeze(db: sqlite3.Connection, run_id: str) -> DispatchState:
    state = DispatchState.FROZEN_UNRECONCILED
    db.execute("UPDATE runs SET dispatch_state = ? WHERE id = ?", (state, run_id))
    return state


def reconcile_run(
    dispatcher: Dispatcher, run_id: str, *, epoch: int | None = None
) -> DispatchState:
    """Serialize observation, optional launch, and attachment with other writers.

    An explicit epoch is required for caller-initiated Phase B. Startup
    reconciliation instead uses the persisted epoch and never accepts a
    superseded run's receipts.
    """
    with dispatcher.ledger._write() as db:
        row = _run(db, run_id)
        state = DispatchState(row["dispatch_state"])
        if epoch is not None:
            _check_epoch(row, epoch)
        revoked = state == DispatchState.SUPERSEDED and row["ended_at"] is None
        if row["runner_type"] == "local" or (state not in INFLIGHT and not revoked):
            return state

        launch = _launch(row)
        observation = dispatcher._observe(launch)
        never_started = (
            observation.state == HostState.NOT_STARTED and not _has_launch_evidence(row)
        )
        if (
            revoked
            or row["current_epoch"] != launch.epoch
            or row["current_spec"] != launch.spec_version
        ):
            if never_started or observation.state in {
                HostState.FINISHED,
                HostState.STOPPED,
            }:
                db.execute(
                    "UPDATE runs SET dispatch_state = ?, ended_at = ? WHERE id = ?",
                    (DispatchState.SUPERSEDED, dispatcher._now(), run_id),
                )
                return DispatchState.SUPERSEDED
            return state if revoked else _freeze(db, run_id)

        execution = observation.execution
        if observation.state == HostState.NOT_STARTED:
            task = _task(db, launch.task_id)
            if (
                state
                not in {DispatchState.INTENT_WRITTEN, DispatchState.FROZEN_UNRECONCILED}
                or not never_started
                or launch.base_commit is None
                or task.state != TaskState.IN_PROGRESS
            ):
                return _freeze(db, run_id)
            try:
                execution = dispatcher.host.start(launch)
            except HostUnavailable:
                return _freeze(db, run_id)
        elif observation.state not in {HostState.LIVE, HostState.FINISHED}:
            return _freeze(db, run_id)

        now = dispatcher._now()
        try:
            _attach(db, row, execution, now)
        except DispatchBlocked:
            return _freeze(db, run_id)
        if observation.completion is not None:
            _complete(db, _run(db, run_id), observation.completion, now)
        return DispatchState(_run(db, run_id)["dispatch_state"])


def reconcile_inflight(
    dispatcher: Dispatcher, project_id: str | None = None
) -> dict[str, DispatchState]:
    """Recover unfinished reservations using a fresh comparison for each run."""
    with closing(dispatcher.ledger._connect()) as db:
        run_ids = [
            row["id"]
            for row in db.execute(
                f"""SELECT id FROM runs WHERE ({OCCUPIED})
                    AND (? IS NULL OR task_id IN (SELECT id FROM tasks WHERE project_id = ?))
                    ORDER BY rowid""",
                (*INFLIGHT, project_id, project_id),
            )
        ]
    return {run_id: reconcile_run(dispatcher, run_id) for run_id in run_ids}

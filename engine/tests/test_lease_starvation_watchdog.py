"""Regression coverage for JAC-180 through the normal daemon tick."""

import json
import shutil
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from test_daemon_mcp import (
    ASSERT,
    PROFILE,
    REVIEW,
    Schedule,
    SyntheticHost,
    direct_plan,
)

from autoloop_engine.daemon.local import LocalHost, write_record
from autoloop_engine.daemon.service import Daemon
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.dispatch.conflict_gate import ActiveWorktree, registered_worktrees
from autoloop_engine.dispatch.dispatcher import (
    Completion,
    HostState,
    Observation,
    StaleDispatch,
)
from autoloop_engine.merge.worktree import _git
from autoloop_engine.models import ProjectBot, TaskState
from autoloop_engine.watchdog.lease import Lease, LeaseView
from autoloop_engine.watchdog.starvation import (
    Reason,
    _deferred,
    _epoch,
    _same_cause,
    _starving,
)

NOW = datetime(2026, 12, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    "host,age,expected",
    [
        (HostState.LIVE, 5, LeaseView.LIVE),
        (HostState.LIVE, -1, LeaseView.RESERVED),
        (HostState.LIVE, 120, LeaseView.RESERVED),
        (HostState.STOPPED, 119, LeaseView.RESERVED),
        (HostState.STOPPED, 120, LeaseView.STALLED),
        (HostState.UNKNOWN, 200, LeaseView.RESERVED),
        (HostState.NOT_STARTED, 200, LeaseView.RESERVED),
        (HostState.FINISHED, 200, LeaseView.RESERVED),
    ],
)
def test_lease_view_requires_fresh_heartbeat_and_positive_exit_proof(
    host, age, expected
):
    old = (NOW - timedelta(seconds=age)).isoformat()
    assert Lease(host, old, old).view(NOW, timedelta(minutes=2)) == expected


def test_progress_and_cooldown_rules():
    reason = Reason.from_error(
        "environment_unavailable", FileNotFoundError(2, "private path")
    )
    prior = {
        **reason.payload(),
        "cause": list(reason.cause),
        "version": 3,
        "head": ["one"],
    }
    assert _same_cause(prior, reason, 3, ["one"])
    assert not _same_cause(prior, reason, 4, ["one"])
    assert not _same_cause(prior, reason, 3, ["two"])
    assert not _same_cause(prior, Reason("rate_limited"), 3, ["one"])
    assert not _same_cause(
        prior,
        Reason.from_error(
            "environment_unavailable", PermissionError(1, "private path")
        ),
        3,
        ["one"],
    )
    state = {}
    assert not _starving(state, True, 0, NOW)
    assert _starving(state, True, 0, NOW + timedelta(minutes=1))
    state["last_alert"] = (NOW + timedelta(minutes=1)).isoformat()
    assert not _starving(state, True, 0, NOW + timedelta(minutes=14))
    assert _starving(state, True, 0, NOW + timedelta(minutes=16))
    assert not _starving(state, True, 1, NOW + timedelta(minutes=16))
    assert "zero_since" not in state


def test_defer_requires_current_epoch_even_inside_retry_window():
    state = {}
    epoch = _epoch(state, "before")
    reason = Reason("prereq_missing", ("upstream",))
    state["defer"]["waiting"] = {
        **reason.payload(),
        "since": NOW.isoformat(),
        "epoch": epoch,
    }
    assert _deferred(state, "waiting", NOW) == reason
    assert _epoch(state, "before") == epoch
    assert _epoch(state, "after") == epoch + 1
    assert _deferred(state, "waiting", NOW) is None


@pytest.fixture
def queue(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Fixture")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.hooksPath", "/dev/null")
    (repo / "source.txt").write_text("fixture\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    _git(repo, "branch", "autoloop/integration")
    clock = [NOW]
    ledger = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: clock[0])
    ledger.create_project(
        ProjectBot(
            "p",
            "p",
            "Fixture",
            "synthetic",
            str(repo),
            "main",
            "autoloop/integration",
            max_concurrent=2,
        )
    )
    host = SyntheticHost(repo, tmp_path)
    return repo, ledger, host, clock


def add(
    ledger, task_id, *, state=TaskState.READY, scope=None, policy=None, criteria=None
):
    ledger.create_task(task_id, "p", task_id)
    with ledger._write() as db:
        db.execute(
            """
            UPDATE tasks SET state = ?, archetype = 'patch', write_scope_json = ?,
                policy_override_json = ?, acceptance_criteria_json = ? WHERE id = ?
        """,
            (
                state,
                json.dumps([f"{task_id}.txt"] if scope is None else scope),
                json.dumps({} if policy is None else policy),
                json.dumps(
                    direct_plan("source.txt", task_id)["parent"]["acceptance"]
                    if criteria is None
                    else criteria
                ),
                task_id,
            ),
        )


def persisted(ledger):
    with closing(ledger._connect()) as db:
        state = json.loads(
            db.execute("SELECT payload FROM watchdog_state").fetchone()[0]
        )
        events = [
            json.loads(r[0])
            for r in db.execute("SELECT payload FROM watchdog_events ORDER BY id")
        ]
    return state, events


@pytest.mark.slow
def test_rollup_and_stopped_ghost_leave_real_admission_slots(
    queue, tmp_path, monkeypatch
):
    repo, ledger, host, clock = queue
    daemon = Daemon(ledger, "p", host, Schedule(PROFILE, REVIEW, (ASSERT,)), tmp_path)
    add(ledger, "ghost")
    daemon.tick()
    (old,) = host.launches
    live = host.records[old.run_id]
    add(
        ledger,
        "parent",
        state=TaskState.IN_PROGRESS,
        scope=[],
        policy={"plan_children": True},
    )
    add(ledger, "healthy")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET write_scope_json = '[]' WHERE id = 'ghost'")
        db.execute(
            "INSERT INTO task_dependencies VALUES ('parent', 'healthy', 'parent_rollup')"
        )
    clock[0] += timedelta(minutes=3)
    daemon.tick()
    first, events = persisted(ledger)
    assert first["leases"] == {"parent": "waiting_rollup", "ghost": "live_running"}
    assert first["defer"]["healthy"]["reason"] == "missing_write_scope_on_blocker"
    assert ledger.get_task("healthy").state == TaskState.READY
    assert not events

    host.records[old.run_id] = Observation(HostState.UNKNOWN)
    clock[0] += timedelta(minutes=3)
    daemon.tick()
    assert ledger.get_task("ghost").state == TaskState.IN_PROGRESS
    assert ledger.get_task("healthy").state == TaskState.READY
    assert persisted(ledger)[0]["leases"]["ghost"] == "reserved_or_unverified"

    host.records[old.run_id] = Observation(HostState.STOPPED, live.execution)
    daemon.tick()  # no clock advance, so the prior defer must be invalidated by release
    assert ledger.get_task("ghost").state == TaskState.BLOCKED
    assert ledger.get_task("parent").state == TaskState.IN_PROGRESS
    assert ledger.get_task("healthy").state == TaskState.IN_PROGRESS
    assert [launch.task_id for launch in host.launches] == ["ghost", "healthy"]
    with pytest.raises(StaleDispatch):
        daemon.dispatch.mark_running(old.run_id, old.epoch)
    state, events = persisted(ledger)
    assert state["state_epoch"] > first["state_epoch"]
    assert state["leases"]["healthy"] == "live_running"
    assert state["leases"]["ghost"] == "stalled_no_worker"
    assert sum(row["event"] == "lease_released" for row in events) == 1
    assert sum(row["event"] == "stalled_no_worker" for row in events) == 1
    daemon.tick()
    assert persisted(ledger)[1] == events

    # A real launch rejection can be proved. An abandoned owner lock alone cannot.
    local = LocalHost(
        tmp_path / "local", ledger,
        {PROFILE.role: {"provider": PROFILE.provider, "model": PROFILE.model, "effort": PROFILE.effort},
         "assertions": []}, "p"
    )
    directory, _ = local._paths(old)
    directory.mkdir(mode=0o700)
    (directory / "owner").touch(mode=0o600)
    write_record(directory / "request.json", {"launch": local._identity(old)})
    assert local.observe(old).state == HostState.UNKNOWN
    (directory / "owner").unlink()
    (directory / "request.json").unlink()
    directory.rmdir()
    monkeypatch.setattr(
        "autoloop_engine.daemon.local._worker_command",
        lambda *_: (str(tmp_path / "absent-executable"),),
    )
    with pytest.raises(RuntimeError, match="local launch could not be confirmed"):
        local.start(old)
    assert local.observe(old).state == HostState.STOPPED


@pytest.mark.slow
def test_two_pass_fuse_epoch_invalidation_and_alert_cooldown(queue, tmp_path, caplog):
    repo, ledger, host, clock = queue
    stale = tmp_path / "stale"
    _git(repo, "worktree", "add", "--detach", str(stale))
    shutil.rmtree(stale)
    daemon = Daemon(
        ledger,
        "p",
        host,
        Schedule(PROFILE, REVIEW, (ASSERT,)),
        tmp_path,
        active_worktrees=lambda repo: [
            ActiveWorktree(path, ())
            for path in registered_worktrees(repo)
            if path == stale
        ],
    )
    add(ledger, "bad", criteria=["invalid criterion"])
    add(ledger, "upstream", state=TaskState.TODO)
    add(ledger, "dependent")
    add(ledger, "healthy")
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES ('dependent', 'upstream', 'hard_blocks')"
        )

    daemon.tick()
    assert ledger.get_task("bad").state == TaskState.READY
    initial, events = persisted(ledger)
    assert initial["defer"]["dependent"]["reason"] == "prereq_missing"
    assert initial["defer"]["healthy"]["reason"] == "stale_worktree_lock"
    assert not events and not host.launches

    clock[0] += timedelta(minutes=1)
    daemon.tick()
    assert ledger.get_task("bad").state == TaskState.BLOCKED
    state, events = persisted(ledger)
    assert len(events) == 2
    fuse, alert = events
    assert (fuse["event"], fuse["reason"], fuse["rounds"]) == (
        "scheduler_circuit_open",
        "parse_error",
        2,
    )
    assert (alert["severity"], alert["live_running"]) == ("P1", 0)
    assert alert["ready"] == [
        {"task_id": "dependent", "reason": "prereq_missing", "blockers": ["upstream"]},
        {"task_id": "healthy", "reason": "stale_worktree_lock", "blockers": []},
    ]
    assert (
        sum("scheduler_starvation" in rec.getMessage() for rec in caplog.records) == 1
    )

    # Re-populate the cache after the circuit changed the project epoch.
    daemon.tick()
    before, second = persisted(ledger)
    assert second == events
    assert before["state_epoch"] == state["state_epoch"]
    assert before["defer"]["dependent"]["reason"] == "prereq_missing"
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state = 'Done', version = version + 1 WHERE id = 'upstream'"
        )
    daemon.tick()
    updated, _ = persisted(ledger)
    assert updated["state_epoch"] > before["state_epoch"]
    assert updated["defer"]["dependent"]["reason"] == "stale_worktree_lock"
    with ledger._write() as db:
        # A task-field update can also invalidate defer independently of version.
        db.execute("UPDATE tasks SET title = 'updated' WHERE id = 'healthy'")
    daemon.tick()
    changed, _ = persisted(ledger)
    assert changed["state_epoch"] > updated["state_epoch"]
    assert changed["defer"]["healthy"]["epoch"] == changed["state_epoch"]
    _git(repo, "worktree", "prune", "--expire", "now")
    daemon.tick()
    assert {launch.task_id for launch in host.launches} == {"healthy", "dependent"}
    assert persisted(ledger)[0]["state_epoch"] > changed["state_epoch"]
    assert len(persisted(ledger)[1]) == 2

    healthy = next(launch for launch in host.launches if launch.task_id == "healthy")
    live = host.records[healthy.run_id]
    host.records[healthy.run_id] = Observation(
        HostState.FINISHED,
        live.execution,
        Completion(False, {"route_status": "rate_limited"}),
    )
    add(ledger, "next")
    daemon.tick()
    assert ledger.get_task("healthy").state == TaskState.IN_PROGRESS
    assert ledger.get_task("next").state == TaskState.IN_PROGRESS
    # Restore the daemon from the same SQLite across the two observations.
    daemon = Daemon(ledger, "p", host, Schedule(PROFILE, REVIEW, (ASSERT,)), tmp_path)
    daemon.tick()
    assert ledger.get_task("healthy").state == TaskState.BLOCKED
    assert persisted(ledger)[1][-1]["reason"] == "rate_limited"


def test_t3_attempt_stays_with_its_broker_past_native_lease_timeout(queue, tmp_path):
    _, ledger, host, clock = queue
    daemon = Daemon(ledger, "p", host, Schedule(PROFILE, REVIEW, (ASSERT,)), tmp_path)
    add(ledger, "t3", state=TaskState.IN_PROGRESS,
        policy={"workspace_run": {"status": "running", "run": "t3-run"}})
    daemon.tick()
    clock[0] += timedelta(minutes=3)
    daemon.tick()
    assert ledger.get_task("t3").state == TaskState.IN_PROGRESS
    state, events = persisted(ledger)
    assert state["leases"]["t3"] == "reserved_or_unverified"
    assert not any(row["event"] == "stalled_no_worker" for row in events)

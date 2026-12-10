"""Exercise dispatch with real Git and SQLite and a durable, isolated fake host."""

import json
import multiprocessing
import os
import signal
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Barrier

import pytest

from autoloop_engine.db.ledger import Ledger
from autoloop_engine.dispatch.conflict_gate import ActiveWorktree, DispatchBlocked
from autoloop_engine.dispatch.dispatcher import (
    Completion,
    Dispatcher,
    HostExecution,
    HostState,
    HostUnavailable,
    Launch,
    Observation,
    StaleDispatch,
)
from autoloop_engine.dispatch.recovery import reconcile_inflight
from autoloop_engine.models import (
    DispatchState,
    ProjectBot,
    RoleProfile,
    TaskState,
    WorkerRole,
)

ROLE = RoleProfile(WorkerRole.BUILDER, "test-provider", "test-model", "test-effort")


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class SimulatedHost:
    """Per-run durable records model a host process table and completion receipts."""

    def __init__(self, state: Path, crash_on_start: bool = False):
        self.state = state
        self.crash_on_start = crash_on_start
        self.unavailable = False

    def _path(self, launch):
        return self.state / f"{launch.run_id}.json"

    def entry(self, launch):
        path = self._path(launch)
        return json.loads(path.read_text()) if path.exists() else None

    def _write(self, launch, data):
        path = self._path(launch)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data))
        temporary.replace(path)

    def observe(self, launch):
        if self.unavailable:
            raise HostUnavailable()
        row = self.entry(launch)
        if row is None:
            # A complete, exclusively owned fake process/worktree inventory.
            if (self.state / launch.worktree_label).exists():
                return Observation(HostState.UNKNOWN)
            return Observation(HostState.NOT_STARTED)
        assert row["environment"] == launch.environment
        assert row["label"] == launch.worktree_label
        state = HostState(row["state"])
        execution = HostExecution(row["handle"], Path(row["path"]), row["pid"])
        receipt = Completion(**row["receipt"]) if state == HostState.FINISHED else None
        return Observation(state, execution, receipt)

    def start(self, launch):
        # Fail on any duplicate request even if a real adapter deduplicates it.
        assert self.observe(launch).state == HostState.NOT_STARTED
        path = self.state / launch.worktree_label
        git(
            launch.repository,
            "worktree",
            "add",
            "--detach",
            str(path),
            launch.base_commit,
        )
        row = {
            "handle": f"fake:{launch.run_id}",
            "pid": 9000 + len(list(self.state.glob("*.json"))),
            "path": str(path),
            "environment": launch.environment,
            "label": launch.worktree_label,
            "state": HostState.LIVE,
            "starts": 1,
        }
        self._write(launch, row)
        if self.crash_on_start:
            os.kill(os.getpid(), signal.SIGKILL)
        return self.observe(launch).execution

    def finish(self, launch):
        row = self.entry(launch)
        assert row["state"] == HostState.LIVE
        path = Path(row["path"])
        git(path, "commit", "--allow-empty", "-m", "simulated completion")
        row["receipt"] = {
            "succeeded": True,
            "summary": {"output": "synthetic"},
            "head_commit": git(path, "rev-parse", "HEAD"),
        }
        row["state"] = HostState.FINISHED
        self._write(launch, row)
        return Completion(**row["receipt"])

    def stop(self, launch):
        row = self.entry(launch)
        assert row["state"] == HostState.LIVE
        row["state"] = HostState.STOPPED
        self._write(launch, row)


@dataclass
class Scenario:
    repo: Path
    base: str
    ledger: Ledger
    host: SimulatedHost
    dispatcher: Dispatcher

    def task(self, task_id, scope, *, prerequisites=(), project="p"):
        self.ledger.create_task(task_id, project, task_id)
        with self.ledger._write() as db:
            db.execute(
                "UPDATE tasks SET write_scope_json = ?, prerequisites_json = ? WHERE id = ?",
                (json.dumps(scope), json.dumps(prerequisites), task_id),
            )
        return self.ledger.transition_task(task_id, TaskState.READY, expected_version=1)

    def reserve(self, task_id, *, dispatcher=None, base=None):
        return (dispatcher or self.dispatcher).reserve(
            task_id,
            expected_version=2,
            verified_base=base or self.base,
            requested=ROLE,
            runner_type="simulation",
        )

    def runs(self):
        with closing(self.ledger._connect()) as db:
            return [
                dict(row) for row in db.execute("SELECT * FROM runs ORDER BY rowid")
            ]

    def verify_model(self, launch):
        with self.ledger._write() as db:
            db.execute(
                "UPDATE runs SET observation_status = 'verified', observed_provider = ?, "
                "observed_model = ?, observed_effort = ? WHERE id = ?",
                (ROLE.provider, ROLE.model, ROLE.effort, launch.run_id),
            )


@pytest.fixture
def scenario(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "integration")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "core.hooksPath", "/dev/null")
    git(repo, "config", "commit.gpgSign", "false")
    for name in ("required.txt", "staged.txt", "unstaged.txt", "old.txt"):
        (repo / name).write_text("baseline\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "baseline")
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_project(
        ProjectBot(
            "p",
            "proj",
            "Test",
            "synthetic",
            str(repo),
            "integration",
            "integration",
            max_concurrent=3,
        )
    )
    host_dir = tmp_path / "host"
    host_dir.mkdir()
    host = SimulatedHost(host_dir)
    return Scenario(
        repo, git(repo, "rev-parse", "HEAD"), ledger, host, Dispatcher(ledger, host)
    )


def crash_daemon(ledger_path, host_path, base, point):
    host = SimulatedHost(host_path, crash_on_start=point == "started")
    dispatcher = Dispatcher(Ledger(ledger_path), host)
    launch = dispatcher.reserve(
        "crash-task",
        expected_version=2,
        verified_base=base,
        requested=ROLE,
        runner_type="simulation",
    )
    if point != "intent":
        assert dispatcher.spawn(launch.run_id, launch.epoch) == DispatchState.SPAWNED
        assert point == "finished"
        dispatcher.mark_running(launch.run_id, launch.epoch)
        host.finish(launch)
    os.kill(os.getpid(), signal.SIGKILL)


@pytest.mark.parametrize(
    ("point", "before", "execution_count"),
    [
        ("intent", DispatchState.INTENT_WRITTEN, 0),
        ("started", DispatchState.INTENT_WRITTEN, 1),
        ("finished", DispatchState.RUNNING, 1),
    ],
    ids=["before-launch", "after-launch-before-handle", "after-finish-before-receipt"],
)
def test_recovers_sigkill_at_each_dispatch_boundary(
    scenario, point, before, execution_count
):
    s = scenario
    s.task("crash-task", ["src"], prerequisites=["required.txt", f"commit:{s.base}"])
    crashed = multiprocessing.get_context("spawn").Process(
        target=crash_daemon, args=(s.ledger.path, s.host.state, s.base, point)
    )
    crashed.start()
    try:
        crashed.join(timeout=15)
        assert crashed.exitcode == -signal.SIGKILL
    finally:
        if crashed.is_alive():
            crashed.kill()
            crashed.join(timeout=5)

    (before_row,) = s.runs()
    run_id, epoch = before_row["id"], before_row["fencing_epoch"]
    launch = Launch(
        run_id, epoch, "crash-task", 1, s.repo, s.base, "simulation", ROLE, False
    )
    assert before_row["dispatch_state"] == before
    assert bool(before_row["host_handle"]) == (point == "finished")
    assert before_row["ended_at"] is None
    assert len(list(s.host.state.glob("*.json"))) == execution_count
    assert (
        git(s.repo, "worktree", "list", "--porcelain").count("worktree ")
        == execution_count + 1
    )
    assert s.ledger.get_task(launch.task_id).state == TaskState.IN_PROGRESS

    restarted = Dispatcher(Ledger(s.ledger.path), SimulatedHost(s.host.state))
    if point == "started":
        orphan = s.host.observe(launch).execution.worktree
        (orphan / "out-of-scope.txt").write_text("observed before attaching the handle")
        s.task("orphan-conflict", ["OUT-OF-SCOPE.TXT"])
        with pytest.raises(DispatchBlocked, match="write scope conflicts"):
            s.reserve("orphan-conflict", dispatcher=restarted)
        assert s.runs() == [before_row]
    recovered = reconcile_inflight(restarted)
    if point != "finished":
        assert recovered == {run_id: DispatchState.SPAWNED}
        execution = s.host.observe(launch).execution
        row = s.runs()[0]
        assert (row["host_handle"], row["pid"], row["worktree_path"]) == (
            execution.handle,
            execution.pid,
            str(execution.worktree),
        )
        assert reconcile_inflight(restarted) == recovered
        receipt = s.host.finish(launch)
        recovered = reconcile_inflight(restarted)
    else:
        receipt = s.host.observe(launch).completion
    assert recovered == {run_id: DispatchState.COMPLETED}
    (completed,) = s.runs()
    assert completed["ended_at"]
    assert json.loads(completed["summary_json"]) == receipt.summary
    assert completed["head_commit"] == receipt.head_commit
    assert s.host.entry(launch)["starts"] == 1
    assert len(list(s.host.state.glob("*.json"))) == 1
    assert git(s.repo, "worktree", "list", "--porcelain").count("worktree ") == 2
    assert s.host.observe(launch).state == HostState.FINISHED
    assert reconcile_inflight(restarted) == {}
    assert restarted.spawn(run_id, epoch) == DispatchState.COMPLETED
    restarted.record_completion(run_id, epoch, receipt)
    assert s.runs() == [completed]
    s.verify_model(launch)
    assert restarted.advance_to_review(run_id, epoch, expected_version=3).version == 4
    assert s.ledger.get_task(launch.task_id).state == TaskState.IN_REVIEW
    print(
        f"{point}: daemon SIGKILL, one host execution, one linked worktree, one terminal run"
    )


def test_casefold_conflict_is_serial_and_nonoverlap_runs_in_parallel(scenario):
    s = scenario
    s.task("a", ["Src/Feature"])
    s.task("b", ["src/feature/module.py"])
    s.task("c", ["src/feature_extra"])
    a = s.reserve("a")
    with pytest.raises(DispatchBlocked, match="write scope conflicts"):
        s.reserve("b")
    assert s.dispatcher.spawn(a.run_id, a.epoch) == DispatchState.SPAWNED
    c = s.reserve("c")
    assert s.dispatcher.spawn(c.run_id, c.epoch) == DispatchState.SPAWNED
    assert [s.host.observe(run).state for run in (a, c)] == [
        HostState.LIVE,
        HostState.LIVE,
    ]
    s.dispatcher.record_completion(a.run_id, a.epoch, s.host.finish(a))
    b = s.reserve("b")
    assert s.dispatcher.spawn(b.run_id, b.epoch) == DispatchState.SPAWNED
    assert [s.host.observe(run).state for run in (a, b, c)] == [
        HostState.FINISHED,
        HostState.LIVE,
        HostState.LIVE,
    ]


@pytest.mark.parametrize(
    "scopes",
    [("src", "SRC/sub"), ("a", "b")],
    ids=["write-conflict", "repository-limit"],
)
def test_concurrent_admission_has_one_winner_at_the_scope_or_capacity_limit(
    scenario, scopes
):
    s = scenario
    alternate = s.host.state / "project-alias"
    git(s.repo, "worktree", "add", "--detach", str(alternate), s.base)
    limit = 3 if scopes[0] == "src" else 1
    s.ledger.create_project(
        ProjectBot(
            "alias",
            "alias",
            "Alias",
            "synthetic",
            str(alternate),
            "integration",
            "integration",
            max_concurrent=limit,
        )
    )
    s.task("a", [scopes[0]])
    s.task("b", [scopes[1]], project="alias")
    barrier = Barrier(2, timeout=10)

    def reserve(task):
        dispatcher = Dispatcher(Ledger(s.ledger.path), s.host)
        barrier.wait()
        try:
            return s.reserve(task, dispatcher=dispatcher)
        except DispatchBlocked as stopped:
            return str(stopped)

    with ThreadPoolExecutor(2) as pool:
        outcomes = list(pool.map(reserve, ("a", "b")))
    assert sum(isinstance(outcome, Launch) for outcome in outcomes) == 1
    expected = "write scope conflicts" if limit == 3 else "repository concurrency limit"
    assert expected in next(outcome for outcome in outcomes if isinstance(outcome, str))
    (intent,) = s.runs()
    assert intent["dispatch_state"] == DispatchState.INTENT_WRITTEN


def test_concurrent_phase_b_and_recovery_attach_one_execution(scenario):
    s = scenario
    s.task("a", ["src"])
    a = s.reserve("a")
    barrier = Barrier(2, timeout=10)

    def recover(startup):
        dispatcher = Dispatcher(Ledger(s.ledger.path), SimulatedHost(s.host.state))
        barrier.wait()
        if startup:
            return reconcile_inflight(dispatcher)[a.run_id]
        return dispatcher.spawn(a.run_id, a.epoch)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(recover, (True, False))) == [DispatchState.SPAWNED] * 2
    assert len(s.runs()) == 1
    assert s.host.entry(a)["starts"] == 1
    assert git(s.repo, "worktree", "list", "--porcelain").count("worktree ") == 2


def test_active_checkout_paths_union_all_git_layers(scenario):
    s = scenario
    live_path = s.host.state / "external"
    git(s.repo, "worktree", "add", "--detach", str(live_path), s.base)
    (live_path / "committed\nfile.txt").write_text("unmerged")
    git(live_path, "add", ".")
    git(live_path, "commit", "-m", "active changes")
    (live_path / "staged.txt").write_text("staged")
    git(live_path, "add", "staged.txt")
    (live_path / "staged.txt").write_text("baseline\n")
    git(live_path, "mv", "old.txt", "renamed.txt")
    (live_path / "unstaged.txt").write_text("unstaged")
    (live_path / "untracked.txt").write_text("untracked")
    dispatcher = Dispatcher(
        s.ledger,
        s.host,
        active_worktrees=lambda _repo: [
            ActiveWorktree(live_path, ("declared",)),
        ],
    )
    for i, scope in enumerate(
        [
            "COMMITTED\nFILE.TXT",
            "staged.txt",
            "unstaged.txt",
            "untracked.txt",
            "old.txt",
            "renamed.txt",
            "declared/path",
        ]
    ):
        task = f"conflict-{i}"
        s.task(task, [scope])
        with pytest.raises(DispatchBlocked, match="write scope conflicts"):
            s.reserve(task, dispatcher=dispatcher)
    assert not s.runs()
    s.task("nonoverlap", ["elsewhere"])
    assert s.reserve("nonoverlap", dispatcher=dispatcher)


@pytest.mark.parametrize("requirement", ["file", "commit"])
def test_worktree_only_prerequisite_does_not_satisfy_verified_base(
    scenario, requirement
):
    s = scenario
    branch_path = s.host.state / "unintegrated"
    git(s.repo, "worktree", "add", "--detach", str(branch_path), s.base)
    (branch_path / "new.txt").write_text("only on another branch")
    git(branch_path, "add", "new.txt")
    git(branch_path, "commit", "-m", "not yet integrated")
    new_commit = git(branch_path, "rev-parse", "HEAD")
    value = "new.txt" if requirement == "file" else f"commit:{new_commit}"
    s.task("dependent", ["src"], prerequisites=[value])
    with pytest.raises(DispatchBlocked, match="prerequisite absent"):
        s.reserve("dependent")
    with pytest.raises(DispatchBlocked, match="verified baseline differs"):
        s.reserve("dependent", base=new_commit)
    assert s.ledger.get_task("dependent").state == TaskState.READY
    assert not s.runs()
    git(s.repo, "merge", "--ff-only", new_commit)
    assert s.reserve("dependent", base=new_commit).base_commit == new_commit


def test_unknown_outcome_freezes_without_respawn_or_takeover(scenario):
    s = scenario
    s.task("a", ["src"])
    a = s.reserve("a")
    s.host.unavailable = True
    assert reconcile_inflight(s.dispatcher) == {
        a.run_id: DispatchState.FROZEN_UNRECONCILED
    }
    assert not s.host.entry(a)
    with pytest.raises(DispatchBlocked, match="requires proof"):
        s.dispatcher.takeover(
            a.run_id, a.epoch, expected_version=3, verified_base=s.base
        )
    s.task("conflicts", ["src/file"])
    with pytest.raises(DispatchBlocked, match="cannot account"):
        s.reserve("conflicts")
    s.host.unavailable = False
    assert reconcile_inflight(s.dispatcher) == {a.run_id: DispatchState.SPAWNED}
    assert s.host.entry(a)["starts"] == 1


def test_missing_host_entry_cannot_relaunch_a_previously_attached_run(scenario):
    s = scenario
    s.task("a", ["src"])
    a = s.reserve("a")
    s.dispatcher.spawn(a.run_id, a.epoch)
    # Even a host reporting NOT_STARTED cannot override positive ledger evidence.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            s.host, "observe", lambda _launch: Observation(HostState.NOT_STARTED)
        )
        for _ in range(2):
            assert reconcile_inflight(s.dispatcher) == {
                a.run_id: DispatchState.FROZEN_UNRECONCILED
            }
    assert reconcile_inflight(s.dispatcher) == {a.run_id: DispatchState.SPAWNED}
    assert s.host.entry(a)["starts"] == 1


def test_takeover_fences_late_completion_heartbeat_and_task_advance(scenario):
    s = scenario
    s.task("a", ["src"])
    old = s.reserve("a")
    s.dispatcher.spawn(old.run_id, old.epoch)
    with pytest.raises(DispatchBlocked, match="requires proof"):
        s.dispatcher.takeover(
            old.run_id, old.epoch, expected_version=3, verified_base=s.base
        )
    s.host.stop(old)
    assert reconcile_inflight(s.dispatcher) == {
        old.run_id: DispatchState.FROZEN_UNRECONCILED
    }
    new = s.dispatcher.takeover(
        old.run_id, old.epoch, expected_version=3, verified_base=s.base
    )
    assert new.run_id != old.run_id and new.epoch == old.epoch + 1
    s.dispatcher.spawn(new.run_id, new.epoch)
    receipt = s.host.finish(new)
    s.dispatcher.record_completion(new.run_id, new.epoch, receipt)
    completed = s.runs()
    for operation in (
        lambda: s.dispatcher.spawn(old.run_id, old.epoch),
        lambda: s.dispatcher.mark_running(old.run_id, old.epoch),
        lambda: s.dispatcher.record_completion(old.run_id, old.epoch, receipt),
        lambda: s.dispatcher.record_completion(new.run_id, old.epoch, receipt),
        lambda: s.dispatcher.advance_to_review(
            old.run_id, old.epoch, expected_version=3
        ),
        lambda: s.dispatcher.advance_to_review(
            new.run_id, old.epoch, expected_version=3
        ),
    ):
        with pytest.raises(StaleDispatch):
            operation()
    assert s.runs() == completed
    assert [run["dispatch_state"] for run in completed] == [
        DispatchState.SUPERSEDED,
        DispatchState.COMPLETED,
    ]
    assert s.ledger.get_task("a").state == TaskState.IN_PROGRESS
    s.verify_model(new)
    assert s.dispatcher.advance_to_review(
        new.run_id, new.epoch, expected_version=3
    ).state == (TaskState.IN_REVIEW)


def test_phase_a_rolls_back_task_slot_if_task_update_fails(scenario):
    s = scenario
    s.task("a", ["src"])
    with s.ledger._write() as db:
        db.execute(
            "CREATE TRIGGER fail_update BEFORE UPDATE OF state ON tasks "
            "BEGIN SELECT raise(ABORT, 'injected write failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="injected write failure"):
        s.reserve("a")
    assert s.runs() == []
    assert Ledger(s.ledger.path).get_task("a").state == TaskState.READY


def test_planner_revocation_keeps_a_live_run_reserved_until_the_host_confirms_exit(
    scenario,
):
    s = scenario
    s.task("build", ["src"])
    s.task("other", ["SRC/sub"])
    launch = s.reserve("build")
    s.dispatcher.spawn(launch.run_id, launch.epoch)
    # A planner revision revokes the run without recording physical exit.
    with s.ledger._write() as db:
        db.execute(
            "UPDATE runs SET dispatch_state = 'superseded' WHERE id = ?",
            (launch.run_id,),
        )
        db.execute("UPDATE tasks SET spec_version = 2 WHERE id = 'build'")
    assert reconcile_inflight(s.dispatcher) == {launch.run_id: DispatchState.SUPERSEDED}
    assert s.runs()[0]["ended_at"] is None
    with pytest.raises(DispatchBlocked, match="write scope conflicts"):
        s.reserve("other")
    s.host.stop(launch)
    assert reconcile_inflight(s.dispatcher) == {launch.run_id: DispatchState.SUPERSEDED}
    assert s.runs()[0]["ended_at"]
    assert reconcile_inflight(s.dispatcher) == {}
    assert s.reserve("other")


def test_unassigned_worktree_checks_local_changes_without_occupying_a_slot(scenario):
    s = scenario
    path = s.host.state / "archived-branch"
    git(s.repo, "worktree", "add", "--detach", str(path), s.base)
    (path / "historical.txt").write_text("already committed")
    git(path, "add", ".")
    git(path, "commit", "-m", "historical changes")
    (path / "active.txt").write_text("uncommitted")
    with s.ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=1")
    dispatcher = Dispatcher(s.ledger, s.host, active_worktrees=lambda _: [ActiveWorktree(path)])
    s.task("overlap", ["active.txt"])
    with pytest.raises(DispatchBlocked) as denied:
        s.reserve("overlap", dispatcher=dispatcher)
    assert denied.value.reason == "write_scope_conflict"
    assert denied.value.blockers == ("archived-branch/active.txt",)
    s.task("clear", ["historical.txt"])
    assert s.reserve("clear", dispatcher=dispatcher)

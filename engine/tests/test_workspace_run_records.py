"""Exercise workspace run auditing and fencing through the broker entry points."""

import json
from contextlib import closing
from datetime import timedelta

from test_daemon_mcp import PROJECT, SyntheticHost, isolated  # noqa: F401
from test_workspace_delivery import workspace_reconcile_infra, workspace_reuse_builder_check  # noqa: F401
from test_workspace_project_pickup import dispatch_pickup  # noqa: F401

from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.db.automatic_budget import budget_reason
from autoloop_engine.models import RoleProfile, WorkerRole
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import ViewModels
from autoloop_engine.web_api.workspace_checks import check_workspace_builder


def _runs(ledger, task):
    with closing(ledger._connect()) as db:
        return db.execute("SELECT * FROM runs WHERE task_id=? ORDER BY fencing_epoch", (task,)).fetchall()


def _rejections(ledger):
    with closing(ledger._connect()) as db:
        return db.execute("SELECT * FROM workspace_run_rejections ORDER BY id").fetchall()


def test_pickup_replay_records_one_run_and_refreshes_heartbeat(dispatch_pickup, monkeypatch):
    ledger, create, start, _ = dispatch_pickup
    first, second = create({}, {})
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=2 WHERE id=?", (PROJECT,))
    start("first", first)
    [launch] = workspace_runs.poll(ledger)["jobs"]
    [replay] = workspace_runs.poll(ledger)["jobs"]
    [reserved] = _runs(ledger, first)
    epoch = launch["fencing_epoch"]
    assert replay["fencing_epoch"] == epoch == reserved["fencing_epoch"] == 1
    assert (reserved["runner_type"], reserved["dispatch_state"]) == ("workspace", "intent_written")
    identity = json.loads(reserved["allowed_policy_json"])
    assert (identity["thread"], identity["attempt"]) == (launch["thread"], launch["attempt"])
    fields = ("provider", "model", "effort")
    assert [reserved[f"requested_{field}"] for field in fields] == [launch["profile"][field] for field in fields]
    assert reserved["observed_model"] is reserved["heartbeat_at"] is None

    running = {**launch, "status": "running", "run": "t3-run"}
    # T3 v1 already reports its projected model under the structured profile.
    actual = {"provider": "fallback-provider", "model": "fallback-model", "effort": "high"}
    assert workspace_runs.report(ledger, {**running, "profile": actual}) == {"status": "running"}
    [observed] = _runs(ledger, first)
    assert observed["host_handle"] == "t3-run"
    assert [observed[f"observed_{field}"] for field in fields] == [actual[field] for field in fields]
    assert observed["requested_model"] == reserved["requested_model"]
    assert observed["observation_status"] == "mismatch"
    version = ledger.get_task(first).version
    later = ledger._clock() + timedelta(seconds=5)
    monkeypatch.setattr(ledger, "_clock", lambda: later)
    pulse = {key: value for key, value in running.items() if key != "profile"}
    assert workspace_runs.report(ledger, pulse) == {"status": "running"}
    [renewed] = _runs(ledger, first)
    assert renewed["heartbeat_at"] > observed["heartbeat_at"]
    assert renewed["observed_model"] == "fallback-model"
    assert ledger.get_task(first).version == version

    start("second", second)
    assert {item["task"] for item in workspace_runs.poll(ledger)["jobs"]} == {first, second}
    with closing(ledger._connect()) as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (first,)).fetchone()
        assert budget_reason(db, task, json.loads(task["policy_override_json"]), later, new_attempt=True) is None


def test_retry_fences_old_report_and_handoff_and_accepts_v1_identity(dispatch_pickup):
    ledger, create, start, _ = dispatch_pickup
    [task] = create({})
    start("first", task)
    [first] = workspace_runs.poll(ledger)["jobs"]
    old = {**first, "run": "old-t3-run", "status": "running"}
    assert workspace_runs.report(ledger, old) == {"status": "running"}
    assert workspace_runs.stop(ViewModels(ledger), PROJECT, task)["status"] == "stopping"
    assert workspace_runs.report(ledger, {**old, "status": "stopped"}) == {"status": "stopped"}
    start("second", task)
    [second] = workspace_runs.poll(ledger)["jobs"]
    assert second["fencing_epoch"] == first["fencing_epoch"] + 1
    new = {**second, "run": "new-t3-run", "status": "running"}
    version = ledger.get_task(task).version
    assert workspace_runs.report(ledger, {**old, "status": "failed"}) == {"status": "stale_epoch"}
    handoff = {"thread": first["thread"], "run": old["run"], "worktree": "/old-task",
               "summary": "old result", "fencing_epoch": first["fencing_epoch"]}
    assert workspace_runs.handoff(ledger, handoff)["diagnostic"] == "stale_epoch"
    previous, current = _runs(ledger, task)
    assert previous["dispatch_state"] == "superseded" and previous["ended_at"]
    assert current["dispatch_state"] == "intent_written" and current["heartbeat_at"] is None
    assert ledger.get_task(task).version == version
    assert [(item["operation"], item["received_epoch"], item["expected_epoch"])
            for item in _rejections(ledger)] == [("report", 1, 2), ("handoff", 1, 2)]
    legacy = {key: value for key, value in new.items() if key not in {"fencing_epoch", "profile"}}
    assert workspace_runs.report(ledger, legacy) == {"status": "running"}
    assert _runs(ledger, task)[-1]["observed_model"] is None
    assert workspace_runs.report(ledger, {**new, "actual_profile": {"model": "observed-later"}}) == {"status": "running"}
    assert _runs(ledger, task)[-1]["observed_model"] == "observed-later"


def test_only_current_epoch_can_pin_a_checked_candidate(workspace_reconcile_infra):
    views, _, _, binding, launch, _, head, completion, saved = workspace_reconcile_infra
    ledger = views.ledger
    assert check_workspace_builder(ledger, binding)["status"] == "passed"
    epoch = launch["fencing_epoch"]
    payload = {**binding, "summary": "checked candidate", "fencing_epoch": epoch}
    assert workspace_runs.handoff(ledger, {**payload, "fencing_epoch": epoch + 1})["diagnostic"] == "stale_epoch"
    assert saved()[2]["status"] == "running"
    accepted = {"status": "checking", "accepted": True, "candidate": head}
    assert workspace_runs.handoff(ledger, payload) == accepted
    assert workspace_runs.handoff(ledger, payload) == accepted
    assert workspace_runs.report(ledger, {**completion, "fencing_epoch": epoch + 1}) == {"status": "stale_epoch"}
    assert saved()[2]["handoff"]["candidate"] == head
    assert "pending_delivery" not in saved()[2]


def test_native_recovery_leaves_workspace_reservations_to_t3(isolated, dispatch_pickup):
    state, repo = isolated
    ledger, create, start, _ = dispatch_pickup
    [task] = create({})
    start("workspace", task)
    [launch] = workspace_runs.poll(ledger)["jobs"]
    native = SyntheticHost(repo, state / "native-worktrees")
    schedule = Schedule(RoleProfile(WorkerRole.BUILDER, "fixture", "builder", ""),
                        RoleProfile(WorkerRole.VERIFIER, "fixture", "verifier", ""), ())
    daemon = Daemon(ledger, PROJECT, native, schedule, state)
    assert daemon.startup() == {}
    daemon.tick()
    [record] = _runs(ledger, task)
    assert not native.launches
    assert (record["dispatch_state"], record["fencing_epoch"]) == ("intent_written", launch["fencing_epoch"])


def test_check_audit_keeps_worker_claims_separate_from_host_requests(dispatch_pickup, tmp_path):
    import sqlite3

    from autoloop_engine.workspace_runs.check_audit import read_check_audit

    ledger, create, start, _ = dispatch_pickup
    first, _ = create({}, {})
    start("first", first)
    [launch] = workspace_runs.poll(ledger)["jobs"]
    thread = launch["thread"]
    workspace_runs.report(ledger, {**launch, "status": "running", "run": "host-run"})
    sessions = tmp_path / "sessions.sqlite"
    stamp = ledger._clock().isoformat()
    with closing(sqlite3.connect(sessions)) as host:
        host.executescript("""
            CREATE TABLE orchestration_v2_projection_runs(thread_id,run_id);
            CREATE TABLE orchestration_v2_projection_messages(message_id,thread_id,run_id,role,streaming,payload_json,created_at);
            CREATE TABLE orchestration_v2_projection_nodes(node_id,thread_id,run_id);
            CREATE TABLE orchestration_v2_projection_runtime_requests(runtime_request_id,thread_id,node_id,kind,created_at,resolved_at);
        """)
        host.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?)", (thread, "host-run"))
        host.execute("INSERT INTO orchestration_v2_projection_messages VALUES ('m',?,?,'assistant',0,?,?)",
                     (thread, "host-run", json.dumps({"text": "我没有权限执行这个检查"}), stamp))
        for node, run in [("n1", "host-run"), ("n2", "different-run")]:
            host.execute("INSERT INTO orchestration_v2_projection_nodes VALUES (?,?,?)", (node, thread, run))
            host.execute("INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,'approval',?,NULL)",
                         ("request-" + node, thread, node, stamp))
        host.commit()
    result = read_check_audit(ledger.path, sessions, PROJECT, first)
    assert result["counts"]["host_request"] == result["counts"]["model_reported_permission"] == 1
    assert result["counts"]["engine_refused"] == result["counts"]["check_failed"] == 0
    assert {item["id"] for item in result["events"]} == {"m", "request-n1"}

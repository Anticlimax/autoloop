import json
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_workspace_delivery import _integrate_availability_card

from autoloop_engine.db import Ledger
from autoloop_engine.merge.worktree import _git
from autoloop_engine.planner.target_availability import availability
from autoloop_engine.release import workspace
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.workspace_runs import service
from autoloop_engine.workspace_runs.recheck_queue import queue_live_recheck


def _task(ledger, name):
    with closing(ledger._connect()) as db:
        return db.execute("SELECT * FROM tasks WHERE id=?", (name,)).fetchone()


def _job(ledger, name):
    return json.loads(_task(ledger, name)["policy_override_json"])["workspace_run"]


def test_release_reuses_wait_after_restart_and_rechecks_when_evidence_arrives(isolated, monkeypatch):  # noqa: F811
    state, repo = isolated
    now = datetime.now(UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    target = {"environment": "release_test", "entrypoint": "http://127.0.0.1:8770/"}
    receipt = state / "formal-proof.json"
    ledger.create_task("release", PROJECT, "Formal release")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='release'",
                   (json.dumps({"availability_target": target}),))
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *_: None)
    candidate = _integrate_availability_card(ledger, repo, state, "release", "release-run")
    live = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
    phases = ["prepare", "quiescent", "activate", "rollback", "health", "readback"]
    settings = {"workspace_releases": [{"project": PROJECT, "target": target,
                 "commands": {phase: [sys.executable] for phase in phases},
                 "assertions": {"release": {"spec_version": 1, "scenarios": ["visible", "receipt"],
                                           "evidence_paths": {"receipt": str(receipt)}}}}]}
    calls = []
    timeouts = 0

    def host(plan, phase, ctx, directory, **kwargs):
        if phase == "health":
            return {"commit": live, "target": target}
        assert phase == "readback"
        card, = ctx["cards"]
        assert (card["id"], card["spec_version"], card["candidate"], card["integration"]) == (
            "release", 1, candidate, live)
        calls.append(card["scenarios"])
        if timeouts:
            raise TimeoutError("readback transport")
        proof = {"visible": {"status": "passed", "evidence": "visible"}}
        if "receipt" in card["scenarios"]:
            proof["receipt"] = ({"status": "passed", "evidence": str(receipt)}
                                if receipt.is_file() else {"status": "unverified", "evidence": "待正式业务回执"})
        return {"commit": live, "target": target, "tasks": {"release": proof}}

    def publish():
        return workspace.publish_workspace(ledger, settings)["targets"][0]

    def readback_state():
        with closing(ledger._connect()) as db:
            task = _task(ledger, "release")
            return availability(db, task, json.loads(task["policy_override_json"]))

    monkeypatch.setattr(workspace, "_host_call", host)
    waiting = publish()
    assert waiting.get("outcomes") == {"release": "readback_unverified"}, waiting
    records = state / "workspace-releases"
    path, = [p for p in records.glob("*/readback-progress/*.json")
             if json.loads(p.read_text())["status"] == "unverified"]
    first_wait = json.loads(path.read_text())["waiting"]
    assert first_wait["reason"] == "待正式业务回执"
    assert readback_state()["release"]["scenarios"]["receipt"]["reason"] == first_wait["reason"]
    ledger = Ledger(ledger.path, clock=lambda: now, migrate=False)
    for _ in range(3):
        now += timedelta(seconds=30)
        assert publish()["evidence"] == waiting["evidence"]
    assert calls == [["visible", "receipt"]]

    now += timedelta(minutes=5)
    timeouts = 1
    assert publish()["outcomes"] == {"release": "readback_retry"}
    retry = json.loads(path.read_text())
    assert retry["waiting"] == first_wait
    assert retry["transient"]["reason"] == "TimeoutError"
    assert datetime.fromisoformat(retry["next_at"]) - now == timedelta(seconds=15)
    now += timedelta(seconds=14)
    publish()
    assert len(calls) == 2
    now += timedelta(seconds=1)
    publish()
    retry = json.loads(path.read_text())
    assert datetime.fromisoformat(retry["next_at"]) - now == timedelta(seconds=30)

    timeouts = 0
    now += timedelta(seconds=30)
    publish()
    assert json.loads(path.read_text())["waiting"] == first_wait
    assert len([event for event in readback_state()["release"]["history"]
                if event["status"] == "readback_unverified"]) == 1
    assert len(list(records.glob("*/*.json"))) == 1
    receipt.write_text("formal receipt")
    # The host invokes the same entry point for the evidence event. No time advances.
    passed = publish()
    assert passed["outcomes"] == {"release": "passed"}
    assert readback_state()["status"] == "available"
    assert calls == [["visible", "receipt"], ["receipt"], ["receipt"], ["receipt"], ["receipt"]]
    assert json.loads(Path(passed["evidence"]).read_text())["report"]["tasks"]["release"] == {
        "visible": {"status": "passed", "evidence": "visible"},
        "receipt": {"status": "passed", "evidence": str(receipt)},
    }


def test_waiting_live_review_queues_once_and_wakes_from_committed_receipt(isolated, monkeypatch):  # noqa: F811
    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("live", PROJECT, "Read live receipt")
    gate = "live-" + "1" * 40
    job = {"status": "review", "thread": "live-thread", "run": "live-run", "profile": {},
           "live_readback_gate": gate, "live_readback_required": True, "reason": "等待实际业务回执"}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=? WHERE id='live'",
                   (json.dumps({"workspace_run": job}),))
    lookup = lambda db: db.execute(service._REVIEW_TASK + " WHERE t.id='live'").fetchone()
    for key in ("retry-1", "retry-2"):
        assert service.recheck(workspace_runs, ledger, lookup, key)["status"] == "review"
    assert _job(ledger, "live") == job

    scheduled = Event()
    calls = []

    def schedule(ledger, task, thread):
        calls.append((task, thread, _job(ledger, task)["status"]))
        scheduled.set()

    monkeypatch.setattr(workspace_runs, "_schedule_review", schedule)
    service._listen_for_live_evidence(workspace_runs, Ledger(ledger.path, migrate=False))
    with ledger._write() as db:
        db.execute("""INSERT INTO evidences (id,task_id,spec_version,kind,commit_sha,passed,summary)
                      VALUES (?, 'live', 1, 'live_test_readback', 'readback', 1, '{}')""", (gate,))
        queue_live_recheck(db, lookup(db), gate)
        assert not scheduled.is_set()
    assert scheduled.wait(5)
    saved = _job(ledger, "live")
    assert calls == [("live", "live-thread", "checking")]
    assert [attempt["key"] for attempt in saved["rechecks"]] == [gate]
    assert "live_recheck_request" not in saved


def test_console_resumes_original_review_after_persisted_backoff(isolated, monkeypatch):  # noqa: F811
    state, _ = isolated
    now = datetime.now(UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    ledger.create_task("transient", PROJECT, "Verify original output")
    job = {"thread": "thread", "run": "run", "key": "attempt", "status": "checking", "profile": {},
           "pending_delivery": {"message": {"id": "delivery", "preview": "original"}}}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=? WHERE id='transient'",
                   (json.dumps({"workspace_run": job}),))
    calls = []

    def finish(ledger, row, attempt, data, *, evidence):
        calls.append((row["spec_version"], data))
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(["host-readback"], 10)
        return {"status": "done", "reason": "已核对原交付物"}

    monkeypatch.setattr(workspace_runs, "finish_delivery", finish)
    workspace_runs._reconcile_delivery(ledger, "transient", "thread")
    first = _job(ledger, "transient")
    assert first["status"] == "checking" and first["review_retry"]["failures"] == 1
    assert first["pending_delivery"] == job["pending_delivery"]
    ledger = Ledger(ledger.path, clock=lambda: now, migrate=False)
    now += timedelta(seconds=14)
    workspace_runs._reconcile_delivery(ledger, "transient", "thread")
    assert len(calls) == 1 and _job(ledger, "transient") == first
    now += timedelta(seconds=1)
    workspace_runs._reconcile_delivery(ledger, "transient", "thread")
    final = _job(ledger, "transient")
    assert calls[0] == calls[1] and len(calls) == 2
    assert final["status"] == "done" and final["last_review_retry"] == first["review_retry"]

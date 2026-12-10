import json
from contextlib import closing

from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from autoloop_engine.db import Ledger
from autoloop_engine.web_api.workspace_delivery import finish_delivery


def test_registered_business_readback_without_git_rechecks_external_state(isolated):  # noqa: F811
    state, root = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    key = "partner-status"
    ledger.create_task(key, PROJECT, "读取回执")
    worker = root / "receipt.txt"
    worker.write_text("accepted")
    argv = ["/bin/cat", str(worker)]
    card = {
        "id": "delivered",
        "method": "command",
        "argv": argv,
        "operator": "equals",
        "expected": "accepted",
    }
    job = {
        "thread": "thread",
        "run": "run",
        "status": "checking",
        "base": "git-baseline-without-delivery",
    }
    with ledger._write() as db:
        db.execute(
            "UPDATE projects SET policy_json=? WHERE id=?",
            (json.dumps({"panel_checks": [{"paths": [], "argv": argv}]}), PROJECT),
        )
        db.execute(
            "UPDATE tasks SET state='InReview',policy_override_json=?,acceptance_criteria_json=? WHERE id=?",
            (
                json.dumps({"deliverable": "readback", "workspace_run": job}),
                json.dumps([card]),
                key,
            ),
        )
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
    done = finish_delivery(
        ledger, row, job, {"thread": "thread", "run": "run", "delivery": {}}
    )
    assert done["status"] == "done" and done["checks"] == [
        {"id": "delivered", "passed": True, "exit": 0}
    ]
    worker.write_text("pending")
    failed = finish_delivery(
        ledger, row, job, {"thread": "thread", "run": "run", "delivery": {}}
    )
    assert failed["status"] == "failed"
    assert failed["evidence"] != done["evidence"]


def test_poll_retries_console_error_once_on_the_bound_readback(isolated, monkeypatch):
    from autoloop_engine.web_api import workspace_runs

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    key = "aggregate"
    ledger.create_task(key, PROJECT, "复验条目页")
    old = {"id": "entry-title", "method": "browser", "item": "old-read",
           "issue": "Chromium 页面控制台报告错误，详见双端验收记录", "thread": "parent", "run": "original"}
    job = {"thread": "parent", "run": "original", "key": "attempt", "profile": {},
           "status": "review", "observed": [old], "delivery_checked_at": ledger._clock().isoformat()}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=? WHERE id=?",
                   (json.dumps({"deliverable":"readback","workspace_run":job}), key))
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    workspace_runs.poll(ledger)
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (key,)).fetchone()[0])
    updated = policy["workspace_run"]
    assert updated["status"] == "checking" and updated["retry_observations"] == ["entry-title"]
    assert updated["previous_observations"] == [old]
    assert updated["run"] == "original" and updated["host_read_retry_at"]
    updated["status"] = "review"
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (json.dumps(policy), key))
    assert workspace_runs.poll(ledger)["jobs"] == []
    with closing(ledger._connect()) as db:
        assert json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (key,)).fetchone()[0]) == policy


def test_registered_relative_readback_uses_host_then_project_tool(isolated, monkeypatch):
    from autoloop_engine.web_api.workspace_checks import verify_registered_readback

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    key = "relative-tool"
    ledger.create_task(key, PROJECT, "按项目工具核对条目")
    marker = state / "tools"
    marker.mkdir()
    tool = marker / "fixture-readback"
    tool.write_text("#!/bin/sh\nprintf stored\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(marker))
    argv = [tool.name]
    criterion = {"id":"stored","method":"command","argv":argv,"operator":"equals","expected":"stored"}
    job = {"thread":"test-thread","run":"test-run","status":"checking"}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"panel_checks":[{"paths":[],"argv":argv}]}), PROJECT))
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=?,acceptance_criteria_json=? WHERE id=?",
                   (json.dumps({"deliverable":"readback","workspace_run":job}), json.dumps([criterion]), key))
    assert verify_registered_readback(ledger, key, job, [criterion])["status"] == "done"
    local = repo / "node_modules/.bin"
    local.mkdir(parents=True)
    tool.rename(local / tool.name)
    assert verify_registered_readback(ledger, key, job, [criterion])["status"] == "done"

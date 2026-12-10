import json
from contextlib import closing

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401

from autoloop_engine.db import Ledger
from autoloop_engine.merge.worktree import WorktreeManager, _git
from autoloop_engine.planner.delivery_contract import intent_for, workspace_code_implementation
from autoloop_engine.planner.write_scope import task_write_scope
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.backlog import create_cards
from autoloop_engine.web_api.starts import request_start
from autoloop_engine.web_api.viewmodels import ViewModels
from autoloop_engine.web_api.workspace_checks import check_workspace_builder


@pytest.mark.parametrize("legacy", [False, True], ids=["new-card", "stored-verify"])
def test_code_verify_dispatches_writes_and_hands_off(isolated, monkeypatch, legacy):  # noqa: F811
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    path = "tests/test_behavior.py"
    test_line = "def test_behavior():"
    card = {
        "key": "add-test", "title": "新增业务回归测试", "deliverable": "code", "intent": "verify",
        "acceptance": [{"id": "new-test", "method": "command", "operator": "exit_code", "expected": 0,
                        "argv": ["/usr/bin/grep", "-Fx", test_line, path]}],
    }
    body = {"cards": [card]}
    [created] = create_cards(views, PROJECT, body, "host")["cards"]
    with ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE task_number=?", (created["task_number"],)).fetchone()
        assert json.loads(row["policy_override_json"])["intent"] == "change_behavior"
        if legacy:
            db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json,'$.intent','verify')"
                       " WHERE id=?", (row["id"],))
    assert create_cards(views, PROJECT, body, "host")["cards"] == [created]

    config = state / "runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    [queued] = request_start(views, PROJECT, {"agent": "workspace", "key": "start",
                                             "task": created["task_number"]}, "host", config)["cards"]
    assert queued["status"] == "queued"
    [launch] = workspace_runs.poll(ledger)["jobs"]
    assert launch["status"] == "starting"
    assert "本步只读取仓库" not in launch["request"]
    assert "交付逐项验证报告" not in launch["request"]
    assert "autoloop_tasks(action=check)" in launch["request"]

    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (launch["task"],)).fetchone()
    assert task_write_scope(row, json.loads(row["policy_override_json"])) is None
    checkout = WorktreeManager(repo).create(state / "code-worktree", branch="task/add-test")
    data = {"thread": launch["thread"], "run": "fixture-run", "worktree": str(checkout)}
    running = workspace_runs.report(ledger, {"task": launch["task"], **data, "status": "running"})
    assert running == {"status": "running"}
    target = checkout / path
    target.parent.mkdir()
    target.write_text(test_line + "\n    assert 1 + 1 == 2\n")
    _git(checkout, "add", path)
    _git(checkout, "commit", "-m", "Add behavior test")
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    proof = check_workspace_builder(ledger, data)
    assert proof["status"] == "passed" and proof["candidate"] == head
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    assert workspace_runs.handoff(ledger, {**data, "summary": "测试文件已交付"}) == {
        "status": "checking", "accepted": True, "candidate": head,
    }


@pytest.mark.parametrize(
    ("deliverable", "mode", "paths", "intent", "scope", "can_handoff"),
    [
        ("code", "regression", [], "verify", (), False),
        ("readback", "implementation", [], "verify", (), False),
        ("code", "implementation", ["tests/test_behavior.py"], "change_behavior", ("tests/test_behavior.py",), True),
    ],
)
def test_verify_intent_preserves_regression_and_declared_paths(
    deliverable, mode, paths, intent, scope, can_handoff
):
    row = {"execution_mode": mode, "source_type": None, "write_scope_json": json.dumps(paths)}
    policy = {"deliverable": deliverable, "intent": "verify"}
    assert intent_for(row, policy) == intent
    assert task_write_scope(row, policy) == scope
    assert workspace_code_implementation(row, policy) is can_handoff

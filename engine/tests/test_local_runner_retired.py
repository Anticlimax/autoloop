import json
from contextlib import closing
from pathlib import Path

from test_daemon_mcp import PROJECT
from test_daemon_mcp import isolated as isolated
from test_web_api import request, running_server

from autoloop_engine.daemon.entry import run_daemon
from autoloop_engine.db import Ledger
from autoloop_engine.dispatch.dispatcher import Dispatcher
from autoloop_engine.merge.worktree import WorktreeManager
from autoloop_engine.web_api.viewmodels import public_key

SETTINGS = {
    "workspace_sessions": True,
    "builder": {"provider": "codex", "model": "fixture", "effort": "high"},
    "verifier": {"provider": "codex", "model": "fixture", "effort": "high"},
}


def configure(state: Path, *, connected=True):
    path = state / "native-runner.json"
    path.write_text(json.dumps({**SETTINGS, "workspace_sessions": connected}))
    path.chmod(0o600)


def test_exact_start_rejects_l0_without_authorizing_any_run(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    configure(state)
    for task in ("l0", "other"):
        ledger.create_task(task, PROJECT, task)
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='Todo', policy_override_json=?
                      WHERE id='l0'""", (json.dumps({"sandbox_level": "L0"}),))
        db.execute("UPDATE tasks SET state='Todo' WHERE id='other'")
    path = f"/api/projects/{PROJECT}/start"
    with running_server(ledger, approver="fixture") as port:
        for agent in ("auto", "workspace", "workspace:codex/fixture", "default", "local-checks"):
            status, body, _ = request(port, path, method="POST", payload={
                "agent": agent, "key": "reject", "task": public_key("l0"),
            })
            assert status == 409 and "旧本机运行器已下线" in body["error"], body
        status, body, _ = request(
            port, path, method="POST", payload={"agent": "workspace", "key": "project"},
        )
        assert status == 200
        [refused] = body["cards"]
        assert (refused["task_key"], refused["status"]) == (public_key("l0"), "unavailable")
        assert "L0" in refused["issue"]
        status, body, _ = request(port, "/api/workspace/poll", method="POST", payload={
            "project_roots": [str(repo)],
        })
        assert status == 200
        [job] = body["jobs"]
        assert job["task"] == "other"
        configure(state, connected=False)
        status, body, _ = request(port, path, method="POST", payload={
            "agent": "default", "key": "disconnected", "task": public_key("other"),
        })
        assert status == 409 and "没有连接工作台会话执行器" in body["error"]
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute(
            "SELECT policy_override_json FROM tasks WHERE id='l0'",
        ).fetchone()[0])
        assert "start_request" not in policy and "workspace_run" not in policy
        assert {row[0] for row in db.execute("SELECT runner_type FROM runs")} == {"workspace"}


def test_old_local_intent_never_launches_and_history_remains_readable(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    configure(state)
    head = WorktreeManager(repo).verified_base()
    for task in ("historical", "stranded", "queued"):
        ledger.create_task(task, PROJECT, task)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id='historical'")
        db.execute("UPDATE tasks SET state='InProgress' WHERE id='stranded'")
        db.execute(
            "UPDATE tasks SET state='Ready',archetype='implementation',policy_override_json=? WHERE id='queued'",
            (json.dumps({
                "sandbox_level": "L0",
                "start_request": {"status": "queued", "scope": "task", "key": "old"},
            }),),
        )
        for task, dispatch_state in (("historical", "completed"), ("stranded", "intent_written")):
            db.execute("""
                INSERT INTO runs (
                    id,task_id,spec_version,fencing_epoch,role,runner_type,dispatch_state,
                    base_commit,head_commit,requested_provider,requested_model,requested_effort,summary_json
                ) VALUES (?,?,1,1,'builder','local',?,?,?,'codex','old-model','high',?)
            """, (
                f"run-{task}", task, dispatch_state, head, head if task == "historical" else None,
                json.dumps({"startup": {"provider": "codex", "model": "old-model"}}),
            ))
    result = run_daemon(ledger, PROJECT, SETTINGS, state, once=True)
    assert result == {"reconciled": {}}
    assert Dispatcher(ledger, None).spawn("run-stranded", 1) == "intent_written"
    with running_server(ledger, approver="fixture") as port:
        status, detail, _ = request(port, f"/api/tasks/{public_key('historical')}")
        assert status == 200
        [run] = detail["execution_history"]
        assert run["status"] == "completed" and "old-model" in run["agent"]
        status, detail, _ = request(port, f"/api/tasks/{public_key('queued')}")
        assert status == 200
        assert detail["execution"]["status"] == "unavailable"
        assert "L0" in detail["execution"]["issue"]
    with closing(ledger._connect()) as db:
        assert [tuple(row) for row in db.execute(
            "SELECT runner_type,dispatch_state,head_commit FROM runs ORDER BY rowid",
        )] == [("local", "completed", head), ("local", "intent_written", None)]
    assert not (state / "runs").exists()

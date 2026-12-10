import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from math import ceil
from pathlib import Path

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401

from autoloop_engine.db import Ledger
from autoloop_engine.db.ledger import InvalidTransition
from autoloop_engine.merge.worktree import _git
from autoloop_engine.models import TaskState
from autoloop_engine.web_api.workspace_delivery import finish_delivery
from autoloop_engine.web_api.workspace_runs import poll, report


@pytest.mark.parametrize(
    "initial,answer,expected",
    [
        ("running", "已核对服务器日志", "done"),
        ("review", "原会话答复", "done"),
        ("running", "", "failed"),
    ],
)
def test_text_completion_uses_bound_final_answer(
    isolated, monkeypatch, initial, answer, expected  # noqa: F811
):  # noqa: F811
    from autoloop_engine.web_api import workspace_runs

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    task = "research"
    thread = "thread"
    ledger.create_task(task, PROJECT, "核对服务器日志")
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id=?",
            (
                json.dumps(
                    {
                        "deliverable": "text",
                        "workspace_run": {
                            "thread": thread,
                            "status": initial,
                            "run": "expected",
                        },
                    }
                ),
                task,
            ),
        )
    monkeypatch.setattr(
        workspace_runs, "_schedule_review", lambda ledger, task, thread: None
    )
    delivery = {
        "message": {
            "id": "final-1",
            "preview": answer,
            "sha256": sha256(answer.encode()).hexdigest(),
            "bytes": len(answer.encode()),
        }
    }
    response = {
        "task": task,
        "thread": thread,
        "run": "other-run",
        "status": "review",
        "delivery": delivery,
    }
    assert report(ledger, response)["status"] == initial
    response["run"] = "expected"
    assert report(ledger, response)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, task, thread)
    assert report(ledger, response)["status"] == expected
    assert poll(ledger) == {"jobs": []}


def test_file_delivery_reads_original_assertion_and_keeps_commit(isolated):  # noqa: F811
    state, repo = isolated
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = state / "file-worktree"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    target = tree / "report.txt"
    target.write_text("三条原始记录")
    row = {
        "repo_path": str(repo),
        "id": "file",
        "policy_override_json": json.dumps({"deliverable": "file"}),
        "acceptance_criteria_json": json.dumps(
            [
                {
                    "id": "records",
                    "method": "inspect",
                    "target": "report.txt",
                    "operator": "contains",
                    "expected": "三条",
                }
            ]
        ),
    }
    request = {
        "thread": "file-session",
        "run": "first",
        "delivery": {"worktree": str(tree)},
    }
    ledger = Ledger(state / "ledger.sqlite3")
    result = finish_delivery(ledger, row, {"base": base}, request)
    assert result["status"] == "done"
    assert result["head"] != base
    assert Path(result["worktree"]).joinpath("report.txt").read_text() == "三条原始记录"
    snapshot = Path(result["artifact_dir"])
    assert snapshot.parent == state / "artifacts"
    assert result["artifacts"] == ["report.txt"]
    assert (snapshot / "report.txt").read_text() == "三条原始记录"
    assert finish_delivery(ledger, row, {"base": base}, request)["artifact_dir"] == str(snapshot)
    target.write_text("错误")
    wrong = finish_delivery(ledger, row, {"base": base}, request)
    assert wrong["status"] == "failed" and "records" in wrong["reason"]
    _git(repo, "worktree", "remove", "--force", str(tree))
    assert (snapshot / "report.txt").read_text() == "三条原始记录"


def test_workspace_picker_route(isolated, monkeypatch):
    from test_web_api import request, running_server

    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = state / "native-runner.json"
    retired = {"provider": "codex", "model": "retired", "effort": "high"}
    coding = {"provider": "codex", "model": "code", "effort": "high"}
    second = {"provider": "codex", "model": "other-code", "effort": "medium"}
    browser = {"provider": "claude-instance", "model": "browser", "effort": "medium"}
    unspecified = {"provider": browser["provider"], "model": browser["model"]}
    local = {"provider": "local", "model": "registered-checks", "effort": "none"}
    host = {"provider": "host", "model": "项目验收", "effort": ""}
    runtime = {
        "workspace_sessions": True,
        "builder": {**retired, "capabilities": ["code", "browser"]},
        "builders": {
            "code": {**coding, "capabilities": ["code"], "priority": 10},
            "browser": {**browser, "capabilities": ["browser"]},
            "other-code": {**second, "capabilities": ["code"], "priority": 1},
        },
    }
    config.write_text(json.dumps(runtime))
    config.chmod(0o600)
    project_policy = {
        "panel_checks": [{"paths": ["source.txt"], "argv": ["/usr/bin/true"]}],
        "verification_profiles": {"host": {
            "probe": ["/usr/bin/true"], "command": ["/usr/bin/true"],
            "revision": "1", "scenarios": ["D01"], "host_only": True,
        }},
    }
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=12,policy_json=? WHERE id=?",
                   (json.dumps(project_policy), PROJECT))
    claims = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: claims.append(task))

    with running_server(ledger, approver="host") as port:
        def post(path, payload, expected=200):
            status, body, _ = request(port, path, method="POST", payload=payload)
            assert status == expected, body
            return body

        def card(key, *capabilities, **fields):
            [created] = post(f"/api/projects/{PROJECT}/backlog", {
                "cards": [{"key": key, "title": key, "write_scope": [key + ".txt"], **fields}],
            })["cards"]
            task = created["task_key"]
            if capabilities:
                with ledger._write() as db:
                    db.execute("UPDATE tasks SET required_capabilities_json=? WHERE id=?",
                               (json.dumps(capabilities), task))
            return task

        def start(agent, key, task=None, expected=200, **options):
            payload = {"agent": agent, "key": key, **options}
            if task is not None:
                payload["task"] = task
            return post(f"/api/projects/{PROJECT}/start", payload, expected)

        pinned, pinned_legacy, auto_legacy, workspace_legacy = map(
            card, ("pinned", "pinned-legacy", "auto-legacy", "workspace-legacy"),
        )
        explicit = "workspace:custom-instance/owner/model"
        selected = {"provider": "custom-instance", "model": "owner/model", "effort": "xhigh"}
        receipt = start(explicit, "pin", pinned, effort="xhigh")
        assert receipt["agent"] == receipt["cards"][0]["agent"] == selected
        assert start(explicit, "pin", pinned, effort="xhigh") == receipt
        start(explicit, "pin", pinned, expected=409, effort="high")
        assert start(explicit, "legacy", pinned_legacy)["cards"][0]["agent"] == {**selected, "effort": ""}
        assert start("auto", "legacy-auto", auto_legacy)["cards"][0]["agent"] == retired
        assert start("workspace", "legacy-workspace", workspace_legacy)["cards"][0]["agent"] == {
            "provider": "workspace", "model": "项目默认", "effort": "",
        }

        browser_without_exact = card("browser-without-exact", "browser")
        failed = start("auto", "missing", browser_without_exact, expected=409, candidates=[])
        assert "T3" in failed["error"] and "模型候选" in failed["error"]
        start("auto", "missing", browser_without_exact, expected=400, candidates=[{"provider": "codex"}])
        failed = start("auto", "missing", browser_without_exact, expected=409, candidates=[coding, unspecified])
        assert "能力要求" in failed["error"]

        code_task = card("code-task", "code")
        browser_task = card("browser-task", "browser")
        unknown_task = card("unknown-task", "unregistered")
        regression = card("regression", mode="regression")
        candidates = [unspecified, coding, browser, second]
        auto = start("auto", "project", candidates=candidates)
        queued = {item["task_key"]: item["agent"] for item in auto["cards"] if item["status"] == "queued"}
        assert queued == {browser_without_exact: browser, code_task: coding, browser_task: browser,
                          regression: {**unspecified, "effort": ""}}
        assert ledger.get_task(unknown_task).state == TaskState.BACKLOG
        assert start("auto", "project", candidates=candidates) == auto
        start("auto", "project", expected=409, candidates=list(reversed(candidates)))

        unavailable = card("unavailable")
        host_check = card("host-check", intent="verify", verification_profile="host")
        local_check = card("local-check", mode="regression")
        assert start("local-checks", "l0", local_check)["cards"][0]["agent"] == local
        mixed = {item["task_key"]: item for item in start("auto", "mixed", candidates=[])["cards"]}
        assert mixed[unavailable]["status"] == "unavailable" and "模型候选" in mixed[unavailable]["issue"]
        assert mixed[host_check]["agent"] == host and local_check not in mixed
        assert ledger.get_task(unavailable).state == TaskState.BACKLOG

        roots = {"project_roots": [str(repo)]}
        jobs = {job["task"]: job["profile"] for job in post("/api/workspace/poll", roots)["jobs"]}
        assert jobs == {
            pinned: selected, pinned_legacy: {**selected, "effort": ""}, auto_legacy: retired,
            workspace_legacy: {"provider": "workspace", "model": "项目默认", "effort": ""},
            browser_without_exact: browser, code_task: coding, browser_task: browser,
            regression: coding,
        }
        assert claims == [host_check]

        config.write_text(json.dumps({**runtime, "workspace_sessions": False}))
        native = start("auto", "native", unavailable, candidates=[browser])
        assert native["cards"][0]["agent"] == retired
        assert unavailable not in {job["task"] for job in post("/api/workspace/poll", roots)["jobs"]}


def test_unregistered_regression_and_large_import_use_workspace(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_checks import import_assertions
    import subprocess

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    runner.write_text(json.dumps({"builder": {"provider": "codex", "model": "fixture", "effort":"high"},
                                 "workspace_sessions": True}))
    runner.chmod(0o600)
    paths = [f"资料 {n}.dat" for n in range(10)]
    for path in paths:
        (repo / path).write_bytes(bytes(range(256)) * 512)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "registered binary sources")
    ref = _git(repo, "rev-parse", "HEAD").stdout.strip()
    sources = dict.fromkeys(paths, ref)
    cards = create_cards(views, PROJECT, {"cards":[
        {"key":"import","title":"导入资料","mode":"import","sources":sources},
        {"key":"regress","title":"复跑订单","mode":"regression"},
    ]}, "fixture")["cards"]
    pre = preflight(views, PROJECT, runner)
    assert all(c["issue"] is None for c in pre["cards"])
    assert not any(c["registered_regression"] for c in pre["cards"])
    for card,agent in zip(cards, ("workspace", "local-checks"), strict=True):
        result = request_start(views, PROJECT, {"task":card["task_key"], "agent":agent, "key":"launch"}, "fixture", runner)
        assert result["cards"][0]["agent"]["provider"] == "workspace"
    job = poll(ledger)["jobs"][0]
    assert job["mode"] == "import" and job["sources"] == sources
    commands = import_assertions(repo, sources)
    assert all(subprocess.run(command,cwd=repo).returncode == 0 for command in commands)
    _git(repo, "rm", paths[-1])
    _git(repo, "commit", "-m", "incomplete import")
    assert any(subprocess.run(command,cwd=repo).returncode != 0 for command in commands)
    with pytest.raises(ValueError, match="缺少常规文件"):
        import_assertions(repo, {"absent.dat":ref})

    from autoloop_engine.web_api import workspace_runs

    checkout = state / "actual-workspace"
    _git(repo, "worktree", "add", "--detach", str(checkout), job["base"])
    _git(checkout, "restore", "--source", ref, "--", *paths)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    callback = {"task": job["task"],"thread":job["thread"],"run":"import-run","status":"review",
                "delivery":{"worktree":str(checkout)}}
    assert report(ledger,callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger,job["task"],job["thread"])
    assert report(ledger,callback)["status"] == "done", views.task_detail(job["task"])
    assert _git(repo, "rev-parse", "autoloop/integration:"+paths[0]).stdout == _git(repo, "rev-parse", ref+":"+paths[0]).stdout

    regression = poll(ledger)["jobs"][0]
    assert regression["mode"] == "regression" and regression["profile"]["provider"] == "workspace"
    regtree = state / "regression-workspace"
    _git(repo, "worktree", "add", "--detach", str(regtree), regression["base"])
    report_data = {"worktree":str(regtree), "message":{"id":"reply","preview":"已在会话中执行"},
                   "commands":[{"command":"git status", "exit_code":0,"status":"completed"}]}
    callback = {"task":regression["task"],"thread":regression["thread"],"run":"regression-run",
                "status":"review","delivery":report_data}
    assert report(ledger,callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger,regression["task"],regression["thread"])
    assert report(ledger,callback)["status"] == "review"
    assert "等待登记宿主独立复验命令" in views.task_detail(regression["task"])["execution"]["issue"]


@pytest.mark.parametrize(
    "case",
    [
        "plain",
        "inspect",
        "bad-merge-tree",
        "registered",
        "no-change",
        "manual",
        "business-exists",
    ],
)
def test_code_candidate_closes_against_original_card(isolated, monkeypatch, case):  # noqa: F811
    from contextlib import closing
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    (repo / "follow.txt").write_text("registered fixture")
    _git(repo, "commit", "-am", "register reference")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/heads/autoloop/integration", base)
    tree = state / "code-tree"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    if case != "no-change":
        (tree / "source.txt").write_text("shipped\n")
    criterion = {
        "id": "file-content",
        "method": "inspect",
        "target": "follow.txt",
        "operator": "contains",
        "expected": "registered fixture",
    }
    criteria = [criterion] if case in ("inspect", "bad-merge-tree") else []
    if case == "manual":
        criteria = [{**criterion, "method": "manual"}]
    if case == "business-exists":
        criteria = [
            {
                **criterion,
                "operator": "exists",
                "expected": True,
                "use_case": {"outcome": "购物车可提交"},
            }
        ]
    policy = {
        "deliverable": "code",
        "workspace_run": {
            "thread": "thread",
            "run": "run",
            "profile": {},
            "status": "running",
            "base": base,
        },
    }
    ledger.create_task("change", PROJECT, "交付代码")
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state='InProgress',policy_override_json=?,acceptance_criteria_json=? WHERE id='change'",
            (json.dumps(policy), json.dumps(criteria)),
        )
        if case == "registered":
            db.execute(
                "UPDATE projects SET policy_json=? WHERE id=?",
                (
                    json.dumps(
                        {
                            "panel_checks": [
                                {
                                    "paths": ["source.txt"],
                                    "argv": ["/usr/bin/grep", "shipped", "source.txt"],
                                },
                                {"paths": ["other.txt"], "argv": ["/usr/bin/false"]},
                            ]
                        }
                    ),
                    PROJECT,
                ),
            )
    if case == "bad-merge-tree":
        (repo / "follow.txt").write_text("changed by concurrent work")
        _git(repo, "commit", "-am", "other task")
        _git(repo, "update-ref", "refs/heads/autoloop/integration", "HEAD", base)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    data = {
        "task": "change",
        "thread": "thread",
        "run": "run",
        "status": "review",
        "delivery": {
            "worktree": str(tree),
            "message": {"id": "answer", "preview": "已交付改动"},
        },
    }
    assert report(ledger, data)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "change", "thread")
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
        job = json.loads(row["policy_override_json"])["workspace_run"]
    if case == "bad-merge-tree":
        assert job["status"] == "failed" and "file-content" in job["reason"], job
        assert "file-content" in Path(job["evidence"]).read_text()
    elif case in ("manual", "business-exists", "no-change"):
        assert job["status"] == "review", job
        assert ("没有代码改动" if case == "no-change" else "file-content") in job[
            "reason"
        ]
    else:
        assert row["state"] == "Done", job
        assert (
            _git(repo, "show", "autoloop/integration:source.txt").stdout == "shipped\n"
        )
        assert job["run"] == "run" and job["message"]["id"] == "answer"
        assert job["business_checks"] == (case != "plain")
        if case == "plain":
            from autoloop_engine.web_api.viewmodels import ViewModels
            from autoloop_engine.web_api.viewmodels import public_key

            card = ViewModels(ledger).task_detail(public_key("change"))
            assert "原卡未指定业务验收" in card["execution"]["issue"]
    if case in ("plain", "inspect", "bad-merge-tree", "registered"):
        [log] = (state / "workspace-reviews").glob("*/checks.log")
        assert not log.with_name("review").exists()
        worktrees = _git(repo, "worktree", "list", "--porcelain").stdout
        assert f"worktree {log.with_name('review')}" not in worktrees


@pytest.mark.parametrize("conflict_stage", ["review", "refinery"])
def test_unchanged_integration_failure_reuses_host_receipt(isolated, monkeypatch, conflict_stage):  # noqa: F811
    from autoloop_engine.web_api import workspace_checks, workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    task, thread, run = "conflict-card", "original-thread", "original-run"
    integration = "refs/heads/autoloop/integration"
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    candidate = state / "candidate"
    _git(repo, "worktree", "add", "--detach", str(candidate), base)
    (candidate / "source.txt").write_text("candidate\n")
    _git(candidate, "commit", "-am", "original candidate")
    head = _git(candidate, "rev-parse", "HEAD").stdout.strip()
    (repo / "source.txt").write_text("concurrent\n")
    _git(repo, "commit", "-am", "conflicting integration")
    conflicting = _git(repo, "rev-parse", "HEAD").stdout.strip()

    invocations = state / "profile-runs"
    profile = {"revision": "1", "probe": ["/usr/bin/true"], "scenarios": ["D01"],
               "command": ["/bin/sh", "-c",
                           'printf "checked\\n" >> "$1"; '
                           'printf "%s" \'<testsuite><testcase name="test_d01"/></testsuite>\' > "$AUTOLOOP_JUNIT"',
                           "check", str(invocations)]}
    ledger.create_task(task, PROJECT, "交付候选")
    policy = {"deliverable": "code", "verification_profile": "formal-fixture",
              "start_request": {"key": "first"},
              "workspace_run": {"status": "running", "key": "first", "base": base,
                                "thread": thread, "run": run, "profile": {"provider": "codex"}}}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id=?",
                   (json.dumps(policy), task))
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {"formal-fixture": profile}}), PROJECT))

    if conflict_stage == "review":
        _git(repo, "update-ref", integration, conflicting, base)
    else:
        original_merge = workspace_checks.Refinery.merge

        def advance_during_review(refinery, *args, **kwargs):
            _git(repo, "update-ref", integration, conflicting, base)
            monkeypatch.setattr(workspace_checks.Refinery, "merge", original_merge)
            return original_merge(refinery, *args, **kwargs)

        monkeypatch.setattr(workspace_checks.Refinery, "merge", advance_during_review)

    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args[1:]))
    callback = dict(task=task, thread=thread, run=run, status="review",
                    delivery={"worktree": str(candidate), "message": {"id": "answer", "preview": "候选已提交"}})
    assert report(ledger, callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, task, thread)

    def saved():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        policy = json.loads(row["policy_override_json"])
        return row, policy, policy["workspace_run"]

    def actions():
        return (_git(repo, "worktree", "list", "--porcelain").stdout,
                tuple(sorted(state.glob("workspace-reviews/*"))), tuple(sorted(state.glob("merge/*"))),
                invocations.read_text().splitlines() if invocations.exists() else [])

    row, old_policy, job = saved()
    assert job["status"] == "failed" and job["next_action"] == "integration"
    receipt = job["integration_conflict"]
    assert (receipt["spec_version"], receipt["head"], receipt["baseline"]) == (
        row["spec_version"], head, conflicting
    )
    assert (receipt["merged_head"] == head) == (conflict_stage == "review")
    log = Path(receipt["evidence"])
    original_log = log.read_bytes()
    assert b"CONFLICT (content)" in original_log and b"source.txt" in original_log
    assert not list(state.glob("workspace-reviews/*/review"))
    assert not list(state.glob("merge/*/candidate"))
    worktrees = _git(repo, "worktree", "list", "--porcelain").stdout
    assert f"worktree {state / 'workspace-reviews'}" not in worktrees
    assert f"worktree {state / 'merge'}" not in worktrees
    assert "等待集成基线变化" in views.task_detail(public_key(task))["execution"]["issue"]
    before = actions()
    assert len(before[-1]) == (1 if conflict_stage == "refinery" else 0)
    for key in ("click-1", "click-2"):
        failure = workspace_runs.recheck(views, public_key(PROJECT), public_key(task), key)
        assert failure["status"] == "failed" and failure["run"] == run
        assert failure["integration_conflict"] == receipt
    assert saved()[0]["version"] == row["version"]
    assert poll(ledger) == {"jobs": []} and scheduled == [(task, thread)]
    assert actions() == before
    profile["revision"] = "2"
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {"formal-fixture": profile}}), PROJECT))
    assert poll(ledger) == {"jobs": []} and scheduled == [(task, thread)]
    assert actions() == before

    # A host verification already queued before the guard must also reuse the receipt.
    with ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
        policy = json.loads(row["policy_override_json"])
        policy["workspace_run"].update(status="checking", recheck_head=head)
        workspace_runs._save(ledger, db, row, policy)
    workspace_runs._reconcile_delivery(ledger, task, thread)
    assert saved()[2]["delivery_checked_at"] == job["delivery_checked_at"]
    assert poll(ledger) == {"jobs": []} and scheduled == [(task, thread)]
    assert actions() == before

    _git(repo, "update-ref", "-d", integration, conflicting)
    failure = workspace_runs.recheck(views, public_key(PROJECT), public_key(task), "unreadable")
    assert failure["integration_conflict"] == receipt
    assert "暂无法读取当前集成基线" in failure["reason"]
    assert "已从" not in failure["reason"] and actions() == before

    _git(repo, "revert", "--no-edit", conflicting)
    restored = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", integration, restored)
    retry = workspace_runs.recheck(views, public_key(PROJECT), public_key(task), "new-base")
    assert retry["status"] == "checking" and retry["run"] == run
    assert restored[:12] in retry["reason"] and conflicting[:12] in retry["reason"]
    assert workspace_runs.recheck(views, public_key(PROJECT), public_key(task), "duplicate")["status"] == "checking"
    assert scheduled == [(task, thread), (task, thread)]
    workspace_runs._reconcile_delivery(ledger, task, thread)
    _, final_policy, final = saved()
    assert final["status"] == "done" and final["failure_kind"] is None
    assert final["thread"] == thread and final["run"] == run and final["head"] == head
    assert final["integration_recheck"] == {
        "previous": conflicting, "current": restored, "expected": "原候选应能合入新基线，并通过原验收项"
    }
    assert final["integration_conflicts"] == [receipt]
    assert log.read_bytes() == original_log
    assert final_policy["first_delivery"] == old_policy["first_delivery"]
    assert "execution_history" not in final_policy and "workspace_reworks" not in final_policy
    assert len(actions()[-1]) == len(before[-1]) + 1
    assert _git(repo, "show", f"{integration}:source.txt").stdout == "candidate\n"
    assert workspace_runs.recheck(views, public_key(PROJECT), public_key(task), "new-base") == {
        "status": "done", "run": run,
    }


@pytest.mark.parametrize("intent,probe", [("verify", "/usr/bin/true"),
                                          ("verify", "/usr/bin/false"),
                                          ("change_behavior", "/usr/bin/true")])
def test_profile_keeps_report_and_business_outcomes_distinct(isolated, monkeypatch, intent, probe):
    from contextlib import closing
    from autoloop_engine.planner.delivery_contract import outstanding
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/heads/autoloop/integration", base)
    checkout = state / "profile-candidate"
    _git(repo, "worktree", "add", "--detach", str(checkout), base)
    (checkout / "code.py").write_text("value = 1\n")
    fixture = state / "profile-check.sh"
    fixture.write_text("""printf '%s' '<testsuite><testcase name="test_x[D01]"><failure message="wrong result"/></testcase></testsuite>' > "$AUTOLOOP_JUNIT"
exit 1
""")
    ledger.create_task("profile-card", PROJECT, "profile card")
    ledger.create_task("report-consumer", PROJECT, "report consumer")
    ledger.create_task("behavior-consumer", PROJECT, "behavior consumer")
    policy = {"intent": intent, "verification_profile": "isolated", "start_request": {"key": "first"},
              "workspace_run": {"thread": "thread", "run": "initial", "base": base,
                                "key": "first", "profile": {"provider": "codex"}, "status": "running"}}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps({
            "verification_profiles": {"isolated": {"probe": [probe], "command": ["/bin/sh", str(fixture)],
                                                    "revision": "1", "scenarios": ["D01"]}}
        }), PROJECT))
        db.execute("""UPDATE tasks SET state='InProgress',policy_override_json=?,write_scope_json='["code.py"]'
                      WHERE id='profile-card'""", (json.dumps(policy),))
        for name, required in (("report-consumer", "delivery"), ("behavior-consumer", "behavior")):
            db.execute("INSERT INTO task_dependencies VALUES(?,'profile-card','hard_blocks')", (name,))
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps({"dependency_inputs": {"profile-card": required}}), name))
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    receipt = dict(task="profile-card", thread="thread", run="initial", attempt="first", status="review",
                   delivery={"worktree": str(checkout), "message": {"id": "msg", "preview": "报告"}})
    assert report(ledger, receipt)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "profile-card", "thread")
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id='profile-card'").fetchone()[0])
        blockers = {row[0] for row in db.execute(
            f"SELECT id FROM tasks t WHERE id LIKE '%-consumer' AND EXISTS ({outstanding()})")}
    job = policy["workspace_run"]
    if probe == "/usr/bin/false":
        assert job["failure_kind"] == "environment" and "outcome" not in job
        assert blockers == {"report-consumer", "behavior-consumer"}
    elif intent == "verify":
        assert job["status"] == "done" and job["outcome"]["status"] == "failed"
        assert blockers == {"behavior-consumer"}
        with closing(ledger._connect()) as db:
            defect = db.execute("""SELECT t.state,t.policy_override_json,d.relation_type FROM tasks t
                                    JOIN task_dependencies d ON d.task_id=t.id AND d.blocker_task_id='profile-card'
                                    WHERE t.source_type='verification_defect'""").fetchone()
            assert defect["state"] == "Backlog" and defect["relation_type"] == "related"
            assert json.loads(defect["policy_override_json"])["failure_scenarios"] == ["D01"]
    else:
        assert job["status"] == "queued" and job["thread"] == "thread"
        assert policy["workspace_reworks"] == 1
        assert report(ledger, receipt)["status"] == "queued"
        queued = poll(ledger)["jobs"][0]
        assert queued["resume_worktree"] == str(checkout)
        assert queued["attempt"] != "first"


def test_unverified_authorized_task_dispatches_instead_of_opening_recovery_analysis(isolated):
    """An unbound verification contract is a remark, never a reason to withhold the run."""
    from contextlib import closing

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("verify-card", PROJECT, "复跑原始业务场景")
    policy = {
        "intent": "verify",
        "start_request": {"key": "authorized"},
        "workspace_run": {"thread": "original", "status": "queued", "key": "authorized",
                          "profile": {"provider": "codex", "model": "gpt", "effort": ""}},
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=? WHERE id='verify-card'",
                   (json.dumps(policy),))
    [job] = poll(ledger)["jobs"]
    assert job["thread"] == "original" and not job.get("analysis")
    with closing(ledger._connect()) as db:
        parent = db.execute("SELECT state,policy_override_json FROM tasks WHERE id='verify-card'").fetchone()
        saved = json.loads(parent["policy_override_json"])
        assert parent["state"] != "Blocked"
        assert "recovery_analysis" not in saved
        assert db.execute("SELECT count(*) FROM tasks WHERE source_ref='verify-card'").fetchone()[0] == 0


def test_delivery_cohort_keeps_first_twenty_original_requests(isolated):
    from test_web_api import request, running_server

    state, _ = isolated
    since = datetime(2026, 1, 1, 12, tzinfo=UTC)
    (state / "delivery-cohort-since").write_text(since.isoformat())
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: since + timedelta(hours=1))
    # Insert the tied 21st request before the 20th. The original keys break the tie.
    for index in reversed(range(41)):
        task = f"task-{index:02}"
        submitted = since + timedelta(minutes=19 if index == 20 else index)
        done = index not in {0, 20}
        ledger.create_task(task, PROJECT, task)
        policy = {"chat_signature": task, "first_submitted_at": submitted.isoformat()}
        if index == 20:
            policy["delivery_batch"] = task
        if done:
            policy["first_delivery"] = {"status": "done"}
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state=?,policy_override_json=? WHERE id=?",
                       ("Done" if done else "Blocked", json.dumps(policy), task))
            if done:
                completed = submitted + timedelta(minutes=11 if index == 21 else 0)
                db.execute("UPDATE tasks SET completed_at=? WHERE id=?", (completed.isoformat(), task))

    ledger.create_task("split-child", PROJECT, "第 21 单的后续子任务")
    child_submitted = since + timedelta(minutes=55)
    child = {
        "chat_signature": "split-child",
        "delivery_batch": "task-20",
        "first_submitted_at": child_submitted.isoformat(),
        "first_delivery": {"status": "done"},
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done',policy_override_json=? WHERE id='split-child'",
                   (json.dumps(child),))
        db.execute("UPDATE tasks SET completed_at=? WHERE id='split-child'",
                   ((child_submitted + timedelta(minutes=1)).isoformat(),))

    with running_server(ledger) as port:
        status, default, _ = request(port, "/api/overview")
        assert status == 200
        score = default["delivery_score"]
        assert "cohort" not in score
        assert score["total"] == score["target"] == 20
        assert score["first_on_time"] == score["delivered"] == 19
        assert score["pending"] == score["over_budget"] == 1

        status, first, _ = request(port, "/api/overview?delivery_cohort=1")
        assert status == 200
        assert first == {**default, "delivery_score": {**score, "cohort": 1}}

        status, second, _ = request(port, "/api/overview?delivery_cohort=2")
        assert status == 200
        score = second["delivery_score"]
        assert score["cohort"] == 2 and score["since"] == since.isoformat()
        assert score["total"] == score["target"] == 20
        assert score["first_on_time"] == 18 and score["delivered"] == 19
        assert score["pending"] == 1 and score["over_budget"] == 2

        status, third, _ = request(port, "/api/overview?delivery_cohort=3")
        assert status == 200
        assert third["delivery_score"]["total"] == third["delivery_score"]["first_on_time"] == 1

        for cohort in (4, 2**63):
            status, empty, _ = request(port, f"/api/overview?delivery_cohort={cohort}")
            assert status == 200
            score = empty["delivery_score"]
            assert score["cohort"] == cohort
            assert score["total"] == score["delivered"] == score["first_on_time"] == 0


@pytest.mark.parametrize("source", ["chat", "panel"])
def test_original_delivery_reopen_preserves_failed_first_pass(
    isolated, monkeypatch, source  # noqa: F811
):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    state, _ = isolated
    original = datetime.now(UTC) - timedelta(minutes=4)
    (state / "delivery-cohort-since").write_text(original.isoformat())
    ledger = Ledger(state / "ledger.sqlite3")
    policy = {
        "deliverable": "text",
        "workspace_run": {"thread": "first", "status": "running", "profile": {}},
    }
    for task in ("work", "peer"):
        ledger.create_task(task, PROJECT, task)
    if source == "panel":
        ledger.create_task("draft", PROJECT, "原需求")
    with ledger._write() as db:
        if source == "panel":
            db.execute(
                "UPDATE tasks SET source_type='panel_requirement' WHERE id='draft'"
            )
            db.execute(
                "INSERT INTO task_revisions VALUES ('accepted','draft',1,'owner','提交',?,?)",
                (
                    json.dumps(
                        {
                            "first_submitted_at": original.isoformat(),
                            "receipt": {"task_id": "peer"},
                        }
                    ),
                    original.isoformat(),
                ),
            )
            db.execute(
                """UPDATE tasks SET source_type='panel_intake',source_ref='draft',
                          parent_task_id=CASE id WHEN 'peer' THEN 'draft' ELSE 'peer' END,
                          description=? WHERE id IN ('work','peer')""",
                (json.dumps({"first_submitted_at": original.isoformat()}),),
            )
        for task in ("work", "peer"):
            metadata = (
                {
                    "chat_signature": task,
                    "delivery_batch": "original",
                    "first_submitted_at": original.isoformat(),
                }
                if source == "chat"
                else {}
            )
            db.execute(
                "UPDATE tasks SET state=?,policy_override_json=? WHERE id=?",
                (
                    "InProgress" if task == "work" else "Merging",
                    json.dumps({**metadata, **(policy if task == "work" else {})}),
                    task,
                ),
            )
    peer = ledger.get_task("peer")
    ledger.transition_task(peer.id, TaskState.DONE, expected_version=peer.version)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    assert (
        report(
            ledger,
            {
                "task": "work",
                "thread": "first",
                "run": "original-run",
                "status": "review",
                "delivery": {"message": {"id": "answer", "preview": "首轮验收结果"}},
            },
        )["status"]
        == "checking"
    )
    workspace_runs._reconcile_delivery(ledger, "work", "first")

    view = ViewModels(ledger)
    key = public_key("work")
    done = ledger.get_task("work")
    assert done.state == TaskState.DONE
    before = view.overview()["delivery_score"]
    assert before["total"] == before["delivered"] == before["first_on_time"] == 1
    detail = view.task_detail(key)
    assert detail["delivery"]["first_pass"] is True
    if source == "panel":
        assert "plan_execution" not in detail
        assert detail["execution"]["status"] == "done"
    with closing(ledger._connect()) as db:
        row = db.execute(
            "SELECT completed_at,policy_override_json FROM tasks WHERE id='work'"
        ).fetchone()
    first_completed = row["completed_at"]
    first_delivery = json.loads(row["policy_override_json"])["first_delivery"]
    assert (
        first_delivery["status"] == "done" and first_delivery["run"] == "original-run"
    )

    revision = {
        "changed_by": "owner",
        "change_reason": "原交付遗漏回归断言",
        "diff": {},
    }
    with pytest.raises(InvalidTransition, match="regression criterion"):
        ledger.revise_task(done.id, expected_version=done.version, **revision)
    reopened = ledger.revise_task(
        done.id,
        expected_version=done.version,
        acceptance_criteria=["复验原始输入"],
        **revision,
    )
    assert reopened.state == TaskState.READY
    during = view.overview()["delivery_score"]
    assert during["total"] == during["pending"] == 1
    assert during["delivered"] == during["first_on_time"] == 0
    assert view.task_detail(key)["delivery"]["first_pass"] is False

    current = ledger.revise_task(
        reopened.id, expected_version=reopened.version, **revision
    )
    for target in (
        TaskState.IN_PROGRESS,
        TaskState.IN_REVIEW,
        TaskState.MERGING,
        TaskState.DONE,
    ):
        current = ledger.transition_task(
            current.id, target, expected_version=current.version
        )
    assert current.state == TaskState.DONE
    after = view.overview()["delivery_score"]
    assert after["total"] == after["delivered"] == 1
    assert (
        after["pending"]
        == after["first_on_time"]
        == after["over_budget"]
        == after["repaired"]
        == 0
    )
    with closing(ledger._connect()) as db:
        row = db.execute(
            "SELECT completed_at,policy_override_json FROM tasks WHERE id='work'"
        ).fetchone()
        events = db.execute("""SELECT e.kind,e.spec_version,e.occurred_at,r.created_at
            FROM activity_events e LEFT JOIN task_revisions r ON r.id=e.source_id
            WHERE e.task_id='work' AND e.kind IN ('completed','delivery_reopened') ORDER BY e.sequence""").fetchall()
    assert json.loads(row["policy_override_json"])["first_delivery"] == first_delivery
    assert [(e["kind"], e["spec_version"]) for e in events] == [
        ("completed", done.spec_version),
        ("delivery_reopened", reopened.spec_version),
        ("completed", current.spec_version),
    ]
    assert events[0]["occurred_at"] == first_completed
    assert events[1]["occurred_at"] == events[1]["created_at"]
    assert events[2]["occurred_at"] == row["completed_at"]
    completed = datetime.fromisoformat(row["completed_at"])
    assert datetime.fromisoformat(first_completed) < completed
    assert view.task_detail(key)["delivery"] == {
        "elapsed_seconds": ceil((completed - original).total_seconds()),
        "reworks": 0,
        "first_pass": False,
        "over_budget": False,
        **({"completed_at": completed.isoformat()} if source == "chat" else {}),
    }


def test_profile_reuses_actual_pass_with_environment_probe(tmp_path):
    from types import SimpleNamespace
    from autoloop_engine.web_api.verification_profiles import verify_profile

    previous = tmp_path / "previous"
    previous.mkdir()
    evidence = previous / "checks.log"
    evidence.write_text("executed")
    (previous / "scenarios.xml").write_text('<testsuite><testcase name="test_d01"/></testsuite>')
    cache = SimpleNamespace(id="host-receipt", evidence_path=str(evidence))
    profile = {"revision": "1", "scenarios": ["D01"], "probe": ["/usr/bin/true"],
               "command": ["/usr/bin/false"]}
    response = verify_profile("fixture", profile, tmp_path, tmp_path / "checks.log", cached=cache)
    assert response["receipt"] == "host-receipt"
    assert response["outcome"]["scenarios"] == [{"id": "D01", "status": "passed", "actual": ""}]
    failed = verify_profile("fixture", {**profile, "probe": ["/usr/bin/false"]}, tmp_path,
                            tmp_path / "checks.log", cached=cache)
    assert failed["failure_kind"] == "environment" and "receipt" not in failed


def test_registered_report_only_suite_runs_on_host_without_t3(isolated, monkeypatch):
    from contextlib import closing
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    _git(repo, "update-ref", "refs/heads/autoloop/integration", "HEAD")
    command = state / "host-only.sh"
    command.write_text("""printf '%s' '<testsuite><testcase name="test_d01"/></testsuite>' > "$AUTOLOOP_JUNIT"
""")
    ledger.create_task("host-check", PROJECT, "报告")
    policy = {"intent": "verify", "verification_profile": "fixture", "start_request": {"key": "host"},
              "workspace_run": {"thread": "host-attempt", "key": "host", "status": "queued",
                                "profile": {"provider": "codex", "model": "selected", "effort": ""}}}
    profile = {"probe": ["/usr/bin/true"], "command": ["/bin/sh", str(command)], "revision": "1",
               "scenarios": ["D01"], "host_only": True}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps({"verification_profiles": {"fixture": profile}}), PROJECT))
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=? WHERE id='host-check'", (json.dumps(policy),))
    claims = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: claims.append((task, thread)))
    assert poll(ledger)["jobs"] == [] and claims == [("host-check", "host-attempt")]
    workspace_runs._reconcile_delivery(ledger, *claims[0])
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT state,policy_override_json from tasks WHERE id='host-check'").fetchone()
        job = json.loads(row["policy_override_json"])["workspace_run"]
    assert row["state"] == "Done" and job["outcome"]["status"] == "passed"
    assert job["run"] is None and job["profile"]["provider"] == "host"
    assert poll(ledger)["jobs"] == [] and len(claims) == 1


@pytest.mark.parametrize("route", ["registered", "unregistered", "observations"])
def test_command_only_parent_verification_uses_the_bound_host(isolated, monkeypatch, route):
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "update-ref", "refs/heads/autoloop/integration", base)
    command = ["/usr/bin/true"]
    criterion = {"id": "business", "method": "command", "argv": command,
                 "operator": "exit_code", "expected": 0}
    ledger.create_task("host-parent", PROJECT, "Integrate the original business behavior")
    plan = {"lane": "run_queue", "intent": "verify", "execution_mode": "regression", "plan_children": {"child": "existing"},
            "workspace_run": {"thread": "host-attempt", "key": "host", "status": "queued",
                              "planned": True, "integration_check": True, "base": base,
                              "profile": {"provider": "grok", "model": "selected", "effort": ""}}}
    if route == "observations":
        plan["observations"] = [{"id": "visible-text", "method": "browser",
                                 "target": "http://localhost/", "field": "visibleText",
                                 "operator": "contains", "expected": "data"}]
    with ledger._write() as db:
        checks = [] if route == "unregistered" else [{"paths": [], "argv": command}]
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"panel_checks": checks}), PROJECT))
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=?,acceptance_criteria_json=? "
                   "WHERE id='host-parent'", (json.dumps(plan), json.dumps([criterion])))
    claims = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: claims.append((task, thread)))
    jobs = poll(ledger)["jobs"]
    if route == "observations":
        assert not claims
        return
    assert not jobs and claims == [("host-parent", "host-attempt")]
    workspace_runs._reconcile_delivery(ledger, *claims[0])
    with ledger._connect() as db:
        row = db.execute("SELECT state,policy_override_json FROM tasks WHERE id='host-parent'").fetchone()
    assert row["state"] == "Done"
    job = json.loads(row["policy_override_json"])["workspace_run"]
    assert job["profile"]["provider"] == "host"
    assert job["run"] is None and job["head"] == base
    assert poll(ledger)["jobs"] == [] and len(claims) == 1


@pytest.mark.parametrize("registered_spec,submitted", [
    (1, "2026-01-01T08:00:00+08:00"),
    (2, "2026-01-01T08:00:00+08:00"),
    (None, None),
    (None, "2026-01-01T08:00:00"),
], ids=["registered", "different-spec", "legacy", "no-timezone"])
def test_workspace_builder_handoff(isolated, registered_spec, submitted):
    from autoloop_engine.daemon.execution_mode import workspace_request

    state, _ = isolated
    now = datetime(2026, 1, 1, 0, 8, tzinfo=UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    ledger.create_task("change", PROJECT, "原卡交付")
    criterion = {"id": "original", "method": "inspect", "target": "source.txt",
                 "operator": "contains", "expected": "新内容"}
    with ledger._write() as db:
        task = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
        job = workspace_request(task, PROJECT, "attempt", {})
        policy = {"workspace_run": job}
        if registered_spec == 1:
            policy["deliverable"] = "code"
        if submitted is not None:
            policy["first_submitted_at"] = submitted
        db.execute("""UPDATE tasks SET state='Ready',raw_request='原卡要求修改源文件',
                      policy_override_json=?,acceptance_criteria_json=? WHERE id='change'""",
                   (json.dumps(policy), json.dumps([criterion])))
        if registered_spec is not None:
            registration = {"verification_environment": "host-fixture",
                            "workspace_checks": {"change": {"spec_version": registered_spec, "reuse_pass": True,
                            "commands": [["/usr/bin/env", "HOST_ONLY_TOKEN=secret", "/usr/bin/true"]]}}}
            db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps(registration), PROJECT))

    [launch] = poll(ledger)["jobs"]
    assert launch["status"] == "starting"
    assert launch["acceptance"] == [criterion]
    request = launch["request"]
    assert request.startswith("原卡要求修改源文件")
    assert ("宿主将独立执行本卡当前规格已登记的 1 项检查" in request) == (registered_spec == 1)
    for host_only in ("/usr/bin/env", "HOST_ONLY_TOKEN", "secret", "/usr/bin/true"):
        assert host_only not in json.dumps(launch)
    assert "同一候选、同一断言在有效环境中的通过证据" in request
    assert "最小可验证结果后立即交回" in request
    assert "具体受影响的用户行为及未覆盖的断言" in request
    assert "如实记录当前状态，继续完成原业务验证" in request
    if registered_spec is None:
        assert "delivery_deadline_at" not in launch and "delivery_deadline_at" not in request
    else:
        deadline = launch["delivery_deadline_at"]
        assert datetime.fromisoformat(deadline) == datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
        assert json.dumps({"delivery_deadline_at": deadline}, separators=(",", ":")) in request


@pytest.fixture
def workspace_reuse_builder_check(isolated):
    from autoloop_engine.daemon.execution_mode import workspace_request
    from autoloop_engine.merge.worktree import WorktreeManager

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("change", PROJECT, "定向验收")
    count = state / "check-invocations"
    command = ["/bin/sh", "-c", 'pwd -P >> "$1"; sleep 0.15; test "$(cat source.txt)" != rejected', "sh", str(count)]
    settings = {"verification_environment": "host-1", "workspace_checks": {"change": {
        "spec_version": 1, "reuse_pass": True, "commands": [command],
    }}}

    def configure():
        with ledger._write() as db:
            db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps(settings), PROJECT))

    configure()
    with ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
        job = workspace_request(row, PROJECT, "attempt", {})
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=? WHERE id='change'",
                   (json.dumps({"workspace_run": job}),))
    [launch] = poll(ledger)["jobs"]
    checkout = WorktreeManager(repo).create(state / "task-worktree", branch="task/change")
    data = {"thread": launch["thread"], "run": "real-run", "worktree": str(checkout)}
    assert report(ledger, {"task": "change", **data, "status": "running"}) == {"status": "running"}
    return ledger, repo, checkout, data, launch, settings, configure, count


def test_workspace_reuse_builder_check_reuses_only_exact_pass(workspace_reuse_builder_check):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from test_web_api import request, running_server

    ledger, repo, checkout, data, launch, settings, configure, count = workspace_reuse_builder_check
    assert "autoloop_tasks(action=check)" in launch["request"]
    assert poll(ledger)["jobs"][0]["check_worktree"] == str(checkout)
    candidate = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    with running_server(ledger, approver="host") as port:
        def check():
            status, body, _ = request(port, "/api/workspace/check", method="POST", payload=data)
            assert status == 200
            return body

        start = Barrier(2)

        def simultaneous_check():
            start.wait(timeout=2)
            return check()

        with ThreadPoolExecutor(2) as pool:
            pending = [pool.submit(simultaneous_check) for _ in range(2)]
            first, reused = sorted((call.result() for call in pending), key=lambda body: body["reused"])
        assert first == {"status": "passed", "reused": False, "receipt": first["receipt"],
                         "candidate": candidate, "check_id": first["check_id"]}
        assert first["receipt"] and reused == {**first, "reused": True} and check() == reused
        [executed_in] = count.read_text().splitlines()
        assert Path(executed_in).name == "candidate" and executed_in != str(checkout)
        assert not Path(executed_in).exists()
        with closing(ledger._connect()) as db:
            [receipt] = db.execute("SELECT * FROM verification_receipts").fetchall()
            assert receipt["id"] == first["receipt"] and Path(receipt["evidence_path"]).is_file()

        # An empty commit has the same Git tree but is a different immutable candidate.
        _git(checkout, "commit", "--allow-empty", "-m", "new candidate")
        second = check()
        assert second["status"] == "passed" and not second["reused"]
        assert second["candidate"] != candidate and second["receipt"] != first["receipt"]
        settings["verification_environment"] = "host-2"
        configure()
        third = check()
        assert third["status"] == "passed" and not third["reused"]
        assert third["candidate"] == second["candidate"] and third["receipt"] != second["receipt"]
        assert len(count.read_text().splitlines()) == 3

        (checkout / "source.txt").write_text("rejected\n")
        _git(checkout, "commit", "-am", "failing candidate")
        with ThreadPoolExecutor(2) as pool:
            pending = [pool.submit(simultaneous_check) for _ in range(2)]
            failed, same_failure = (call.result() for call in pending)
        assert failed == same_failure and failed["status"] == "failed"
        assert not failed["reused"] and failed["receipt"] is None and "退出码 1" in failed["reason"]
        assert Path(failed["evidence"]).is_file() and len(count.read_text().splitlines()) == 4
    assert ledger.get_task("change").state == TaskState.IN_PROGRESS
    assert _git(repo, "rev-parse", "autoloop/integration").stdout.strip() == candidate


def test_workspace_builder_running_receipt(workspace_reuse_builder_check, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from http.client import HTTPConnection
    from threading import Event

    from autoloop_engine.web_api import workspace_checks
    from test_web_api import WORKBENCH_HEADERS, request, running_server

    ledger, _, checkout, data, _, settings, configure, count = workspace_reuse_builder_check
    (checkout / "source.txt").write_text("rejected\n")
    _git(checkout, "commit", "-am", "failing candidate")
    candidate = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    command_started = Event()
    release_command = Event()
    run_commands = workspace_checks._run_workspace_commands

    def slow_first_check(*args):
        command_started.set()
        assert release_command.wait(timeout=10)
        return run_commands(*args)

    monkeypatch.setattr(workspace_checks, "_BUILDER_CHECK_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(workspace_checks, "_run_workspace_commands", slow_first_check)
    with running_server(ledger, approver="host") as port:
        def check():
            status, body, _ = request(port, "/api/workspace/check", method="POST", payload=data)
            assert status == 200
            return body

        try:
            # Disconnect the initial caller with the command still held by the host.
            with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
                client.request("POST", "/api/workspace/check", json.dumps(data),
                               {"Content-Type": "application/json", **WORKBENCH_HEADERS})
                assert command_started.wait(timeout=3)
            with ThreadPoolExecutor(2) as pool:
                pending = [pool.submit(check) for _ in range(2)]
                running, other = (call.result(timeout=3) for call in pending)
            assert running == other == check()
            assert running["status"] == "running" and running["candidate"] == candidate
            assert running["check_id"] and running["receipt"] is None
            assert "autoloop_tasks(action=check)" in running["reason"] and "无需从 shell 重跑" in running["reason"]
            assert not count.exists()
        finally:
            release_command.set()

        monkeypatch.setattr(workspace_checks, "_BUILDER_CHECK_WAIT_SECONDS", 2)
        failed = check()
        assert failed == check()
        assert failed["status"] == "failed" and failed["candidate"] == candidate
        assert failed["check_id"] == running["check_id"] and "退出码 1" in failed["reason"]
        assert Path(failed["evidence"]).is_file()
        [executed_in] = count.read_text().splitlines()
        assert Path(executed_in).name == "candidate" and executed_in != str(checkout)
        assert not Path(executed_in).exists()

        _git(checkout, "commit", "--allow-empty", "-m", "new candidate")
        new_candidate = check()
        assert new_candidate["candidate"] != candidate

        entry = settings["workspace_checks"]["change"]
        entry["commands"][0].append("changed-argument")
        configure()
        new_command = check()

        settings["verification_environment"] = "host-2"
        configure()
        new_environment = check()
        assert new_environment["candidate"] == new_command["candidate"] == new_candidate["candidate"]
        results = (failed, new_candidate, new_command, new_environment)
        assert all(result["status"] == "failed" for result in results)
        assert len({result["check_id"] for result in results}) == len(results)
        assert len({result["evidence"] for result in results}) == len(results)
        assert len(count.read_text().splitlines()) == len(results)


def test_workspace_reuse_builder_check_rejects_unbound_or_unregistered(workspace_reuse_builder_check):
    from test_web_api import request, running_server

    ledger, repo, checkout, data, launch, settings, configure, count = workspace_reuse_builder_check
    other = checkout.parent / "other-worktree"
    _git(repo, "worktree", "add", "--detach", str(other))
    with running_server(ledger, approver="host") as port:
        def unavailable(reason, **changes):
            status, body, _ = request(port, "/api/workspace/check", method="POST", payload={**data, **changes})
            assert status == 200 and body["status"] == "unavailable" and reason in body["reason"]
            assert body["receipt"] is None and not body["reused"]

        unavailable("未绑定", thread="forged-thread")
        unavailable("未绑定", run="old-run")
        report(ledger, {"task": "change", **data, "worktree": str(other), "status": "running"})
        unavailable("不匹配", worktree=str(other))
        unavailable("不匹配", worktree=str(repo))
        unavailable("只接受", command=["/bin/true"])
        (checkout / "untracked").touch()
        unavailable("待提交改动")
        (checkout / "untracked").unlink()

        entry = settings["workspace_checks"]["change"]
        entry["spec_version"] = 2
        configure()
        unavailable("没有可由宿主执行的检查")
        entry["spec_version"] = 1
        entry["reuse_pass"] = False
        configure()
        unavailable("未启用")
        assert "autoloop_tasks(action=check)" not in poll(ledger)["jobs"][0]["request"]
        entry["reuse_pass"] = True
        settings.pop("verification_environment")
        configure()
        unavailable("缺少宿主验收环境版本")
    assert not count.exists()


@pytest.mark.parametrize("case", ["same-tree", "new-tree", "new-environment", "new-command",
                                  "missing-evidence", "residual-fails"])
def test_workspace_review_reuses_builder_pass(workspace_reuse_builder_check, monkeypatch, case):
    from autoloop_engine.merge.refinery import suite_identity, tree_sha
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder

    ledger, repo, checkout, data, launch, settings, configure, count = workspace_reuse_builder_check
    entry = settings["workspace_checks"]["change"]
    [command] = entry["commands"]
    criteria = [
        {"id": "registered", "method": "command", "argv": command, "operator": "exit_code", "expected": 0},
        {"id": "keep-follow-up", "method": "inspect", "target": "source.txt", "operator": "contains",
         "expected": "candidate" if case != "residual-fails" else "absent"},
    ]
    with ledger._write() as db:
        db.execute("UPDATE tasks SET acceptance_criteria_json=? WHERE id='change'", (json.dumps(criteria),))
    (checkout / "source.txt").write_text("candidate\n")
    _git(checkout, "commit", "-am", "builder candidate")
    candidate = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    builder = check_workspace_builder(ledger, data)
    assert builder["status"] == "passed" and builder["candidate"] == candidate and not builder["reused"]
    with closing(ledger._connect()) as db:
        [builder_row] = db.execute("SELECT * FROM verification_receipts").fetchall()
    assert builder_row["id"] == builder["receipt"]
    assert Path(builder_row["evidence_path"]).is_file()

    if case == "new-tree":
        (repo / "concurrent.txt").write_text("other integration change\n")
        _git(repo, "add", "concurrent.txt")
        _git(repo, "commit", "-m", "advance integration with a distinct tree")
        _git(repo, "update-ref", "refs/heads/autoloop/integration", "HEAD", launch["base"])
    if case == "new-environment":
        monkeypatch.setenv("PYTHONPATH", "fixture-review-environment")
    if case == "new-command":
        new_command = [*command, "review-argument"]
        entry["commands"] = [new_command]
        criteria[0]["argv"] = new_command
        configure()
        with ledger._write() as db:
            db.execute("UPDATE tasks SET acceptance_criteria_json=? WHERE id='change'", (json.dumps(criteria),))
    if case == "missing-evidence":
        Path(builder_row["evidence_path"]).unlink()

    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    callback = {"task": "change", **data, "status": "review", "delivery": {
        "worktree": str(checkout), "message": {"id": "answer", "preview": "候选已提交"},
    }}
    assert report(ledger, callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])

    reused = case in ("same-tree", "residual-fails")
    invocations = [Path(line).name for line in count.read_text().splitlines()]
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
        job = json.loads(row["policy_override_json"])["workspace_run"]
        assert invocations == (["candidate"] if reused else ["candidate", "review"]), job["reason"]
        if case == "residual-fails":
            assert job["status"] == "failed" and job["reason"].endswith("keep-follow-up"), job
            assert db.execute("SELECT count(*) FROM verification_receipts").fetchone()[0] == 1
            return
        assert row["state"] == "Done", job
        review = db.execute("SELECT * FROM evidences WHERE kind='independent_review' AND passed=1").fetchone()
        summary = json.loads(review["summary"])
        full_receipt = db.execute("SELECT * FROM verification_receipts WHERE id=?", (summary["receipt"],)).fetchone()
        refinery = db.execute("SELECT summary FROM evidences WHERE kind='refinery' AND passed=1").fetchone()

    integrated = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
    integrated_tree = tree_sha(repo, integrated)
    assert (integrated_tree == builder_row["git_tree_sha"]) == (case != "new-tree")
    assert full_receipt["git_tree_sha"] == integrated_tree == summary["tree"]
    assert full_receipt["id"] != builder["receipt"]
    assert json.loads(refinery["summary"])["reused_receipt_id"] == full_receipt["id"]
    assert summary.get("builder_receipt_id") == (builder["receipt"] if reused else None)
    review_log = Path(full_receipt["evidence_path"]).read_text()
    assert (f"builder_receipt_id {builder['receipt']}" in review_log) == reused
    residual, structural = [json.loads(line) for line in review_log.splitlines() if line.startswith("[")][-2:]
    assert "--assert" in residual
    assert structural[1:] == ["merge-base", "--is-ancestor", candidate, "HEAD"]
    assert full_receipt["suite_name"] == suite_identity("refinery", [entry["commands"][0], residual, structural])


@pytest.fixture
def workspace_reconcile_infra(workspace_reuse_builder_check, monkeypatch):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels

    ledger, repo, checkout, data, launch, settings, _, count = workspace_reuse_builder_check
    [command] = settings["workspace_checks"]["change"]["commands"]
    criteria = [{"id": "original", "method": "command", "argv": command,
                 "operator": "exit_code", "expected": 0}]
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,'$.deliverable','code'),
                      acceptance_criteria_json=? WHERE id='change'""", (json.dumps(criteria),))
    (checkout / "source.txt").write_text("candidate\n")
    _git(checkout, "commit", "-am", "original candidate")
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    callback = {"task": "change", **data, "status": "review", "delivery": {
        "worktree": str(checkout), "message": {"id": "answer", "preview": "候选已提交"},
    }}

    def saved():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
        policy = json.loads(row["policy_override_json"])
        return row, policy, policy["workspace_run"]

    return ViewModels(ledger), repo, checkout, data, launch, count, head, callback, saved


def test_workspace_reconcile_infra_rechecks_original_checkout_timeout(workspace_reconcile_infra, monkeypatch):
    from subprocess import TimeoutExpired

    from autoloop_engine.merge import worktree
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import public_key
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder

    views, repo, checkout, data, launch, count, head, callback, saved = workspace_reconcile_infra
    ledger = views.ledger
    builder = check_workspace_builder(ledger, data)
    assert (builder["status"], builder["candidate"]) == ("passed", head)
    assert report(ledger, callback)["status"] == "checking"
    real_materialize = worktree._materialize
    checkouts = []

    def checkout_timeout(path, commit, workers):
        checkouts.append((workers, commit))
        if len(checkouts) <= 2:
            raise TimeoutExpired(("git", "reset", commit), worktree.DETACHED_CHECKOUT_TIMEOUT)
        return real_materialize(path, commit, workers)

    monkeypatch.setattr(worktree.os, "cpu_count", lambda: 32)
    monkeypatch.setattr(worktree, "_materialize", checkout_timeout)
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])
    row, policy, job = saved()
    assert job["status"] == "checking"
    retry = job["review_retry"]
    assert "独立验收工作树检出超时" in retry["reason"]
    assert retry["head"] == head and retry["spec_version"] == row["spec_version"] == 1
    assert (job["thread"], job["run"], job["key"]) == (data["thread"], data["run"], "attempt")
    assert job["pending_delivery"]["message"] == callback["delivery"]["message"]
    failed_log = Path(retry["evidence"])
    assert "timed out" in failed_log.read_text()
    assert "first_delivery" not in policy and not policy.get("workspace_reworks")
    assert poll(ledger) == {"jobs": []}
    assert checkouts[:2] == [(("-c", "checkout.workers=8"), launch["base"])] * 2
    assert worktree.DETACHED_CHECKOUT_TIMEOUT > 60
    assert _git(repo, "config", "--local", "--get", "checkout.workers", check=False).returncode == 1

    _git(repo, "config", "--local", "checkout.workers", "2")
    (checkout / "source.txt").write_text("rejected\n")
    _git(checkout, "commit", "-am", "later unrelated change")
    due = datetime.fromisoformat(retry["next_at"])
    monkeypatch.setattr(ledger, "_clock", lambda: due)
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])
    _, _, retained = saved()
    assert retained["status"] == "review" and retained["head"] == head
    retry = workspace_runs.recheck(views, public_key(PROJECT), public_key("change"), "retry")
    assert retry["status"] == "checking" and retry["run"] == data["run"]
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])
    row, policy, job = saved()
    assert row["state"] == "Done" and job["head"] == head and job["failure_kind"] is None
    assert policy["first_delivery"]["head"] == head and not policy.get("execution_history")
    assert job["last_review_retry"]["evidence"] == str(failed_log)
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"
    assert len(count.read_text().splitlines()) == 1
    assert f"builder_receipt_id {builder['receipt']}" in Path(job["evidence"]).read_text()
    assert checkouts[2:] and all(not workers for workers, _ in checkouts[2:])
    assert _git(repo, "config", "--local", "--get", "checkout.workers").stdout.strip() == "2"


def test_workspace_review_removes_checkout_if_creation_raises(workspace_reconcile_infra, monkeypatch):
    from autoloop_engine.merge.worktree import WorktreeManager
    from autoloop_engine.web_api import workspace_runs

    views, repo, _, data, _, _, _, callback, saved = workspace_reconcile_infra
    assert report(views.ledger, callback)["status"] == "checking"
    create_review = WorktreeManager.create_review

    def fail_after_registration(manager, path, baseline):
        create_review(manager, path, baseline)
        raise OSError("synthetic failure after review checkout registration")

    monkeypatch.setattr(WorktreeManager, "create_review", fail_after_registration)
    workspace_runs._reconcile_delivery(views.ledger, "change", data["thread"])
    _, _, job = saved()
    [log] = (views.ledger.path.parent / "workspace-reviews").glob("*/checks.log")
    assert job["status"] == "review"
    assert Path(job["evidence"]) == log
    assert "synthetic failure after review checkout registration" in log.read_text()
    assert not log.with_name("review").exists()
    assert f"worktree {log.with_name('review')}" not in _git(repo, "worktree", "list", "--porcelain").stdout


def test_workspace_reconcile_infra_does_not_pin_unbound_worktree(workspace_reconcile_infra):
    from autoloop_engine.web_api import workspace_runs

    views, repo, checkout, data, _, count, head, callback, saved = workspace_reconcile_infra
    other = checkout.with_name("other-run")
    _git(repo, "worktree", "add", "--detach", str(other), head)
    callback["delivery"].update(worktree=str(other), head=head)
    assert report(views.ledger, callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(views.ledger, "change", data["thread"])
    _, _, job = saved()
    assert job["status"] == "review" and "绑定的任务工作树不匹配" in job["reason"]
    assert not any(field in job for field in ("head", "worktree", "candidate_spec_version"))
    assert not count.exists()


@pytest.mark.parametrize("probe_failure", ["退出码 23", "超时（15 秒）", "未启动"])
def test_browser_probe_recheck_keeps_original_candidate(workspace_reconcile_infra, monkeypatch, probe_failure):
    import subprocess
    import sys

    from autoloop_engine.web_api import verification_profiles, workspace_runs
    from autoloop_engine.web_api.viewmodels import public_key
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    views, repo, _, data, _, _, head, callback, saved = workspace_reconcile_infra
    ledger = views.ledger
    calls = ledger.path.with_name("browser-calls")
    probe = [sys.executable, "-c", "pass"]
    command = [sys.executable, "-c", "import os, sys; from pathlib import Path; "
               "Path(sys.argv[1]).touch(); Path(os.environ['AUTOLOOP_JUNIT']).write_text("
               "'<testsuite><testcase name=\"overview\"/></testsuite>')", str(calls)]
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json, '$.deliverable', 'browser', "
                   "'$.intent', 'change_behavior') "
                   "WHERE id='change'")
    register_contracts(ledger, PROJECT, {
        "workspace_checks": {"change": {"spec_version": 1, "verification_profile": "desktop"}},
        "verification_profiles": {"desktop": {"channel": "browser", "revision": "1", "scenarios": ["overview"],
                                                "probe": probe, "command": command}},
    })
    run = verification_profiles.run_host_check

    def blocked(argv, **kwargs):
        assert argv == probe
        if probe_failure.startswith("超时"):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if probe_failure == "未启动":
            raise FileNotFoundError(2, "probe missing")
        return subprocess.CompletedProcess(argv, 23)

    monkeypatch.setattr(verification_profiles, "run_host_check", blocked)
    assert report(ledger, callback)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])
    _, prior, job = saved()
    assert job["status"] == "review" and job["failure_kind"] == "environment"
    assert f"环境探针{probe_failure}" in job["reason"] and "业务场景未执行" in job["reason"]
    assert f"环境探针{probe_failure}" in Path(job["evidence"]).read_text()
    assert not calls.exists() and "first_delivery" not in prior and not prior.get("workspace_reworks")

    # Exercise the reservation's write boundary with real SQLite contention.
    connect = ledger._connect
    with closing(connect()) as locker:
        locker.execute("BEGIN IMMEDIATE")

        def connect_without_wait():
            db = connect()
            db.execute("PRAGMA busy_timeout=0")
            return db

        monkeypatch.setattr(ledger, "_connect", connect_without_wait)
        monkeypatch.setattr(workspace_runs, "sleep", lambda delay: None)
        unavailable = workspace_runs.recheck(views, public_key(PROJECT), public_key("change"), "recover")
        assert unavailable["status"] == "unavailable" and "尚未排队" in unavailable["reason"]
        assert saved()[1] == prior
        locker.execute("ROLLBACK")
    queued = workspace_runs.recheck(views, public_key(PROJECT), public_key("change"), "recover")
    assert queued["status"] == "checking" and queued["run"] == job["run"]
    assert workspace_runs.recheck(views, public_key(PROJECT), public_key("change"), "recover")["status"] == "checking"
    monkeypatch.setattr(verification_profiles, "run_host_check", run)
    workspace_runs._reconcile_delivery(ledger, "change", data["thread"])
    row, policy, final = saved()
    assert row["state"] == "Done" and calls.exists()
    assert (final["head"], final["thread"], final["run"]) == (head, job["thread"], job["run"])
    assert final["rechecks"][0]["evidence"] == job["evidence"] and len(final["rechecks"]) == 1
    assert final["outcome"]["scenarios"] == [{"id": "overview", "status": "passed", "actual": ""}]
    assert policy["first_delivery"]["head"] == head
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"


@pytest.mark.parametrize("changed", [None, "spec", "run", "key"])
def test_workspace_reconcile_infra_retries_only_publication(workspace_reconcile_infra, monkeypatch, changed):
    import sqlite3

    from autoloop_engine.web_api import workspace_runs

    views, _, _, data, _, count, head, callback, saved = workspace_reconcile_infra
    ledger = views.ledger
    assert report(ledger, callback)["status"] == "checking"
    real_connect = ledger._connect
    publish = workspace_runs._publish_delivery
    computed = []
    delays = []

    def connect_without_wait():
        db = real_connect()
        db.execute("PRAGMA busy_timeout=0")
        return db

    with closing(real_connect()) as locker:
        def lock_first_publication(ledger, row, job, result, baseline):
            computed.append(result)
            if len(computed) == 1:
                locker.execute("BEGIN IMMEDIATE")
            return publish(ledger, row, job, result, baseline)

        def release_lock(delay):
            delays.append(delay)
            locker.execute("ROLLBACK")
            if changed == "spec":
                locker.execute("UPDATE tasks SET spec_version=spec_version+1 WHERE id='change'")
            elif changed:
                locker.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json, ?, 'new') "
                               "WHERE id='change'", ("$.workspace_run." + changed,))

        monkeypatch.setattr(ledger, "_connect", connect_without_wait)
        monkeypatch.setattr(workspace_runs, "_publish_delivery", lock_first_publication)
        monkeypatch.setattr(workspace_runs, "sleep", release_lock)
        workspace_runs._reconcile_delivery(ledger, "change", data["thread"])

    assert len(delays) == 1 and len(computed) == 2 and computed[0] is computed[1]
    assert len(count.read_text().splitlines()) == 1
    row, policy, job = saved()
    if changed:
        assert job["status"] == "checking" and "pending_delivery" in job
        assert "head" not in job and "first_delivery" not in policy
        if changed == "spec":
            assert row["spec_version"] == 2
        else:
            assert job[changed] == "new"
    else:
        assert row["state"] == "Done" and job["status"] == "done" and job["head"] == head
        assert job["message"] == callback["delivery"]["message"]
        assert "pending_delivery" not in job and policy["first_delivery"]["head"] == head


@pytest.fixture
def workspace_early_handoff(workspace_reuse_builder_check, monkeypatch):
    from autoloop_engine.web_api import workspace_runs

    ledger, repo, checkout, data, _, _, _, count = workspace_reuse_builder_check
    criteria = [{"id": "original-assertion", "method": "inspect", "target": "source.txt",
                 "operator": "contains", "expected": "candidate"}]
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET acceptance_criteria_json=?, policy_override_json=json_set(
                      policy_override_json,'$.deliverable','code','$.availability_target',json(?)) WHERE id='change'""",
                   (json.dumps(criteria), json.dumps(target)))
    (checkout / "source.txt").write_text("candidate\n")
    _git(checkout, "commit", "-am", "builder candidate")
    candidate = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    return ledger, repo, checkout, data, count, candidate, scheduled, target


def test_workspace_early_handoff_pins_candidate_and_resumes_host_check(workspace_early_handoff):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from autoloop_engine.planner.target_availability import availability, record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder
    from test_web_api import request, running_server

    ledger, repo, checkout, data, count, candidate, scheduled, target = workspace_early_handoff
    builder = check_workspace_builder(ledger, data)
    assert builder["status"] == "passed" and builder["candidate"] == candidate
    payload = {**data, "summary": "已提交候选，宿主定向检查通过"}
    callback = {"task": "change", **data, "status": "review", "delivery": {
        "worktree": str(checkout), "message": {"id": "late-answer", "preview": "迟到的交付答复"},
    }}
    checking = {"status": "checking", "accepted": True, "candidate": candidate}
    with running_server(ledger, approver="host") as port:
        barrier = Barrier(2)

        def handoff(**changes):
            status, body, _ = request(port, "/api/workspace/handoff", method="POST", payload={**payload, **changes})
            assert status == 200
            return body

        def simultaneous_handoff():
            barrier.wait(timeout=2)
            return handoff()

        with ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(simultaneous_handoff) for _ in range(2)]
            assert [call.result() for call in calls] == [checking, checking]
        assert scheduled == [(ledger, "change", data["thread"])]
        assert report(ledger, callback) == {"status": "checking"}
        (checkout / "source.txt").write_text("later committed version\n")
        _git(checkout, "commit", "-am", "later commit")
        later = _git(checkout, "rev-parse", "HEAD").stdout.strip()
        (checkout / "source.txt").write_text("later uncommitted edit\n")
        assert handoff(summary="后续摘要") == checking
        assert len(scheduled) == 1

        # A fresh host recovers the already persisted request from its normal poll.
        restarted = Ledger(ledger.path)
        assert poll(restarted) == {"jobs": []}
        assert scheduled[-1] == (restarted, "change", data["thread"])
        workspace_runs._reconcile_delivery(*scheduled[-1])
        assert handoff() == {**checking, "status": "done"}
        assert report(ledger, callback) == {"status": "done"}
        assert poll(restarted) == {"jobs": []} and len(scheduled) == 2

        with ledger._write() as db:
            row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
            policy = json.loads(row["policy_override_json"])
            job = policy["workspace_run"]
            assert job["head"] == job["handoff"]["candidate"] == candidate
            assert job["handoff"]["summary"] == payload["summary"] and job["handoff"]["receipt"] == builder["receipt"]
            assert not job.get("message") and not job.get("pending_delivery")
            assert availability(db, row, policy)["status"] == "waiting_for_availability"
            recorded = record_availability(ledger, db, row, target=target, spec_version=1, commit=candidate,
                                           evidence="fixture-target-readback", available_at=ledger._clock().isoformat())
            [review] = db.execute("SELECT summary,artifact_path FROM evidences WHERE kind='independent_review'").fetchall()
            assert json.loads(review["summary"])["builder_receipt_id"] == builder["receipt"]
            assert "original-assertion" in Path(review["artifact_path"]).read_text()
        assert handoff() == {**checking, "status": "done"}
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id='change'").fetchone()
            assert availability(db, row, json.loads(row["policy_override_json"])) == recorded

    assert [Path(line).name for line in count.read_text().splitlines()] == ["candidate"]
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"
    assert _git(checkout, "rev-parse", "HEAD").stdout.strip() == later
    assert _git(checkout, "diff", "--cached", "--name-only").stdout == ""
    assert (checkout / "source.txt").read_text() == "later uncommitted edit\n"


def test_workspace_early_handoff_rejects_ineligible_candidates_and_keeps_completion(workspace_early_handoff, monkeypatch):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder
    from test_web_api import request, running_server

    ledger, repo, checkout, data, count, candidate, scheduled, _ = workspace_early_handoff
    payload = {**data, "summary": "本次候选已提交"}
    with running_server(ledger, approver="host") as port:
        def unavailable(reason, **changes):
            status, body, _ = request(port, "/api/workspace/handoff", method="POST", payload={**payload, **changes})
            assert status == 200 and body["status"] == "unavailable" and reason in body["reason"]
            assert not scheduled and ledger.get_task("change").state == TaskState.IN_PROGRESS

        unavailable("缺少有效")
        unavailable("未绑定", run="old-run")
        unavailable("不匹配", worktree=str(repo))
        unavailable("summary", summary=" ")
        assert not count.exists()
        builder = check_workspace_builder(ledger, data)
        assert builder["status"] == "passed" and builder["candidate"] == candidate
        (checkout / "untracked").touch()
        unavailable("待提交改动")
        (checkout / "untracked").unlink()
        with monkeypatch.context() as env:
            env.setenv("PYTHONPATH", "different-host-environment")
            unavailable("缺少有效")
        with ledger._write() as db:
            db.execute("UPDATE tasks SET spec_version=2 WHERE id='change'")
        unavailable("执行纪元或任务规格已过期")
        with ledger._write() as db:
            db.execute("""UPDATE tasks SET spec_version=1,
                          policy_override_json=json_set(policy_override_json,'$.deliverable','file') WHERE id='change'""")
        unavailable("代码实现")
        with ledger._write() as db:
            db.execute("""UPDATE tasks SET policy_override_json=json_set(
                          policy_override_json,'$.deliverable','code') WHERE id='change'""")

        callback = {"task": "change", **data, "status": "review", "delivery": {
            "worktree": str(checkout), "message": {"id": "legacy-answer", "preview": "正常回合交回"},
        }}
        assert report(ledger, callback) == {"status": "checking"}
        status, body, _ = request(port, "/api/workspace/handoff", method="POST", payload=payload)
        assert status == 200 and body["status"] == "unavailable"
        assert scheduled == [(ledger, "change", data["thread"])]
        workspace_runs._reconcile_delivery(*scheduled[0])
        with closing(ledger._connect()) as db:
            [policy] = db.execute("SELECT policy_override_json FROM tasks WHERE id='change'").fetchone()
            job = json.loads(policy)["workspace_run"]
            assert job["status"] == "done" and job["message"]["id"] == "legacy-answer" and "handoff" not in job


def test_workspace_builder_handoff_keeps_cross_project_clock_on_resume(isolated):
    from autoloop_engine.daemon.execution_mode import workspace_request
    from autoloop_engine.models import ProjectBot
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    original = datetime(2026, 1, 1, tzinfo=UTC)
    now = [original]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    ledger.create_project(ProjectBot("workbench", "workbench", "Workbench", "synthetic",
                                     str(repo), "main", "autoloop/integration"))
    views = ViewModels(ledger)
    [first] = create_cards(views, PROJECT, {"cards": [{"key": "engine", "title": "原需求"}]}, "host")["cards"]
    now[0] += timedelta(minutes=3)
    [late] = create_cards(views, "workbench", {"cards": [{"key": "t3", "title": "后建子卡"}]}, "host")["cards"]
    with ledger._write() as db:
        batch = db.execute("SELECT json_extract(policy_override_json,'$.delivery_batch') FROM tasks WHERE id=?",
                           (first["task_key"],)).fetchone()[0]
        task = db.execute("SELECT * FROM tasks WHERE id=?", (late["task_key"],)).fetchone()
        initial = workspace_request(task, "workbench", "initial", {})
        db.execute("""UPDATE tasks SET state='Ready',policy_override_json=json_set(policy_override_json,
                      '$.delivery_batch',?,'$.workspace_run',json(?)) WHERE id=?""",
                   (batch, json.dumps(initial), task["id"]))
    [launch] = poll(ledger)["jobs"]
    deadline = launch["delivery_deadline_at"]
    assert datetime.fromisoformat(deadline) == original + timedelta(minutes=10)

    now[0] = original + timedelta(minutes=11)
    resume = workspace_request(task, "workbench", "repair-initial", {})
    resume.update(thread=launch["thread"], base=launch["base"], repair_head=launch["base"],
                  resume_worktree=str(state / "original-worktree"))
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='Ready',updated_at=?,policy_override_json=json_set(policy_override_json,
                      '$.workspace_run',json(?)) WHERE id=?""", (now[0].isoformat(), json.dumps(resume), task["id"]))
    [continued] = poll(ledger)["jobs"]
    assert continued["status"] == "starting" and continued["thread"] == launch["thread"]
    assert continued["attempt"] != launch["attempt"] and continued["resume_worktree"] == resume["resume_worktree"]
    assert continued["delivery_deadline_at"] == deadline and deadline in continued["request"]


@pytest.fixture
def budget_tail_card(isolated):
    state, _ = isolated
    original = datetime(2026, 1, 1, tzinfo=UTC)
    now = [original + timedelta(minutes=8)]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    ledger.create_task("tail", PROJECT, "核对原任务")
    policy = {
        "first_submitted_at": original.isoformat(),
        "start_request": {"key": "original-attempt", "authorized_at": now[0].isoformat()},
        "deliverable": "text",
        "workspace_run": {
            "thread": "original-thread", "run": "original-run", "key": "original-attempt",
            "status": "running", "phase": "running",
            "profile": {"provider": "codex", "model": "fixture", "effort": "high"},
        },
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id='tail'", (json.dumps(policy),))
    return ledger, original, now


@pytest.mark.parametrize("phase,status,stage,hint,action", [
    ("model", "running", "model", "模型正在生成", "继续原会话"),
    ("tool", "running", "tool", "工具调用尚未结束", "等待原工具回执"),
    ("waiting", "waiting", "external", "等待外部输入", "等待原会话的输入或授权"),
    ("running", "running", "unknown", "等待阶段未知", "核对原会话和运行回执"),
    (None, "running", "unknown", "等待阶段未知", "核对原会话和运行回执"),
])
def test_budget_tail_uses_bound_t3_phase_report(budget_tail_card, phase, status, stage, hint, action):
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, now = budget_tail_card
    receipt = {"task": "tail", "thread": "original-thread", "run": "original-run",
               "status": status, "phase": phase}
    assert report(ledger, receipt)["status"] == status
    assert report(ledger, {**receipt, "run": "previous-run", "phase": "old"})["status"] == status

    [job] = poll(ledger)["jobs"]
    views = ViewModels(ledger)
    detail = views.task_detail(public_key("tail"))
    diagnosis = detail["delivery"]["budget_tail"]
    assert diagnosis["stage"] == stage
    assert hint in detail["execution"]["issue"] and action in detail["execution"]["issue"]
    assert (job["thread"], job["run"], job["attempt"]) == ("original-thread", "original-run", "original-attempt")

    now[0] += timedelta(seconds=30)
    assert report(ledger, receipt)["status"] == status
    assert poll(ledger)["jobs"] == [job]
    repeat = views.task_detail(public_key("tail"))
    assert repeat["delivery"]["budget_tail"] == diagnosis
    assert repeat["version"] == detail["version"]
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
        assert json.loads(db.execute("SELECT policy_override_json FROM tasks").fetchone()[0])["budget_tail"] == diagnosis


def test_budget_tail_keeps_original_panel_clock_and_dispatches_after_timeout(budget_tail_card, monkeypatch):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, original, now = budget_tail_card
    ledger.create_task("draft", PROJECT, "原始需求")
    ledger.create_task("request", PROJECT, "当前计划")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET source_type='panel_requirement' WHERE id='draft'")
        db.execute("""UPDATE tasks SET source_type='panel_intake',parent_task_id='draft',
                      description=? WHERE id='request'""", (json.dumps({"first_submitted_at": original.isoformat()}),))
        db.execute("""UPDATE tasks SET source_type='panel_intake',source_ref='draft',state='Ready',
                      policy_override_json=json_set(policy_override_json,
                          '$.first_submitted_at', ?, '$.workspace_run.status','queued',
                          '$.workspace_run.phase',null,'$.workspace_run.run',null)
                      WHERE id='tail'""", (now[0].isoformat(),))
        db.execute("UPDATE projects SET paused=1 WHERE id=?", (PROJECT,))
    view = ViewModels(ledger)

    now[0] = original + timedelta(seconds=479)
    assert poll(ledger)["jobs"] == []
    assert "budget_tail" not in view.task_detail(public_key("tail"))["delivery"]
    now[0] += timedelta(seconds=1)
    assert poll(ledger)["jobs"] == []
    tail = view.task_detail(public_key("tail"))["delivery"]
    assert tail["elapsed_seconds"] == 480 and tail["budget_tail"]["stage"] == "queue"
    now[0] = original + timedelta(seconds=600)
    assert view.task_detail(public_key("tail"))["delivery"]["over_budget"] is False
    now[0] += timedelta(seconds=1)
    assert poll(ledger)["jobs"] == []
    late = view.task_detail(public_key("tail"))["delivery"]
    assert late["elapsed_seconds"] == 601 and late["over_budget"] and late["budget_tail"]["over_budget"]
    assert "已超过十分钟" in late["budget_tail"]["message"]

    with ledger._write() as db:
        db.execute("UPDATE projects SET paused=0 WHERE id=?", (PROJECT,))
    [job] = poll(ledger)["jobs"]
    assert job["status"] == "starting" and job["thread"] == "original-thread"
    assert job["attempt"] == "original-attempt"

    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    completed = {
        "task": "tail", "thread": job["thread"], "run": "completed-run", "attempt": job["attempt"],
        "status": "review", "delivery": {"message": {"id": "answer", "preview": "原任务已完成"}},
    }
    assert report(ledger, completed)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "tail", job["thread"])
    assert poll(ledger)["jobs"] == []
    closed = view.task_detail(public_key("tail"))
    assert closed["execution"]["status"] == "done"
    assert closed["delivery"]["budget_tail"] == late["budget_tail"]
    assert late["budget_tail"]["message"] not in (closed["execution"].get("issue") or "")


def test_budget_tail_preserves_failure_reason_and_recovery_action(budget_tail_card):
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, now = budget_tail_card
    assert poll(ledger)["jobs"][0]["run"] == "original-run"
    now[0] += timedelta(minutes=3)
    failed = {"task": "tail", "thread": "original-thread", "run": "original-run",
              "status": "failed", "reason": "宿主返回原始失败原因：原会话连接已关闭"}
    assert report(ledger, failed)["status"] == "failed"
    assert report(ledger, {**failed, "reason": "迟到的通用理由"})["status"] == "failed"
    assert poll(ledger)["jobs"] == []
    view = ViewModels(ledger).task_detail(public_key("tail"))
    assert view["execution"]["issue"].splitlines()[0] == failed["reason"]
    assert view["execution"]["next_action"] == "resume"
    assert "从原任务的恢复入口继续" in view["execution"]["issue"]
    assert view["delivery"]["budget_tail"]["reason"] == failed["reason"]
    assert view["delivery"]["over_budget"]


def test_budget_tail_skips_tasks_with_a_candidate(budget_tail_card):
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, _ = budget_tail_card
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,
                      '$.workspace_run.base', 'base', '$.workspace_run.head', 'candidate',
                      '$.workspace_run.phase', 'model')
                      WHERE id='tail'""")
    assert poll(ledger)["jobs"][0]["run"] == "original-run"
    assert "budget_tail" not in ViewModels(ledger).task_detail(public_key("tail"))["delivery"]


def test_budget_tail_follows_progress_on_the_same_attempt(budget_tail_card):
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, _ = budget_tail_card
    receipt = {"task": "tail", "thread": "original-thread", "run": "original-run",
               "attempt": "original-attempt", "status": "running"}
    view = ViewModels(ledger)
    key = public_key("tail")
    assert report(ledger, {**receipt, "phase": "model"})["status"] == "running"
    [model_job] = poll(ledger)["jobs"]
    assert view.task_detail(key)["delivery"]["budget_tail"]["stage"] == "model"
    assert report(ledger, {**receipt, "phase": "tool"})["status"] == "running"
    [tool_job] = poll(ledger)["jobs"]
    assert tool_job == {**model_job, "phase": "tool"}
    assert view.task_detail(key)["delivery"]["budget_tail"]["stage"] == "tool"


@pytest.fixture
def delivery_cohort(isolated):  # noqa: F811
    state, _ = isolated
    original = datetime(2026, 1, 1, tzinfo=UTC)
    now = [original + timedelta(minutes=8)]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    ledger.create_task("engine", PROJECT, "Engine 交付")
    ledger.create_task("tail", PROJECT, "T3 交付")
    policy = {
        "chat_signature": "engine",
        "delivery_batch": "original-request",
        "first_submitted_at": original.isoformat(),
        "workspace_run": {"status": "done", "thread": "engine-thread", "profile": {}, "reason": "Engine 已交付"},
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done',policy_override_json=? WHERE id='engine'", (json.dumps(policy),))
        # The completion trigger stamps the state transition with wall time.
        db.execute("UPDATE tasks SET completed_at=? WHERE id='engine'", ((original + timedelta(minutes=7)).isoformat(),))
        db.execute("""UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id='tail'""", (json.dumps({
            **policy,
            "chat_signature": "tail",
            "workspace_run": {
                "status": "running", "thread": "original-thread", "run": "original-run", "profile": {},
            },
        }),))
    return ledger, original, now


def test_delivery_cohort_validates_explicit_query(delivery_cohort):
    from test_web_api import request, running_server

    ledger, original, _ = delivery_cohort
    baseline = ledger.path.parent / "delivery-cohort-since"
    path = "/api/overview"
    with running_server(ledger) as port:
        status, default, _ = request(port, path)
        assert status == 200
        assert default["delivery_score"]["total"] == 1
        assert "cohort" not in default["delivery_score"]
        for cohort in (1, 2):
            assert request(port, f"{path}?delivery_cohort={cohort}")[0] == 400
        for unusable_baseline in ("\n", "invalid"):
            baseline.write_text(unusable_baseline)
            assert request(port, f"{path}?delivery_cohort=2")[0] == 400

        baseline.write_text(original.isoformat())
        for query in (
            "delivery_cohort", "delivery_cohort=", "delivery_cohort=0", "delivery_cohort=000",
            "delivery_cohort=-1", "delivery_cohort=+1", "delivery_cohort=%2B1",
            "delivery_cohort=1.0", "delivery_cohort=1e2", "delivery_cohort=2%20",
            "delivery_cohort=%EF%BC%91", "delivery_cohort=2&delivery_cohort=2",
            "delivery_cohort=2&%64elivery_cohort=", "delivery_cohort=1,2",
        ):
            assert request(port, f"{path}?{query}")[0] == 400, query

        status, response, _ = request(port, f"{path}?delivery_cohort=00%31")
        assert status == 200
        assert response["delivery_score"]["cohort"] == 1


def test_delivery_cohort_cause_uses_only_undelivered_members(delivery_cohort):
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, _ = delivery_cohort
    view = ViewModels(ledger)
    score = view.overview()["delivery_score"]
    assert score["total"] == score["pending"] == 1
    assert score["delivered"] == score["over_budget"] == 0
    assert score["pending_reasons"] == {"running": 1}
    assert score["over_budget_reasons"] == {}
    engine = view.task_detail(public_key("engine"))
    assert engine["execution"]["status"] == "done"
    assert engine["execution"]["issue"].splitlines() == ["Engine 已交付", "原需求还有子任务正在执行。"]


def test_delivery_cohort_cause_retains_timeout_after_merge(delivery_cohort, isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, original, now = delivery_cohort
    state, repo = isolated
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = state / "cohort-candidate"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    (tree / "source.txt").write_text("cohort delivered\n")
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,
                      '$.deliverable','code','$.workspace_run.base',?) WHERE id='tail'""", (base,))
    now[0] = original + timedelta(seconds=601)
    receipt = {"task": "tail", "thread": "original-thread", "run": "original-run"}
    assert report(ledger, {**receipt, "status": "running", "phase": "tool"})["status"] == "running"
    view = ViewModels(ledger)
    before = view.overview()["delivery_score"]
    assert before["over_budget"] == before["pending"] == 1
    assert before["pending_reasons"] == {"running": 1}
    assert before["over_budget_reasons"] == {"tool": 1}
    diagnosis = view.task_detail(public_key("tail"))["delivery"]["budget_tail"]

    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    now[0] += timedelta(seconds=15)
    delivery = {"worktree": str(tree), "message": {"id": "answer", "preview": "已交付改动"}}
    assert report(ledger, {**receipt, "status": "review", "delivery": delivery})["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "tail", receipt["thread"])
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "cohort delivered\n"
    assert view.task_detail(public_key("tail"))["delivery"]["budget_tail"] == diagnosis
    after = view.overview()["delivery_score"]
    assert after["total"] == after["delivered"] == after["over_budget"] == 1
    assert after["pending"] == after["first_on_time"] == 0
    assert after["pending_reasons"] == {}
    assert after["over_budget_reasons"] == {"tool": 1}


def test_delivery_cohort_cause_unknown_for_history_without_evidence(delivery_cohort):
    from autoloop_engine.web_api.viewmodels import ViewModels

    ledger, original, now = delivery_cohort
    now[0] = original + timedelta(minutes=11)
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='Done',completed_at=?,
                      policy_override_json=json_set(policy_override_json,'$.workspace_run.status','done')
                      WHERE id='tail'""", (now[0].isoformat(),))
        db.execute("""UPDATE tasks SET completed_at=?,
                      policy_override_json=json_set(policy_override_json,'$.budget_tail.stage','queue',
                          '$.budget_tail.observed_at',?) WHERE id='engine'""",
                   ((original + timedelta(minutes=9)).isoformat(), (original + timedelta(minutes=8)).isoformat()))
    score = ViewModels(ledger).overview()["delivery_score"]
    assert score["total"] == score["delivered"] == score["over_budget"] == 1
    assert score["pending_reasons"] == {}
    assert score["over_budget_reasons"] == {"unknown": 1}


@pytest.mark.parametrize("reverse", [False, True], ids=["engine-first", "t3-first"])
@pytest.mark.parametrize("integration_offset,tail_stage,expected", [
    (12, "model", "model"),
    (0, "model", "availability"),
    (12, None, "unknown"),
    (None, None, "unknown"),
])
def test_delivery_cohort_cause_at_original_deadline(reverse, integration_offset, tail_stage, expected):
    from autoloop_engine.planner.delivery_contract import _timeout_stage

    deadline = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=600)
    released = deadline + timedelta(seconds=25)
    members = [
        ({}, {"integrated_at": (deadline - timedelta(seconds=30)).isoformat()}, released),
        (
            {"budget_tail": {"stage": tail_stage, "over_budget": True}} if tail_stage else {},
            {"integrated_at": (deadline + timedelta(seconds=integration_offset)).isoformat()}
            if integration_offset is not None else {},
            released if integration_offset is not None else None,
        ),
        ({"budget_tail": {"stage": "queue"}}, None, deadline),
    ]
    if reverse:
        members.reverse()
    assert _timeout_stage(*zip(*members, strict=True), deadline) == expected


def _integrate_availability_card(ledger, repo, state, task, attempt, *, run=None):
    from autoloop_engine.web_api.workspace_runs import _reconcile_delivery

    base = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
    tree = state / attempt
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    (tree / "source.txt").write_text(attempt + "\n")
    run = attempt if run is None else run
    job = json.dumps({"thread": attempt, "run": run, "status": "running", "profile": {}, "base": base})
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='InProgress',policy_override_json=json_set(
                      policy_override_json,'$.workspace_run',json(?)) WHERE id=?""", (job, task))
    data = {"task": task, "thread": attempt, "run": run, "status": "review",
            "delivery": {"worktree": str(tree), "message": {"id": "answer", "preview": "候选已提交"}}}
    assert report(ledger, data)["status"] == "checking"
    _reconcile_delivery(ledger, task, attempt)
    assert report(ledger, data)["status"] == "done"
    return _git(tree, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("state,job,reason,note", [
    ("InProgress", {"status": "running", "run": "original-run"}, "running", "子任务正在执行"),
    ("Ready", {"status": "queued"}, "queued", "子任务正在排队"),
    ("InReview", {"status": "checking"}, "checking", "子任务正在验收"),
    ("Blocked", {"status": "failed", "next_action": "integration", "reason": "原候选集成失败"},
     "integration", "子任务需要复验集成结果"),
    ("InProgress", {"status": "running"}, "unconfirmed", "当前原因尚未确认"),
])
def test_delivery_cohort_current_wait_keeps_remaining_execution(delivery_cohort, isolated, monkeypatch,
                                                               state, job, reason, note):  # noqa: F811
    from autoloop_engine.planner.target_availability import PENDING_LABEL
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, _ = delivery_cohort
    state_dir, repo = isolated
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,
                      '$.deliverable','code','$.availability_target',json(?)) WHERE id='engine'""", (json.dumps(target),))
        db.execute("""UPDATE tasks SET state=?,policy_override_json=json_set(policy_override_json,
                      '$.workspace_run',json(?)) WHERE id='tail'""",
                   (state, json.dumps({"thread": "original-thread", "profile": {}, **job})))
    _integrate_availability_card(ledger, repo, state_dir, "engine", "engine-release")

    view = ViewModels(ledger)
    score = view.overview()["delivery_score"]
    assert score["total"] == score["pending"] == 1
    assert score["pending_reasons"] == {reason: 1}
    engine = view.task_detail(public_key("engine"))
    assert engine["state"] == "Done" and engine["execution"]["status"] == "review"
    assert engine["availability"]["status"] == "waiting_for_availability"
    assert engine["delivery"]["completed_at"] is None
    assert engine["execution"]["issue"].splitlines()[0] == PENDING_LABEL
    assert note in engine["execution"]["issue"].splitlines()[-1]
    tail = view.task_detail(public_key("tail"))
    assert tail["state"] == state and tail["execution"]["status"] == job["status"]
    assert tail["execution"]["next_action"] == job.get("next_action")
    if job.get("reason"):
        assert tail["execution"]["issue"].splitlines()[0] == job["reason"]


def test_delivery_cohort_current_wait_for_all_remaining_targets(delivery_cohort, isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    ledger, _, now = delivery_cohort
    state, repo = isolated
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,
                      '$.deliverable','code','$.availability_target',json(?)) WHERE id='tail'""", (json.dumps(target),))
    candidate = _integrate_availability_card(ledger, repo, state, "tail", "tail-release")

    view = ViewModels(ledger)
    assert view.overview()["delivery_score"]["pending_reasons"] == {"availability": 1}
    engine = view.task_detail(public_key("engine"))
    assert engine["execution"]["status"] == "done"
    assert engine["delivery"]["completed_at"] is None
    assert engine["execution"]["issue"].splitlines() == ["Engine 已交付", "原需求还有子任务等待发布或目标回读。"]

    with ledger._write() as db:
        tail = db.execute("SELECT * FROM tasks WHERE id='tail'").fetchone()
        record_availability(ledger, db, tail, target=target, spec_version=1, commit=candidate,
                            available_at=now[0].isoformat(), evidence="host-readback.json")
    assert view.overview()["delivery_score"]["pending_reasons"] == {}
    closed = view.task_detail(public_key("engine"))
    assert datetime.fromisoformat(closed["delivery"]["completed_at"]) == now[0]
    assert closed["execution"]["issue"] == "Engine 已交付"


@pytest.mark.parametrize("declare_target", [False, True], ids=["completed", "target-receipt"])
def test_delivery_cohort_clock_spans_projects(isolated, monkeypatch, declare_target):  # noqa: F811
    from autoloop_engine.models import ProjectBot
    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    original = datetime(2026, 1, 1, tzinfo=UTC)
    now = [original]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    ledger.create_project(ProjectBot("workbench", "workbench", "Workbench", "synthetic",
                                     str(repo), "main", "autoloop/integration"))
    views = ViewModels(ledger)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    [first] = create_cards(views, PROJECT, {"cards": [
        {"key": "engine", "title": "Engine 交付", "deliverable": "code"},
    ]}, "host")["cards"]
    now[0] = original + timedelta(seconds=191)
    [late] = create_cards(views, "workbench", {"cards": [
        {"key": "t3", "title": "T3 交付", "deliverable": "code",
         **({"availability_target": target} if declare_target else {})},
    ]}, "host")["cards"]
    first_id, late_id = first["task_key"], late["task_key"]
    # Match the explicit batch already recorded on historically split requests.
    attempt = {"thread": "late-attempt", "run": "late-attempt"}
    with ledger._write() as db:
        batch = db.execute("SELECT json_extract(policy_override_json,'$.delivery_batch') FROM tasks WHERE id=?",
                           (first_id,)).fetchone()[0]
        db.execute("""UPDATE tasks SET state='InProgress',policy_override_json=json_set(policy_override_json,
                      '$.delivery_batch',?,'$.workspace_run',json(?)) WHERE id=?""",
                   (batch, json.dumps({**attempt, "status": "running", "profile": {}}), late_id))

    now[0] = original + timedelta(minutes=7)
    _integrate_availability_card(ledger, repo, state, first_id, "first-attempt")
    # The SQLite completion trigger uses wall time, outside the test ledger clock.
    with ledger._write() as db:
        db.execute("UPDATE tasks SET completed_at=? WHERE id=?", (now[0].isoformat(), first_id))
    first_view = views.task_detail(first_id)
    assert ledger.get_task(first_id).state == TaskState.DONE
    assert "availability" not in first_view
    assert first_view["delivery"]["completed_at"] is None

    now[0] = original + timedelta(minutes=8)
    assert report(ledger, {"task": late_id, **attempt, "status": "running", "phase": "tool"})["status"] == "running"
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (late_id,)).fetchone()[0])
    assert policy["budget_tail"]["stage"] == "tool"
    assert datetime.fromisoformat(policy["budget_tail"]["observed_at"]) == now[0]
    for task_id in (first_id, late_id):
        assert views.task_detail(task_id)["delivery"]["elapsed_seconds"] == 480

    now[0] = original + timedelta(seconds=620)
    assert views.task_detail(first_id)["delivery"]["elapsed_seconds"] == 620
    summary = views.overview()["delivery_score"]
    assert summary["total"] == summary["pending"] == summary["over_budget"] == 1
    candidate = _integrate_availability_card(ledger, repo, state, late_id, attempt["thread"])
    completed = now[0]
    if not declare_target:
        with ledger._write() as db:
            db.execute("UPDATE tasks SET completed_at=? WHERE id=?", (completed.isoformat(), late_id))
    now[0] = original + timedelta(minutes=12)
    if declare_target:
        assert views.task_detail(late_id)["availability"]["status"] == "waiting_for_availability"
        waiting = views.task_detail(first_id)["delivery"]
        assert waiting["completed_at"] is None and waiting["elapsed_seconds"] == 720
        completed = original + timedelta(minutes=11)
        with ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (late_id,)).fetchone()
            receipt = record_availability(ledger, db, task, target=target, spec_version=1, commit=candidate,
                                          available_at=completed.isoformat(), evidence="host-readback.json")
        assert views.task_detail(late_id)["availability"] == receipt
        assert datetime.fromisoformat(receipt["available_at"]) == completed

    for task_id in (first_id, late_id):
        delivery = views.task_detail(task_id)["delivery"]
        assert datetime.fromisoformat(delivery["completed_at"]) == completed
        assert delivery["elapsed_seconds"] == (completed - original).total_seconds()
        assert delivery["over_budget"]
    summary = views.overview()["delivery_score"]
    assert summary["total"] == summary["delivered"] == summary["over_budget"] == 1
    assert summary["pending"] == 0


def test_workspace_delivery_wake(isolated, monkeypatch):  # noqa: F811
    from urllib.parse import urlencode

    from test_web_api import request, running_server

    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    [card] = create_cards(ViewModels(ledger), PROJECT, {"cards": [
        {"key": "release", "title": "正式工作台发布", "deliverable": "code", "availability_target": target},
    ]}, "host")["cards"]
    task_id = card["task_key"]
    path = "/api/workspace/continuation-status"

    def record(candidate):
        with ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            record_availability(
                ledger, db, task, target=target, spec_version=task["spec_version"],
                commit=candidate, evidence="host-readback.json", available_at=datetime.now(UTC).isoformat(),
            )

    with running_server(ledger) as port:
        def check(thread, run, expected):
            query = urlencode({"thread": thread, "run": run})
            status, body, _ = request(port, f"{path}?{query}")
            assert status == 200 and body == {"delivered": expected}

        thread, run = "original-thread", "original-run"
        check(thread, run, False)
        candidate = _integrate_availability_card(ledger, repo, state, task_id, thread, run=run)
        done = ledger.get_task(task_id)
        assert done.state == TaskState.DONE
        check(thread, run, False)
        record(candidate)
        check(thread, run, True)
        check(thread, "other-run", False)
        check("other-thread", run, False)
        check("ordinary-conversation", "ordinary-run", False)
        check(thread, "", False)
        assert request(port, path, method="POST")[0] == 404

        retry = "retry-attempt"
        ledger.revise_task(
            task_id, expected_version=done.version, changed_by="host", change_reason="补充验收断言",
            diff={}, acceptance_criteria=[{
                "id": "retry-output", "method": "inspect", "target": "source.txt",
                "operator": "contains", "expected": retry,
            }],
        )
        check(thread, run, False)
        candidate = _integrate_availability_card(ledger, repo, state, task_id, retry)
        check(retry, retry, False)
        record(candidate)
        check(retry, retry, True)
        check(thread, run, False)


@pytest.fixture
def workspace_release_drain_queue(isolated, monkeypatch):
    import sys

    from autoloop_engine.release import t3_server
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    views = ViewModels(ledger)
    config = state / "runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=8 WHERE id=?", (PROJECT,))

    def queue(key, **fields):
        [card] = create_cards(views, PROJECT, {"cards": [
            {"key": key, "title": key, "description": "原始业务请求",
             "write_scope": [key + ".txt"], **fields},
        ]}, "host")["cards"]
        task = card["task_key"]
        [started] = request_start(views, PROJECT, {
            "key": key, "agent": "workspace:codex/selected", "task": task,
        }, "host", config)["cards"]
        assert started["status"] == "queued"
        return task

    def cli(capsys, command, *options, code=0):
        with monkeypatch.context() as patch:
            patch.setattr(t3_server, "Ledger", lambda path: Ledger(path, clock=lambda: now[0]))
            patch.setattr(sys, "argv", ["autoloop-t3-release", command, "--ledger", str(ledger.path), *options])
            assert t3_server.main() == code
        return json.loads(capsys.readouterr().out)

    return ledger, views, now, repo, queue, cli


@pytest.mark.parametrize("resume", ["undrain", "expiry", "bad_marker"])
def test_workspace_release_drain_keeps_bound_work_and_original_queue(
    workspace_release_drain_queue, monkeypatch, capsys, resume,
):
    from autoloop_engine.release.drain import marker_path
    from autoloop_engine.web_api import workspace_runs

    ledger, views, now, repo, queue, cli = workspace_release_drain_queue
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    submitted_at = now[0]
    starting = queue("starting")
    running = queue("running", deliverable="text")
    waiting = queue("waiting")
    original = {job["task"]: job for job in poll(ledger)["jobs"]}
    assert set(original) == {starting, running, waiting}
    assert report(ledger, {**original[running], "run": "running", "status": "running", "phase": "model"}) == {
        "status": "running",
    }
    assert report(ledger, {**original[waiting], "run": "waiting", "status": "waiting"}) == {"status": "waiting"}
    lease = cli(capsys, "drain", "--commit", commit)
    assert lease == {"status": "active", "target_commit": commit, "starting_count": 1,
                     "expires_at": (now[0] + timedelta(seconds=120)).isoformat(timespec="microseconds")}

    held = queue("held")
    command = ledger.path.parent / "host-only.sh"
    command.write_text("""printf '%s' '<testsuite><testcase name="test_d01"/></testsuite>' > "$AUTOLOOP_JUNIT"
""")
    profile = {"probe": ["/usr/bin/true"], "command": ["/bin/sh", str(command)], "revision": "1",
               "scenarios": ["D01"], "host_only": True}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {"fixture": profile}}), PROJECT))
    host = queue("host", intent="verify", verification_profile="fixture")
    dependent = queue("dependent", requires=[{"task": held, "reason": "沿用原任务结果"}])

    def policy(task):
        with closing(ledger._connect()) as db:
            return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()[0])

    before = policy(held)
    claims = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: claims.append((task, thread)))
    jobs = {job["task"]: job for job in poll(ledger)["jobs"]}
    assert set(jobs) == {starting, running, waiting}
    assert jobs[starting] == original[starting]
    assert (jobs[running]["status"], jobs[running]["phase"], jobs[running]["profile"]) == (
        "running", "model", original[running]["profile"],
    )
    assert jobs[waiting]["status"] == "waiting"
    for field in ("workspace_run", "start_request", "first_submitted_at"):
        assert policy(held)[field] == before[field]
    assert views.task_detail(held)["execution"]["issue"] == "工作台正在切换版本，完成后自动开始"
    assert "等待前置任务" in views.task_detail(dependent)["execution"]["issue"]
    assert "workspace_release_drain" not in policy(dependent)

    assert claims == [(host, policy(host)["workspace_run"]["thread"])]
    workspace_runs._reconcile_delivery(ledger, *claims.pop())
    assert views.task_detail(host)["execution"]["outcome"]["status"] == "passed"
    assert report(ledger, {**jobs[running], "status": "review", "delivery": {
        "message": {"id": "answer", "preview": "已完成原业务记录核对"},
    }}) == {"status": "checking"}
    workspace_runs._reconcile_delivery(ledger, *claims.pop())
    assert views.task_detail(running)["execution"]["status"] == "done"
    assert report(ledger, {**jobs[starting], "run": "started", "status": "running"}) == {"status": "running"}
    assert cli(capsys, "drain-status") == {**lease, "starting_count": 0}

    if resume == "undrain":
        now[0] += timedelta(seconds=10)
        cli(capsys, "undrain", "--commit", commit)
    elif resume == "expiry":
        now[0] = datetime.fromisoformat(lease["expires_at"])
    else:
        marker_path(ledger).write_bytes(bytes([255]))
    assert cli(capsys, "drain-status") == {
        "status": "inactive", "target_commit": None, "expires_at": None, "starting_count": 0,
    }
    detail = views.task_detail(held)
    assert detail["execution"]["status"] == "queued" and not detail["execution"]["issue"]
    assert detail["delivery"]["elapsed_seconds"] == (now[0] - submitted_at).total_seconds()
    jobs = {job["task"]: job for job in poll(ledger)["jobs"]}
    assert set(jobs) == {starting, waiting, held}
    assert jobs[held]["status"] == "starting"
    assert jobs[held]["attempt"] == before["start_request"]["key"]
    assert jobs[held]["thread"] == before["workspace_run"]["thread"]
    assert jobs[held]["profile"] == before["workspace_run"]["profile"]
    assert datetime.fromisoformat(jobs[held]["delivery_deadline_at"]) == submitted_at + timedelta(minutes=10)
    assert "原始业务请求" in jobs[held]["request"]
    assert "workspace_release_drain" not in policy(held)


def test_workspace_release_drain_cli_ownership(workspace_release_drain_queue, capsys):
    _, _, now, repo, _, cli = workspace_release_drain_queue
    first = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "commit", "--allow-empty", "-m", "next release")
    second = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert cli(capsys, "drain", "--commit", first[:12], code=2)["status"] == "error"
    for seconds in ("0", "181"):
        assert cli(capsys, "drain", "--commit", first, "--seconds", seconds, code=2)["status"] == "error"
    lease = cli(capsys, "drain", "--commit", first, "--seconds", "1")
    assert datetime.fromisoformat(lease["expires_at"]) == now[0] + timedelta(seconds=1)
    now[0] += timedelta(milliseconds=500)
    assert cli(capsys, "drain", "--commit", first, "--seconds", "180") == lease
    assert first in cli(capsys, "drain", "--commit", second, code=2)["reason"]
    now[0] += timedelta(milliseconds=500)
    replacement = cli(capsys, "drain", "--commit", second, "--seconds", "180")
    assert datetime.fromisoformat(replacement["expires_at"]) == now[0] + timedelta(seconds=180)
    assert second in cli(capsys, "undrain", "--commit", first, code=2)["reason"]
    assert cli(capsys, "drain-status") == replacement
    inactive = cli(capsys, "undrain", "--commit", second)
    assert inactive["status"] == "inactive"
    assert cli(capsys, "undrain", "--commit", second) == inactive


@pytest.mark.parametrize("first", ["poll", "drain"])
def test_workspace_release_drain_serializes_with_starting(workspace_release_drain_queue, monkeypatch, first):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from threading import Event

    from autoloop_engine.release import drain
    from autoloop_engine.web_api import workspace_runs

    ledger, _, now, repo, queue, _ = workspace_release_drain_queue
    task = queue("launch-race")
    release_ledger = Ledger(ledger.path, clock=lambda: now[0])
    commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
    transaction_entered, second_attempted, proceed = Event(), Event(), Event()
    if first == "poll":
        module, name, second = workspace_runs, "_dispatch_base", release_ledger
    else:
        module, name, second = drain, "write_record", ledger
    original = getattr(module, name)
    original_write = second._write

    def pause_write(*args):
        transaction_entered.set()
        assert proceed.wait(5)
        return original(*args)

    @contextmanager
    def watch_second():
        second_attempted.set()
        with original_write() as db:
            yield db

    monkeypatch.setattr(module, name, pause_write)
    monkeypatch.setattr(second, "_write", watch_second)
    actions = {"poll": lambda: poll(ledger),
               "drain": lambda: drain.release_drain(release_ledger, "drain", commit=commit)}
    other = "drain" if first == "poll" else "poll"
    with ThreadPoolExecutor(2) as pool:
        futures = {first: pool.submit(actions[first])}
        try:
            assert transaction_entered.wait(5)
            futures[other] = pool.submit(actions[other])
            assert second_attempted.wait(5)
            assert not futures[other].done()
        finally:
            proceed.set()
        jobs = futures["poll"].result(timeout=5)["jobs"]
        status = futures["drain"].result(timeout=5)
    assert status["starting_count"] == (1 if first == "poll" else 0)
    assert [(job["task"], job["status"]) for job in jobs] == ([(task, "starting")] if first == "poll" else [])


def test_target_availability_delivery_scores_actual_target_time(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    original = datetime.now(UTC) - timedelta(minutes=15)
    now = [original]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    views = ViewModels(ledger)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    formal = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    service = {"environment": "formal_service", "entrypoint": "http://127.0.0.1:8765/health"}
    with pytest.raises(ValueError, match="availability_target"):
        create_cards(views, PROJECT, {"cards": [{"key": "invalid", "title": "无效目标", "availability_target": "formal"}]}, "host")
    first, last = create_cards(views, PROJECT, {"cards": [
        {"key": "web", "title": "工作台发布", "deliverable": "code", "availability_target": formal},
        {"key": "service", "title": "服务发布", "deliverable": "code", "availability_target": service, "after": ["web"]},
    ]}, "host")["cards"]
    now[0] = original + timedelta(minutes=7)
    candidate = _integrate_availability_card(ledger, repo, state, first["task_key"], "first-promotion")
    now[0] = original + timedelta(minutes=9)
    _integrate_availability_card(ledger, repo, state, last["task_key"], "last-promotion")
    first_view = views.task_detail(first["task_key"])
    last_view = views.task_detail(last["task_key"])
    assert first_view["availability"]["candidate"] == candidate
    assert last_view["availability"]["status"] == "waiting_for_availability"
    assert datetime.fromisoformat(last_view["availability"]["integrated_at"]) == now[0]
    assert last_view["delivery"]["completed_at"] is None
    assert last_view["task"]["status_label"] == "待发布或目标回读"
    assert last_view["execution"]["status"] == "review"
    review_column = next(c for c in views.board(PROJECT)["columns"] if c["key"] == "in_review")
    assert {t["task_key"] for t in review_column["tasks"]} == {first["task_key"], last["task_key"]}
    assert views.overview()["delivery_score"]["pending_reasons"] == {"availability": 1}
    assert poll(ledger) == {"jobs": []}

    def record(card, target, commit, stamp, **changes):
        receipt = {"target": target, "spec_version": 1, "commit": commit,
                   "available_at": stamp.isoformat(), "evidence": "target-readback.json", **changes}
        with ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (card["task_key"],)).fetchone()
            return record_availability(ledger, db, task, **receipt)

    first_available = original + timedelta(minutes=9, seconds=30)
    now[0] = original + timedelta(minutes=12)
    with pytest.raises(ValueError, match="declared target"):
        record(first, service, candidate, first_available)
    with pytest.raises(ValueError, match="integrated candidate"):
        record(last, service, candidate, first_available)
    with pytest.raises(ValueError, match="between integration and recording"):
        record(first, formal, candidate, original + timedelta(minutes=6))
    with pytest.raises(ValueError, match="between integration and recording"):
        record(first, formal, candidate, now[0] + timedelta(seconds=1))
    receipt = record(first, formal, candidate, first_available)
    assert record(first, formal, candidate, first_available) == receipt
    with pytest.raises(ValueError, match="already exists"):
        record(first, formal, candidate, first_available - timedelta(seconds=1))
    score = views.overview()["delivery_score"]
    assert score["pending"] == score["over_budget"] == 1 and score["delivered"] == 0

    last_available = original + timedelta(minutes=11)
    record(last, service, last_view["availability"]["integration"], last_available)
    score = views.overview()["delivery_score"]
    assert score["total"] == score["delivered"] == score["over_budget"] == 1
    assert score["pending"] == score["first_on_time"] == 0
    assert score["over_budget_reasons"] == {"availability": 1}
    for card in (first, last):
        timing = views.task_detail(card["task_key"])["delivery"]
        assert timing["elapsed_seconds"] == 660
        assert datetime.fromisoformat(timing["completed_at"]) == last_available

    # A finished old spec is retained in the ledger, but does not close a new spec.
    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=2 WHERE id=?", (last["task_key"],))
    assert views.overview()["delivery_score"]["pending"] == 1
    with pytest.raises(ValueError, match="current task spec"):
        record(last, service, last_view["availability"]["integration"], last_available)
    with pytest.raises(ValueError, match="integrated candidate"):
        record(last, service, last_view["availability"]["integration"], last_available, spec_version=2)


def test_target_availability_delivery_accepts_verified_legacy_refinery(isolated, monkeypatch):  # noqa: F811
    from test_daemon_mcp import cli

    from autoloop_engine.merge import refinery
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    monkeypatch.setattr(refinery, "integration_binding", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    [card] = create_cards(views, PROJECT, {"cards": [
        {"key": "first-release", "title": "正式首发", "deliverable": "code", "availability_target": target}
    ]}, "host")["cards"]
    candidate = _integrate_availability_card(ledger, repo, state, card["task_key"], "old-engine-promotion")
    current = views.task_detail(card["task_key"])["availability"]
    assert current["legacy_merge"] and current["status"] == "waiting_for_availability"
    with closing(ledger._connect()) as db:
        old_summary = db.execute("SELECT summary FROM evidences WHERE id=?", (current["merge_evidence"],)).fetchone()[0]
    assert "availability" not in json.loads(old_summary)
    args = ("record-availability", card["task_number"], "--environment", target["environment"],
            "--entrypoint", target["entrypoint"], "--spec-version", "1", "--commit", candidate,
            "--evidence", "host-readback.json", "--available-at", datetime.now(UTC).isoformat())
    answer = cli(state, *args)
    assert answer["status"] == "available"
    assert cli(state, *args) == answer
    assert views.overview()["delivery_score"]["delivered"] == 1
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT summary FROM evidences WHERE id=?", (current["merge_evidence"],)).fetchone()[0] == old_summary
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress' WHERE id=?", (card["task_key"],))
        db.execute("UPDATE tasks SET state='Done' WHERE id=?", (card["task_key"],))
    assert views.task_detail(card["task_key"])["availability"]["status"] == "waiting_for_integration"


@pytest.mark.parametrize("route", ["native", "workspace"])
def test_target_availability_prerequisite_dispatch(isolated, monkeypatch, route):  # noqa: F811
    import os

    from test_daemon_mcp import ASSERT, PROFILE, REVIEW, SyntheticHost, cli

    from autoloop_engine.daemon.service import Daemon, Schedule
    from autoloop_engine.merge import refinery
    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    upstream, downstream = create_cards(views, PROJECT, {"cards": [
        {"key": "release", "title": "发布工作台", "deliverable": "code", "availability_target": target},
        {"key": "consumer", "title": "更新后续", "description": "follow.txt 写入 done", "after": ["release"]},
    ]}, "host")["cards"]
    up, down = upstream["task_key"], downstream["task_key"]

    def host_receipt(spec, commit):
        return cli(state, "record-availability", upstream["task_number"],
                   "--environment", target["environment"], "--entrypoint", target["entrypoint"],
                   "--spec-version", str(spec), "--commit", commit, "--evidence", "host-readback.json",
                   "--available-at", datetime.now(UTC).isoformat())

    workspace = route == "workspace"
    config = state / "runner.json"
    config.write_text(json.dumps({"workspace_sessions": workspace,
                                  "builder": {"provider": "codex", "model": "fixture", "effort": "high"}}))
    config.chmod(0o600)

    def preflight_issue():
        return next(c["issue"] for c in preflight(views, PROJECT, config)["cards"] if c["task_key"] == down)

    with monkeypatch.context() as legacy:
        legacy.setattr(refinery, "integration_binding", lambda *args: None)
        first = _integrate_availability_card(ledger, repo, state, up, "first-release")
    assert host_receipt(1, first)["status"] == "available"
    assert preflight_issue() is None
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress' WHERE id=?", (up,))
        db.execute("UPDATE tasks SET state='Done' WHERE id=?", (up,))
    assert "可用" in preflight_issue()
    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=2 WHERE id=?", (up,))
    current = _integrate_availability_card(ledger, repo, state, up, "current-release")

    expected_issue = f"等待前置任务：{upstream['task_number']}（等待 formal_workbench 的 {target['entrypoint']} 可用）"
    assert preflight_issue() == expected_issue
    request = {"agent": "workspace" if workspace else "default", "key": "original-start"}
    if not workspace:
        request["task"] = downstream["task_number"]
    [queued] = request_start(views, PROJECT, request, "host", config)["cards"]
    assert queued["task_key"] == down and queued["status"] == "queued"
    assert views.task_detail(down)["execution"]["issue"] == expected_issue

    host = SyntheticHost(repo, state)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state,
                    local_assertions=lambda checks: (ASSERT,))

    def dispatched():
        if workspace:
            return [job["task"] for job in poll(ledger)["jobs"]]
        daemon.tick()
        return [launch.task_id for launch in host.launches]

    assert dispatched() == []
    wrong_receipt = {"target": target, "spec_version": 2, "commit": current,
                     "evidence": "fixture", "available_at": datetime.now(UTC).isoformat()}
    for changes, error in [
        ({"spec_version": 1}, "current task spec"),
        ({"commit": first}, "integrated candidate"),
        ({"target": {**target, "entrypoint": "http://127.0.0.1:8770/other"}}, "declared target"),
    ]:
        with pytest.raises(ValueError, match=error), ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (up,)).fetchone()
            record_availability(ledger, db, task, **{**wrong_receipt, **changes})
    assert dispatched() == []

    os.mkfifo(state / "wake", 0o600)
    fifo = os.open(state / "wake", os.O_RDWR | os.O_NONBLOCK)
    try:
        assert host_receipt(2, current)["status"] == "available"
        assert os.read(fifo, 8) == b"+"
    finally:
        os.close(fifo)
    assert dispatched() == [down]
    assert views.task_detail(down)["execution"].get("issue") != expected_issue


def test_target_availability_prerequisite_merge_unlock_preserves_edge_semantics(isolated, monkeypatch):  # noqa: F811
    from test_daemon_mcp import ASSERT, PROFILE, REVIEW, SyntheticHost, cli, direct_plan

    from autoloop_engine.daemon.service import Daemon, Schedule
    from autoloop_engine.planner.delivery_contract import outstanding
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    edges = [("release", "hard_blocks"), ("release", "contract_then_parallel"),
             ("release", "related"), ("ordinary", "hard_blocks")]
    for name in ("release", "ordinary", "behavior", "contract", "related", "legacy"):
        ledger.create_task(name, PROJECT, name)
    plan = state / "contract.json"
    plan.write_text(json.dumps(direct_plan("source.txt", "contract")))
    cli(state, "task", "plan", "contract", str(plan), "--expected-version", "1")
    consumers = ("behavior", "contract", "related", "legacy")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Todo' WHERE id IN ('behavior','contract','related','legacy')")
        db.executemany("INSERT INTO task_dependencies VALUES(?,?,?)",
                       [(name, *edge) for name, edge in zip(consumers, edges, strict=True)])
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='release'", (json.dumps({"availability_target": target}),))
        db.execute("""UPDATE tasks SET policy_override_json='{"dependency_inputs":{"release":"behavior"}}'
                      WHERE id='behavior'""")

    def blocked():
        with closing(ledger._connect()) as db:
            return {row[0] for row in db.execute(f"""SELECT t.id FROM tasks t
                WHERE EXISTS ({outstanding()})""")}

    assert blocked() == {"behavior", "contract", "legacy"}
    head = _integrate_availability_card(ledger, repo, state, "release", "declared-target")
    _integrate_availability_card(ledger, repo, state, "ordinary", "ordinary-merge")
    assert blocked() == {"behavior", "contract"}
    assert ledger.get_task("contract").state == TaskState.TODO
    assert ledger.get_task("legacy").state == TaskState.READY

    # A plan already marked Ready must also wait, including after watchdog deferral.
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Ready' WHERE id='contract'")
    host = SyntheticHost(repo, state)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state)
    daemon.tick()
    daemon.tick()
    assert not host.launches
    assert "contract" in daemon.watchdog.begin().deferred_tasks
    cli(state, "record-availability", "release", "--environment", target["environment"],
        "--entrypoint", target["entrypoint"], "--spec-version", "1", "--commit", head,
        "--evidence", "host-readback.json", "--available-at", datetime.now(UTC).isoformat())
    daemon.tick()
    assert [launch.task_id for launch in host.launches] == ["contract"]
    assert blocked() == {"behavior"}
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET policy_override_json=json_set(policy_override_json,
                      '$.workspace_run.business_checks',1) WHERE id='release'""")
    assert blocked() == set()


def test_project_auto_model_routes_by_type_and_project_history(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = state / "native-runner.json"
    config.write_text('{"workspace_sessions":true}')
    config.chmod(0o600)
    views = ViewModels(ledger)
    candidates = [
        {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        {"provider": "claude", "model": "claude-opus", "effort": "high"},
        {"provider": "codex", "model": "gpt-6.1-terra", "effort": "medium"},
        {"provider": "codex", "model": "gpt-6-luna", "effort": "medium"},
        {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"},
    ]
    cards = create_cards(views, PROJECT, {"cards": [
        {"key": "backend", "title": "修复队列事务"},
        {"key": "visual", "title": "修复前端视觉布局"},
        {"key": "browser", "title": "浏览器验收会员台", "deliverable": "browser"},
        {"key": "quick", "title": "快修错别字"},
    ]}, "host")["cards"]
    ledger.create_task("prior-layout", PROJECT, "前端视觉改版")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done',policy_override_json=? WHERE id='prior-layout'", (
            json.dumps({"workspace_run": {"run": "previous", "status": "done", "profile": candidates[4]}}),
        ))
    queued = request_start(views, PROJECT, {"agent": "auto", "key": "auto", "candidates": candidates},
                           "host", config)["cards"]
    selections = {row["task_key"]: row for row in queued}
    for card, model, kind in zip(cards, (0, 4, 2, 3),
                                 ("后端逻辑", "前端视觉", "浏览器验收", "快修"), strict=True):
        selected = selections[card["task_key"]]
        assert selected["agent"] == candidates[model]
        assert kind in selected["selection_reason"]
        assert views.task_detail(card["task_key"])["execution"]["selection_reason"] == selected["selection_reason"]
    assert "1/1" in selections[cards[1]["task_key"]]["selection_reason"]


def test_project_pause_stop_and_single_card_override(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import StartUnavailable, control_queue, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = state / "native-runner.json"
    config.write_text('{"workspace_sessions":true}')
    config.chmod(0o600)
    views = ViewModels(ledger)
    first, held, single = [card["task_key"] for card in create_cards(views, PROJECT, {"cards": [
        {"key": name, "title": name, "deliverable": "text"} for name in ("first", "held", "single")
    ]}, "host")["cards"]]
    request_start(views, PROJECT, {"agent": "workspace", "key": "batch"}, "host", config)
    launch, = poll(ledger)["jobs"]
    assert launch["task"] == first
    assert report(ledger, {**launch, "status": "running", "run": "active"})["status"] == "running"

    assert control_queue(views, PROJECT, {"action": "pause"}, "host") == {"paused": True}
    assert [job["task"] for job in poll(ledger)["jobs"]] == [first]
    with pytest.raises(StartUnavailable, match="暂停"):
        request_start(views, PROJECT, {"agent": "workspace", "key": "second-batch"}, "host", config)
    request_start(views, PROJECT, {"agent": "workspace", "key": "single", "task": single}, "host", config)
    assert [job["task"] for job in poll(ledger)["jobs"]] == [first]

    stopped = control_queue(views, PROJECT, {"action": "stop"}, "host")
    assert stopped == {"paused": True, "pause_mode": "emergency", "stopping": 1, "stop_unconfirmed": []}
    stopping, = poll(ledger)["jobs"]
    assert (stopping["task"], stopping["status"]) == (first, "stopping")
    assert report(ledger, {**stopping, "status": "stopped"})["status"] == "stopped"
    assert not poll(ledger)["jobs"]
    assert views.task_detail(held)["execution"]["status"] == "queued"

    request_start(views, PROJECT, {"agent": "workspace", "key": "resume-one", "task": first}, "host", config)
    override, = poll(ledger)["jobs"]
    assert (override["task"], override["status"]) == (first, "starting")
    assert views.task_detail(single)["execution"]["status"] == "queued"


@pytest.mark.parametrize("expected,status", [("original", "done"), ("wrong", "failed")])
def test_l1_regression_requires_host_command(isolated, monkeypatch, expected, status):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    config = state / "native-runner.json"
    config.write_text('{"workspace_sessions":true}')
    config.chmod(0o600)
    command = ["/usr/bin/grep", "-Fx", expected, "source.txt"]
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (
            json.dumps({"panel_checks": [{"paths": ["source.txt"], "argv": command}]}), PROJECT))
    card, = create_cards(views, PROJECT, {"cards": [
        {"key": "regression", "title": "验证登记测试", "mode": "regression"},
    ]}, "host")["cards"]
    request_start(views, PROJECT, {"agent": "workspace", "key": "start", "task": card["task_key"]},
                  "host", config)
    job, = poll(ledger)["jobs"]
    tree = state / "l1-regression"
    _git(repo, "worktree", "add", "--detach", str(tree), job["base"])
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    completion = {**job, "run": "candidate", "status": "review", "delivery": {
        "worktree": str(tree), "message": {"id": "answer", "preview": "模型报告通过"},
        "commands": [{"command": "true", "exit_code": 0}],
    }}
    assert report(ledger, completion)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, job["task"], job["thread"])
    assert report(ledger, completion)["status"] == status
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (job["task"],)).fetchone()
    result = json.loads(row[0])["workspace_run"]
    assert json.dumps(command, separators=(",", ":")) in Path(result["evidence"]).read_text()
    assert _git(repo, "rev-parse", "autoloop/integration").stdout.strip() == job["base"]


def test_project_emergency_stop_cancels_running_host_command(isolated):
    from time import monotonic, sleep

    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import control_queue, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    config = state / "native-runner.json"
    config.write_text('{"workspace_sessions":true}')
    config.chmod(0o600)
    pid_file = state / "host-command.pid"
    command = ["/bin/sh", "-c", 'printf "%s" "$$" > "$1"; exec /bin/sleep 60', "check", str(pid_file)]
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (
            json.dumps({"panel_checks": [{"paths": ["source.txt"], "argv": command}]}), PROJECT))
    card, = create_cards(views, PROJECT, {"cards": [
        {"key": "checks", "title": "宿主验收", "mode": "regression"},
    ]}, "host")["cards"]
    request_start(views, PROJECT, {"agent": "workspace", "key": "start", "task": card["task_key"]},
                  "host", config)
    job, = poll(ledger)["jobs"]
    checkout = state / "checking"
    _git(repo, "worktree", "add", "--detach", str(checkout), job["base"])
    assert report(ledger, {**job, "run": "checking", "status": "review",
                            "delivery": {"worktree": str(checkout)}})["status"] == "checking"
    deadline = monotonic() + 8
    while monotonic() < deadline and not pid_file.is_file():
        sleep(0.05)
    assert pid_file.is_file()
    pid = int(pid_file.read_text())
    assert control_queue(views, PROJECT, {"action": "stop"}, "host")["stopping"] == 1
    while monotonic() < deadline and views.task_detail(card["task_key"])["execution"]["status"] != "stopped":
        sleep(0.05)
    assert views.task_detail(card["task_key"])["execution"]["status"] == "stopped"
    import os

    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert poll(ledger)["jobs"] == []


def test_workspace_dispatch_rechecks_quota_and_preserves_authorization(isolated):  # noqa: F811
    from test_web_api import request, running_server

    from autoloop_engine.routing.usage import UsageSnapshot

    state, repo = isolated
    now = datetime.now(UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    codex = {"provider": "account-a", "model": "gpt-codex", "effort": "high"}
    gemini = {"provider": "agy", "model": "gemini-pro", "effort": "high"}
    grok = {"provider": "grok", "model": "grok", "effort": ""}
    config = state / "native-runner.json"
    config.write_text(json.dumps({
        "workspace_sessions": True,
        "builder": {**codex, "capabilities": ["code", "exclusive"]},
        "builders": {"gemini": {**gemini, "capabilities": ["code"]}},
    }))
    config.chmod(0o600)
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=5 WHERE id=?", (PROJECT,))

    reset = now + timedelta(hours=4)

    def snapshot(used):
        providers = (
            {"instanceId": codex["provider"], "driver": "codex", "status": "ready",
             "usageLimits": {"checkedAt": now.isoformat(), "windows": [
                 {"id": "primary", "kind": "session", "usedPercent": used, "resetsAt": (reset - timedelta(hours=2)).isoformat()},
                 {"id": "secondary", "kind": "weekly", "usedPercent": used, "resetsAt": reset.isoformat()},
             ]}},
            {"instanceId": gemini["provider"], "driver": "antigravity", "status": "ready"},
            {"instanceId": grok["provider"], "driver": "acpRegistry", "status": "ready"},
        )
        return UsageSnapshot(now, providers)

    current = snapshot(100)
    reads = []

    def usage_snapshot():
        reads.append(current)
        return current

    with running_server(ledger, approver="host", usage_snapshot=usage_snapshot) as port:
        def post(path, data):
            status, body, _ = request(port, path, method="POST", payload=data)
            assert status == 200, body
            return body

        def poll_jobs():
            return {item["task"]: item for item in post(
                "/api/workspace/poll", {"project_roots": [str(repo)]}
            )["jobs"]}

        def detail(task):
            return request(port, f"/api/tasks/{task}")[1]["execution"]

        root = f"/api/projects/{PROJECT}"
        keys = ("auto-fallback", "auto-held", "manual")
        auto, held, handpicked = [item["task_key"] for item in post(root + "/backlog", {"cards": [
            {"key": key, "title": key, "deliverable": "text"} for key in keys
        ]})["cards"]]
        with ledger._write() as db:
            db.execute("UPDATE tasks SET required_capabilities_json=? WHERE id=?", ('["code"]', auto))
            db.execute("UPDATE tasks SET required_capabilities_json=? WHERE id=?", ('["exclusive"]', held))
        post(root + "/start", {"task": handpicked, "agent": "workspace:account-a/gpt-codex",
                              "effort": "high", "key": "manual"})
        queued = post(root + "/start", {"agent": "auto", "key": "auto",
                                       "candidates": [codex, gemini, grok]})
        assert {item["task_key"]: item["agent"] for item in queued["cards"]} == {auto: codex, held: codex}
        assert not reads

        jobs = poll_jobs()
        assert len(reads) == 1
        assert jobs[handpicked]["profile"] == codex
        assert jobs[auto]["profile"] == gemini
        assert held not in jobs
        routed = detail(auto)["routing_receipt"]
        assert routed["snapshot_at"] == current.checked_at.isoformat()
        assert routed["windows"][0]["unknown"] == "no_readable_window"
        assert {item["reason"] for item in routed["skipped"]} == {"quota_exhausted", "missing_capability"}
        assert reset.isoformat() in detail(held)["issue"]
        assert detail(held)["routing_receipt"]["earliest_recovery_at"] == reset.isoformat()

        failed = {"task": auto, "thread": jobs[auto]["thread"], "attempt": jobs[auto]["attempt"],
                  "status": "failed", "reason": "[QUOTA_EXHAUSTED] Gemini refused launch"}
        assert post("/api/workspace/report", failed)["status"] == "queued"
        assert post("/api/workspace/report", failed)["status"] == "queued"
        waiting_thread = detail(held)["thread_id"]
        assert set(poll_jobs()) == {handpicked}

        now += timedelta(minutes=1)
        current = snapshot(2)
        recovered = poll_jobs()
        assert recovered[held]["thread"] == waiting_thread
        assert recovered[held]["profile"] == codex
        assert recovered[auto]["thread"] != jobs[auto]["thread"]
        assert recovered[auto]["profile"] == codex
        assert len(detail(auto)["startup_quota_failures"]) == 1
        assert detail(held)["routing_receipt"]["windows"][1]["remaining"] == 98

        bound = {"task": held, "thread": recovered[held]["thread"],
                 "attempt": recovered[held]["attempt"], "run": "bound-run"}
        assert post("/api/workspace/report", {**bound, "status": "running"})["status"] == "running"
        assert post("/api/workspace/report", {
            **bound, "status": "failed", "reason": "[QUOTA_EXHAUSTED] during execution",
        })["status"] == "failed"
        assert held not in poll_jobs()


@pytest.mark.parametrize("source", ["default-command", "allowlisted-command", "profile", "candidate-script", "output", "project-rule"])
def test_workspace_code_auto_binding_checks_and_hands_off(isolated, monkeypatch, source):
    from autoloop_engine.merge.worktree import WorktreeManager
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    command = ["/usr/bin/grep", "-Fx", "candidate", "source.txt"]
    criterion = {"id": "original", "method": "inspect", "target": "source.txt",
                 "operator": "contains", "expected": "candidate"}
    card = {"key": "change", "title": "修改原始记录", "description": "修改源文件", "deliverable": "code", "lane": "run_queue",
            "acceptance": [criterion], "write_scope": ["source.txt"]}
    if source == "profile":
        profile_command = ["/bin/sh", "-c",
                           'grep -Fx candidate source.txt && printf "%s" '
                           '\'<testsuite><testcase name="test_original"/></testsuite>\' > "$AUTOLOOP_JUNIT"']
        settings = {"verification_profiles": {"project-tests": {
            "revision": "fixture-v1", "scenarios": ["original"], "probe": ["/usr/bin/true"],
            "command": profile_command,
        }}}
        card["verification_profile"] = "project-tests"
    elif source == "project-rule":
        tool = state / "fixture-vp"
        probe = state / "private-host-marker"
        probe.write_text("fixture only")
        tool.write_text(f"#!/bin/sh\nif cat '{probe}' >/dev/null 2>&1; then exit 82; fi\n"
                        "grep -Fx candidate source.txt\n")
        tool.chmod(0o755)
        args = ["test", "run", "apps/web/value.test.ts"]
        command = ["vp", *args]
        settings = {"panel_check_rules": {"vp": str(tool)}}
        card["acceptance"] = [{"id": "original", "method": "command", "argv": ["vp", *args],
                               "operator": "exit_code", "expected": 0}]
    elif source in ("candidate-script", "output"):
        command = ["./check-candidate"]
        settings = {}
        card["write_scope"].append("check-candidate")
        card["acceptance"] = [{"id": "original", "method": "command", "argv": command,
                               "operator": "contains" if source == "output" else "exit_code",
                               "expected": "candidate" if source == "output" else 0}]
    else:
        paths = ["source.txt"] if source == "default-command" else ["another.txt"]
        settings = {"panel_checks": [{"paths": paths, "argv": command}]}
        if source == "allowlisted-command":
            card["acceptance"] = [{"id": "original", "method": "command", "argv": command,
                                   "operator": "exit_code", "expected": 0}]
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps(settings), PROJECT))
    config = state / "runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    [created] = create_cards(views, PROJECT, {"cards": [card]}, "host")["cards"]
    [preview] = preflight(views, PROJECT, config)["cards"]
    assert preview["issue"] is None
    [queued] = request_start(views, PROJECT, {"agent": "workspace", "key": "start",
                                             "task": created["task_number"]}, "host", config)["cards"]
    assert queued["status"] == "queued"

    [launch] = poll(ledger)["jobs"]
    assert launch["status"] == "starting"
    assert "autoloop_tasks(action=check)" in launch["request"]
    with closing(ledger._connect()) as db:
        raw = db.execute("SELECT policy_json FROM projects WHERE id=?", (PROJECT,)).fetchone()[0]
        entry = json.loads(raw)["workspace_checks"][launch["task"]]
        assert entry["spec_version"] == 1 and entry["reuse_pass"] is True
        if source == "output":
            assert len(entry["commands"]) == 1
        else:
            assert entry["commands"] == ([] if source == "profile" else [command])
    checkout = WorktreeManager(repo).create(state / "code-worktree", branch="task/code")
    data = {"thread": launch["thread"], "run": "fixture-run", "worktree": str(checkout)}
    assert report(ledger, {"task": launch["task"], **data, "status": "running"}) == {"status": "running"}
    if source == "project-rule":
        (checkout / "source.txt").write_text("wrong value\n")
        _git(checkout, "commit", "-am", "incorrect candidate")
        tool.rename(tool.with_suffix(".offline"))
        missing = check_workspace_builder(ledger, data)
        assert missing["failure_kind"] == "environment" and not missing.get("receipt")
        tool.with_suffix(".offline").rename(tool)
        failed = check_workspace_builder(ledger, data)
        assert failed["status"] == "failed" and failed["failure_kind"] != "environment" and not failed.get("receipt")
    (checkout / "source.txt").write_text("candidate\n")
    if source in ("candidate-script", "output"):
        script = checkout / "check-candidate"
        script.write_text("#!/bin/sh\ngrep -Fx candidate source.txt\n")
        script.chmod(0o755)
        _git(checkout, "add", "check-candidate")
    _git(checkout, "commit", "-am", "candidate")
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    proof = check_workspace_builder(ledger, data)
    assert proof["status"] == "passed" and proof["candidate"] == head and proof["receipt"]

    if source == "project-rule":
        with closing(ledger._connect()) as db:
            transitions = db.execute(
                "SELECT outcome,check_id FROM workspace_check_events WHERE task_id=? ORDER BY rowid",
                (launch["task"],),
            ).fetchall()
        assert [event["outcome"] for event in transitions] == ["waiting_environment", "check_failed", "passed"]
        assert transitions[-1]["check_id"] == proof["check_id"]

    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    assert workspace_runs.handoff(ledger, {**data, "summary": "检查通过"}) == {
        "status": "checking", "accepted": True, "candidate": head,
    }
    assert scheduled == [(ledger, launch["task"], launch["thread"])]
    workspace_runs._reconcile_delivery(*scheduled[0])
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT state,policy_override_json FROM tasks WHERE id=?", (launch["task"],)).fetchone()
        assert row["state"] == "Done"
        assert json.loads(row["policy_override_json"])["workspace_run"]["handoff"]["receipt"] == proof["receipt"]


@pytest.mark.parametrize("with_untrusted_acceptance", [False, True])
def test_workspace_code_without_host_check_still_starts(isolated, with_untrusted_acceptance):
    """Command registration is advisory: a code card always reaches execution."""
    from autoloop_engine.daemon.queued_starts import migrate_authorized_queue
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    config = state / "runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    card = {"key": "change", "title": "修改原始记录", "deliverable": "code"}
    if with_untrusted_acceptance:
        # The original command can use different arguments from the project check.
        card.update(lane="run_queue", description="修改源文件", write_scope=["source.txt"], acceptance=[
            {"id": "other", "method": "command", "argv": ["/usr/bin/true", "changed-args"],
             "operator": "exit_code", "expected": 0},
        ])
        with ledger._write() as db:
            db.execute("UPDATE projects SET policy_json=? WHERE id=?", (
                json.dumps({"panel_checks": [{"paths": ["another.txt"], "argv": ["/usr/bin/true"]}]}), PROJECT,
            ))
    [created] = create_cards(views, PROJECT, {"cards": [card]}, "host")["cards"]
    [preview] = preflight(views, PROJECT, config)["cards"]
    payload = {"agent": "workspace", "key": "start", "task": created["task_number"]}
    assert preview["issue"] is None
    if with_untrusted_acceptance:
        assert request_start(views, PROJECT, payload, "host", config)["cards"][0]["status"] == "queued"
        assert poll(ledger)["jobs"][0]["status"] == "starting"
        return
    # No registered host check is a remark on the card, never a start refusal.
    assert preview["note"]
    assert request_start(views, PROJECT, payload, "host", config)["cards"][0]["status"] == "queued"
    assert poll(ledger)["jobs"][0]["status"] == "starting"

    # A queue authorized before deployment reaches the same router and also starts.
    from autoloop_engine.daemon.queued_starts import content_key

    with ledger._write() as db:
        db.execute("DELETE FROM runs WHERE task_id=(SELECT id FROM tasks WHERE project_id=?)", (PROJECT,))
        task = db.execute("SELECT * FROM tasks WHERE project_id=?", (PROJECT,)).fetchone()
        policy = json.loads(task["policy_override_json"])
        policy.pop("start_request", None)
        policy.pop("workspace_run", None)
        policy["start_request"] = {"status": "queued", "scope": "task", "key": "legacy",
                                   "authorized_at": task["updated_at"], "content": content_key(task),
                                   "profile": {"provider": "workspace", "model": "fixture", "effort": ""}}
        db.execute("UPDATE tasks SET state='Backlog', policy_override_json=? WHERE id=?",
                   (json.dumps(policy), task["id"]))
    assert migrate_authorized_queue(ledger, PROJECT, {"workspace_sessions": True}) == [task["id"]]
    assert poll(ledger)["jobs"]
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT state, policy_override_json FROM tasks WHERE id=?", (task["id"],)).fetchone()
        assert row["state"] != "Blocked"
        assert json.loads(row["policy_override_json"])["workspace_run"]["status"] in ("starting", "queued", "running")


def test_host_command_rules_are_project_bound_and_restrict_arguments():
    from autoloop_engine.planner.check_commands import resolve_rule

    project = {"panel_check_rules": {"pytest": "/host/uv", "vp": "/host/vp"}}
    pytest_prefix = ("uv", "run", "--no-project", "--offline", "--with-editable", ".", "--with",
                     "pytest>=8,<10", "python", "-m", "pytest", "-q")
    command = (*pytest_prefix, "tests/test_api.py", "-k", "active and not retired")
    assert resolve_rule(project, command) == ("/host/uv", *command[1:])
    assert resolve_rule({}, command) is None
    for arg in ("../tests/test_api.py", "tests/../test_api.py", "tests/test_api.py;id", "--override-ini"):
        assert resolve_rule(project, (*pytest_prefix, arg)) is None
    assert resolve_rule(project, [*command[:-1], "$(id)"]) is None
    assert resolve_rule(project, ["vp", "test", "run", "apps/web/path/dialog.browser.test.tsx"]) == (
        "/host/vp", "test", "run", "apps/web/path/dialog.browser.test.tsx")
    assert resolve_rule(project, ["vp", "run", "--filter", "@t3tools/web", "build"])
    assert not resolve_rule(project, ["vp", "run", "--filter", "*", "build"])
    assert not resolve_rule(project, ["vp", "test", "run", "apps/server/other.ts"])


def test_workspace_preflight_notes_unbound_manual_then_accepts_same_original_ids(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    runner = state / "runner.json"
    runner.write_text(json.dumps({"workspace_sessions": True}))
    runner.chmod(0o600)
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps({
            "panel_checks": [{"paths": [], "argv": ["/usr/bin/true"]}],
            "verification_environment": "host",
        }), PROJECT))
    [card] = create_cards(views, PROJECT, {"cards": [{
        "key": "with-note", "title": "修改原始记录", "deliverable": "code",
        "acceptance": [{"id": "result", "method": "manual", "target": "原业务文件",
                        "operator": "equals", "expected": "更新后的业务数据"}],
    }]}, "host")["cards"]
    preview = preflight(views, PROJECT, runner)["cards"][0]
    # The unbound manual criterion is reported on the card and does not stop the run.
    assert preview["issue"] is None and "原卡验收：result" in preview["note"]
    assert request_start(views, PROJECT, {"agent": "workspace", "key": "start",
                                         "task": card["task_number"]}, "host", runner)["cards"][0]["status"] == "queued"
    register_contracts(ledger, PROJECT, {"workspace_checks": {card["task_number"]: {
        "spec_version": 1, "manual_checks": {"result": ["/usr/bin/true"]},
    }}})
    assert "原卡验收：result" not in (preflight(views, PROJECT, runner)["cards"][0]["note"] or "")


def test_explicit_manual_acceptance_is_visible_and_rechecks_the_original_candidate(isolated, monkeypatch):
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.manual_acceptance import human_gate, open_pending_gate
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("visual", PROJECT, "核对人工验收")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    job = {"head": head, "status": "review", "profile": {}, "thread": "original",
           "run": "original-run", "candidate_spec_version": 1}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InReview' WHERE id='visual'")
        task = db.execute("SELECT * FROM tasks WHERE id='visual'").fetchone()
    contract = {"approver": "host", "criteria": ["observed"]}
    criteria = [{"id": "observed", "target": "原界面", "expected": "确认结果"}]
    pending = human_gate(ledger, task, job, head, contract, criteria)
    job.update(pending)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='visual'",
                   (json.dumps({"workspace_run": job}),))
    open_pending_gate(ledger, task["id"])
    views = ViewModels(ledger)
    assert views.task_detail(public_key(task["id"]))["pending_decisions"]
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: scheduled.append((task, thread)))
    decision = views.decide(public_key(pending["manual_acceptance_gate"]["id"]), "host", {
        "approver_id": "host", "option_key": "A", "device_id": "fixture", "idempotency_key": "approved",
    })
    assert decision["status"] == "approved"
    assert scheduled == [("visual", "original")]
    assert ledger.get_task("visual").state == TaskState.IN_REVIEW
    assert human_gate(ledger, task, job, head, contract, criteria) is None


def test_workspace_host_environment_tracks_registered_tool_and_script(tmp_path):
    from autoloop_engine.web_api.workspace_checks import _builder_receipt_key

    tool = tmp_path / "python3"
    script = tmp_path / "assertion"
    tool.write_text("tool-v1")
    script.write_text("script-v1")
    commands = [(str(tool), str(script))]
    task = {"project_id": "project", "spec_version": 1, "id": "task", "policy_json": "{}"}
    original = _builder_receipt_key(task, "candidate", "tree", commands, "registered-v1")
    script.write_text("updated-script")
    updated = _builder_receipt_key(task, "candidate", "tree", commands, "registered-v1")
    assert updated != original
    tool.unlink()
    assert _builder_receipt_key(task, "candidate", "tree", commands, "registered-v1") != updated


def test_workspace_check_omits_ambient_host_variables(isolated, monkeypatch):
    from autoloop_engine.web_api.workspace_checks import _run_workspace_commands

    state, repo = isolated
    marker = "AUTOLOOP_TEST_ONLY_HOST_MARKER"
    monkeypatch.setenv(marker, "local-fixture")
    argv = ("/bin/sh", "-c", 'test -z "$AUTOLOOP_TEST_ONLY_HOST_MARKER"')
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert _run_workspace_commands(repo, head, [argv], state / "environment.log") is None



def test_project_rule_runtime_registration_is_bound_to_tool(isolated):
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = {"panel_check_rules": {"vp": "/fixture/tool"}, "panel_check_runtimes": {"vp": "tests-v1"}}
    register_contracts(ledger, PROJECT, config)
    exact = ["/bin/sh", "/fixture/driver"]
    with ledger._write() as db:
        policy = json.loads(db.execute("SELECT policy_json FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
        policy["panel_checks"] = [{"argv": exact, "paths": []}]
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps(policy), PROJECT))
    for argv in (["sh", "/fixture/driver"], ["/other/tool"]):
        with pytest.raises(ValueError):
            register_contracts(ledger, PROJECT, {"panel_routine_checks": [{"argv": argv, "rule": "vp"}]})
    register_contracts(ledger, PROJECT, {"panel_routine_checks": [{"argv": exact, "rule": "vp"}]})
    for invalid in ({"vp": "../private"}, {"pytest": "tests-v1"}):
        with pytest.raises(ValueError):
            register_contracts(ledger, PROJECT, {"panel_check_runtimes": invalid})
    register_contracts(ledger, PROJECT, {"panel_check_rules": {"vp": "/fixture/replacement"}})
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT policy_json FROM projects WHERE id=?", (PROJECT,)).fetchone()
    assert json.loads(row[0])["panel_check_runtimes"] == {}


@pytest.mark.parametrize("candidate_value", ["candidate", "incorrect", "missing-runtime"])
def test_new_project_argv_from_intake_executes_against_candidate(isolated, monkeypatch, candidate_value):
    import shutil

    from test_daemon_mcp import PROFILE, REVIEW
    from test_plan_card_confirmation import ACTIVATION
    from test_web_api import request, running_server

    from autoloop_engine.daemon.service import Daemon, Schedule
    from autoloop_engine.merge.worktree import WorktreeManager
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.host_check_process import cancel_check
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_checks import check_workspace_builder

    if not shutil.which("node"):
        pytest.skip("fixture requires Node.js")
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=?", (json.dumps({"auto_pickup": ACTIVATION}),))

    source = repo / "order-source.js"
    source.write_text("original\n")
    tool = repo / "check-order.mjs"
    tool.write_text(
        'import { readFileSync } from "node:fs";\n'
        'import assert from "node:assert/strict";\n'
        'assert.deepEqual(process.argv.slice(2, 4), ["--order-policy", "whole trip"]);\n'
        'assert.equal(process.env.ENTRY, "private callback");\n'
        'assert.equal(readFileSync(process.argv[4], "utf8").trim(), "candidate", "whole-trip value");\n'
    )
    _git(repo, "add", tool.name, source.name)
    _git(repo, "commit", "-m", "add project order tool")
    _git(repo, "branch", "-f", "autoloop/integration", "HEAD")
    executable = state / "project-order-runtime"
    runtime_tool = str(executable) if candidate_value == "missing-runtime" else "node"
    argv = ["/usr/bin/env", "ENTRY=private callback", runtime_tool, str(tool),
            "--order-policy", "whole trip", str(source)]
    criterion = {"id": "whole-trip-value", "method": "command", "argv": argv,
                 "operator": "exit_code", "expected": 0}
    draft_key = "5" * 32
    body = {"key": draft_key, "project": PROJECT, "original_request": "修复整车运费，按原命令验证",
            "form": {"environment": "隔离工作区", "entry": "企微私聊", "example": "整趟运费三千六",
                     "acceptance": "原订单保留整车运费", "preserve": "保留原订单", "parallel": False,
                     "steps": [{"id": "order", "title": "修复整车运费", "focus": "implementation",
                                "intent": "change_behavior", "paths": [source.name],
                                "output": "原订单保存整车运费", "checks": [criterion]}]}}
    with running_server(ledger, approver="host") as port:
        _, context, _ = request(port, f"/api/projects/{PROJECT}/planning-context")
        assert context["registered_checks"] == []
        status, draft, _ = request(port, "/api/intake", method="POST", payload=body)
        assert status == 200 and draft["plan"]["can_confirm"], draft["plan"]
        assert draft["form"]["steps"][0]["checks"][0] == criterion
        status, confirmed, _ = request(port, f"/api/intake/{draft_key}/confirm", method="POST",
                                       payload={"key": "6" * 32, "version": 1})
        assert status == 200, confirmed

    runtime = {"workspace_sessions": True, "builder": ACTIVATION["profile"]}
    config = state / "native-runner.json"
    config.write_text(json.dumps(runtime))
    config.chmod(0o600)
    Daemon(ledger, PROJECT, runtime, Schedule(PROFILE, REVIEW, ()), state / "daemon").tick()
    [launch] = poll(ledger)["jobs"]
    assert launch["status"] == "starting"
    checkout = WorktreeManager(repo).create(state / "order-worktree", branch="task/order")
    value = "incorrect" if candidate_value == "incorrect" else "candidate"
    (checkout / source.name).write_text(value + "\n")
    _git(checkout, "commit", "-am", "candidate order result")
    head = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    data = {"thread": launch["thread"], "run": "order-run", "worktree": str(checkout)}
    assert report(ledger, {"task": launch["task"], **data, "status": "running"}) == {"status": "running"}
    builder = check_workspace_builder(ledger, data)
    assert builder["candidate"] == head
    assert builder["status"] == ("passed" if candidate_value == "candidate" else "failed")

    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    if candidate_value == "candidate":
        assert workspace_runs.handoff(ledger, {**data, "summary": "整车运费候选提交"})["candidate"] == head
    else:
        completion = {"task": launch["task"], **data, "status": "review",
                      "delivery": {"worktree": str(checkout),
                                   "message": {"id": "order-report", "preview": "整车运费断言失败"}}}
        assert report(ledger, completion)["status"] == "checking"
    token = cancel_check.set(lambda: False)
    try:
        workspace_runs._reconcile_delivery(*scheduled[0])
    finally:
        cancel_check.reset(token)
    if candidate_value == "missing-runtime":
        with closing(ledger._connect()) as db:
            policy = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (launch["task"],)).fetchone()[0]
        failure = json.loads(policy)["workspace_run"]
        assert failure["failure_kind"] == "environment" and failure["head"] == head
        executable.write_text(f'#!/bin/sh\nexec "{shutil.which("node")}" "$@"\n')
        executable.chmod(0o755)
        recheck = workspace_runs.recheck(ViewModels(ledger), PROJECT, confirmed["receipt"]["task_key"], "same-candidate")
        assert recheck["status"] == "checking" and recheck["run"] == data["run"]
        token = cancel_check.set(lambda: False)
        try:
            workspace_runs._reconcile_delivery(*scheduled[-1])
        finally:
            cancel_check.reset(token)
    with closing(ledger._connect()) as db:
        stored = db.execute("SELECT * FROM tasks WHERE id=?", (launch["task"],)).fetchone()
        [original] = json.loads(stored["acceptance_criteria_json"])
        assert original["id"] == criterion["id"] and original["argv"] == argv
        policy = json.loads(stored["policy_override_json"])
        job = policy["workspace_run"]
        receipt = db.execute("""SELECT passed,commit_sha,artifact_path FROM evidences
                              WHERE task_id=? AND kind='independent_review'""", (launch["task"],)).fetchone()
    if candidate_value != "incorrect":
        assert job["head"] == head
        assert WorktreeManager(repo).is_ancestor(head, receipt["commit_sha"])
        assert stored["state"] == "Done" and receipt["passed"] == 1
        assert _git(repo, "show", f"autoloop/integration:{source.name}").stdout == "candidate\n"
    else:
        assert stored["state"] == "Ready" and job["status"] == "queued" and job["repair_head"] == head
        failure = policy["execution_history"][-1]
        assert failure["head"] == head and failure["failure_kind"] == "business"
        assert failure["next_action"] == "repair" and failure["failed_assertion"] == criterion["id"]
        assert "whole-trip value" in Path(failure["evidence"]).read_text()
        assert _git(repo, "show", f"autoloop/integration:{source.name}").stdout == "original\n"
        [repair] = poll(ledger)["jobs"]
        assert repair["task"] == launch["task"] and repair["base"] == head
        assert failure["evidence"] in repair["request"] and criterion["id"] in repair["request"]
        (checkout / source.name).write_text("candidate\n")
        _git(checkout, "commit", "-am", "fix the original assertion")
        binding = {field: repair[field] for field in ("task", "thread", "attempt", "fencing_epoch")}
        fixed = {**binding, "run": "repaired-order-run", "worktree": str(checkout)}
        assert report(ledger, {**fixed, "status": "running"}) == {"status": "running"}
        checked = check_workspace_builder(ledger, {field: fixed[field] for field in ("thread", "run", "worktree")})
        assert checked["status"] == "passed", checked
        assert report(ledger, {**fixed, "status": "review", "delivery": {
            "worktree": str(checkout), "message": {"id": "fixed-order", "preview": "整车断言通过"},
        }})["status"] == "checking"
        workspace_runs._reconcile_delivery(*scheduled[-1])
        assert ledger.get_task(launch["task"]).state == "Done"
        assert _git(repo, "show", f"autoloop/integration:{source.name}").stdout == "candidate\n"

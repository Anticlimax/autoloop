import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_web_api import request, running_server

from autoloop_engine.db import Ledger
from autoloop_engine.merge.worktree import _git
from autoloop_engine.models import ProjectBot
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import ViewModels


def checkout(repo, path, base):
    _git(repo, "worktree", "add", "--detach", str(path), base)
    return path


def commit(tree, path, text):
    target = tree / path
    target.parent.mkdir(exist_ok=True, parents=True)
    target.write_text(text)
    _git(tree, "add", "--", path)
    _git(tree, "commit", "-m", "fixture candidate")
    return _git(tree, "rev-parse", "HEAD").stdout.strip()


def deliver(ledger, job, tree, run):
    callback = {
        "task": job["task"], "thread": job["thread"], "attempt": job["attempt"], "run": run,
    }
    assert workspace_runs.report(ledger, {**callback, "status": "running", "worktree": str(tree)})["status"] == "running"
    assert workspace_runs.report(ledger, {**callback, "status": "review", "delivery": {
        "worktree": str(tree), "message": {"id": run + "-message", "preview": "已提交候选"},
    }})["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, job["task"], job["thread"])


def engine(state, monkeypatch):
    runtime = state / "native-runner.json"
    runtime.write_text(json.dumps({"workspace_sessions": True}))
    runtime.chmod(0o600)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *_: None)
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (
            json.dumps({"panel_checks": [{"paths": [], "argv": ["/usr/bin/true"]}]}), PROJECT,
        ))
    return ledger


def test_project_start_keeps_dependency_chain_and_reserves_scope(isolated, monkeypatch):  # noqa: F811
    state, repo = isolated
    ledger = engine(state, monkeypatch)
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=3 WHERE id=?", (PROJECT,))
    api = f"/api/projects/{PROJECT}"
    separate_repo = state / "other-repo"
    _git(repo, "clone", "--local", str(repo), str(separate_repo))
    _git(separate_repo, "branch", "autoloop/integration")
    shared_checkout = checkout(repo, state / "shared-repo", "HEAD")
    for project, project_repo in (("other", separate_repo), ("shared", shared_checkout)):
        ledger.create_project(ProjectBot(project, project, project, "synthetic", str(project_repo),
                                         "main", "autoloop/integration"))
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=(SELECT policy_json FROM projects WHERE id=?) WHERE id IN ('other','shared')",
                   (PROJECT,))
    projection = {"project_roots": [str(path) for path in (repo, separate_repo, shared_checkout)]}
    with running_server(ledger, approver="host") as port:
        def post(path, payload):
            status, body, _ = request(port, path, method="POST", payload=payload)
            assert status == 200, body
            return body

        def card(key, **fields):
            return {"key": key, "title": key, "deliverable": "code", **fields}

        def move_to_todo(key, **changes):
            path = f"/api/tasks/{key}"
            status, detail, _ = request(port, path)
            assert status == 200, detail
            post(path + "/update", {"version": detail["version"], "changes": {"state": "Todo", **changes}})

        first, same, chain, separate, unknown = [item["task_key"] for item in post(api + "/backlog", {
            "cards": [
                card("first", write_scope=["source.txt"]),
                card("same", description="修改范围：`source.txt`"),
                card("downstream", after=["first"], write_scope=["new.txt"]),
                card("separate", write_scope=["follow.txt"]),
                card("unknown"),
            ],
        })["cards"]]
        for key in (first, same, separate, unknown):
            move_to_todo(key)
        move_to_todo(chain, priority=1)
        launch = {"key": "project", "agent": "workspace:codex/fixture", "effort": "high"}
        status, preflight, _ = request(port, api + "/preflight")
        assert status == 200, preflight
        preview = preflight["pickup_preview"]["cards"]
        assert [card["task_key"] for card in preview] == [first, chain, same, separate, unknown]
        assert "等待前置任务" in preview[1]["prerequisite_issue"]
        assert post(api + "/start", launch)["cards"] == []
        [other_task] = post("/api/projects/other/backlog", {
            "cards": [card("other", write_scope=["source.txt"])],
        })["cards"]
        move_to_todo(other_task["task_key"])
        post("/api/projects/other/start", launch)
        [shared_task] = post("/api/projects/shared/backlog", {
            "cards": [card("shared", write_scope=["source.txt"])],
        })["cards"]
        move_to_todo(shared_task["task_key"])
        post("/api/projects/shared/start", launch)
        other = other_task["task_key"]
        shared = shared_task["task_key"]
        jobs = {job["task"]: job for job in post("/api/workspace/poll", projection)["jobs"]}
        assert set(jobs) == {first, separate, other}
        board = ViewModels(ledger).board(PROJECT)
        labels = {task["task_key"]: task["status_label"]
                  for column in board["columns"] for task in column["tasks"]}
        assert labels[first] == "进行中"
        assert labels[chain] == "等待前置任务"

        first_tree = checkout(repo, state / "first", jobs[first]["base"])
        upstream = commit(first_tree, "source.txt", "upstream delivered\n")
        post(api + "/queue", {"action": "pause"})
        deliver(ledger, jobs[first], first_tree, "run-first")
        assert {job["task"] for job in post("/api/workspace/poll", projection)["jobs"]} == {separate, other, shared}
        post(api + "/queue", {"action": "resume"})

        next_jobs = {job["task"]: job for job in post("/api/workspace/poll", projection)["jobs"]}
        assert set(next_jobs) == {chain, separate, other, shared}
        assert _git(repo, "merge-base", "--is-ancestor", upstream, next_jobs[chain]["base"]).returncode == 0
        shared_tree = checkout(repo, state / "shared-task", next_jobs[shared]["base"])
        commit(shared_tree, "source.txt", "shared behavior\n")
        deliver(ledger, next_jobs[shared], shared_tree, "run-shared")
        next_jobs = {job["task"]: job for job in post("/api/workspace/poll", projection)["jobs"]}
        assert set(next_jobs) == {same, chain, separate, other}
        assert "workspace_run" not in _pickup_policy(ledger, unknown)


def test_scope_confirmation_rechecks_same_candidate(isolated, monkeypatch):  # noqa: F811
    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    with running_server(ledger, approver="host") as port:
        def post(path, payload):
            status, body, _ = request(port, path, method="POST", payload=payload)
            assert status == 200, body
            return body

        api = f"/api/projects/{PROJECT}"
        batch = [{"key": "scope", "title": "scope", "write_scope": ["follow.txt"], "deliverable": "code"}]
        [task] = post(api + "/backlog", {"cards": batch})["cards"]
        task_key = task["task_key"]
        post(api + "/start", {"key": "start", "agent": "workspace", "task": task_key})
        projection = {"project_roots": [str(repo)]}
        [job] = post("/api/workspace/poll", projection)["jobs"]
        tree = checkout(repo, state / "scope", job["base"])
        candidate = commit(tree, "source.txt", "new behavior\n")
        deliver(ledger, job, tree, "original")
        detail = views.task_detail(task_key)
        assert detail["execution"]["head"] == candidate
        assert detail["execution"]["scope_outside"] == ["source.txt"]
        post(f"/api/tasks/{task_key}/update", {
            "version": detail["version"], "changes": {"write_scope": ["source.txt", "follow.txt"]},
        })
        assert post("/api/workspace/poll", projection)["jobs"] == []
        workspace_runs._reconcile_delivery(ledger, task_key, job["thread"])
        result = views.task_detail(task_key)["execution"]
        assert (result["status"], result["head"], result["run_id"]) == ("done", candidate, "original")


@pytest.mark.parametrize("legacy,revised_passes", [(True, False), (False, True)])
def test_recheck_cancelled_browser_repair_uses_original_run(isolated, monkeypatch, legacy, revised_passes):
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    trace = state / "scenarios-run"
    driver = state / "run-scenarios.py"
    driver.write_text("""import os, sys
from pathlib import Path
trace, revision, result, scenario = sys.argv[1:]
with open(trace, 'a') as stream:
    stream.write(revision + '\\n')
failure = '<failure message="original assertion"/>' if result == 'fail' else ''
Path(os.environ['AUTOLOOP_JUNIT']).write_text(
    f'<testsuite><testcase name="{scenario}">{failure}</testcase></testsuite>')
sys.exit(bool(failure))
""")
    api = f"/api/projects/{PROJECT}"

    def register(revision, result, scenario="overview"):
        profile = {"channel": "browser", "revision": revision, "scenarios": [scenario],
                   "probe": ["/usr/bin/true"],
                   "command": [sys.executable, str(driver), str(trace), revision, result, scenario]}
        register_contracts(ledger, PROJECT, {"verification_profiles": {"desktop": profile},
                           "workspace_checks": {task: {"spec_version": 1, "verification_profile": "desktop"}}})

    def read_policy():
        with closing(ledger._connect()) as db:
            return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()[0])

    with running_server(ledger, approver="host") as port:
        def post(path, payload, expected=200):
            status, body, _ = request(port, path, method="POST", payload=payload)
            assert status == expected, body
            return body

        [card] = post(api + "/backlog", {"cards": [
            {"key": "browser", "title": "overview", "write_scope": ["overview.py"],
             "deliverable": "browser", "intent": "change_behavior"}
        ]})["cards"]
        task = card["task_key"]
        register("1", "fail")
        post(api + "/start", {"key": "start", "agent": "workspace", "task": task})
        [job] = post("/api/workspace/poll", {"project_roots": [str(repo)]})["jobs"]
        tree = checkout(repo, state / "original", job["base"])
        head = commit(tree, "overview.py", "# Overview candidate\n")
        deliver(ledger, job, tree, "original-run")
        assert views.task_detail(task)["execution"]["status"] == "queued"
        policy = read_policy()
        original = policy["execution_history"][-1]
        assert original["failure_kind"] == "business" and original["head"] == head
        report_path = Path(original["evidence"]).with_name("scenarios.xml")
        first_report = report_path.read_bytes()
        if legacy:
            # Existing cancelled repairs retained these fields before full receipts were archived.
            policy["execution_history"][-1] = {field: original[field] for field in
                ("thread", "run", "profile", "status", "reason", "head", "outcome")}
            with ledger._write() as db:
                db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (json.dumps(policy), task))
        path = f"{api}/tasks/{task}"
        assert post(path + "/stop", {"key": "stop"})["status"] == "stopped"
        stopped = read_policy()
        post(path + "/recheck", {"key": "no-revision"}, 400)
        register("2", "pass", "different")
        post(path + "/recheck", {"key": "different", "verification_revision": "2"}, 400)
        assert read_policy() == stopped and trace.read_text().splitlines() == ["1"]
        register("2", "pass" if revised_passes else "fail")
        payload = {"key": "corrected", "verification_revision": "2"}
        assert post(path + "/recheck", payload)["status"] == "checking"
        assert post(path + "/recheck", payload)["status"] == "checking"
        workspace_runs._reconcile_delivery(ledger, task, job["thread"])

    final = read_policy()
    resumed = final["workspace_run"]
    assert (resumed["head"], resumed["thread"], resumed["run"]) == (head, job["thread"], "original-run")
    assert resumed["status"] == ("done" if revised_passes else "failed")
    assert resumed["failure_kind"] == (None if revised_passes else "business")
    assert len(resumed["rechecks"]) == 1 and resumed["rechecks"][0]["outcome"] == original["outcome"]
    assert final["first_delivery"] == policy["first_delivery"] and final["workspace_reworks"] == 1
    assert final["execution_history"][-1]["status"] == "stopped"
    assert trace.read_text().splitlines() == ["1", "2"] and report_path.read_bytes() == first_report
    integrated = _git(repo, "merge-base", "--is-ancestor", head, "autoloop/integration", check=False)
    assert (integrated.returncode == 0) == revised_passes


@pytest.mark.parametrize("case", ["resolved", "outside_scope", "rewound"])
def test_single_conflict_continuation_keeps_original_run_and_evidence(isolated, monkeypatch, case):  # noqa: F811
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    [card] = create_cards(views, PROJECT, {"cards": [
        {"key": "conflicted", "title": "冲突候选", "deliverable": "code", "write_scope": ["source.txt"]},
    ]}, "host")["cards"]
    key = card["task_key"]
    request_start(views, PROJECT, {"key": "start", "agent": "workspace:codex/fixture", "task": key},
                  "host", state / "native-runner.json")
    [job] = workspace_runs.poll(ledger)["jobs"]
    original = checkout(repo, state / "candidate", job["base"])
    original_head = commit(original, "source.txt", "candidate behavior\n")
    baseline = commit(repo, "source.txt", "integrated behavior\n")
    _git(repo, "update-ref", "refs/heads/autoloop/integration", baseline, job["base"])
    deliver(ledger, job, original, "original-run")
    first = views.task_detail(key)["execution"]["integration_conflict"]
    conflict_log = Path(first["evidence"]).read_bytes()
    assert b"source.txt" in conflict_log and first["head"] == original_head

    [resume] = workspace_runs.poll(ledger)["jobs"]
    assert (resume["task"], resume["thread"]) == (key, job["thread"])
    assert resume["base"] == original_head and resume["resume_worktree"] == str(original)
    assert resume["attempt"] != job["attempt"] and baseline in resume["request"]
    assert workspace_runs.poll(ledger)["jobs"][0]["attempt"] == resume["attempt"]
    assert workspace_runs.report(ledger, {"task": key, "thread": job["thread"], "attempt": job["attempt"],
                                          "run": "original-run", "status": "failed"})["status"] == "starting"

    assert _git(original, "merge", "--no-edit", baseline, check=False).returncode == 1
    resolved = commit(original, "source.txt", "integrated behavior\ncandidate behavior\n")
    if case == "outside_scope":
        resolved = commit(original, "follow.txt", "unapproved edit\n")
    elif case == "rewound":
        from autoloop_engine.web_api.workspace_checks import Refinery

        merge = Refinery.merge

        def rewind_before_final_merge(refinery, *args, **kwargs):
            monkeypatch.setattr(Refinery, "merge", merge)
            _git(repo, "update-ref", "refs/heads/autoloop/integration", job["base"], baseline)
            return merge(refinery, *args, **kwargs)

        monkeypatch.setattr(Refinery, "merge", rewind_before_final_merge)
    deliver(ledger, resume, original, "conflict-run")
    final = views.task_detail(key)["execution"]
    if case != "resolved":
        assert (final["status"], final["head"]) == ("failed", original_head)
        assert _git(repo, "rev-parse", "autoloop/integration").stdout.strip() == (job["base"] if case == "rewound" else baseline)
        result = workspace_runs.recheck(views, PROJECT, key, "repeat")
        if case == "rewound":
            assert result["status"] == "checking"
            workspace_runs._reconcile_delivery(ledger, key, job["thread"])
            assert views.task_detail(key)["execution"]["head"] == original_head
            assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate behavior\n"
        else:
            assert result["status"] == "failed" and result["head"] == original_head
    else:
        assert final["status"] == "done" and final["head"] == resolved
        assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "integrated behavior\ncandidate behavior\n"
    assert Path(first["evidence"]).read_bytes() == conflict_log
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (key,)).fetchone()[0])
    assert policy["workspace_reworks"] == 1
    assert policy["execution_history"][0]["run"] == "original-run"
    assert policy["workspace_run"]["integration_conflicts"] == [first]
    assert workspace_runs.poll(ledger) == {"jobs": []}


def test_project_pickup_skips_external_human_gates_and_never_auto_closes_them(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    created = create_cards(views, PROJECT, {"cards": [
        {
            "key": "ext-gate",
            "title": "外部阻塞｜财务拍板 Q26 跨零点、现金隐藏与税码字段",
            "description": "【外部人工门控 · 阻塞一期 1C 上线】待财务签认。",
            "deliverable": "file",
        },
        {
            "key": "normal-code",
            "title": "一期1A｜普通研发卡",
            "deliverable": "code",
            "write_scope": ["source.txt"],
        },
        {"key": "roadmap", "title": "二期｜规划池", "write_scope": ["roadmap.txt"]},
        {"key": "deferred", "title": "三期｜远期", "write_scope": ["later.txt"]},
    ]}, "host")["cards"]
    ext_key, code_key, roadmap_key, deferred_key = [card["task_key"] for card in created]
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Todo' WHERE id IN (?, ?, ?)", (ext_key, code_key, deferred_key))
        db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json, '$.deferred_scope', json('true')) "
                   "WHERE id IN (?, ?)", (roadmap_key, deferred_key))

    pre = preflight(views, PROJECT, runner)
    issues = {card["task_key"]: card["issue"] for card in pre["cards"]}
    assert "外部人工门控" in (issues[ext_key] or "")
    assert issues[code_key] is None
    preview = pre["pickup_preview"]
    assert [card["task_key"] for card in preview["cards"]] == [code_key]
    assert [(card["task_key"], card["issue"]) for card in preview["skipped_external"]] == [(ext_key, issues[ext_key])]
    assert preview["planning_pool_count"] == 2
    assert pre["baseline_behind_default"] == 0 and pre["baseline_issue"] is None

    started = request_start(views, PROJECT, {"key": "project-pickup", "agent": "workspace:codex/fixture"}, "host", runner)
    by_key = {card["task_key"]: card for card in started["cards"]}
    assert by_key[ext_key]["status"] == "unavailable"
    assert "workspace_run" not in _pickup_policy(ledger, code_key)

    # Even if started explicitly by task key, an external human-gate card must stay in review, never auto-Done.
    request_start(views, PROJECT, {"key": "explicit-ext", "agent": "workspace:codex/fixture", "task": ext_key}, "host", runner)
    jobs = {job["task"]: job for job in workspace_runs.poll(ledger)["jobs"]}
    assert ext_key in jobs
    tree = checkout(repo, state / "ext-tree", jobs[ext_key]["base"])
    commit(tree, "docs-checklist.md", "已整理财务缺项清单\n")
    deliver(ledger, jobs[ext_key], tree, "ext-run")
    detail = views.task_detail(ext_key)
    assert detail["execution"]["status"] == "review"
    assert "外部人工门控" in (detail["execution"]["issue"] or "")
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT state FROM tasks WHERE id=?", (ext_key,)).fetchone()[0] == "InReview"

    explicit = request_start(views, PROJECT, {
        "key": "explicit-roadmap", "agent": "workspace:codex/fixture", "task": roadmap_key,
    }, "host", runner)
    [card] = explicit["cards"]
    assert (explicit["scope"], card["task_key"], card["status"]) == ("task", roadmap_key, "queued")


@pytest.mark.parametrize("entrypoint", ["backlog", "graph"])
def test_created_lanes_keep_project_pickup_to_runnable_cards(isolated, monkeypatch, entrypoint):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.graph import apply_proposal
    from autoloop_engine.web_api.starts import StartUnavailable, preflight, request_start

    state, _ = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    cards = [
        {"title": "增加订单地址校验", "description": "缺少收件地址时提示补齐。", "lane": "run_queue",
         "write_scope": ["source.txt"], "acceptance": [
             {"id": "address", "method": "inspect", "target": "source.txt",
              "operator": "contains", "expected": "address required"},
         ]},
        {"title": "确认跨日订单", "description": "等待财务签认订单日期口径。", "lane": "external_wait"},
        {"title": "支持多币种订单", "description": "二期再评估币种范围。", "lane": "roadmap"},
    ]
    if entrypoint == "backlog":
        # Older tool clients can send an explicit lane and scope through the description.
        code = {key: value for key, value in cards[0].items() if key not in {"lane", "write_scope"}}
        code["description"] = "lane: run_queue\n缺少收件地址时提示补齐。\n修改范围：`source.txt`"
        body = {"cards": [
            {**card, "key": f"lane-{index}"} for index, card in enumerate([code, *cards[1:]])
        ]}
        for invalid, error in (
            ({"lane": "unknown"}, "lane"),
            ({"lane": "run_queue"}, "修改范围"),
            ({"lane": "run_queue", "write_scope": ["source.txt"]}, "自动验收"),
        ):
            with pytest.raises(ValueError, match=error):
                create_cards(views, PROJECT, {"cards": [
                    *body["cards"], {"key": "invalid", "title": "补齐订单", "description": "核对输入。", **invalid},
                ]}, "host")
            assert views.graph(PROJECT)["nodes"] == {}
        created = create_cards(views, PROJECT, body, "host")
        assert create_cards(views, PROJECT, body, "host") == created
        run, gate, later = [item["task_key"] for item in created["cards"]]
    else:
        result = apply_proposal(views, PROJECT, {
            "key": "create-lanes", "revision": views.graph(PROJECT)["revision"],
            "actions": [{**card, "op": "create_task", "group": "企微录单", "reason": "订单规划"} for card in cards],
        }, "host")
        run, gate, later = [item["task"] for item in result["applied"]]

    nodes = views.graph(PROJECT)["nodes"]
    assert (nodes[run]["state"], nodes[gate]["state"], nodes[later]["state"]) == ("Todo", "Blocked", "Backlog")
    assert nodes[gate]["manual_gate"] is True
    assert nodes[later]["deferred_scope"] is True
    assert nodes[run]["scope"] == ["source.txt"]
    assert workspace_runs.poll(ledger) == {"jobs": []}
    pickup = preflight(views, PROJECT, runner)["pickup_preview"]
    assert [card["task_key"] for card in pickup["cards"]] == [run]
    assert [card["task_key"] for card in pickup["skipped_external"]] == [gate]
    assert pickup["planning_pool_count"] == 1
    agent = {"agent": "workspace:codex/fixture"}
    launched = request_start(views, PROJECT, {**agent, "key": "pickup-lanes"}, "host", runner)
    assert {card["task_key"]: card["status"] for card in launched["cards"]} == {
        gate: "unavailable",
    }
    with pytest.raises(StartUnavailable, match="Blocked"):
        request_start(views, PROJECT, {**agent, "key": "target-gate", "task": gate}, "host", runner)
    assert [job["task"] for job in workspace_runs.poll(ledger)["jobs"]] == [run]
    with closing(ledger._connect()) as db:
        assert _pickup_policy(ledger, run)["workspace_run"]["status"] == "starting"
        for task, flag, expected in ((gate, "manual_gate", "Blocked"), (later, "deferred_scope", "Backlog")):
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
            policy = json.loads(row["policy_override_json"])
            assert row["state"] == expected and row["completed_at"] is None
            assert policy[flag] is True and "workspace_run" not in policy and "start_request" not in policy


def test_native_project_pickup_prepares_ready_and_keeps_legacy_backlog_parked(isolated, monkeypatch):
    from autoloop_engine.daemon.queued_starts import prepare_next
    from autoloop_engine.merge.worktree import WorktreeManager
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    ready, backlog = [card["task_key"] for card in create_cards(views, PROJECT, {"cards": [
        {"key": "ready", "title": "登记回归", "mode": "regression"},
        {"key": "legacy", "title": "规划回归", "mode": "regression"},
    ]}, "host")["cards"]]
    request_start(views, PROJECT, {"key": "old", "agent": "local-checks", "task": backlog}, "host", runner)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Ready' WHERE id=?", (ready,))
        db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json, "
                   "'$.start_request.scope', 'project') WHERE id=?", (backlog,))
    worktrees = WorktreeManager(repo)
    assert not prepare_next(ledger, PROJECT, worktrees, tuple)

    preview = preflight(views, PROJECT, runner)["pickup_preview"]
    [card] = preview["cards"]
    assert (card["task_key"], card["state"]) == (ready, "Ready")
    started = request_start(views, PROJECT, {"key": "new", "agent": "local-checks"}, "host", runner)
    assert started["auto_pickup"] and started["cards"] == []
    assert prepare_next(ledger, PROJECT, worktrees, tuple)
    assert not prepare_next(ledger, PROJECT, worktrees, tuple)

    request_start(views, PROJECT, {"key": "manual", "agent": "local-checks", "task": backlog}, "host", runner)
    assert prepare_next(ledger, PROJECT, worktrees, tuple)


def test_unresolved_blocker_reply_prevents_auto_done_without_business_checks(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api import workspace_checks
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json='{}' WHERE id=?", (PROJECT,))
    # Simulate an unrelated project regression command that exits 0.
    monkeypatch.setattr(
        workspace_checks,
        "project_verification",
        lambda slug, repo_path: {"name": "unrelated-regression", "command": ("/usr/bin/true",)},
    )
    [card] = create_cards(views, PROJECT, {"cards": [
        {"key": "unverified", "title": "底座｜员工会话与主数据（待联调）"},
    ]}, "host")["cards"]
    key = card["task_key"]
    request_start(views, PROJECT, {"key": "start-unverified", "agent": "workspace:codex/fixture", "task": key}, "host", runner)
    [job] = workspace_runs.poll(ledger)["jobs"]
    tree = checkout(repo, state / "unverified-tree", job["base"])
    commit(tree, "source.txt", "partial local sync\n")
    callback = {"task": job["task"], "thread": job["thread"], "attempt": job["attempt"], "run": "run-1"}
    assert workspace_runs.report(ledger, {**callback, "status": "running", "worktree": str(tree)})["status"] == "running"
    assert workspace_runs.report(ledger, {**callback, "status": "review", "delivery": {
        "worktree": str(tree),
        "message": {
            "id": "msg-blocked",
            "preview": "真实联调仍待确认 OpenSES TEST 应用与授权。本轮未取得宿主通过回执，未执行 AutoLoop 交回。",
        },
    }})["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, job["task"], job["thread"])
    detail = views.task_detail(key)
    assert detail["execution"]["status"] == "review"
    assert "阻塞或未完成验收" in (detail["execution"]["issue"] or "")
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT state FROM tasks WHERE id=?", (key,)).fetchone()[0] == "InReview"
    assert _git(repo, "show", "autoloop/integration:source.txt").stdout != "partial local sync\n"


def test_project_pickup_rejects_stale_integration_behind_default_branch(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import (
        StartUnavailable,
        preflight,
        request_start,
    )

    state, repo = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    [card] = create_cards(views, PROJECT, {"cards": [
        {"key": "stale-test", "title": "普通研发卡", "deliverable": "code"},
    ]}, "host")["cards"]
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Todo' WHERE id=?", (card["task_key"],))
    # Advance default branch (main) ahead of autoloop/integration.
    (repo / "master-only.txt").write_text("ahead on default branch\n")
    _git(repo, "add", "master-only.txt")
    _git(repo, "commit", "-m", "advance default branch")

    pre = preflight(views, PROJECT, runner)
    assert pre["baseline_behind_default"] == 1
    assert "落后于主分支" in (pre["baseline_issue"] or "")
    assert "落后于主分支" in (pre["cards"][0]["issue"] or "")
    assert pre["pickup_preview"]["cards"] == []

    with pytest.raises(StartUnavailable, match="落后于主分支"):
        request_start(views, PROJECT, {"key": "stale-pickup", "agent": "workspace:codex/fixture"}, "host", runner)


def test_local_unregistered_command_acceptance_runs_without_pre_registration(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start

    state, _ = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)
    runner = state / "native-runner.json"
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json='{}' WHERE id=?", (PROJECT,))
    [card] = create_cards(views, PROJECT, {"cards": [
        {
            "key": "local-cmd",
            "title": "普通本地命令验收卡",
            "deliverable": "code",
            "acceptance": [
                {
                    "id": "py-ok",
                    "method": "command",
                    "argv": ["python3", "-c", "print('ok')"],
                    "operator": "exit_code",
                    "expected": 0,
                }
            ],
        }
    ]}, "host")["cards"]
    key = card["task_key"]
    pre = preflight(views, PROJECT, runner)
    assert pre["cards"][0]["issue"] is None
    started = request_start(
        views, PROJECT, {"key": "start-local-cmd", "agent": "workspace:codex/fixture", "task": key}, "host", runner
    )
    assert started["cards"][0]["status"] == "queued"




def _pickup_policy(ledger, task):
    with closing(ledger._connect()) as db:
        return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()[0])


@pytest.fixture
def dispatch_pickup(isolated, monkeypatch):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import control_queue, request_start

    state, _ = isolated
    ledger = engine(state, monkeypatch)
    views = ViewModels(ledger)

    def create(*cards):
        return [card["task_key"] for card in create_cards(views, PROJECT, {"cards": [
            {"key": str(i), "title": f"任务 {i}", "write_scope": [f"source-{i}.txt"], "deliverable": "text", **card}
            for i, card in enumerate(cards)
        ]}, "host")["cards"]]

    def start(key, task=None):
        payload = {"key": key, "agent": "workspace:codex/fixture"}
        if task:
            payload["task"] = task
        return request_start(views, PROJECT, payload, "host", state / "native-runner.json")

    def queue(action):
        return control_queue(views, PROJECT, {"action": action}, "host")

    return ledger, create, start, queue


@pytest.mark.parametrize(("card", "lane"), [
    ({"title": "外部阻塞｜等财务确认"}, "external_wait"),
    ({"description": "交付前先处理\n外部阻塞：等待对方签认"}, "external_wait"),
    ({}, "roadmap"),
])
def test_dispatch_time_pickup_skips_legacy_queued_lanes(dispatch_pickup, card, lane):
    ledger, create, start, queue = dispatch_pickup
    [task] = create(card)
    start("old", task)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state=?,policy_override_json=json_set(policy_override_json, "
                   "'$.start_request.scope','project') WHERE id=?", (
                       "Ready" if lane == "external_wait" else "Backlog", task,
                   ))
    queue("pause")
    queue("resume")
    assert workspace_runs.poll(ledger) == {"jobs": []}
    policy = _pickup_policy(ledger, task)
    assert policy["lane"] == lane
    assert policy["workspace_run"]["status"] == "queued"


def test_dispatch_time_pickup_reserves_next_runnable_card_only_in_poll(dispatch_pickup):
    ledger, create, start, _ = dispatch_pickup
    first, downstream, remaining, roadmap = create({}, {"after": ["0"]}, {}, {})
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=1 WHERE id=?", (PROJECT,))
        db.execute("UPDATE tasks SET state='Todo' WHERE id IN (?,?,?)", (first, downstream, remaining))
        db.execute("UPDATE tasks SET priority=1 WHERE id=?", (downstream,))
        # A valid lane wins over old wording or flags.
        db.execute("UPDATE tasks SET title='外部阻塞｜旧标题', policy_override_json=json_set("
                   "policy_override_json,'$.lane','run_queue') WHERE id=?", (first,))
    assert workspace_runs.poll(ledger) == {"jobs": []}
    assert start("enable")["auto_pickup"] is True
    for task in (first, downstream, remaining, roadmap):
        assert {"start_request", "workspace_run"}.isdisjoint(_pickup_policy(ledger, task))

    [job] = workspace_runs.poll(ledger)["jobs"]
    assert job["task"] == first and job["status"] == "starting"
    assert _pickup_policy(ledger, first)["start_request"]["scope"] == "project"
    for task in (downstream, remaining, roadmap):
        assert {"start_request", "workspace_run"}.isdisjoint(_pickup_policy(ledger, task))
    assert _pickup_policy(ledger, roadmap)["lane"] == "roadmap"


def test_dispatch_time_pickup_emergency_stop_clears_only_unstarted_project_queue(dispatch_pickup):
    ledger, create, start, queue = dispatch_pickup
    old_workspace, old_native, explicit = create({}, {}, {})
    for i, task in enumerate((old_workspace, old_native, explicit)):
        start(f"old-{i}", task)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=json_set(policy_override_json,"
                   "'$.start_request.scope','project') WHERE id IN (?,?)", (old_workspace, old_native))
        db.execute("UPDATE tasks SET policy_override_json=json_remove(policy_override_json, "
                   "'$.workspace_run') WHERE id=?", (old_native,))
    start("enable")
    assert queue("stop")["paused"]
    for task in (old_workspace, old_native):
        assert {"workspace_run", "start_request"}.isdisjoint(_pickup_policy(ledger, task))
    assert _pickup_policy(ledger, explicit)["workspace_run"]["status"] == "queued"
    queue("resume")
    assert [job["task"] for job in workspace_runs.poll(ledger)["jobs"]] == [explicit]


def test_dispatch_time_pickup_exact_start_only_queues_the_named_card(dispatch_pickup):
    ledger, create, start, _ = dispatch_pickup
    selected, sibling = create({}, {})
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Todo' WHERE id IN (?,?)", (selected, sibling))
    [card] = start("single", selected)["cards"]
    assert (card["task_key"], card["status"]) == (selected, "queued")
    assert _pickup_policy(ledger, selected)["start_request"]["scope"] == "task"
    assert {"workspace_run", "start_request"}.isdisjoint(_pickup_policy(ledger, sibling))
    assert [job["task"] for job in workspace_runs.poll(ledger)["jobs"]] == [selected]
    assert _pickup_policy(ledger, selected)["lane"] == _pickup_policy(ledger, sibling)["lane"] == "run_queue"

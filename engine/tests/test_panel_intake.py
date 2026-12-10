import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from itertools import count
from threading import Thread

import pytest

from autoloop_engine.bots.storage import BotStore
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.models import ProjectBot
from autoloop_engine.planner.intake import draft_plan
from autoloop_engine.planner.recon import Recon
from autoloop_engine.web_api.graph import GRAPH_ANALYSIS_OUTPUT
from autoloop_engine.web_api.intake import PanelIntake, intake_payload
from autoloop_engine.web_api.server import ConsoleServer

RAW = "在项目概览增加刷新提醒\n请保留原来的筛选条件。"
FORM = {
    "environment": "本机桌面工作台",
    "acceptance": "包含：上次刷新",
    "entry": "项目总览",
    "example": "选中进行中的项目后点击刷新",
    "preserve": "继续按进行中筛选",
    "parallel": False,
}
KEY = "1" * 32


@pytest.fixture
def recon():
    return Recon(
        "a" * 40,
        frozenset({"web/overview.ts", "srv/feed.py", "srv/report.py"}),
        frozenset({".", "web", "srv"}),
        frozenset(),
        {"MEMORY.md": "项目总览由 web/overview.ts 维护。"},
        (), (), 3, frozenset(),
    )


def test_repository_plan_records_usage_and_separates_tolerance(recon):
    draft = draft_plan(recon, RAW, {**FORM, "tolerance": "允许按钮留白略有不同"})
    assert draft["issues"] == []
    assert len(draft["steps"]) == 1
    assert not draft["plan"]["children"]
    step = draft["plan"]["parent"]
    assert step["write_scope"] == ["web/overview.ts"]
    usage = step["acceptance"][0]["use_case"]
    assert usage["original_request"] == RAW
    assert usage["environment"] == FORM["environment"]
    assert usage["entry"] == "项目总览"
    assert usage["example"] == FORM["example"]
    assert usage["result"] == FORM["acceptance"]
    assert usage["preserve"] == FORM["preserve"]
    assert draft["notes"] == "允许按钮留白略有不同"
    assert "tolerance" not in usage


def test_parallel_correction_drops_sequencing_and_keeps_hard_inputs(recon):
    form = {
        **FORM,
        "clarification": (
            "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)\n"
            "工作项：维护报表 (srv/report.py)\n硬前置：刷新项目 → 维护报表\n"
            "前置文件：srv/contract.json\n等待任务：确认字段"
        ),
    }
    serial = draft_plan(recon, RAW, form)
    parallel = draft_plan(recon, RAW, {**form, "parallel": True})
    assert serial["plan"]["parallelism"] == 2
    assert parallel["plan"]["parallelism"] == 2
    assert serial["steps"][1]["after"] == []
    assert parallel["steps"][1]["after"] == []
    assert parallel["steps"][2]["after"] == ["work-2"]
    assert parallel["products"] == ["srv/contract.json"]
    assert parallel["waits"] == ["确认字段"]


@pytest.mark.parametrize("patch", [
    {"clarification": "工作项：调整权限 (srv/feed.py)\n需要生产发布"},
    {"clarification": "工作项：补状态 (srv/feed.py)\n硬前置：补状态 → 补状态"},
    {"clarification": "工作项：找不到入口 (outside/code.py)"},
    {"entry": "菜单里找不到的入口"},
])
def test_unresolved_or_gated_changes_never_get_an_executable_plan(recon, patch):
    proposed = draft_plan(recon, RAW, {**FORM, **patch})
    assert proposed["plan"] is None
    assert proposed["issues"]


@pytest.mark.parametrize("bad", [
    b'{"key": "x", "key": "xx"}',
    b'{"key": "x", "version": true}',
    b'{"key": "x", "version": 1, "approver": "owner"}',
    b"[]",
])
def test_confirmation_payload_rejects_malformed_requests(bad):
    with pytest.raises(ValueError):
        intake_payload(bad, "confirm")


def _git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


@pytest.fixture
def service(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Intake Fixture")
    _git(root, "config", "user.email", "fixture@example.test")
    (root / "web").mkdir()
    (root / "srv").mkdir()
    (root / "MEMORY.md").write_text("项目总览由 web/overview.ts 维护。", encoding="utf-8")
    (root / "web" / "overview.ts").write_text("export const name = '项目总览';")
    for name in ("feed.py", "report.py", "contract.json"):
        (root / "srv" / name).write_text("{}")
    _git(root, "add", ".")
    _git(root, "commit", "--no-gpg-sign", "-m", "project fixture")
    _git(root, "branch", "autoloop/integration")
    start = datetime(2026, 10, 1, 1, 3, 5, tzinfo=UTC)
    ticks = (start + timedelta(seconds=i) for i in count())
    ledger = Ledger(tmp_path / "isolated.sqlite", clock=lambda: next(ticks))
    ledger.create_project(ProjectBot(
        "project", "engine", "工作台", "local", str(root), "main",
        "autoloop/integration", max_concurrent=3,
    ))
    return PanelIntake(ledger, "local-owner")


@pytest.fixture
def loopback(service):
    with ConsoleServer(service.ledger, port=0, approver=service.approver,
                       workbench_environment_id="intake-fixture") as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def request(path, body=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=12)
            try:
                if body is None:
                    conn.request("GET", path)
                else:
                    conn.request("POST", path, json.dumps(body), {
                        "Content-Type": "application/json", "X-AutoLoop-Environment-Id": "intake-fixture",
                    })
                reply = conn.getresponse()
                return reply.status, json.load(reply)
            finally:
                conn.close()

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.slow
def test_loopback_simple_intake_replays_unknown_result_after_reload(service, loopback):
    body = {"key": KEY, "project": "engine", "original_request": RAW, "form": FORM}
    endpoint = f"/api/intake/{KEY}"
    assert loopback("/api/intake", {**body, "project": "missing"})[0] == 404
    assert loopback("/api/intake", {**body, "form": {**FORM, "parallel": "no"}})[0] == 400
    assert loopback(f"/api/intake/{'0' * 32}")[0] == 404
    status, draft = loopback("/api/intake", body)
    assert status == 200
    assert datetime.fromisoformat(draft["first_submitted_at"]) == datetime(2026, 10, 1, 1, 3, 6, tzinfo=UTC)
    assert draft["original_request"] == RAW
    assert draft["plan"]["can_confirm"] and not draft["receipt"]
    assert loopback("/api/intake", body) == (200, draft)
    with closing(service.ledger._connect()) as db:
        assert db.execute("SELECT state FROM tasks").fetchall()[0][0] == "Inbox"
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
    confirmation = {"key": "2" * 32, "version": 1}
    # Both callers submit the same key even if the first response is lost.
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(loopback, endpoint + "/confirm", confirmation) for _ in range(2)
        ]
        results = [future.result() for future in futures]
    assert results[0] == results[1]
    status, confirmed = results[0]
    assert status == 200 and confirmed["receipt"]
    assert loopback(endpoint) == (200, confirmed)
    only = confirmed["receipt"]["tasks"]
    assert len(only) == 1
    assert loopback(f"/api/tasks/{only[0]['task_key']}")[0] == 200
    with closing(service.ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM approvals WHERE consumed_at IS NOT NULL").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM tasks WHERE state = 'Ready'").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM acceptance_mappings").fetchone()[0] == 1
    assert loopback(endpoint + "/confirm", {**confirmation, "version": 2})[0] == 400
    changed = {
        "key": "3" * 32, "version": 1, "reason": "改用另一个代表输入",
        "form": {**FORM, "example": "切换另一项目后点刷新"},
    }
    status, revised = loopback(endpoint + "/revise", changed)
    assert status == 200 and revised["version"] == 2 and revised["receipt"] is None
    assert loopback(endpoint + "/revise", changed) == (200, revised)
    assert revised["first_submitted_at"] == draft["first_submitted_at"]
    assert revised["previous_receipts"][0]["task_key"] == only[0]["task_key"]
    assert loopback(endpoint + "/confirm", {"key": "4" * 32, "version": 2})[0] == 400
    status, old = loopback(endpoint + "/confirm", confirmation)
    assert status == 200 and old["version"] == 1 and old["current_version"] == 2


@pytest.mark.slow
def test_confirm_parallel_revision_persists_real_scheduler_edges(service):
    body = {
        "key": KEY, "project": "engine", "original_request": RAW,
        "form": {**FORM, "clarification": (
            "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)\n"
            "工作项：维护报表 (srv/report.py)\n硬前置：刷新项目 → 维护报表\n"
            "前置文件：srv/contract.json\n等待任务：确认字段"
        )},
    }
    service.ledger.create_task("existing", "project", "确认字段")
    with service.ledger._write() as db:
        db.execute("UPDATE tasks SET archetype = 'contract' WHERE id = 'existing'")
    draft = service.submit(body)
    assert draft["plan"]["can_confirm"]
    revised = service.revise(KEY, {
        "key": "3" * 32, "version": 1, "reason": "同意独立工作并行",
        "form": {**body["form"], "parallel": True},
    })
    assert revised["plan"]["steps"][1]["waits_for"] == ["确认字段"]
    assert revised["plan"]["steps"][2]["waits_for"] == ["刷新项目", "确认字段"]
    assert revised["plan"]["steps"][2]["waits_for_delivery"]
    with pytest.raises(ValueError):
        service.confirm(KEY, {"key": "2" * 32, "version": 1})
    saved = service.confirm(KEY, {"key": "2" * 32, "version": 2})
    assert len(saved["receipt"]["tasks"]) == 3
    with closing(service.ledger._connect()) as db:
        children = db.execute(
            "SELECT * FROM tasks WHERE source_type = 'panel_intake' AND seq_key IS NOT NULL"
        ).fetchall()
        assert {json.loads(row["human_brief_json"])["summary"] for row in children} == {
            "更新提示", "刷新项目", "维护报表",
        }
        assert {row["raw_request"] for row in children} == {RAW}
        assert {row["spec_version"] for row in children} == {2}
        assert {row["state"] for row in children} == {"Todo"}
        assert {row["prerequisites_json"] for row in children} == {'["srv/contract.json"]'}
        assert {json.loads(row["description"])["first_submitted_at"] for row in children} == {
            draft["first_submitted_at"]
        }
        assert len({row["source_ref"] for row in children}) == 1
        assert {tuple(row) for row in db.execute("""
            SELECT t.title, b.title FROM task_dependencies d
            JOIN tasks t ON t.id = d.task_id JOIN tasks b ON b.id = d.blocker_task_id
            WHERE d.relation_type = 'hard_blocks'
        """)} == {
            ("更新提示", "确认字段"), ("刷新项目", "确认字段"),
            ("维护报表", "确认字段"), ("维护报表", "刷新项目"),
        }
        assert db.execute("SELECT count(*) FROM acceptance_mappings").fetchone()[0] == 4


def test_selects_only_registered_checks_for_changed_paths(recon):
    targeted = ("/usr/bin/grep", "-F", "refresh state", "web/overview.ts")
    unrelated = ("/usr/bin/grep", "-F", "report state", "srv/report.py")
    draft = draft_plan(
        recon, RAW, {**FORM, "acceptance": "刷新后显示时间"},
        trusted_checks=((("web",), targeted), (("srv/report.py",), unrelated)),
    )
    assert draft["issues"] == []
    assert [(a["method"], a["argv"]) for a in draft["plan"]["parent"]["acceptance"]] == [
        ("command", list(targeted)),
    ]


def test_confirmed_steps_run_in_workspace_and_unblock_their_parent(service, loopback, tmp_path, monkeypatch):
    from test_daemon_mcp import PROFILE, REVIEW

    from autoloop_engine.daemon.service import Daemon, Schedule
    from autoloop_engine.web_api import workspace_runs
    from autoloop_engine.web_api.viewmodels import public_key

    ledger, repo = service.ledger, tmp_path / "repo"
    daemon = Daemon(ledger, "project", {"workspace_sessions": True}, Schedule(PROFILE, REVIEW, ()),
                    tmp_path / "state")
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    ledger.create_task("research", "project", "确认字段")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done', archetype='research', policy_override_json=? WHERE id='research'",
                   (json.dumps({"deliverable": "text", "workspace_run": {"status": "done", "run": "research-run"}}),))
    form = {**FORM, "acceptance": "包含：SHELL-READY",
            "clarification": "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)\n硬前置：更新提示 → 刷新项目\n等待任务：确认字段"}
    assert loopback("/api/intake", {"key": KEY, "project": "engine", "original_request": RAW, "form": form})[0] == 200
    daemon.tick()
    assert workspace_runs.poll(ledger)["jobs"] == []
    status, confirmed = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, confirmed
    for index, (title, path) in enumerate((("更新提示", "web/overview.ts"), ("刷新项目", "srv/feed.py"))):
        daemon.tick()
        daemon.tick()  # The first tick unlocks Todo from either a text delivery or an integrated change.
        job, = workspace_runs.poll(ledger)["jobs"]
        assert path in job["request"] and title in job["request"]
        assert job["profile"]["provider"] == PROFILE.provider
        checkout = tmp_path / ("step-" + str(index))
        _git(repo, "worktree", "add", "--detach", str(checkout), job["base"])
        if index:
            assert "SHELL-READY" in (checkout / "web/overview.ts").read_text()
        (checkout / path).write_text("SHELL-READY\n")
        report = {"task": job["task"], "thread": job["thread"], "run": "run-" + str(index),
                  "status": "review", "delivery": {"worktree": str(checkout)}}
        assert workspace_runs.report(ledger, report)["status"] == "checking"
        workspace_runs._reconcile_delivery(ledger, job["task"], job["thread"])
        result = workspace_runs.report(ledger, report)
        assert result["status"] == "done", result
    daemon.tick()
    parent, = workspace_runs.poll(ledger)["jobs"]
    assert public_key(parent["task"]) == confirmed["receipt"]["execution_task_key"]
    assert "这是整合验收" in parent["request"]
    assert parent["profile"]["provider"] == PROFILE.provider
    assert workspace_runs.poll(ledger)["jobs"] == [parent]
    checkout = tmp_path / "parent-review"
    _git(repo, "worktree", "add", "--detach", str(checkout), parent["base"])
    assert all("SHELL-READY" in (checkout / path).read_text() for path in ("web/overview.ts", "srv/feed.py"))
    report = {"task": parent["task"], "thread": parent["thread"], "run": "parent-run",
              "status": "review", "delivery": {"worktree": str(checkout)}}
    assert workspace_runs.report(ledger, report)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, parent["task"], parent["thread"])
    assert workspace_runs.report(ledger, report)["status"] == "done"


@pytest.mark.parametrize("legacy_parent", [False, True])
def test_confirmed_parent_keeps_authorized_workspace_profile(service, tmp_path, monkeypatch, legacy_parent):
    from test_daemon_mcp import PROFILE, REVIEW

    from autoloop_engine.daemon.service import Daemon, Schedule

    ledger = service.ledger
    profile = {"provider": "codex", "model": "explicitly-authorized", "effort": "medium"}
    activation = {"enabled": True, "key": "confirmed-start",
                  "agent": "workspace:codex/explicitly-authorized", "profile": profile}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=?", (json.dumps({"auto_pickup": activation}),))
    service.submit({"key": KEY, "project": "engine", "original_request": RAW, "form": {
        **FORM, "clarification": "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)",
    }})
    service.confirm(KEY, {"key": "2" * 32, "version": 1})
    daemon = Daemon(ledger, "project", {"workspace_sessions": True}, Schedule(PROFILE, REVIEW, ()),
                    tmp_path / "state")
    monkeypatch.setattr(daemon, "_bind_child_merge", lambda *_: None)
    with ledger._write() as db:
        parent = db.execute("SELECT * FROM tasks WHERE json_type(policy_override_json, '$.plan_children') IS NOT NULL").fetchone()
        parent_policy = json.loads(parent["policy_override_json"])
        if legacy_parent:
            parent_policy.pop("confirmed_execution", None)
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps(parent_policy), parent["id"]))
        db.execute("UPDATE tasks SET state='Done' WHERE parent_task_id=?", (parent["id"],))
        parent = db.execute("SELECT * FROM tasks WHERE id=?", (parent["id"],)).fetchone()

    daemon.tick()
    with closing(ledger._connect()) as db:
        result = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?",
                                       (parent["id"],)).fetchone()[0])
    assert result["workspace_run"]["profile"] == profile
    assert result["start_request"]["scope"] == "task"
    assert result["confirmed_execution"] == activation


def test_graph_and_structured_draft_share_step_specific_dependencies(service, loopback):
    from autoloop_engine.web_api.viewmodels import public_key

    ledger = service.ledger
    ledger.create_task("existing", "project", "已有字段约定")
    old = public_key("existing")
    other = {"title": "补充说明", "focus": "docs", "paths": ["web/overview.ts"],
             "output": "说明文字", "intent": "artifact"}
    second = {"title": "读取单据", "focus": "implementation", "paths": ["srv/feed.py"],
              "output": "真实单据", "intent": "change_behavior",
              "after": [{"task": old, "reason": "读取约定中的订单标识"}]}
    form = {**FORM, "parallel": True, "steps": [other, second]}
    status, draft = loopback("/api/intake", {"key": KEY, "project": "engine", "original_request": RAW, "form": form})
    assert status == 200 and draft["plan"]["can_confirm"], draft
    a, b = draft["plan"]["steps"]
    assert not a["after"]
    assert b["after"] == [{"from": old, "reason": "读取约定中的订单标识"}]
    status, result = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, result
    a, b = [step["task_key"] for step in result["receipt"]["tasks"]]
    assert loopback(f"/api/tasks/{a}")[1]["state"] == "Ready"
    assert loopback(f"/api/tasks/{b}")[1]["state"] == "Todo"
    board = loopback("/api/projects/engine/board")[1]["graph"]
    assert board["nodes"][a]["focus"] == "docs"
    assert {"from": old, "to": b, "kind": "hard_blocks", "reason": "读取约定中的订单标识",
            "input": "delivery", "decision": "upstream_incomplete"} in board["links"]
    save = {"key": "edit-1", "revision": board["revision"], "changes": [
        {"op": "add", "from": b, "to": old, "reason": "读取单据"},
    ]}
    assert loopback("/api/projects/engine/graph", save)[0] == 409
    assert loopback("/api/projects/engine/board")[1]["graph"] == board
    save["changes"] = [{"op": "remove", "from": old, "to": b}]
    status, saved = loopback("/api/projects/engine/graph", save)
    assert status == 200 and len(saved["links"]) == len(board["links"]) - 1
    assert loopback("/api/projects/engine/graph", save) == (200, saved)
    assert loopback("/api/projects/engine/graph", {**save, "key": "edit-2"})[0] == 409
    mark_optional = {"key": "optional-1", "revision": saved["revision"],
                     "changes": [{"op": "optional", "to": a, "value": True}]}
    status, changed = loopback("/api/projects/engine/graph", mark_optional)
    assert status == 200 and changed["revision"] != saved["revision"]
    assert changed["nodes"][a]["optional"] and changed["links"] == saved["links"]
    assert loopback("/api/projects/engine/board")[1]["graph"] == changed


def test_behavior_change_document_only_cannot_confirm(recon):
    form = {**FORM, "steps": [{"title": "修复口语录单", "focus": "implementation",
                             "paths": ["MEMORY.md"], "output": "明确运费后实际建单",
                             "intent": "change_behavior"}]}
    draft = draft_plan(recon, "修复口语录单", form)
    assert draft["plan"] is None
    assert any("只有说明文档" in issue for issue in draft["issues"])


def test_project_analysis_uses_existing_workspace_without_adding_visible_cards(service, loopback):
    import os

    state = service.ledger.path.parent
    BotStore(state / "bots").initialize(ProjectBot(
        "project", "engine", "工作台", "local", str(state / "repo"), "main",
        "autoloop/integration", max_concurrent=3,
    ))
    runner = service.ledger.path.parent / "native-runner.json"
    runner.write_text(json.dumps({"workspace_sessions": True, "builder": {"provider": "codex", "model": "fixture"}}))
    os.chmod(runner, 0o600)
    api = "/api/projects/engine/"
    status, context = loopback(api + "planning-context")
    assert status == 200 and context["registered_checks"] == []
    assert context["repository"]["root_entries"] == ["MEMORY.md", "srv", "web"]
    assert context["repository"]["integration"] == context["repository"]["checkout"]
    assert context["project_assets"]["commit"]
    assert {asset["path"] for asset in context["project_assets"]["assets"]} == {"SOUL.md", "MEMORY.md"}
    assert context["graph"]["nodes"] == {}
    before = context["graph"]
    goal = "按用户打开项目总览的入口梳理已完成和剩余开发"
    body = {"revision": before["revision"], "key": "analysis", "task": None, "goal": goal}
    status, result = loopback(api + "graph-analysis", body)
    assert status == 200, result
    assert loopback(api + "graph-analysis", body) == (200, result)
    after = loopback(api + "board")[1]
    assert after["graph"] == before
    status, detail = loopback("/api/tasks/" + result["key"])
    assert status == 200 and detail["execution"]["status"] == "queued"
    assert detail["execution"]["scope"] == "project"
    assert detail["execution"]["thread_id"] == after["analyses"][0]["thread"]
    assert detail.get("description", "") == ""
    assert [item["status"] for item in after["analyses"]] == ["queued"]
    with closing(service.ledger._connect()) as db:
        prompt, policy_json = db.execute(
            "SELECT raw_request,policy_override_json FROM tasks WHERE source_type='graph_analysis'"
        ).fetchone()
    job = json.loads(policy_json)["workspace_run"]
    assert job["profile"] == {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}
    assert "fallback" not in job
    assert goal in prompt and context["review_guidance"] in prompt
    assert context["board_proposal_guidance"] in prompt
    captured = json.loads(prompt.rsplit("\n", 1)[1])
    assert captured == {key: context[key] for key in ("graph", "repository", "project_assets", "tasks")}
    assert GRAPH_ANALYSIS_OUTPUT in prompt
    assert "1–3 分钟" not in prompt and "恰好三句话" not in prompt
    assert "提案数组" not in context["review_guidance"]
    assert "输出一个标记为 json" not in context["review_guidance"]


def test_shape_board_proposal_and_versioned_requirement_draft_can_coexist(service, loopback):
    service.ledger.create_task("order", "project", "读取订单")
    project = "/api/projects/engine/"
    board = loopback(project + "planning-context")[1]["graph"]
    body = {
        "project": "engine", "key": KEY, "revision": board["revision"],
        "report": "把读取订单归到订单主线。",
        "actions": [{"op": "set_group", "task": "order", "group": "订单主线", "reason": "统一业务归属"}],
    }
    assert loopback("/api/intake/board-proposal", {**body, "revision": "old"})[0] == 409
    status, preview = loopback("/api/intake/board-proposal", body)
    assert status == 200, preview
    assert preview["preview_href"] == f"/autoloop#/projects/engine/proposal/{preview['key']}"
    assert preview["group_coverage"]["ungrouped_active_count"] == 0
    read = project + "graph/proposals/" + preview["key"]
    assert loopback(read) == (200, preview)
    assert loopback("/api/intake/board-proposal", body) == (200, preview)
    assert loopback("/api/intake/board-proposal", {**body, "report": "改正版"})[0] == 409
    assert loopback(project + "planning-context")[1]["graph"] == board

    status, draft = loopback("/api/intake", {"project": "engine", "key": KEY, "original_request": RAW, "form": FORM})
    assert status == 200 and draft["version"] == 1
    assert loopback("/api/intake/" + KEY) == (200, draft)
    assert loopback(read) == (200, preview)

    apply = project + "graph/apply-proposal"
    selection = {"proposal_key": preview["key"], "key": "apply", "revision": board["revision"], "selected_indices": [0]}
    status, applied = loopback(apply, selection)
    assert status == 200 and applied["applied"] == [{"index": 0, "op": "set_group", "task": "order", "group": "订单主线"}]
    assert loopback(apply, selection) == (200, applied)
    assert loopback(apply, {**selection, "key": "retry-again"})[0] == 409
    assert not loopback(read)[1]["proposal_actions"][0]["applicable"]
    assert loopback("/api/intake/" + KEY) == (200, draft)


def test_project_context_distinguishes_uncommitted_unborn_and_unavailable(tmp_path):
    from autoloop_engine.web_api.graph import repository_context

    project = {"repo_path": str(tmp_path), "integration_branch": "autoloop/integration"}
    assert repository_context(project)["status"] == "unavailable"
    _git(tmp_path, "init", "-b", "main")
    empty = repository_context(project)
    assert empty["status"] == "no_commit" and empty["working_changes"] == []
    (tmp_path / "feature.py").write_text("def feature(): return True")
    pending = repository_context(project)
    assert pending["integration"] is None and "?? feature.py" in pending["working_changes"]


def test_project_wide_registered_checks_are_visible_in_shape(service, loopback):
    command = ["/usr/bin/true"]
    with service.ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id='project'",
                   (json.dumps({"panel_checks": [{"paths": [], "argv": command}]}),))
    status, context = loopback("/api/projects/engine/planning-context")
    assert status == 200 and context["registered_checks"] == [{"paths": [], "argv": command}]


@pytest.mark.parametrize("mode", ["allowed", "no-rule", "outside", "revoked"])
def test_shape_project_rule_at_draft_and_confirmation(service, loopback, tmp_path, monkeypatch, mode):
    from autoloop_engine.planner.delivery_contract import workspace_code_implementation, workspace_host_check
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_checks import _run_workspace_commands

    tools = tmp_path / "bin"
    tools.mkdir()
    runner = tools / "vp"
    runner.write_text("#!/bin/sh\nprintf 'checked %s\\n' \"$3\"\ntest -f \"$3\"\n")
    runner.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools), prepend=":")
    repo = tmp_path / "repo"
    fixture = repo / "apps" / "web" / "value.test.ts"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("export const value = 'ok';\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "--no-gpg-sign", "-m", "candidate check")
    _git(repo, "branch", "-f", "autoloop/integration", "HEAD")
    policy = {} if mode == "no-rule" else {"panel_check_rules": {"vp": str(runner)}}
    def set_policy(value):
        with service.ledger._write() as db:
            db.execute("UPDATE projects SET policy_json=?", (json.dumps(value),))
    set_policy(policy)
    target = "apps/web/value.test.ts" if mode != "outside" else "unlisted/value.ts"
    argv = ["vp", "test", "run", target]
    assertion = {"id": "refresh", "method": "command", "argv": argv, "operator": "exit_code", "expected": 0}
    body = {"key": KEY, "project": "engine", "original_request": RAW,
            "form": {**FORM, "checks": [assertion]}}
    status, draft = loopback("/api/intake", body)
    assert status == 200
    assert draft["plan"]["can_confirm"], draft["plan"]["issues"]
    assert draft["form"]["checks"] == [assertion]
    if mode == "revoked":
        set_policy({})
    status, result = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    if mode == "revoked":
        assert status in (400, 409)
        assert not loopback(f"/api/intake/{KEY}")[1]["receipt"]
        return
    assert status == 200 and result["receipt"]
    create_cards(ViewModels(service.ledger), "engine", {"cards": [{"key": "normal", "title": "刷新提醒",
                 "deliverable": "code", "write_scope": ["web/overview.ts"], "acceptance": [assertion]}]}, "host")
    with closing(service.ledger._connect()) as db:
        rows = db.execute("SELECT * FROM tasks WHERE acceptance_criteria_json LIKE '%refresh%'").fetchall()
        assert len(rows) == 2
        for row in rows:
            [saved] = json.loads(row["acceptance_criteria_json"])
            assert {key: saved[key] for key in assertion} == assertion
            assert workspace_code_implementation(row, json.loads(row["policy_override_json"]))
            binding = workspace_host_check(row, json.loads(row["policy_override_json"]), policy)
            assert binding["commands"] == [argv]
        assert db.execute("SELECT count(*) FROM approvals WHERE consumed_at IS NOT NULL").fetchone()[0] == 1
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    log = tmp_path / "host-check.log"
    failure = _run_workspace_commands(repo, head, [argv], log, labels=[assertion["id"]], project=policy)
    if mode == "outside":
        assert failure["failure_kind"] == "business" and failure["failed_assertion"] == assertion["id"]
    else:
        assert failure is None
    assert json.loads(log.read_text().splitlines()[1]) == argv
    assert f"checked {target}\n" in log.read_text()


@pytest.mark.parametrize("command_ok,observation_ok", [(True, True), (False, True), (True, False)])
def test_split_parent_rechecks_command_and_observation(service, loopback, tmp_path, command_ok, observation_ok):
    from autoloop_engine.web_api.workspace_delivery import finish_delivery

    repo = tmp_path / "repo"
    view = tmp_path / "integration"
    _git(repo, "worktree", "add", str(view), "autoloop/integration")
    (view / "srv/feed.py").write_text("persisted" if command_ok else "missing")
    _git(view, "commit", "-am", "integrated result")
    base = subprocess.check_output(["git", "-C", view, "rev-parse", "HEAD"], text=True).strip()
    _git(repo, "worktree", "remove", str(view))
    command = ["/usr/bin/grep", "-Fx", "persisted", "srv/feed.py"]
    check = {"id": "persisted", "method": "command", "argv": command, "operator": "exit_code", "expected": 0}
    observation = {"id": "visible", "method": "browser", "target": "http://localhost/entries",
                   "field": "visibleText", "operator": "contains", "expected": "保存成功"}
    form = {**FORM, "clarification": "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)",
            "checks": [check], "observations": [observation]}
    with service.ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=?", (json.dumps({"panel_checks": [{"paths": [], "argv": command}]}),))
    status, draft = loopback("/api/intake", {"key": KEY, "project": "engine", "original_request": RAW, "form": form})
    assert status == 200 and draft["plan"]["can_confirm"]
    with closing(service.ledger._connect()) as db:
        parent = json.loads(db.execute("SELECT diff_json FROM task_revisions").fetchone()[0])["proposal"]["plan"]["parent"]
        assert parent["observations"] == [observation]
        assert [c["id"] for c in parent["acceptance"]] == ["persisted"]
    status, confirmed = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200 and len(confirmed["receipt"]["tasks"]) == 2
    job = {"thread": "parent", "run": "attempt", "observed": [], "integration_check": True, "base": base}
    if observation_ok:
        job["observed"].append({**observation, "thread": "parent", "run": "attempt", "item": "fixture-observation", "value": "保存成功"})
    with service.ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE acceptance_criteria_json LIKE '%persisted%' AND seq_key IS NULL").fetchone()
        task_id = row["id"]
        policy = json.loads(row["policy_override_json"])
        assert policy["observations"] == [observation]
        policy["workspace_run"] = job
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=? WHERE id=?", (json.dumps(policy), task_id))
        row = db.execute("SELECT t.*, p.repo_path, p.policy_json AS project_policy FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?", (task_id,)).fetchone()
    outcome = finish_delivery(service.ledger, row, job, job)
    assert (outcome["status"] == "done") == (command_ok and observation_ok), outcome
    assert outcome["checks"][0]["passed"] == command_ok


def test_shape_diagnoses_weakened_child_mapping(service, loopback, tmp_path):
    from pathlib import Path
    import os

    full = {"id": "refresh", "method": "inspect", "target": "web/overview.ts",
            "operator": "equals", "expected": "刷新后读到原值 42"}
    weak = {**full, "operator": "contains", "expected": "刷新"}
    existence = {**full, "operator": "exists", "expected": True}
    form = {**FORM, "checks": [full], "steps": [
        {"title": "保存原值", "focus": "implementation", "intent": "artifact",
         "paths": ["web/overview.ts"], "output": "保存记录", "checks": [weak]},
        {"title": "读取记录", "focus": "docs", "intent": "artifact",
         "paths": ["srv/feed.py"], "output": "刷新报告",
         "checks": [{**full, "id": "report", "target": "srv/feed.py"}]},
    ]}
    body = {"key": KEY, "project": "engine", "original_request": "保存条目后，刷新仍能读到同一值",
            "form": form}

    def record(name, request, response):
        path = Path(os.environ.get("AUTOLOOP_ROUND_TWO_EVIDENCE", tmp_path))
        (path / (name + ".json")).write_text(json.dumps(
            {"request": request, "status": response[0], "response": response[1]},
            ensure_ascii=False, indent=2) + "\n")

    existence_form = {**form, "steps": [{**form["steps"][0], "checks": [existence]}, form["steps"][1]]}
    exists_request = {**body, "key": "2" * 32, "form": existence_form}
    exists_response = loopback("/api/intake", exists_request)
    record("shape-exists-guard", exists_request, exists_response)
    assert exists_response[0] == 200 and not exists_response[1]["plan"]["can_confirm"]

    response = loopback("/api/intake", body)
    baseline = os.environ.get("AUTOLOOP_ROUND_TWO_BASELINE")
    record("shape-baseline" if baseline else "shape-weak", body, response)
    status, draft = response
    assert status == 200
    if baseline:
        assert draft["plan"]["can_confirm"]
        return
    assert not draft["plan"]["can_confirm"], draft
    assert any("work-1/refresh" in issue for issue in draft["plan"]["issues"])
    missing_owner = {**body, "key": "a" * 32, "form": {**form, "acceptance_mappings": []}}
    response = loopback("/api/intake", missing_owner)
    record("shape-missing-owner", missing_owner, response)
    assert response[0] == 200 and not response[1]["plan"]["can_confirm"]
    assert any("delivery" in issue and "refresh" in issue for issue in response[1]["plan"]["issues"])
    uncertain_form = {**form, "steps": [
        {**form["steps"][0], "checks": [{**weak, "target": "srv/feed.py"}]},
        form["steps"][1],
    ]}
    uncertain = {**body, "key": "b" * 32, "form": uncertain_form}
    response = loopback("/api/intake", uncertain)
    record("shape-uncertain", uncertain, response)
    assert response[0] == 200 and response[1]["plan"]["can_confirm"]
    assert any("work-1/refresh" in warning for warning in response[1]["plan"]["warnings"])
    revised_form = {**form, "acceptance_mappings": [
        {"parent_criterion_id": "refresh", "layer": "parent_integration"},
    ]}
    revision = {"key": "3" * 32, "version": 1, "reason": "刷新后原值由父级集成验收负责",
                "form": revised_form}
    response = loopback(f"/api/intake/{KEY}/revise", revision)
    record("shape-revised", revision, response)
    assert response[0] == 200 and response[1]["plan"]["can_confirm"], response
    confirmation = {"key": "4" * 32, "version": 2}
    response = loopback(f"/api/intake/{KEY}/confirm", confirmation)
    record("shape-confirmed", confirmation, response)
    assert response[0] == 200 and response[1]["receipt"]


def test_shape_compares_three_graphs_for_same_requirement(service, loopback, tmp_path):
    import os
    from pathlib import Path

    def step(title, path, *prerequisites):
        return {
            "title": title, "focus": "implementation", "intent": "artifact",
            "paths": [path], "output": title,
            "checks": [{"id": "local", "method": "inspect", "target": path,
                        "operator": "contains", "expected": title}],
            "after": [{"task": name, "reason": "合流验收", "consumes": name} for name in prerequisites],
        }

    first = step("保存", "web/overview.ts")
    second = step("读取", "srv/feed.py")
    merge = step("刷新检查", "srv/report.py", "保存", "读取")
    serial = {**step("读取", "web/overview.ts", "保存"), "after": [{"task": "保存", "reason": "先做"}]}
    overlap = {**second, "paths": first["paths"]}
    cases = {"serial": [first, serial, merge], "fork": [first, second, merge],
             "overlap": [first, overlap, merge]}
    evidence = Path(os.environ.get("AUTOLOOP_ROUND_TWO_EVIDENCE", tmp_path))
    for index, (kind, steps) in enumerate(cases.items(), start=5):
        body = {"key": str(index) * 32, "project": "engine", "original_request": "保存条目后，刷新仍能读到同一值",
                "form": {**FORM, "parallel": True, "steps": steps}}
        status, draft = loopback("/api/intake", body)
        (evidence / f"shape-{kind}.json").write_text(
            json.dumps({"request": body, "status": status, "response": draft}, ensure_ascii=False, indent=2) + "\n"
        )
        assert status == 200 and draft["plan"]["can_confirm"], draft
        preview = draft["plan"]["execution_preview"]
        if kind == "serial":
            assert preview["topological_pairs"] == [] and preview["first_wave"] == ["work-1"]
            assert any("work-1 → work-2" in warning for warning in draft["plan"]["warnings"])
            status, saved = loopback(f"/api/intake/{body['key']}/confirm", {"key": "9" * 32, "version": 1})
            assert status == 200 and len(saved["receipt"]["tasks"]) == 3
        else:
            pair, = preview["topological_pairs"]
            assert pair["nodes"] == ["work-1", "work-2"]
            assert preview["predecessors"]["work-3"] == ["work-1", "work-2"]
            if kind == "fork":
                assert preview["first_wave"] == ["work-1", "work-2"]
                assert pair["waits"] == []
            else:
                assert pair["paths"] == [["web/overview.ts", "web/overview.ts"]]
                assert preview["queued"]["work-2"]["waits"] == ["write_scope"]

    with service.ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=1")
    limited = {**body, "key": "8" * 32, "form": {**body["form"], "steps": cases["fork"]}}
    status, draft = loopback("/api/intake", limited)
    (evidence / "shape-project-capacity.json").write_text(json.dumps(
        {"request": limited, "status": status, "response": draft}, ensure_ascii=False, indent=2) + "\n")
    assert status == 200 and draft["plan"]["can_confirm"]
    assert draft["plan"]["execution_preview"]["queued"]["work-2"]["waits"] == ["project_capacity"]


@pytest.mark.parametrize("shared_scope", [False, True])
def test_approved_graph_compares_observed_intervals_and_waits(service, loopback, monkeypatch, shared_scope):
    from test_daemon_mcp import PROFILE, REVIEW

    from autoloop_engine.daemon.service import Daemon, Schedule
    from autoloop_engine.web_api import workspace_runs

    ledger = service.ledger
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    config = ledger.path.parent / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True, "builder": {
        "provider": "codex", "model": "fixture", "effort": "high",
    }}))
    config.chmod(0o600)

    def step(title, path):
        return {"title": title, "focus": "docs", "intent": "artifact", "paths": [path],
                "output": "检查现有文件", "checks": [
                    {"id": "local", "method": "inspect", "target": path,
                     "operator": "contains", "expected": "保留原值"},
                ]}

    body = {"key": KEY, "project": "engine", "original_request": RAW, "form": {
        **FORM, "parallel": True, "steps": [
            step("先查保存", "web/overview.ts"),
            step("再查刷新", "web/overview.ts" if shared_scope else "srv/feed.py"),
        ],
    }}
    status, draft = loopback("/api/intake", body)
    assert status == 200 and draft["plan"]["can_confirm"], draft
    status, approved = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, approved
    receipt = approved["receipt"]

    def comparison():
        status, response = loopback("/api/tasks/" + receipt["task_key"])
        assert status == 200, response
        return response["plan_execution"]

    [before] = comparison()["pairs"]
    assert before["planned_parallel"] is not shared_scope and before["actual_overlap"] is None
    daemon = Daemon(ledger, "project", {"workspace_sessions": True}, Schedule(PROFILE, REVIEW, ()),
                    ledger.path.parent / "daemon")
    daemon.tick()
    jobs = workspace_runs.poll(ledger)["jobs"]
    assert len(jobs) == (1 if shared_scope else 2)
    if shared_scope:
        running = {job["task"] for job in jobs}
        queued, = [node for node in comparison()["nodes"].values()
                   if node["task_key"] not in running and node["waits"]]
        assert [wait["reason"] for wait in queued["waits"]] == ["scope_overlap"]
        assert workspace_runs.poll(ledger)["jobs"][0]["task"] == jobs[0]["task"]
        waited, = [node["waits"] for node in comparison()["nodes"].values() if node["waits"]]
        assert len(waited) == 1
        return

    for job in jobs:
        run = f"run-{job['task']}"
        common = {key: job[key] for key in ("task", "thread", "attempt", "fencing_epoch")}
        assert workspace_runs.report(ledger, {**common, "status": "running", "run": run})["status"] == "running"
        assert workspace_runs.report(ledger, {**common, "status": "review", "run": run,
            "execution_interval": {"started_at": "2026-10-01T01:03:09Z", "ended_at": "2026-10-01T01:03:11Z"},
            "delivery": {"message": {"id": run, "preview": "报告"}}})["status"] == "checking"
    result = comparison()
    assert result["pairs"][0]["actual_overlap"] is True
    assert all(node["waits"] is None for node in result["nodes"].values())


def _ordinary_step(key, title, path, **fields):
    return {
        "id": key, "title": title, "focus": "implementation", "lane": "run_queue",
        "paths": [path], "output": title, "intent": "change_behavior", "after": [],
        **fields,
    }


def _ordinary_body(steps, **form):
    return {
        "key": KEY, "project": "engine", "original_request": RAW,
        "form": {**FORM, "parallel": True, "group": "物流订单协作", "steps": steps, **form},
    }


def _ordinary_steps():
    return [
        _ordinary_step("pricing", "提供订单最终单价", "srv/feed.py"),
        _ordinary_step("receipt", "在回执显示最终单价", "srv/report.py", after=[
            {"step_id": "pricing", "input": "behavior", "reason": "回执使用最终计价结果",
             "consumes": "订单最终单价字段"},
        ]),
        _ordinary_step("help", "更新帮助入口", "web/overview.ts", group="物流帮助"),
    ]


def _existing_inputs(ledger):
    records = [
        ("schema-task", "样本字段协议", "Todo"),
        ("pricing-task", "样本计价行为", "Done"),
        ("release-task", "样本目标读取入口", "Done"),
    ]
    for key, title, _ in records:
        ledger.create_task(key, "project", title)
    with ledger._write() as db:
        for index, (key, _, state) in enumerate(records, 11):
            db.execute("UPDATE tasks SET state=?, task_number=? WHERE id=?", (state, f"FIXTURE-{index}", key))
        db.execute("UPDATE tasks SET availability_target=? WHERE id='release-task'",
                   (json.dumps({"environment": "验收预览", "entrypoint": "订单详情"}),))
    return [
        {"task": "FIXTURE-11", "input": "delivery", "reason": "按字段约定组装回执", "consumes": "订单字段协议"},
        {"task": "pricing-task", "input": "behavior", "reason": "需要实际计算结果", "consumes": "计算后的最终单价"},
        {"task": "release-task", "input": "delivery", "reason": "从可用的目标读取订单", "consumes": "验收环境订单详情"},
    ]


@pytest.mark.parametrize("case, index, expected", [
    ("single", 1, ["refresh"]),
    ("logistics-independent", 2, ["wecom-dialog", "pending-resend", "hosted-rescission"]),
    ("internal-dependency", 3, ["pricing", "help"]),
    ("external-waits", 4, ["help"]),
])
def test_ordinary_draft_api_samples(service, loopback, tmp_path, case, index, expected):
    import os
    from pathlib import Path

    if case == "single":
        steps = [_ordinary_step("refresh", "实现刷新提醒并补测试", "web/overview.ts")]
        body = _ordinary_body(steps, group="项目总览")
    elif case == "logistics-independent":
        steps = [
            _ordinary_step("wecom-dialog", "修复企微对话入口", "web/overview.ts", focus="interface"),
            _ordinary_step("pending-resend", "修复待发送订单重发", "srv/feed.py"),
            _ordinary_step("hosted-rescission", "修复托管签约撤销", "srv/report.py"),
        ]
        body = {**_ordinary_body(
            steps, entry="物流工作台", example="分别打开企微会话、重发待发送订单并撤销托管签约",
            acceptance="包含：当前状态", preserve="保留已有订单状态及操作记录",
        ), "original_request": "修复企微对话入口、待发送订单重发和托管签约撤销"}
    else:
        steps = _ordinary_steps()
        if case == "external-waits":
            steps = [{**steps[1], "after": _existing_inputs(service.ledger)}, steps[2]]
        body = {**_ordinary_body(
            steps, entry="物流订单详情", example="打开含最终单价的订单，再打开帮助入口",
            acceptance="包含：最终单价", preserve="保留历史订单及筛选条件",
        ), "original_request": "在订单回执显示最终单价，并更新帮助入口"}
    body["key"] = f"{index:032x}"
    marker_by_step = {
        "refresh": "上次刷新", "wecom-dialog": "会话列表", "pending-resend": "重发成功",
        "hosted-rescission": "已撤销", "pricing": "最终单价", "receipt": "最终单价", "help": "订单帮助",
    }
    for step in steps:
        step["checks"] = [{
            "id": step["id"], "method": "inspect", "target": step["paths"][0],
            "operator": "contains", "expected": marker_by_step[step["id"]],
        }]
    status, draft = loopback("/api/intake", body)
    assert status == 200 and draft["plan"]["valid"] and draft["plan"]["can_confirm"], draft
    assert loopback(f"/api/intake/{body['key']}") == (200, draft)
    plan = draft["plan"]
    assert plan["group"] == body["form"]["group"]
    assert [step["id"] for step in plan["steps"]] == [step["id"] for step in steps]
    assert all(step["id"] == step["key"] and step["lane"] == "run_queue" for step in plan["steps"])
    preview = plan["execution_preview"]
    assert preview["first_wave_candidates"] == preview["first_wave"] == expected
    assert preview["reserved"] is None and draft["receipt"] is None
    if case in {"single", "logistics-independent"}:
        assert all(step["group"] == plan["group"] and step["after"] == [] for step in plan["steps"])
        assert preview["predecessors"] == {}
    if case == "internal-dependency":
        pricing, receipt, help_step = plan["steps"]
        assert pricing["after"] == help_step["after"] == []
        assert help_step["group"] == "物流帮助"
        assert receipt["after"] == [{
            **steps[1]["after"][0], "from": "pricing", "decision": "planned_upstream",
        }]
        assert preview["predecessors"] == {"receipt": ["pricing"]}
    if case == "external-waits":
        receipt, help_step = plan["steps"]
        assert help_step["after"] == []
        reasons = ["upstream_incomplete", "behavior_unverified", "target_unavailable"]
        assert [edge["decision"] for edge in receipt["after"]] == reasons
        assert [edge["from"] for edge in receipt["after"]] == ["schema-task", "pricing-task", "release-task"]
        assert [edge["consumes"] for edge in receipt["after"]] == [edge["consumes"] for edge in steps[0]["after"]]
        assert preview["queued"]["receipt"]["waits"] == reasons
        assert preview["conditional_on_external_inputs"]
    with closing(service.ledger._connect()) as db:
        expected_tasks = 4 if case == "external-waits" else 1
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == expected_tasks
        assert db.execute("SELECT count(*) FROM task_dependencies").fetchone()[0] == 0
    evidence = Path(os.environ.get("AUTOLOOP_DRAFT_01_EVIDENCE", tmp_path))
    (evidence / f"{case}.json").write_text(
        json.dumps({"request": body, "status": status, "response": draft}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def test_ordinary_draft_api_reorder_rename_and_lane_preview(loopback):
    steps = _ordinary_steps()
    body = _ordinary_body(steps)
    assert loopback("/api/intake", body)[1]["plan"]["can_confirm"]
    revised = [steps[2], steps[1], {**steps[0], "title": steps[1]["title"]}]
    endpoint = f"/api/intake/{KEY}"
    status, draft = loopback(endpoint + "/revise", {
        "key": "2" * 32, "version": 1, "reason": "重排步骤和更新标题",
        "form": {**body["form"], "steps": revised},
    })
    assert status == 200 and draft["plan"]["can_confirm"], draft
    assert draft["plan"]["steps"][1]["after"][0]["from"] == "pricing"
    assert draft["plan"]["execution_preview"]["first_wave"] == ["help", "pricing"]
    revised[2]["lane"] = "external_wait"
    revised.append(_ordinary_step("later", "下期补充字段", "srv/contract.json", lane="roadmap"))
    status, draft = loopback(endpoint + "/revise", {
        "key": "3" * 32, "version": 2, "reason": "确认等待项和延期项",
        "form": {**body["form"], "steps": revised},
    })
    assert status == 200 and draft["plan"]["issues"] == [], draft
    assert draft["plan"]["execution_preview"]["first_wave"] == ["help"]
    assert draft["plan"]["execution_preview"]["queued"]["pricing"]["waits"] == ["external_wait"]
    assert draft["plan"]["execution_preview"]["queued"]["later"]["waits"] == ["roadmap"]
    assert draft["plan"]["can_confirm"] and draft["plan"]["confirmation_blocker"] is None
    status, confirmed = loopback(endpoint + "/confirm", {"key": "4" * 32, "version": 3})
    assert status == 200, confirmed
    assert {member["step_id"]: member["lane"] for member in confirmed["receipt"]["members"]} == {
        "help": "run_queue", "receipt": "run_queue", "pricing": "external_wait", "later": "roadmap",
    }


def test_confirm_existing_mixed_draft_uses_only_current_execution_steps(service, loopback):
    current, _, later = _ordinary_steps()
    later["lane"] = "roadmap"
    body = _ordinary_body([current, later])
    status, draft = loopback("/api/intake", body)
    assert status == 200 and draft["plan"]["can_confirm"]
    # Version 01 saved the same reviewed steps with both nodes in its validator plan.
    with service.ledger._write() as db:
        row = db.execute("SELECT id, diff_json FROM task_revisions").fetchone()
        saved = json.loads(row["diff_json"])
        proposal = saved["proposal"]
        proposal.pop("parked_only")
        proposal.pop("resolved_external_consumes")
        proposal.pop("project_contract")
        current_step = proposal["plan"]["parent"]
        proposal["plan"].update(
            parent={**current_step, "key": "delivery"}, tier="L1", module_count=2,
            children=[current_step, {**current_step, "title": later["title"], "key": "help"}],
        )
        db.execute("UPDATE task_revisions SET diff_json=? WHERE id=?", (json.dumps(saved), row["id"]))
    status, saved = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, saved
    assert saved["receipt"]["task_key"] == saved["receipt"]["members"][0]["task_key"]
    assert [member["lane"] for member in saved["receipt"]["members"]] == ["run_queue", "roadmap"]
    assert loopback(f"/api/intake/{KEY}")[1]["receipt"] == saved["receipt"]


def test_wait_between_runnable_cards_preserves_order_in_execution_detail(loopback):
    upstream, downstream, wait = _ordinary_steps()
    wait.update(lane="external_wait", after=[{"step_id": upstream["id"], "reason": "先查看单价", "consumes": "单价"}])
    downstream["after"] = [{"step_id": wait["id"], "reason": "等待价格决定", "consumes": "确认价"}]
    status, draft = loopback("/api/intake", _ordinary_body([upstream, wait, downstream]))
    assert status == 200 and draft["plan"]["can_confirm"], draft
    status, approved = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, approved
    _, detail = loopback("/api/tasks/" + approved["receipt"]["task_key"])
    pair, = detail["plan_execution"]["pairs"]
    assert not pair["planned_parallel"] and pair["plan_reasons"] == ["dependency"]


def test_single_runnable_member_retains_both_request_and_member_checks(service, loopback):
    current, _, later = _ordinary_steps()
    later["lane"] = "roadmap"
    check = {"id": "price", "method": "inspect", "target": "srv/feed.py",
             "operator": "contains", "expected": "最终单价"}
    current["checks"] = [check]
    global_check = {**check, "id": "integration", "target": "web/overview.ts", "expected": "可查看最终单价"}
    status, draft = loopback("/api/intake", _ordinary_body([current, later], checks=[global_check]))
    assert status == 200 and draft["plan"]["can_confirm"], draft
    status, saved = loopback(f"/api/intake/{KEY}/confirm", {"key": "2" * 32, "version": 1})
    assert status == 200, saved
    with closing(service.ledger._connect()) as db:
        checks = db.execute("SELECT acceptance_criteria_json FROM tasks WHERE task_number=?",
                            (saved["receipt"]["task_number"],)).fetchone()[0]
    assert {criterion["id"]: criterion["expected"] for criterion in json.loads(checks)} == {
        "price": "最终单价", "integration": "可查看最终单价",
    }


@pytest.mark.parametrize("invalid", ["active_action", "unassigned_action", "depends_on_roadmap"])
def test_scope_issue_identifies_the_affected_branch(loopback, invalid):
    current, _, parked = _ordinary_steps()
    parked.update(lane="external_wait", title="确认生产发布")
    body = _ordinary_body([current, parked])
    if invalid == "active_action":
        current["output"] = "生产发布"
        message = current["title"]
    elif invalid == "unassigned_action":
        body["original_request"] += "并对外发送。"
        message = "另行授权"
    else:
        parked["lane"] = "roadmap"
        current["after"] = [{"step_id": parked["id"], "reason": "读取延期项", "consumes": "决定"}]
        message = "help → pricing"
    status, draft = loopback("/api/intake", body)
    assert status == 200 and not draft["plan"]["can_confirm"]
    assert any(message in issue for issue in draft["plan"]["issues"])


@pytest.mark.parametrize("case, fragments", [
    ("cycle", ["pricing", "receipt", "前置顺序"]),
    ("duplicate-id", ["pricing", "重复"]),
    ("missing-id", ["稳定 id", "回执"]),
    ("duplicate-edge", ["pricing", "receipt", "重复"]),
    ("unknown-step", ["absent", "receipt", "定位"]),
    ("missing-consumes", ["pricing", "receipt", "consumes"]),
    ("duplicate-task-alias", ["FIXTURE-11", "receipt", "重复"]),
    ("ambiguous-task", ["schema-task", "receipt", "不同项目任务"]),
    ("title-is-not-task", ["提供订单最终单价", "receipt", "项目任务"]),
    ("different-project", ["other-project-task", "receipt", "项目任务"]),
])
def test_ordinary_draft_api_reports_reference_errors(service, loopback, case, fragments):
    pricing, receipt, help_step = _ordinary_steps()
    edge = receipt["after"][0]
    if case == "cycle":
        pricing["after"] = [{**edge, "step_id": "receipt"}]
    elif case == "duplicate-id":
        help_step["id"] = "pricing"
    elif case == "missing-id":
        del receipt["id"]
    elif case == "duplicate-edge":
        receipt["after"].append(edge)
    elif case == "unknown-step":
        edge["step_id"] = "absent"
    elif case == "missing-consumes":
        del edge["consumes"]
    else:
        del edge["step_id"]
        if case == "title-is-not-task":
            edge["task"] = pricing["title"]
        elif case == "different-project":
            service.ledger.create_project(ProjectBot(
                "other", "other", "其他项目", "local", "/unused", "main", "autoloop/integration",
            ))
            service.ledger.create_task("other-project-task", "other", "跨项目任务")
            edge["task"] = "other-project-task"
        else:
            _existing_inputs(service.ledger)
            edge["task"] = "schema-task"
            if case == "duplicate-task-alias":
                receipt["after"].append({**edge, "task": "FIXTURE-11"})
            else:
                with service.ledger._write() as db:
                    db.execute("UPDATE tasks SET task_number='schema-task' WHERE id='pricing-task'")
    status, draft = loopback("/api/intake", _ordinary_body([pricing, receipt, help_step]))
    assert status == 200 and not draft["plan"]["can_confirm"]
    assert any(all(fragment in issue for fragment in fragments) for issue in draft["plan"]["issues"]), draft


def test_ordinary_draft_api_reports_current_evidence_for_covered_request(service, loopback):
    task = "already-delivered"
    service.ledger.create_task(task, "project", "已有刷新提醒")
    checks = [{
        "id": "refresh", "method": "inspect", "target": "web/overview.ts",
        "operator": "contains", "expected": "上次刷新",
    }]
    body = _ordinary_body([_ordinary_step("refresh", "增加刷新提醒", "web/overview.ts", checks=checks)])
    with service.ledger._write() as db:
        db.execute("UPDATE tasks SET raw_request=?, state='Done', acceptance_criteria_json=? WHERE id=?",
                   (RAW, json.dumps(checks), task))
        db.execute("""INSERT INTO evidences(id,task_id,spec_version,kind,commit_sha,passed,summary)
                      VALUES('legacy-evidence',?,2,'independent_review',?,1,'{"business_checks":true}')""",
                   (task, "a" * 40))
    status, draft = loopback("/api/intake", body)
    assert status == 200 and draft["plan"]["can_confirm"] and draft["plan"]["covered_by"] == []
    with service.ledger._write() as db:
        db.execute("""INSERT INTO evidences(id,task_id,spec_version,kind,commit_sha,passed,summary)
                      VALUES('current-evidence',?,1,'independent_review',?,1,'{"business_checks":true}')""",
                   (task, "b" * 40))
    status, updated = loopback(f"/api/intake/{KEY}/revise", {
        "key": "2" * 32, "version": 1, "reason": "核对已完成任务",
        "form": body["form"],
    })
    assert status == 200 and not updated["plan"]["can_confirm"], updated
    assert updated["plan"]["execution_preview"]["first_wave"] == []
    assert updated["plan"]["covered_by"] == [{
        "task_key": task, "task_number": None, "spec_version": 1,
        "evidence": [{"key": "current-evidence", "kind": "independent_review", "commit": "b" * 40}],
    }]


def test_ordinary_draft_api_reads_legacy_snapshot_without_new_fields(service, loopback):
    stable = _ordinary_steps()[:2]
    old = [{key: value for key, value in step.items() if key not in ("id", "lane")} for step in stable]
    old[1]["after"] = [{"task": old[0]["title"], "input": "behavior", "reason": "读取订单字段"}]
    body = {"key": KEY, "project": "engine", "original_request": RAW, "form": {**FORM, "steps": old}}
    assert loopback("/api/intake", body)[1]["plan"]["can_confirm"]
    with service.ledger._write() as db:
        revision = db.execute("SELECT task_id, diff_json FROM task_revisions").fetchone()
        snapshot = json.loads(revision["diff_json"])
        proposal = snapshot["proposal"]
        for field in ("group", "stable_steps", "evaluated_prerequisites", "covered_by"):
            del proposal[field]
        for field in ("first_wave_candidates", "reserved"):
            del proposal["execution_preview"][field]
        for step in proposal["steps"]:
            for field in ("group", "lane", "prerequisites"):
                del step[field]
        db.execute("UPDATE task_revisions SET diff_json=? WHERE task_id=?",
                   (json.dumps(snapshot), revision["task_id"]))
    status, draft = loopback(f"/api/intake/{KEY}")
    assert status == 200 and draft["plan"]["can_confirm"]
    first, second = draft["plan"]["steps"]
    assert first["key"] == "work-1" and "id" not in first
    assert second["after"] == [{"from": "work-1", "reason": "读取订单字段"}]


def test_ordinary_draft_api_satisfied_external_edge_allows_start(service, loopback):
    ledger = service.ledger
    ledger.create_task("delivered-fields", "project", "已验收的订单字段")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id='delivered-fields'")
        db.execute("""INSERT INTO evidences(id,task_id,spec_version,kind,commit_sha,passed,summary)
                      VALUES('field-check', 'delivered-fields',1,'independent_review',?,1,'{"business_checks":true}')""",
                   ("c" * 40,))
    receipt = _ordinary_steps()[1]
    receipt["after"] = [{"task": "delivered-fields", "input": "behavior", "reason": "回执读取订单字段",
                         "consumes": "订单最终单价字段"}]
    status, draft = loopback("/api/intake", _ordinary_body([receipt]))
    assert status == 200 and draft["plan"]["can_confirm"], draft
    edge, = draft["plan"]["steps"][0]["after"]
    assert edge["decision"] == "satisfied" and edge["evidence"][0]["key"] == "field-check"
    assert draft["plan"]["execution_preview"]["first_wave"] == ["receipt"]
    assert not draft["plan"]["execution_preview"]["conditional_on_external_inputs"]


def test_execution_retry_keeps_reissue_result_and_selector_when_steps_merge(loopback):
    check = {"id": "hosted-reissue-regression", "method": "command",
             "argv": ["python", "-m", "pytest", "-q", "tests/test_hosted_signing.py",
                      "-k", "owner_changes_hosted_order_from_wecom_conversation or reissue"],
             "operator": "exit_code", "expected": 0}
    reissue = _ordinary_step("reissue", "改价后重发", "srv/feed.py", checks=[check],
                             output="旧签署链接失效，新合同显示确认后的金额")
    rescind = _ordinary_step("rescind", "解约", "srv/report.py")
    body = _ordinary_body([reissue, rescind])
    assert loopback("/api/intake", body)[0] == 200
    merged = {**rescind, "paths": reissue["paths"] + rescind["paths"]}
    retry = {"version": 1, "key": "2" * 32, "reason": "合并签署步骤",
             "execution_retry": True, "form": {**body["form"], "steps": [merged]}}
    path = f"/api/intake/{KEY}/revise"
    for change in [{}, {"checks": [check]}, {"output": reissue["output"] + "；解约",
                  "checks": [{**check, "argv": ["python", "--version"]}]}]:
        merged.update(change)
        status, error = loopback(path, retry)
        assert status == 400 and "hosted-reissue-regression" in str(error)
    merged["checks"] = [check]
    status, revised = loopback(path, retry)
    assert status == 200 and revised["plan"]["can_confirm"], revised
    assert loopback(path, retry) == (200, revised)
    status, confirmed = loopback(f"/api/intake/{KEY}/confirm", {"key": "3"*32, "version": 2})
    assert status == 200 and confirmed["receipt"], confirmed
    assert revised["form"]["steps"][0]["checks"] == [check]

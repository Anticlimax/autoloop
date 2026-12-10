from threading import Event

from test_web_api import OWNER, PROJECT, request, running_server
from test_web_api import ledger as ledger_fixture

from autoloop_engine import human_brief
from autoloop_engine.planner import spec_compiler
from autoloop_engine.web_api import task_edits

ledger = ledger_fixture


def test_ai_brief_prefers_plain_language_and_preserves_offline_fallback(
    monkeypatch, tmp_path
):
    brief = {
        "summary": "让店员在门店页面查看现货。",
        "user_outcome": "店员能当场答复顾客还有多少可售商品。",
        "scope_plain": "只调整销售人员看到的库存页面。",
        "human_attention": "请确认缺货时显示的提示。",
    }
    title = "SQLite schema src/stock.py"
    description = "【要做什么】显示门店库存。"

    def respond(config, prompt, *, policy, timeout):
        assert prompt["task"]["technical_spec"] == description
        assert prompt["task"]["title"] == title
        assert prompt["task"]["state"] == "InProgress"
        assert timeout == 18
        return "fixture", brief

    monkeypatch.setattr(spec_compiler, "complete_readonly", respond)
    config = tmp_path / "runner.json"
    assert (
        human_brief.generate_ai_brief(
            config, {}, title, description, state="InProgress"
        )
        == brief
    )

    def unavailable(*args, **kwargs):
        raise spec_compiler.CopilotUnavailable

    monkeypatch.setattr(spec_compiler, "complete_readonly", unavailable)
    assert (
        human_brief.generate_ai_brief(config, {}, title, description)["summary"]
        == "显示门店库存。"
    )


def test_card_edit_saves_before_brief_generation_and_refreshes_afterwards(
    ledger, monkeypatch
):
    task = ledger.create_task("stock", PROJECT.id, "查看门店库存")
    config = ledger.path.parent / "native-runner.json"
    config.write_text('{"builder":{"provider":"codex"}}')
    config.chmod(0o600)
    started, release, saved = Event(), Event(), Event()
    brief = {
        "summary": "让店员看到可售的库存。",
        "user_outcome": "店员能当场答复顾客还有多少商品。",
        "scope_plain": "只调整店员使用的库存页面。",
        "human_attention": "目前无需人工确认。",
    }

    def respond(config, prompt, **kwargs):
        assert "只显示可售库存" in prompt["task"]["technical_spec"]
        started.set()
        assert release.wait(4)
        return "fixture", brief

    refresh = task_edits._refresh_brief

    def tracked_refresh(*args, **kwargs):
        try:
            return refresh(*args, **kwargs)
        finally:
            saved.set()

    monkeypatch.setattr(spec_compiler, "complete_readonly", respond)
    monkeypatch.setattr(task_edits, "_refresh_brief", tracked_refresh)
    with running_server(ledger, approver=OWNER) as port:
        path = "/api/tasks/" + task.id
        version = request(port, path)[1]["version"]
        try:
            status, result, _ = request(
                port,
                path + "/update",
                method="POST",
                payload={
                    "version": version,
                    "changes": {"description": "只显示可售库存"},
                },
            )
            assert status == 200
            assert started.wait(4)
            assert not saved.is_set()
            assert result["version"] == version + 1
        finally:
            release.set()
        assert saved.wait(4)
        after = request(port, path)[1]
        assert after["version"] == result["version"]
        assert {key: after["human_brief"][key] for key in brief} == brief


# Sanitized from the Workbench AUTOLOOP-042 reproduction.
TITLE = "适配 /shape 与「AI 重新梳理」统一看板提案确认"
SPEC = (
    "### 前置依赖\n- 等待后端统一提案。\n"
    "目标：\n"
    "### 背景与现状\n- 更新 `src/proposal.ts`。\n"
    "### 目标与范围\n- 让用户在同一界面勾选看板变更。\n"
    "### 验收标准\n- 运行 pytest。"
)
GENERATED = {
    "summary": "统一两种看板提案的确认流程。",
    "user_outcome": "用户可以在同一界面勾选分组、依赖和新任务后应用到看板。",
    "scope_plain": "影响通过 /shape 和「AI 重新梳理」预览提案的用户。",
    "human_attention": "暂无额外的人工确认说明。",
}
BROKEN = {
    "summary": "### 前置依赖",
    "user_outcome": "完成后可以按卡片约定核对结果。",
    "scope_plain": "目标：",
    "human_attention": "暂无额外的人工确认说明。",
}


def enable_runner(ledger):
    config = ledger.path.parent / "native-runner.json"
    config.write_text('{"builder":{"provider":"codex"}}')
    config.chmod(0o600)


def test_create_routes_persist_briefs_once(ledger, monkeypatch):
    from test_graph_proposal import CREATE

    enable_runner(ledger)
    release, finished = Event(), Event()
    calls = []
    refresh = task_edits._refresh_brief

    def respond(config, prompt, **kwargs):
        assert SPEC in prompt["task"]["technical_spec"]
        calls.append(prompt["task"]["title"])
        assert release.wait(4)
        return "fixture", GENERATED

    def tracked_refresh(*args, **kwargs):
        refresh(*args, **kwargs)
        if len(calls) == 2:
            finished.set()

    monkeypatch.setattr(spec_compiler, "complete_readonly", respond)
    monkeypatch.setattr(task_edits, "_refresh_brief", tracked_refresh)
    with running_server(ledger, approver=OWNER) as port:
        project = f"/api/projects/{PROJECT.slug}"
        graph = project + "/graph"
        proposal_title = "统一两种看板提案的勾选确认"
        backlog = {"cards": [{"key": "direct", "title": TITLE, "description": SPEC}]}
        try:
            direct = request(port, project + "/backlog", method="POST", payload=backlog)
            assert direct[0] == 200, direct
            assert request(port, project + "/backlog", method="POST", payload=backlog) == direct
            revision = request(port, graph)[1]["revision"]
            status, preview, _ = request(port, "/api/intake/board-proposal", method="POST", payload={
                "project": PROJECT.slug, "key": "b" * 32, "revision": revision,
                "report": "统一看板提案确认。",
                "actions": [{**CREATE, "title": proposal_title, "description": SPEC}],
            })
            assert status == 200, preview
            proposal = {
                "key": "apply-selection", "revision": revision,
                "proposal_key": preview["key"], "selected_indices": [0],
            }
            applied = request(port, graph + "/apply-proposal", method="POST", payload=proposal)
            assert applied[0] == 200, applied
            assert request(port, graph + "/apply-proposal", method="POST", payload=proposal) == applied
            paths = [
                "/api/tasks/" + direct[1]["cards"][0]["task_key"],
                "/api/tasks/" + applied[1]["applied"][0]["task"],
            ]
            assert len(set(paths)) == 2
            for path, title in zip(paths, (TITLE, proposal_title), strict=True):
                pending = request(port, path)[1]["human_brief"]
                assert pending["summary"] == title
                assert not pending["user_outcome"] and not pending["scope_plain"]
        finally:
            release.set()
        assert finished.wait(4)
        for path in paths:
            saved = request(port, path)[1]
            assert {key: saved["human_brief"][key] for key in GENERATED} == GENERATED
            assert saved["technical_spec"]["description"] == SPEC
            assert saved["state"] == "Backlog"
        assert len(request(port, graph)[1]["nodes"]) == 2
    with ledger._write() as db:
        stored = db.execute("SELECT human_brief_json FROM tasks WHERE description=?", (SPEC,)).fetchall()
        assert [human_brief.stored_brief(row[0]) for row in stored] == [GENERATED, GENERATED]
    assert calls == [TITLE, proposal_title]


def test_refresh_repairs_nonempty_bad_brief_and_preserves_concurrent_changes(ledger, monkeypatch):
    import json
    from concurrent.futures import ThreadPoolExecutor

    legacy = ledger.create_task("legacy", PROJECT.id, TITLE)
    blocker = ledger.create_task("blocker", PROJECT.id, "统一看板提案")
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET raw_request=?,description=?,human_brief_json=?,policy_override_json=? WHERE id=?",
            (SPEC, SPEC, json.dumps(BROKEN), '{"execution_history":[{"status":"done","head":"recorded"}]}', legacy.id),
        )
        db.execute("INSERT INTO task_dependencies VALUES (?,?,'hard_blocks')", (legacy.id, blocker.id))

    def unavailable(*args, **kwargs):
        raise spec_compiler.CopilotUnavailable("model deadline exceeded")

    monkeypatch.setattr(spec_compiler, "complete_readonly", unavailable)
    with running_server(ledger, approver=OWNER) as port:
        path = "/api/tasks/" + legacy.id
        refresh = path + "/human-brief"
        before = request(port, path)[1]
        assert before["human_brief"]["summary"] == "摘要待生成。"
        assert not before["human_brief"]["user_outcome"] and not before["human_brief"]["scope_plain"]
        failed_model = request(port, refresh, method="POST", payload={})
        assert failed_model[0] == 200, failed_model
        assert failed_model[1]["human_brief"]["summary"] == TITLE
        assert not failed_model[1]["human_brief"]["user_outcome"]
        assert request(port, refresh, method="POST", payload={}) == failed_model

        started, release = Event(), Event()

        def delayed(*args, **kwargs):
            started.set()
            assert release.wait(2)
            return "fixture", GENERATED

        monkeypatch.setattr(spec_compiler, "complete_readonly", delayed)
        with ThreadPoolExecutor(max_workers=1) as pool:
            in_flight = pool.submit(request, port, refresh, method="POST", payload={})
            try:
                assert started.wait(2)
                update = {"version": failed_model[1]["version"], "changes": {"priority": 2}}
                assert request(port, path + "/update", method="POST", payload=update)[0] == 200
            finally:
                release.set()
            assert in_flight.result()[0] == 409
        assert request(port, path)[1]["human_brief"] == failed_model[1]["human_brief"]
        repaired = request(port, refresh, method="POST", payload={})
        assert repaired[0] == 200, repaired
        monkeypatch.setattr(spec_compiler, "complete_readonly", unavailable)
        assert request(port, refresh, method="POST", payload={}) == repaired
        after = request(port, path)[1]
        assert {key: after["human_brief"][key] for key in GENERATED} == GENERATED
        for key in ("relations", "technical_spec", "state", "delivery"):
            if key in before:
                assert before[key] == after[key]
        assert after["task"]["title"] == before["task"]["title"]
        assert after["priority_value"] == 2
    with ledger._write() as db:
        row = db.execute("SELECT human_brief_json, policy_override_json FROM tasks WHERE id=?", (legacy.id,)).fetchone()
        assert json.loads(row["human_brief_json"]) == GENERATED
        assert json.loads(row["policy_override_json"]) == {"execution_history": [{"status": "done", "head": "recorded"}]}

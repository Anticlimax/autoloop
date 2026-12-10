import json
from contextlib import closing

import pytest
import test_web_api
from test_web_api import OWNER, PROJECT, request, running_server

from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.web_api import graph
from autoloop_engine.web_api.viewmodels import ViewModels

ledger_fixture = test_web_api.ledger
isolated = test_web_api.isolated
PATH = f"/api/projects/{PROJECT.slug}/graph"
CREATE = {
    "op": "create_task",
    "title": "补上收件地址验证",
    "group": "企微录单",
    "description": "收到没有收件地址的订单时提示补齐地址。",
    "write_scope": ["src/orders.py", "  ` ./tests/ `  ", "././tests/"],
    "acceptance": [
        {"id": "address", "method": "inspect", "target": "src/orders.py",
         "operator": "exists", "expected": True}
    ],
    "reason": "缺少收件地址时订单无法交付",
}


def _seed_proposal(ledger):
    for key, title in (("source", "读取订单"), ("done", "校验订单"), ("obsolete", "旧对接流程")):
        ledger.create_task(key, PROJECT.id, title)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done',policy_override_json=? WHERE id='done'",
                   (json.dumps({"task_number": "CASE-001", "workspace_run": {
                       "status": "done", "thread": "old-thread", "run": "old-run", "head": "old-head"
                   }}),))
        db.execute("UPDATE tasks SET state='Done',policy_override_json=? WHERE id='obsolete'",
                   (json.dumps({"workspace_run": {"status": "done", "head": "obsolete-head"}}),))
        db.execute("INSERT INTO task_dependencies VALUES ('done','obsolete','hard_blocks')")
    actions = [
        {"op": "add_edge", "from": "source", "to": "CASE-001", "reason": "需要原始订单"},
        {"op": "archive_task", "task": "obsolete", "reason": "流程已下线"},
        CREATE,
        {"op": "set_group", "task": "CASE-001", "group": "M0 底座", "reason": "归入共用能力"},
        {"op": "reopen_task", "task": "CASE-001", "reason": "漏验地址", "target_state": "Ready"},
        {"op": "remove_edge", "from": "obsolete", "to": "CASE-001", "reason": "旧流程已经停用"},
    ]
    return actions


def test_graph_proposal_applies_selected_actions_once(ledger_fixture):
    ledger = ledger_fixture
    actions = _seed_proposal(ledger)
    views = ViewModels(ledger)
    revision = views.graph(PROJECT.slug)["revision"]
    with ledger._write() as db:
        db.execute(
            """INSERT INTO tasks(id,project_id,title,client_scope,state,source_type,policy_override_json)
               VALUES ('analysis',?,'项目分析',?,'Done','graph_analysis',?)""",
            (PROJECT.id, PROJECT.client_scope, json.dumps({
                "graph_revision": revision,
                "workspace_run": {"status": "done", "thread": "review",
                                  "message": {"preview": "总览\n```json\n" + json.dumps(actions) + "\n```\n附录"}},
            })),
        )
    body = {"revision": revision, "key": "attempt", "analysis_key": "analysis",
            "selected_indices": list(range(len(actions)))}
    with running_server(ledger, approver=OWNER) as port:
        status, before, _ = request(port, PATH)
        assert status == 200 and before["groups"] == []
        assert before["nodes"]["done"]["group"] is None
        published = before["analyses"][0]["proposal_actions"]
        assert [item["op"] for item in published] == [item["op"] for item in actions]
        assert all(item["applicable"] is True and item["blocked_reason"] is None for item in published)
        assert published[2]["write_scope"] == ["src/orders.py", "tests"]
        endpoint = PATH + "/apply-proposal"
        assert request(port, endpoint, method="POST", payload={**body, "selected_indices": [0]})[0] == 409
        assert request(port, PATH)[1] == before
        status, applied, _ = request(port, endpoint, method="POST", payload=body)
        assert status == 200, applied
        assert request(port, endpoint, method="POST", payload=body)[:2] == (200, applied)
        assert request(port, endpoint, method="POST", payload={**body, "selected_indices": [2]})[0] == 409
        assert request(port, endpoint, method="POST", payload={**body, "key": "new"})[0] == 409

        _, updated, _ = request(port, PATH)
        assert updated["revision"] == applied["revision"] != revision
        assert updated["groups"] == ["M0 底座", "企微录单"]
        assert "obsolete" not in updated["nodes"]
        assert updated["nodes"]["done"]["state"] == "Ready"
        assert updated["nodes"]["done"]["group"] == "M0 底座"
        [link] = updated["links"]
        assert {field: link[field] for field in ("from", "to", "kind", "reason")} == {
            "from": "source", "to": "done", "kind": "hard_blocks", "reason": "需要原始订单",
        }
        assert updated["nodes"]["source"]["state"] != "Done"
        assert (link["input"], link["decision"]) == ("delivery", "upstream_incomplete")
        assert {"declared_input", "consumes"}.isdisjoint(link)
        created = applied["applied"][2]["task"]
        assert updated["nodes"][created]["group"] == "企微录单"
        assert updated["nodes"][created]["state"] == "Backlog"
        assert all(not item["applicable"] for item in updated["analyses"][0]["proposal_actions"])

    with closing(ledger._connect()) as db:
        done = db.execute("SELECT * FROM tasks WHERE id='done'").fetchone()
        done_policy = json.loads(done["policy_override_json"])
        assert done["spec_version"] == 2 and done["completed_at"] is None
        assert done_policy["execution_history"][0]["head"] == "old-head"
        assert "workspace_run" not in done_policy
        obsolete = db.execute("SELECT * FROM tasks WHERE id='obsolete'").fetchone()
        assert obsolete["state"] == "Cancelled"
        obsolete_policy = json.loads(obsolete["policy_override_json"])
        assert obsolete_policy["archive"]["reason"] == "流程已下线"
        assert obsolete_policy["archive"]["before"] == "Done"
        assert obsolete_policy["execution_history"][0]["head"] == "obsolete-head"
        archived = db.execute(
            "SELECT report_json FROM audit_reports WHERE json_extract(report_json,'$.kind')='task_archived'"
        ).fetchone()
        assert json.loads(archived[0]) == obsolete_policy["archive"]
        rows = db.execute("SELECT * FROM tasks WHERE title=?", (CREATE["title"],)).fetchall()
        assert len(rows) == 1 and json.loads(rows[0]["write_scope_json"]) == ["src/orders.py", "tests"]
        assert json.loads(rows[0]["acceptance_criteria_json"]) == CREATE["acceptance"]
        assert db.execute("SELECT count(*) FROM project_graph_edits").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 5


@pytest.mark.parametrize("scope", [[" `./../external/` "], ["/tmp/project"], ["C:/project"], [" `./` "], []])
def test_graph_proposal_rejects_unsafe_create_scope(ledger_fixture, scope):
    views = ViewModels(ledger_fixture)
    before = views.graph(PROJECT.slug)
    body = {
        "key": "unsafe-create",
        "revision": before["revision"],
        "actions": [{**CREATE, "write_scope": scope}],
    }
    with pytest.raises(graph.StartUnavailable, match="提案第 1 项"):
        graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert views.graph(PROJECT.slug) == before


@pytest.mark.parametrize("state", ["InProgress", "Merging", "Done"])
def test_graph_proposal_rejects_archiving_running_or_reopening_task(ledger_fixture, state):
    ledger = ledger_fixture
    ledger.create_task("order", PROJECT.id, "读取订单")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state=? WHERE id='order'", (state,))
    actions = [{"op": "archive_task", "task": "order", "reason": "流程已下线"}]
    if state == "Done":
        actions.append({"op": "reopen_task", "task": "order", "reason": "核对新流程"})
    views = ViewModels(ledger)
    before = views.graph(PROJECT.slug)
    body = {"key": "invalid-archive", "revision": before["revision"], "actions": actions}
    reason = "重复操作" if state == "Done" else "仅可归档当前没有运行的任务"
    with pytest.raises(graph.StartUnavailable, match=reason):
        graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert views.graph(PROJECT.slug) == before


def test_explicit_proposal_rolls_back_all_writes_on_late_failure(ledger_fixture, monkeypatch):
    ledger = ledger_fixture
    actions = _seed_proposal(ledger)
    views = ViewModels(ledger)
    before = views.graph(PROJECT.slug)
    body = {"key": "explicit", "revision": before["revision"], "actions": actions}

    def fail(db, project):
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 4
        assert db.execute("SELECT state FROM tasks WHERE id='done'").fetchone()[0] == "Ready"
        raise graph.StartUnavailable("candidate graph is invalid")

    with monkeypatch.context() as patch:
        patch.setattr(graph, "_ensure_acyclic", fail)
        with pytest.raises(graph.StartUnavailable, match="candidate graph is invalid"):
            graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert views.graph(PROJECT.slug) == before
    applied = graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert applied == graph.apply_proposal(views, PROJECT.slug, body, OWNER)


def test_group_edit_changes_revision_and_can_clear_group(ledger_fixture):
    ledger = ledger_fixture
    ledger.create_task("order", PROJECT.id, "读取订单")
    with running_server(ledger, approver=OWNER) as port:
        before = request(port, PATH)[1]
        change = {"key": "assign", "revision": before["revision"],
                  "changes": [{"op": "set_group", "task": "order", "group": " 订单处理 "}]}
        status, result, _ = request(port, PATH, method="POST", payload=change)
        assert status == 200 and result["revision"] != before["revision"]
        assert result["nodes"]["order"]["group"] == "订单处理"
        assert result["groups"] == ["订单处理"]
        change = {"key": "clear", "revision": result["revision"],
                  "changes": [{"op": "group", "to": "order", "value": None}]}
        status, result, _ = request(port, PATH, method="POST", payload=change)
        assert status == 200 and result["groups"] == []
        assert result["nodes"]["order"]["group"] is None


def test_graph_proposal_accepts_action_alias_and_large_batch(ledger_fixture):
    ledger = ledger_fixture
    for i in range(60):
        ledger.create_task(f"task-{i:02}", PROJECT.id, f"读取订单 {i}")
    views = ViewModels(ledger)
    before = views.graph(PROJECT.slug)
    actions = [
        {"action": "set_group", "task": f"task-{i:02}", "group": "收银主线", "reason": "归入收银主线"}
        for i in range(60)
    ]
    result = graph.apply_proposal(
        views, PROJECT.slug, {"key": "large-batch", "revision": before["revision"], "actions": actions}, OWNER
    )
    assert len(result["applied"]) == 60
    assert all(item["op"] == "set_group" for item in result["applied"])
    after = views.graph(PROJECT.slug)
    assert after["groups"] == ["收银主线"]
    assert after["active_total"] == 60 and after["ungrouped_active_count"] == 0
    assert '"op"' in graph.GRAPH_ANALYSIS_OUTPUT
    assert "不得只输出 JSON" in graph.GRAPH_ANALYSIS_OUTPUT


@pytest.mark.parametrize("group", [" InDePeNdEnT ", "UNGROUPED", "None", "null", "other"])
def test_graph_proposal_rejects_sentinel_groups(ledger_fixture, group):
    ledger = ledger_fixture
    ledger.create_task("order", PROJECT.id, "读取订单")
    views = ViewModels(ledger)
    before = views.graph(PROJECT.slug)
    for action in (CREATE, {"op": "set_group", "task": "order", "reason": "订单主线"}):
        body = {"key": "sentinel", "revision": before["revision"], "actions": [{**action, "group": group}]}
        with pytest.raises(graph.StartUnavailable, match="英文占位值"):
            graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert views.graph(PROJECT.slug) == before


@pytest.mark.parametrize("group", [None, "  ", "Orders"])
def test_graph_proposal_requires_chinese_group_for_active_tasks(ledger_fixture, group):
    ledger = ledger_fixture
    ledger.create_task("order", PROJECT.id, "读取订单")
    views = ViewModels(ledger)
    before = views.graph(PROJECT.slug)
    body = {
        "key": "no-chinese-group",
        "revision": before["revision"],
        "actions": [{"op": "set_group", "task": "order", "group": group, "reason": "订单主线"}],
    }
    with pytest.raises(graph.StartUnavailable, match="非空中文业务分组"):
        graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert views.graph(PROJECT.slug) == before


def test_graph_proposal_skips_redundant_groups_and_preserves_action_indices(ledger_fixture):
    ledger = ledger_fixture
    order = ledger.create_task("order", PROJECT.id, "读取订单")
    refund = ledger.create_task("refund", PROJECT.id, "核对退款")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='order'",
                   (json.dumps({"group": "订单处理"}),))
    views = ViewModels(ledger)
    revision = views.graph(PROJECT.slug)["revision"]
    action = {"op": "set_group", "task": "order", "group": " 订单处理 ", "reason": "归入订单"}
    assign = {**action, "task": "refund", "group": "售后处理"}
    body = {"key": "redundant", "revision": revision, "actions": [action, assign, assign]}
    applied = graph.apply_proposal(views, PROJECT.slug, body, OWNER)
    assert applied["applied"] == [{"index": 1, "op": "set_group", "task": "refund", "group": "售后处理"}]
    assert graph.apply_proposal(views, PROJECT.slug, body, OWNER) == applied
    with closing(ledger._connect()) as db:
        assert dict(db.execute("SELECT id,version FROM tasks")) == {
            "order": order.version, "refund": refund.version + 1,
        }


def test_shape_and_analysis_use_same_proposal_rules(ledger_fixture, isolated, monkeypatch):
    ledger = ledger_fixture
    actions = _seed_proposal(ledger)
    actions = [
        {**action, "op": op} for action, op in zip(
            actions, ("add_dep", "archive", "create_task", "set_group", "reopen", "remove_dep"), strict=True,
        )
    ]
    actions.extend([
        {**actions[3], "task": "source", "group": "订单读取"},
        actions[3],
        {**actions[3], "task": "source", "group": "Other"},
        {**CREATE, "title": "读取订单"},
    ])
    views = ViewModels(ledger)
    revision = views.graph(PROJECT.slug)["revision"]
    report = "项目处理建议\n```json\n" + json.dumps(actions) + "\n```"
    with ledger._write() as db:
        db.execute("UPDATE tasks SET archetype='implementation' WHERE id='done'")
        db.execute(
            """INSERT INTO tasks(id,project_id,title,client_scope,state,source_type,policy_override_json)
               VALUES ('analysis',?,'项目分析',?,'Done','graph_analysis',?)""",
            (PROJECT.id, PROJECT.client_scope, json.dumps({
                "graph_revision": revision,
                "workspace_run": {"status": "done", "thread": "review", "message": {"preview": report}},
            })),
        )
    monkeypatch.setattr("autoloop_engine.web_api.server.wake", lambda _: pytest.fail("proposal woke execution"))
    with running_server(ledger, approver=OWNER) as port:
        saved = {"project": PROJECT.slug, "revision": revision, "key": "shape", "actions": actions}
        status, preview, _ = request(port, "/api/intake/board-proposal", method="POST", payload=saved)
        assert status == 200, preview
        before = request(port, PATH)[1]
        historical = before["analyses"][0]
        assert request(port, PATH + "/proposals/analysis")[1] == historical
        assert preview["proposal_actions"] == historical["proposal_actions"]
        assert preview["group_coverage"] == historical["group_coverage"]
        assert preview["group_coverage"]["ungrouped_active_count"] == 0
        assert [action["applicable"] for action in preview["proposal_actions"]] == [True] * 7 + [False] * 3
        assert not before["nodes"]["source"]["group"]

        selection = {"revision": revision, "key": "apply", "proposal_key": preview["key"]}
        status, _, _ = request(port, PATH + "/apply-proposal", method="POST", payload={**selection, "selected_indices": [0, 1, 3, 4]})
        assert status == 409
        assert request(port, PATH)[1] == before
        status, applied, _ = request(port, PATH + "/apply-proposal", method="POST", payload={**selection, "selected_indices": [0, 1, 3, 4, 5, 6]})
        assert status == 200, applied
        assert [item["index"] for item in applied["applied"]] == [0, 1, 3, 4, 5, 6]
        assert "obsolete" not in request(port, PATH)[1]["nodes"]
    with closing(ledger._connect()) as db:
        reopened = db.execute("SELECT * FROM tasks WHERE id='done'").fetchone()
        policy = json.loads(reopened["policy_override_json"])
        assert reopened["state"] == "Ready" and reopened["archetype"] == "implementation"
        assert "workspace_run" not in policy and "start_request" not in policy
        assert policy["board_reopen_requires_start"]
    state, repo = isolated
    with ledger._write() as db:
        db.execute("UPDATE projects SET repo_path=?,integration_branch=? WHERE id=?",
                   (str(repo), "autoloop/integration", PROJECT.id))
    from test_daemon_mcp import PROFILE, REVIEW

    Daemon(ledger, PROJECT.id, {"workspace_sessions": True}, Schedule(PROFILE, REVIEW, ()), state).tick()
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT state,policy_override_json FROM tasks WHERE id='done'").fetchone()
        assert row["state"] == "Ready" and "workspace_run" not in json.loads(row["policy_override_json"])
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0


def test_shape_proposal_previews_and_applies_task_lanes(ledger_fixture, monkeypatch):
    monkeypatch.setattr("autoloop_engine.web_api.server.wake", lambda _: pytest.fail("proposal woke execution"))
    runnable = {**CREATE, "lane": "run_queue"}
    external = {
        "op": "create_task", "title": "确认跨日订单政策", "group": "企微录单",
        "description": "lane: external_wait\n由财务签认跨日订单处理规则。", "reason": "需要财务回执",
    }
    roadmap = {
        "op": "create_task", "title": "增加多币种结算", "group": "企微录单",
        "description": "二期有跨币种订单后重新评估。", "reason": "纳入二期规划", "lane": "roadmap",
    }
    actions = [
        runnable, external, roadmap,
        {**runnable, "title": "缺少范围的任务", "write_scope": []},
        {**runnable, "title": "缺少验收的任务", "acceptance": []},
        {**runnable, "title": "需要人工验收的任务",
         "acceptance": [{**CREATE["acceptance"][0], "method": "manual"}]},
        {**runnable, "title": "分类未知的任务", "lane": "later"},
        {**external, "title": "分类冲突的任务", "lane": "roadmap"},
    ]
    with running_server(ledger_fixture, approver=OWNER) as port:
        context = request(port, f"/api/projects/{PROJECT.slug}/planning-context")[1]
        for lane in ("run_queue", "external_wait", "roadmap"):
            assert lane in context["review_guidance"]
            assert lane in context["board_proposal_guidance"]
        revision = context["graph"]["revision"]
        status, preview, _ = request(port, "/api/intake/board-proposal", method="POST", payload={
            "project": PROJECT.slug, "key": "shape-lanes", "revision": revision, "actions": actions,
        })
        assert status == 200, preview
        assert [action["applicable"] for action in preview["proposal_actions"]] == [True] * 3 + [False] * 5
        assert [action["lane"] for action in preview["proposal_actions"][:3]] == [
            "run_queue", "external_wait", "roadmap",
        ]
        assert request(port, PATH)[1]["nodes"] == {}
        body = {"key": "apply-lanes", "revision": revision, "proposal_key": preview["key"]}
        endpoint = PATH + "/apply-proposal"
        assert request(port, endpoint, method="POST", payload={**body, "selected_indices": [0, 4]})[0] == 409
        assert request(port, PATH)[1]["nodes"] == {}
        payload = {**body, "selected_indices": [0, 1, 2]}
        status, applied, _ = request(port, endpoint, method="POST", payload=payload)
        assert status == 200, applied
        assert request(port, endpoint, method="POST", payload=payload)[:2] == (200, applied)
        assert [item["state"] for item in applied["applied"]] == ["Todo", "Blocked", "Backlog"]
        nodes = request(port, PATH)[1]["nodes"]
        run, gate, later = [nodes[item["task"]] for item in applied["applied"]]
        assert (run["state"], gate["state"], later["state"]) == ("Todo", "Blocked", "Backlog")
        assert gate["manual_gate"] is True and gate["focus"] == "decision"
        assert later["deferred_scope"] is True
        assert "manual_gate" not in run and "deferred_scope" not in run


def _lane_card(ledger, key, *, state="Backlog", policy=None, scope=(), acceptance=(), archetype=None):
    ledger.create_task(key, PROJECT.id, f"处理业务事项 {key}")
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state=?,archetype=?,policy_override_json=?,
                      write_scope_json=?,acceptance_criteria_json=? WHERE id=?""",
                   (state, archetype, json.dumps({"group": "企微录单", **(policy or {})}),
                    json.dumps(scope), json.dumps(acceptance), key))


def _apply_lane_proposal(port, key, actions):
    return request(port, PATH + "/apply-proposal", method="POST", payload={
        "key": key, "revision": request(port, PATH)[1]["revision"], "actions": actions,
    })


def _lane_action(task, lane):
    return {"op": "set_lane", "task": task, "lane": lane, "reason": "调整当前业务分工"}


def test_set_lane_updates_existing_card_through_board_proposal(ledger_fixture):
    ledger = ledger_fixture
    _lane_card(ledger, "order", policy={"task_number": "CASE-010"},
               scope=["src/orders.py"], acceptance=CREATE["acceptance"])
    with running_server(ledger, approver=OWNER) as port:
        context = request(port, f"/api/projects/{PROJECT.slug}/planning-context")[1]
        assert "构建、类型检查和文件存在只能作为补充" in context["board_proposal_guidance"]
        assert "set_lane" in context["board_proposal_guidance"]
        action = {**_lane_action("order", "external_wait"), "task_number": "CASE-010"}
        revision = context["graph"]["revision"]
        status, preview, _ = request(port, "/api/intake/board-proposal", method="POST", payload={
            "project": PROJECT.slug, "key": "shape-existing", "revision": revision, "actions": [action],
        })
        assert status == 200 and preview["proposal_actions"][0]["applicable"], preview
        status, applied, _ = request(port, PATH + "/apply-proposal", method="POST", payload={
            "key": "apply-existing", "revision": revision, "proposal_key": preview["key"], "selected_indices": [0],
        })
        assert status == 200 and applied["applied"][0]["state"] == "Blocked", applied
        for lane, target, flag in (("external_wait", "Blocked", "manual_gate"),
                                   ("roadmap", "Backlog", "deferred_scope"),
                                   ("run_queue", "Todo", None)):
            if lane != "external_wait":
                action = {**_lane_action(None, lane), "task_number": "CASE-010"}
                status, applied, _ = _apply_lane_proposal(port, lane, [action])
                assert status == 200 and applied["applied"][0]["state"] == target, applied
            nodes = request(port, PATH)[1]["nodes"]
            assert set(nodes) == {"order"}
            assert (nodes["order"]["lane"], nodes["order"]["state"]) == (lane, target)
            with closing(ledger._connect()) as db:
                row = db.execute("SELECT * FROM tasks WHERE id='order'").fetchone()
            policy = json.loads(row["policy_override_json"])
            assert policy["task_number"] == "CASE-010" and policy["lane"] == lane
            assert (policy.get("manual_gate"), policy.get("deferred_scope")) == (
                True if flag == "manual_gate" else None, True if flag == "deferred_scope" else None,
            )
            assert row["archetype"] == ("human" if lane == "external_wait" else None)


@pytest.mark.parametrize(("scope", "acceptance", "lane"), [
    ([], CREATE["acceptance"], "run_queue"),
    (["src/orders.py"], [], "run_queue"),
    (["src/orders.py"], [{**CREATE["acceptance"][0], "method": "manual"}], "run_queue"),
    (["src/orders.py"], [{**CREATE["acceptance"][0], "method": "command", "target": ""}], "run_queue"),
    (["src/orders.py"], CREATE["acceptance"], "later"),
    (["src/orders.py"], CREATE["acceptance"], None),
])
def test_set_lane_rejects_invalid_classification(ledger_fixture, scope, acceptance, lane):
    _lane_card(ledger_fixture, "order", scope=scope, acceptance=acceptance)
    with running_server(ledger_fixture, approver=OWNER) as port:
        before = request(port, PATH)[1]
        status, result, _ = _apply_lane_proposal(port, "invalid", [_lane_action("order", lane)])
        assert status == 409, result
        assert request(port, PATH)[1] == before


def test_set_lane_clears_unstarted_queue_and_retains_bound_execution(ledger_fixture):
    ledger = ledger_fixture
    start = {"status": "queued", "key": "prior", "scope": "project"}
    for key in ("native", "workspace", "reserved", "bound"):
        policy = {"lane": "run_queue", "start_request": start}
        if key == "workspace":
            policy["workspace_run"] = {"status": "queued"}
        elif key == "reserved":
            policy["workspace_run"] = graph.workspace_request({"id": key, "spec_version": 1}, PROJECT.id, "prior", {})
        elif key == "bound":
            policy["workspace_run"] = {"status": "queued", "thread": "actual-thread", "run": "actual-run"}
        _lane_card(ledger, key, state="Ready", policy=policy)
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = _apply_lane_proposal(port, "park", [
            _lane_action("native", "external_wait"), _lane_action("workspace", "external_wait"),
            _lane_action("reserved", "roadmap"), _lane_action("bound", "roadmap"),
        ])
        assert status == 200, result
    with closing(ledger._connect()) as db:
        policies = {row[0]: json.loads(row[1]) for row in db.execute("SELECT id,policy_override_json FROM tasks")}
        for key in ("native", "workspace", "reserved"):
            assert {"start_request", "workspace_run", "execution_history"}.isdisjoint(policies[key])
        assert policies["bound"]["execution_history"][-1]["run"] == "actual-run"
        assert policies["bound"]["start_request"] == start


def test_set_lane_reopen_preserves_lane_and_restores_its_state(ledger_fixture):
    ledger = ledger_fixture
    for lane, flags in (("run_queue", {}), ("external_wait", {"manual_gate": True}),
                        ("roadmap", {"deferred_scope": True})):
        _lane_card(ledger, lane, state="Done", policy={"lane": lane, **flags})
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = _apply_lane_proposal(port, "reopen", [
            {"op": "reopen_task", "task": lane, "reason": "需要重新核对"}
            for lane in ("run_queue", "external_wait", "roadmap")
        ])
        assert status == 200, result
        assert [action["state"] for action in result["applied"]] == ["Ready", "Blocked", "Backlog"]
        nodes = request(port, PATH)[1]["nodes"]
        for lane in ("run_queue", "external_wait", "roadmap"):
            assert nodes[lane]["lane"] == lane
        assert nodes["external_wait"]["manual_gate"] is True
        assert nodes["roadmap"]["deferred_scope"] is True


def test_set_lane_external_wait_requires_receipt_and_unlocks_downstream(ledger_fixture, isolated):
    from autoloop_engine.web_api.viewmodels import prerequisite_issue

    ledger = ledger_fixture
    _, repo = isolated
    runtime = ledger.path.parent / "native-runner.json"
    runtime.write_text(json.dumps({"workspace_sessions": True}))
    runtime.chmod(0o600)
    _lane_card(ledger, "external", state="Ready", policy={"lane": "run_queue"})
    _lane_card(ledger, "downstream", state="Todo", policy={"lane": "run_queue", "deliverable": "text"},
               scope=["follow.txt"], acceptance=CREATE["acceptance"])
    with ledger._write() as db:
        db.execute("UPDATE projects SET repo_path=?,integration_branch='autoloop/integration' WHERE id=?",
                   (str(repo), PROJECT.id))
        db.execute("INSERT INTO task_dependencies VALUES ('downstream','external','hard_blocks')")
    api = f"/api/projects/{PROJECT.slug}"
    closeout = api + "/tasks/external/complete-external-wait"
    body = {"receipt": "财务已签认跨日订单处理规则。"}
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = _apply_lane_proposal(port, "external", [_lane_action("external", "external_wait")])
        assert status == 200, result
        status, launch, _ = request(port, api + "/start", method="POST", payload={
            "key": "enable", "agent": "workspace:codex/fixture",
        })
        assert status == 200 and launch["auto_pickup"], launch
        assert launch["cards"][0]["task_key"] == "external" and launch["cards"][0]["status"] == "unavailable"
        assert request(port, "/api/workspace/poll", method="POST", payload={"project_roots": [str(repo)]})[1]["jobs"] == []
        assert request(port, closeout, method="POST", payload={"receipt": " \n "})[0] == 400
        assert request(port, api + "/tasks/downstream/complete-external-wait", method="POST", payload=body)[0] == 409
        assert request(port, PATH)[1]["nodes"]["external"]["state"] == "Blocked"
        with closing(ledger._connect()) as db:
            assert prerequisite_issue(db, "downstream")
        status, receipt, _ = request(port, closeout, method="POST", payload=body)
        assert status == 200 and receipt["state"] == "Done", receipt
        assert request(port, closeout, method="POST", payload=body)[:2] == (200, receipt)
        detail = request(port, "/api/tasks/external")[1]
        assert detail["manual_closeout"]["note"] == body["receipt"]
        assert request(port, PATH)[1]["nodes"]["external"]["state"] == "Done"
        with closing(ledger._connect()) as db:
            assert prerequisite_issue(db, "downstream") is None
            assert db.execute("SELECT count(*) FROM runs WHERE task_id='external'").fetchone()[0] == 0
            policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id='external'").fetchone()[0])
            assert {"start_request", "workspace_run"}.isdisjoint(policy)
        jobs = request(port, "/api/workspace/poll", method="POST", payload={"project_roots": [str(repo)]})[1]["jobs"]
        assert [job["task"] for job in jobs] == ["downstream"]

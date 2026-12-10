import json
import sqlite3
from contextlib import closing
from hashlib import sha256

import pytest
import test_web_api
from test_web_api import OWNER, PROJECT, request, running_server

from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.graph import PROJECT_REVIEW, analyze_graph
from autoloop_engine.web_api.viewmodels import ViewModels

ledger_fixture = test_web_api.ledger
PATH = f"/api/projects/{PROJECT.slug}/graph"


def test_graph_analysis_stores_full_bound_projection_answer(ledger_fixture, tmp_path, monkeypatch):
    ledger = ledger_fixture
    views = ViewModels(ledger)
    ledger.create_task("order", PROJECT.id, "读取订单")
    ledger.create_task("archived", PROJECT.id, "之前的流程")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Cancelled' WHERE id='archived'")
    before = views.graph(PROJECT.slug)
    body = {"key": "analysis", "revision": before["revision"], "task": None}
    key = analyze_graph(views, PROJECT.slug, body, OWNER, {"workspace_sessions": True})["key"]
    assert analyze_graph(views, PROJECT.slug, body, OWNER, {"workspace_sessions": True})["key"] == key
    with ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE source_type='graph_analysis'").fetchone()
        job = json.loads(row["policy_override_json"])["workspace_run"]
        assert PROJECT_REVIEW in row["raw_request"]
        assert "之前的流程" not in row["raw_request"]
        assert "标题已有阶段前缀的主线卡也要补齐" in row["raw_request"]
        assert '"independent"' not in row["raw_request"]
        policy = json.loads(row["policy_override_json"])
        policy["workspace_run"]["status"] = "starting"
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id=?",
                   (json.dumps(policy), row["id"]))
    action = {"op": "set_group", "task": "order", "group": "订单处理", "reason": "归入订单处理"}
    answer = "项目处置总览\n" + "核对最近交付回执。\n" * 400 + "\n```json\n" + json.dumps([action]) + "\n```\n附录结尾"
    blob = answer.encode()
    message = {"id": "final", "preview": answer[:2600], "bytes": len(blob), "sha256": sha256(blob).hexdigest()}

    state = tmp_path / "statev2.sqlite"
    with closing(sqlite3.connect(state)) as db:
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_turn_items
                (thread_id,run_id,type,status,payload_json);
            CREATE TABLE orchestration_v2_projection_messages
                (thread_id,run_id,message_id,role,streaming,payload_json);
        """)
        db.execute("INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,'assistant_message','completed',?)",
                   (job["thread"], "current", json.dumps({"text": answer, "messageId": "final"})))
        db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,'final','assistant',0,?)",
                   (job["thread"], "different", json.dumps({"text": "其他运行"})))
        db.commit()

    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    with running_server(ledger, approver=OWNER, analysis_state=state) as port:
        response = {"task": row["id"], "thread": job["thread"], "attempt": job["key"], "status": "running",
                    "run": "current"}
        assert request(port, "/api/workspace/report", method="POST", payload=response)[1]["status"] == "running"
        response.update(status="review", delivery={"message": message})
        assert request(port, "/api/workspace/report", method="POST",
                       payload={**response, "run": "different"})[1]["status"] == "running"
        assert request(port, "/api/workspace/report", method="POST", payload=response)[1]["status"] == "checking"
        state.unlink()  # The full report must now survive the loss of the projection.
        workspace_runs._reconcile_delivery(ledger, row["id"], job["thread"])
        analysis = request(port, PATH)[1]["analyses"][0]
        assert analysis["status"] == "done" and analysis["report"] == answer
        assert analysis["proposal_actions"] == [{**action, "applicable": True, "blocked_reason": None}]
        detail = request(port, "/api/tasks/" + key)[1]
        assert detail["description"] == answer
        assert list(request(port, PATH)[1]["nodes"]) == ["order"]


@pytest.mark.parametrize("complete", [False, True])
def test_graph_analysis_reports_projected_group_coverage(ledger_fixture, complete):
    ledger = ledger_fixture
    views = ViewModels(ledger)
    for task, title in (
        ("order", "M0 读取订单"), ("legacy", "核对退款"), ("grouped", "校验订单"),
        ("retire", "停用接口"), ("done", "完成盘点"), ("cancelled", "取消迁移"),
        ("reopen", "核对报表"),
    ):
        ledger.create_task(task, PROJECT.id, title)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id IN ('done','reopen')")
        db.execute("UPDATE tasks SET state='Cancelled' WHERE id='cancelled'")
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='legacy'",
                   (json.dumps({"group": " OtHeR ", "task_number": "CASE-007"}),))
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='grouped'",
                   (json.dumps({"group": "订单处理"}),))
    revision = views.graph(PROJECT.slug)["revision"]
    group_action = {"op": "set_group", "task": "order", "group": "订单处理", "reason": "归入订单"}
    actions = [
        {**group_action, "task": "grouped"},
        group_action,
        group_action,
        {"op": "archive_task", "task": "retire", "reason": "旧流程已停用"},
        {"op": "reopen_task", "task": "reopen", "reason": "需再次核对报表"},
        {**group_action, "task": "reopen", "group": "经营报表"},
        {**group_action, "task": "legacy", "group": "售后处理" if complete else " UnGrOuPeD "},
    ]
    if not complete:
        actions[1:3] = []
    with ledger._write() as db:
        db.execute(
            """INSERT INTO tasks(id,project_id,title,client_scope,state,source_type,policy_override_json)
               VALUES ('analysis',?,'项目分析',?,'Done','graph_analysis',?)""",
            (PROJECT.id, PROJECT.client_scope, json.dumps({
                "graph_revision": revision,
                "workspace_run": {"status": "done", "thread": "review",
                                  "message": {"preview": "总览\n```json\n" + json.dumps(actions) + "\n```"}},
            })),
        )
    analysis = views.graph(PROJECT.slug)["analyses"][0]
    coverage = analysis["group_coverage"]
    assert coverage["active_total"] == 4
    published = analysis["proposal_actions"]
    assert len(published) == len(actions)
    assert "无需变更" in published[0]["blocked_reason"]
    if complete:
        assert [item["applicable"] for item in published] == [False, True, False, True, True, True, True]
        assert coverage["ungrouped_active_count"] == 0
        assert coverage["ungrouped_tasks"] == []
        assert coverage["warning"] is None
    else:
        assert not published[-1]["applicable"]
        assert "英文占位值" in published[-1]["blocked_reason"]
        assert coverage["ungrouped_active_count"] == 2
        assert coverage["ungrouped_tasks"] == [
            {"task": "legacy", "task_number": "CASE-007", "title": "核对退款"},
            {"task": "order", "task_number": None, "title": "M0 读取订单"},
        ]
        assert "2 张活跃卡" in coverage["warning"]

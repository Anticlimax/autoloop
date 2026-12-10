import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier, Event

from test_daemon_mcp import PROFILE as BUILDER_PROFILE
from test_daemon_mcp import REVIEW
from test_panel_intake import FORM, KEY, RAW, _git
from test_panel_intake import loopback as loopback
from test_panel_intake import service as service

from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.planner import intake
from autoloop_engine.planner.validator import InvalidPlan
from autoloop_engine.web_api import server, workspace_runs
from autoloop_engine.web_api.viewmodels import public_key

DRAFT = f"/api/intake/{KEY}"
CONFIRM = {"key": "2" * 32, "version": 1}
GROUP = "物流订单协作"
BOARD = "/api/projects/engine/board"
PROFILE = {"provider": "codex", "model": "fixture-confirmed", "effort": "medium"}
ACTIVATION = {
    "enabled": True, "key": "confirmed-start",
    "agent": "workspace:codex/fixture-confirmed", "profile": PROFILE,
}


def step(step_id, title, output, path=None, **fields):
    return {
        "id": step_id, "title": title, "focus": "implementation",
        "lane": "run_queue", "paths": [path] if path else [],
        "output": output, "intent": "change_behavior", "after": [],
        **fields,
    }


def submit(loopback, steps, original=RAW, **form):
    status, draft = loopback("/api/intake", {
        "key": KEY, "project": "engine", "original_request": original,
        "form": {**FORM, "parallel": True, "group": GROUP, "steps": steps, **form},
    })
    assert status == 200, draft
    assert draft["plan"]["can_confirm"], (draft["plan"]["issues"], draft["plan"]["confirmation_blocker"])
    assert draft["receipt"] is None
    return draft


def read_receipt(loopback, confirmation=CONFIRM):
    status, confirmed = loopback(DRAFT + "/confirm", confirmation)
    assert status == 200 and confirmed["receipt"], confirmed
    assert loopback(DRAFT) == (200, confirmed)
    receipt = confirmed["receipt"]
    assert receipt["request_key"] == confirmed["request_key"] == KEY
    assert receipt["request_href"] == confirmed["preview_href"] == f"/autoloop#/projects/engine/draft/{KEY}"
    return receipt


def task_rows(db):
    return {public_key(row["id"]): row for row in db.execute("SELECT * FROM tasks")}


def enable_execution(ledger):
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=?", (json.dumps({"auto_pickup": ACTIVATION}),))


def poll_after_tick(ledger):
    config = ledger.path.parent / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True, "builder": PROFILE}))
    config.chmod(0o600)
    daemon = Daemon(ledger, "project", {"workspace_sessions": True},
                    Schedule(BUILDER_PROFILE, REVIEW, ()), ledger.path.parent / "daemon")
    daemon.tick()
    return workspace_runs.poll(ledger)["jobs"]


def assert_member_matches_ledger(member, row, planned_step):
    assert member["step_id"] == planned_step["id"]
    assert member["title"] == row["title"] == planned_step["title"]
    assert member["task_number"] == row["task_number"]
    assert member["task_number"]
    assert member["group"] == row["group"] == planned_step.get("group", GROUP)
    assert member["lane"] == planned_step["lane"]
    assert json.loads(row["write_scope_json"]) == planned_step["paths"]
    policy = json.loads(row["policy_override_json"])
    assert policy["lane"] == planned_step["lane"]
    assert policy["plan_step"]["output"] == planned_step["output"]
    assert "serial_group" not in policy
    return policy


def test_confirm_single_execution_card_and_deferred_card(loopback, service):
    refresh = step("refresh", "增加刷新提醒", "项目总览显示刷新时间", "web/overview.ts")
    later = step("later", "下期保留刷新历史", "刷新历史列表",
                 lane="roadmap", group="项目历史", intent="artifact")
    submit(loopback, [refresh, later])
    receipt = read_receipt(loopback)

    members = {member["step_id"]: member for member in receipt["members"]}
    assert set(members) == {"refresh", "later"}
    current_key, later_key = (members[step_id]["task_key"] for step_id in ("refresh", "later"))
    assert receipt["task_key"] == current_key != later_key
    assert (receipt["task_number"], receipt["group"], receipt["lane"]) == (
        members["refresh"]["task_number"], GROUP, "run_queue",
    )
    assert any(item["title"] == refresh["title"] and item["task_key"] == current_key
               for item in receipt["tasks"])

    with closing(service.ledger._connect()) as db:
        rows = task_rows(db)
        assert len(rows) == 3  # Original request, working card, and deferred card.
        current, deferred = rows[current_key], rows[later_key]
        assert_member_matches_ledger(members["refresh"], current, refresh)
        deferred_policy = assert_member_matches_ledger(members["later"], deferred, later)
        assert not json.loads(current["policy_override_json"]).get("plan_children")
        assert current["state"] == "Ready"
        assert deferred["state"] == "Backlog"
        assert deferred["raw_request"] == RAW
        assert deferred["source_ref"] == current["source_ref"] == current["parent_task_id"]
        assert deferred_policy["deferred_scope"]
        assert db.execute("SELECT count(*) FROM task_dependencies").fetchone()[0] == 0

    status, detail = loopback(f"/api/tasks/{current_key}")
    assert status == 200, detail
    assert detail["task"]["task_number"] == members["refresh"]["task_number"]
    assert set(detail["plan_execution"]["nodes"]) == {"refresh"}
    assert detail["plan_execution"]["pairs"] == []
    board = loopback(BOARD)[1]["graph"]
    assert board["nodes"][later_key]["lane"] == "roadmap"

    # Seed a completed current card so the score can be checked independently of its builder.
    with service.ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id=?", (current["id"],))
        db.execute("UPDATE tasks SET completed_at=? WHERE id=?",
                   (service.ledger._clock().isoformat(), current["id"]))
    status, overview = loopback("/api/overview")
    assert status == 200
    score = overview["delivery_score"]
    assert score["total"] == score["delivered"] == 1 and score["pending"] == 0


def test_confirm_mixed_plan_preserves_contracts_and_is_idempotent(loopback, service):
    original = "更新回执价格和帮助入口。生产发布须由负责人授权，下期再增加历史回执。"
    downstream = step("receipt", "在回执显示最终单价", "回执中的最终单价", "srv/report.py")
    independent = step("help", "更新帮助入口", "帮助菜单入口", "web/overview.ts", group="物流帮助")
    pricing = step("pricing", "提供订单最终单价", "订单最终单价字段", "srv/feed.py")
    wait = step("release", "确认生产发布授权", "负责人签认的发布决定",
                lane="external_wait", group="发布审批", intent="artifact")
    later = step("history", "下期增加历史回执", "可检索的历史回执",
                 lane="roadmap", group="物流规划", intent="artifact")
    downstream["after"] = [
        {"step_id": "pricing", "input": "behavior", "reason": "回执读取实际计算结果",
         "consumes": "订单最终单价字段"},
        {"step_id": "release", "input": "delivery", "reason": "回执分支需要负责人签认",
         "consumes": "发布范围及负责人决定"},
    ]
    for planned, marker in ((downstream, "最终单价"), (pricing, "最终单价"), (independent, "订单帮助")):
        planned["checks"] = [{"id": planned["id"], "method": "inspect", "operator": "contains",
                              "target": planned["paths"][0], "expected": marker}]
    enable_execution(service.ledger)
    # Put the downstream first so confirmation must resolve dependencies by step identity.
    steps = [downstream, independent, pricing, wait, later]
    draft = submit(loopback, steps, original, acceptance="包含：最终单价")
    assert set(draft["plan"]["execution_preview"]["first_wave"]) == {"pricing", "help"}

    barrier = Barrier(2)

    def retry():
        barrier.wait(timeout=10)
        return loopback(DRAFT + "/confirm", CONFIRM)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(retry), executor.submit(retry)
        first_response = first.result()
        assert first_response == second.result()
        assert first_response[0] == 200, first_response[1]
    receipt = read_receipt(loopback)
    assert read_receipt(loopback, {**CONFIRM, "key": "3" * 32}) == receipt
    members = {member["step_id"]: member for member in receipt["members"]}
    keys = {step_id: member["task_key"] for step_id, member in members.items()}
    parent_key = receipt["task_key"]
    assert len(receipt["members"]) == len(steps)
    assert set(members) == {"receipt", "help", "pricing", "release", "history"}
    assert len({parent_key, *keys.values()}) == 6

    with closing(service.ledger._connect()) as db:
        rows = task_rows(db)
        parent = rows[parent_key]
        parent_policy = json.loads(parent["policy_override_json"])
        assert len(rows) == 7
        assert len({row["task_number"] for row in rows.values() if row["task_number"]}) == 6
        assert parent["task_number"] == receipt["task_number"]
        assert parent["group"] == receipt["group"] == GROUP
        assert parent_policy["lane"] == receipt["lane"] == "run_queue"
        assert parent_policy["confirmed_execution"] == ACTIVATION
        assert parent["parent_task_id"] == parent["source_ref"]
        assert rows[public_key(parent["source_ref"])]["raw_request"] == original
        ids = {step_id: rows[key]["id"] for step_id, key in keys.items()}
        policies = {}
        for planned in steps:
            step_id = planned["id"]
            row = rows[keys[step_id]]
            policies[step_id] = assert_member_matches_ledger(members[step_id], row, planned)
            assert row["source_ref"] == parent["source_ref"]
            if planned["lane"] == "run_queue":
                assert row["parent_task_id"] == parent["id"]
                assert policies[step_id]["confirmed_execution"] == ACTIVATION
                criterion, = json.loads(row["acceptance_criteria_json"])
                assert criterion["target"] == planned["paths"][0]
                assert criterion["expected"] == planned["checks"][0]["expected"]
                assert criterion["use_case"]["original_request"] == original
            else:
                assert "confirmed_execution" not in policies[step_id]
                assert "workspace_run" not in policies[step_id]
                assert "start_request" not in policies[step_id]
        assert rows[keys["pricing"]]["state"] == rows[keys["help"]]["state"] == "Ready"
        assert rows[keys["receipt"]]["state"] == "Todo"
        assert rows[keys["release"]]["state"] == "Blocked"
        assert rows[keys["release"]]["archetype"] == "human"
        assert rows[keys["history"]]["state"] == "Backlog"
        relations = {tuple(row) for row in db.execute("SELECT * FROM task_dependencies")}
        assert {(child, source) for child, source, kind in relations if kind == "hard_blocks"} == {
            (ids["receipt"], ids["pricing"]), (ids["receipt"], ids["release"]),
        }
        rollup = {source for child, source, kind in relations
                  if child == parent["id"] and kind == "parent_rollup"}
        assert {ids["receipt"], ids["pricing"], ids["help"]} <= rollup
        assert ids["history"] not in rollup
        assert db.execute("SELECT count(*) FROM approvals WHERE consumed_at IS NOT NULL").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0

    downstream_policy = policies["receipt"]
    for stored, field in (
        ("dependency_inputs", "input"), ("dependency_reasons", "reason"),
        ("dependency_consumes", "consumes"),
    ):
        assert downstream_policy[stored] == {ids[edge["step_id"]]: edge[field] for edge in downstream["after"]}

    status, board = loopback(BOARD)
    assert status == 200
    graph = board["graph"]
    assert set(graph["nodes"]) == {parent_key, *keys.values()}
    for planned in steps:
        node = graph["nodes"][keys[planned["id"]]]
        assert (node["group"], node["lane"], node["artifact"]) == (
            planned.get("group", GROUP), planned["lane"], planned["output"],
        )
    assert graph["nodes"][keys["release"]]["manual_gate"]
    assert graph["nodes"][keys["history"]]["deferred_scope"]
    assert {(edge["from"], edge["to"], edge["input"], edge["reason"], edge["consumes"])
            for edge in graph["links"] if edge["kind"] == "hard_blocks"} == {
        (keys[item["step_id"]], keys["receipt"], item["input"], item["reason"], item["consumes"])
        for item in downstream["after"]
    }

    status, detail = loopback(f"/api/tasks/{parent_key}")
    assert status == 200, detail
    execution = detail["plan_execution"]
    assert {"receipt", "pricing", "help"} <= set(execution["nodes"])
    assert "history" not in execution["nodes"]
    assert all("history" not in pair["nodes"] for pair in execution["pairs"])

    assert loopback(f"/api/intake/{receipt['request_key']}")[1]["original_request"] == original
    jobs = poll_after_tick(service.ledger)
    assert {job["task"] for job in jobs} == {ids["pricing"], ids["help"]}
    assert all(job["profile"] == PROFILE for job in jobs)
    assert all("生产发布" not in job["request"] and "历史回执" not in job["request"] for job in jobs)


def test_confirm_preserves_historical_receipt_and_title_edge(loopback, service):
    pricing = step("pricing", "提供旧版字段", "旧版字段", "srv/feed.py")
    downstream = step("receipt", "在回执显示旧版字段", "旧版字段回执", "srv/report.py", after=[
        {"task": pricing["title"], "input": "behavior", "reason": "回执要读取该字段"},
    ])
    for planned in (pricing, downstream):
        for field in ("id", "lane"):
            del planned[field]
    submit(loopback, [pricing, downstream])
    receipt = read_receipt(loopback)
    saved = receipt["tasks"]
    with service.ledger._write() as db:
        revision = db.execute("SELECT task_id, diff_json FROM task_revisions WHERE spec_version=1").fetchone()
        snapshot = json.loads(revision["diff_json"])
        snapshot["receipt"] = {field: snapshot["receipt"][field] for field in (
            "task_id", "children", "approval_id", "confirmed_at", "approver", "key",
        )}
        for planned in snapshot["proposal"]["steps"]:
            for field in ("id", "lane", "group", "prerequisites"):
                planned.pop(field, None)
        db.execute("UPDATE task_revisions SET diff_json=? WHERE task_id=? AND spec_version=1",
                   (json.dumps(snapshot), revision["task_id"]))
    reread = read_receipt(loopback)
    assert reread["task_key"] == receipt["task_key"]
    assert reread["tasks"] == saved
    assert [row["title"] for row in saved] == [pricing["title"], downstream["title"]]
    graph = loopback(BOARD)[1]["graph"]
    assert any(edge["from"] == saved[0]["task_key"] and edge["to"] == saved[1]["task_key"]
               and edge["kind"] == "hard_blocks" and edge["input"] == "behavior"
               for edge in graph["links"])


def test_confirm_rolls_back_failed_installation_and_retries(loopback, service, monkeypatch):
    submit(loopback, [
        step("refresh", "增加刷新提醒", "项目总览显示刷新时间", "web/overview.ts"),
        step("history", "下期保留刷新历史", "刷新历史列表", lane="roadmap", intent="artifact"),
    ])

    def fail_after_install(db, _project_id):
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 3
        raise InvalidPlan("fixture rejected dependency validation")

    with monkeypatch.context() as patch:
        patch.setattr(intake, "_check_dependencies", fail_after_install)
        assert loopback(DRAFT + "/confirm", CONFIRM)[0] in (400, 409)
    assert loopback(DRAFT)[1]["receipt"] is None
    with closing(service.ledger._connect()) as db:
        for table in ("approvals", "decision_gates", "task_dependencies", "acceptance_mappings"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    assert len(read_receipt(loopback)["members"]) == 2


def test_confirm_requires_current_baseline_and_reuses_unchanged_plan(loopback, service, tmp_path):
    planned = step("refresh", "增加刷新提醒", "项目总览显示刷新时间", "web/overview.ts")
    enable_execution(service.ledger)
    draft = submit(loopback, [planned])
    repo = tmp_path / "repo"
    (repo / "web" / "overview.ts").write_text("export const sidebar = '项目导航';\n", encoding="utf-8")
    _git(repo, "commit", "-am", "update the planned write scope")
    _git(repo, "branch", "-f", "autoloop/integration", "HEAD")

    assert loopback(DRAFT + "/confirm", CONFIRM)[0] in (400, 409)
    assert loopback(DRAFT)[1]["receipt"] is None
    status, revision = loopback(DRAFT + "/revise", {
        "key": "3" * 32, "version": 1, "reason": "核对更新后的项目基线", "form": draft["form"],
    })
    assert status == 200 and revision["version"] == 2 and revision["plan"]["can_confirm"], revision
    assert revision["plan"]["steps"] == draft["plan"]["steps"]
    receipt = read_receipt(loopback, {"key": "4" * 32, "version": 2})
    member, = receipt["members"]
    assert member["step_id"] == planned["id"]
    with closing(service.ledger._connect()) as db:
        rows = task_rows(db)
        assert len(rows) == 2
        row = rows[receipt["task_key"]]
        assert row["spec_version"] == 2
        assert json.loads(row["policy_override_json"])["confirmed_execution"] == ACTIVATION
        assert db.execute("SELECT count(*) FROM approvals WHERE consumed_at IS NOT NULL").fetchone()[0] == 1


def test_confirm_parked_only_has_no_execution_and_allows_later_revision(loopback, service):
    enable_execution(service.ledger)
    draft = submit(loopback, [
        step("decision", "核对业务操作时间", "负责人签认的操作时间", lane="external_wait", intent="artifact"),
        step("history", "下期增加刷新历史", "刷新历史列表", lane="roadmap", intent="artifact"),
    ])
    receipt = read_receipt(loopback)
    assert receipt["execution_task_key"] is None
    assert receipt["task_key"] in {member["task_key"] for member in receipt["members"]}
    assert {member["lane"] for member in receipt["members"]} == {"roadmap", "external_wait"}
    for member in receipt["members"]:
        status, detail = loopback(f"/api/tasks/{member['task_key']}")
        assert status == 200, detail
        assert detail["task"]["task_number"] == member["task_number"]
        assert "delivery" not in detail
    assert poll_after_tick(service.ledger) == []
    assert loopback("/api/overview")[1]["delivery_score"]["total"] == 0
    with closing(service.ledger._connect()) as db:
        rows = task_rows(db)
        assert len(rows) == 3
        assert not any(json.loads(row["policy_override_json"]).get("confirmed_execution") for row in rows.values())
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0

    planned = step("refresh", "增加刷新提醒", "项目总览显示刷新时间", "web/overview.ts")
    status, revision = loopback(DRAFT + "/revise", {
        "key": "3" * 32, "version": 1, "reason": "纳入可开发的刷新提醒",
        "form": {**draft["form"], "steps": [planned]},
    })
    assert status == 200 and revision["plan"]["can_confirm"], revision
    assert revision["previous_receipts"] == [{"version": 1, **receipt}]
    current = read_receipt(loopback, {"key": "4" * 32, "version": 2})
    assert current["task_key"] and current["members"][0]["step_id"] == "refresh"
    status, prior = loopback(DRAFT + "/confirm", CONFIRM)
    assert status == 200 and prior["receipt"] == receipt
    assert prior["version"] == 1 and prior["current_version"] == 2


def test_confirm_resolves_numbered_existing_input_to_ledger_identity(loopback, service):
    existing_id, existing_number = "legacy-pricing-contract", "LEGACY-011"
    service.ledger.create_task(existing_id, "project", "既有订单字段协议")
    with service.ledger._write() as db:
        db.execute("UPDATE tasks SET state='Todo', task_number=? WHERE id=?", (existing_number, existing_id))
    edge = {"task": existing_number, "input": "behavior", "reason": "需要核对实际计价结果",
            "consumes": "经过验收的订单最终单价字段"}
    planned = step("receipt", "在回执显示最终单价", "回执中的最终单价", "srv/report.py", after=[edge])
    draft = submit(loopback, [planned], acceptance="包含：最终单价")
    assert draft["plan"]["steps"][0]["after"] == [{
        **edge, "from": public_key(existing_id), "decision": "upstream_incomplete",
        "task_number": existing_number, "spec_version": 1, "evidence": [],
    }]
    receipt = read_receipt(loopback)
    downstream = receipt["task_key"]
    with closing(service.ledger._connect()) as db:
        rows = task_rows(db)
        assert rows[public_key(existing_id)]["task_number"] == existing_number
        assert rows[downstream]["state"] == "Todo"
        assert [tuple(row) for row in db.execute("SELECT * FROM task_dependencies")] == [
            (rows[downstream]["id"], existing_id, "hard_blocks"),
        ]
        policy = json.loads(rows[downstream]["policy_override_json"])
        assert policy["dependency_inputs"] == {existing_id: edge["input"]}
        assert policy["dependency_reasons"] == {existing_id: edge["reason"]}
        assert policy["dependency_consumes"] == {existing_id: edge["consumes"]}
    status, board = loopback(BOARD)
    assert status == 200
    assert board["graph"]["links"] == [{
        "from": public_key(existing_id), "to": downstream, "kind": "hard_blocks",
        "input": edge["input"], "declared_input": edge["input"], "decision": "upstream_incomplete",
        "reason": edge["reason"], "consumes": edge["consumes"],
    }]


def test_confirm_and_backlog_allocate_unique_numbers_concurrently(loopback, service, monkeypatch):
    planned = step("refresh", "增加刷新提醒", "项目总览显示刷新时间", "web/overview.ts")
    submit(loopback, [planned])
    intake_allocated, backlog_received = Event(), Event()
    allocate = intake.allocate_task_numbers
    create_cards = server.create_cards

    def allocate_under_write_lock(db, project_id, count):
        allocated = allocate(db, project_id, count)
        intake_allocated.set()
        assert backlog_received.wait(10)
        return allocated

    def backlog_arrived(*args, **kwargs):
        backlog_received.set()
        return create_cards(*args, **kwargs)

    monkeypatch.setattr(intake, "allocate_task_numbers", allocate_under_write_lock)
    monkeypatch.setattr(server, "create_cards", backlog_arrived)
    backlog_endpoint = "/api/projects/engine/backlog"
    backlog_request = {"cards": [{"key": "concurrent-backlog", "title": "核对日报归档"}]}
    with ThreadPoolExecutor(max_workers=2) as executor:
        intake_future = executor.submit(loopback, DRAFT + "/confirm", CONFIRM)
        assert intake_allocated.wait(10)
        backlog_future = executor.submit(loopback, backlog_endpoint, backlog_request)
        status, confirmed = intake_future.result()
        backlog_status, created = backlog_future.result()
    assert status == 200, confirmed
    assert backlog_status == 200, created
    receipt = confirmed["receipt"]
    card, = created["cards"]
    assert receipt["task_number"] != card["task_number"]
    assert loopback(backlog_endpoint, backlog_request) == (200, created)
    assert read_receipt(loopback) == receipt
    with closing(service.ledger._connect()) as db:
        assert {tuple(row) for row in db.execute("SELECT id, task_number FROM tasks WHERE task_number IS NOT NULL")} == {
            (receipt["task_key"], receipt["task_number"]), (card["task_key"], card["task_number"]),
        }

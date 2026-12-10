import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from math import ceil
from pathlib import Path
from threading import Barrier, Thread
from types import SimpleNamespace

import pytest
import test_daemon_mcp

from autoloop_engine.bots.storage import BotStore, local_git
from autoloop_engine.daemon.api import Commands
from autoloop_engine.daemon.evolution import _REFLECTIONS, memory_service, reflect
from autoloop_engine.daemon.inbox import DecisionInbox, exact_version
from autoloop_engine.db import ApprovalDenied, Ledger
from autoloop_engine.db.schema import SCHEMA_SQL, SCHEMA_VERSION
from autoloop_engine.memory import FrictionKind, reflection_model
from autoloop_engine.memory.policy import (
    SOUL_BLOCK_END,
    SOUL_BLOCK_START,
    ProtectedPolicyError,
)
from autoloop_engine.memory.reflection import batches, change_for
from autoloop_engine.memory.scope_assets import MARKER as SCOPE_MARKER
from autoloop_engine.models import (
    ActionKind,
    ApprovalScope,
    GateType,
    ProjectBot,
    TaskState,
)
from autoloop_engine.web_api.server import ConsoleServer, decision_payload, request_path
from autoloop_engine.web_api.viewmodels import ViewModels, business_text, public_key

isolated = test_daemon_mcp.isolated

OWNER = "synthetic-owner"
WORKBENCH_ENVIRONMENT = "synthetic-t3-environment"
WORKBENCH_HEADERS = {"X-AutoLoop-Environment-Id": WORKBENCH_ENVIRONMENT}
PROJECT = ProjectBot(
    "project", "sample", "示例项目", "test", "/fixture", "main", "integration"
)
REPLY = {
    "option_key": "A",
    "approver_id": OWNER,
    "device_id": "fixture-device",
    "idempotency_key": "fixture-reply",
}


def move(ledger, task, *states):
    for state in states:
        task = ledger.transition_task(task.id, state, expected_version=task.version)
    return task


def gate(ledger, key="TEST-1", gate_id="confirm", *, task=None):
    if task is None:
        task = ledger.create_task(key, PROJECT.id, "确认测试结果")
    task = move(ledger, task, TaskState.READY, TaskState.IN_PROGRESS)
    scope = ApprovalScope(
        OWNER, PROJECT.id, task.id, 1, ActionKind.APPROVE_DECISION, "local", None, {}
    )
    DecisionInbox(ledger).open(
        gate_id,
        GateType.DECISION,
        scope,
        expected_version=task.version,
        headline="决定是否继续",
        reason="当前测试已完成",
        resume="批准后继续",
        business_context="选择本次验证的下一步",
        why_you_now="需要负责人确认是否继续",
        options_and_default={"A": "继续下一轮", "B": "暂缓处理", "default": "B"},
    )
    return scope


@pytest.fixture
def ledger(tmp_path):
    store = Ledger(tmp_path / "ledger.sqlite3")
    store.create_project(PROJECT)
    return store


@contextmanager
def running_server(ledger, **options):
    options.setdefault("workbench_environment_id", WORKBENCH_ENVIRONMENT)
    with ConsoleServer(ledger, port=0, **options) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        worker.start()
        try:
            assert server.server_address[0] == "127.0.0.1"
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


def request(port, path, *, method="GET", payload=None, headers=None):
    request_headers = dict(headers or {})
    if headers is None and method == "POST" and path.startswith("/api/workspace/"):
        request_headers.update(WORKBENCH_HEADERS)
    body = None
    if payload is not None:
        request_headers.setdefault("Content-Type", "application/json")
        body = json.dumps(payload, ensure_ascii=False).encode()
    with closing(HTTPConnection("127.0.0.1", port, timeout=3)) as client:
        client.request(method, path, body, request_headers)
        response = client.getresponse()
        content_type = response.getheader("Content-Type")
        raw = response.read()
        data = (
            json.loads(raw)
            if raw and content_type.startswith("application/json")
            else raw
        )
        return response.status, data, content_type


def assert_error(response, status):
    actual, body, media = response
    assert actual == status
    assert media.startswith("application/json")
    assert set(body) == {"error"}


def test_project_worktree_health_preview_and_apply(tmp_path, monkeypatch):
    from test_release_gc import _cancelled_execution, _init_repo, _make_ledger

    from autoloop_engine.merge.worktree import WorktreeManager
    from autoloop_engine.release import gc

    repo = _init_repo(tmp_path / "repo")
    ledger = _make_ledger(tmp_path / "state", repo)
    manager = WorktreeManager(repo)
    active = manager.create(tmp_path / "active", branch="active")
    cancelled = manager.create(tmp_path / "cancelled", branch="cancelled")
    (cancelled / "draft.txt").write_text("unsaved")
    _cancelled_execution(ledger, "archived-task", {"worktree": str(cancelled)})
    monkeypatch.setattr(gc, "discover_active_processes", lambda **_: {active: (12345,)})
    config = ledger.path.parent / "native-runner.json"
    config.write_text(json.dumps({"gc_worktree_min_age_seconds": 0, "gc_worktree_archive_ttl_days": 5}))
    config.chmod(0o600)
    endpoint = "/api/projects/sample/worktrees"
    with running_server(ledger) as port:
        status, health, _ = request(port, endpoint)
        assert status == 200
        assert health == {
            "project_slug": "sample", "active_count": 1, "pending_gc_count": 1,
            "archived_count": 0, "archive_ttl_days": 5, "archived": [],
        }
        status, preview, _ = request(port, endpoint + "/gc", method="POST", payload={"action": "preview"})
        assert status == 200
        assert [item["action"] for item in preview["candidates"]] == ["would_archive"]
        assert_error(request(port, endpoint + "/gc", method="POST", payload={"action": "apply"}), 400)
        assert cancelled.is_dir()

    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = request(port, endpoint + "/gc", method="POST", payload={"action": "apply"})
        assert status == 200
        assert result["archived_now"][0]["action"] == "archived"
        status, health, _ = request(port, endpoint)
        assert status == 200
        assert health["active_count"] == 1
        assert health["pending_gc_count"] == 0
        assert health["archived_count"] == 1
        assert health["archived"][0]["tasks"] == ["archived-task"]
        assert_error(request(port, "/api/projects/unknown/worktrees"), 404)
        assert_error(request(port, endpoint + "/gc", method="POST", payload={"action": "apply", "repo": "/tmp"}), 400)
    assert active.is_dir() and not cancelled.exists()


@pytest.mark.parametrize("with_url", [True, False])
def test_imported_task_is_readable_in_board_and_detail(ledger, with_url):
    task = ledger.create_task("legacy-fixture", PROJECT.id, "[JAC-30] 确认门店权限")
    body = "核对 JAC-22。\n\n保留原有门店权限。"
    url = "https://linear.app/workspace/issue/JAC-30"
    with ledger._write() as db:
        db.execute(
            """UPDATE tasks SET state='Backlog', raw_request=?, due_at='2026-12-10',
               external_source='linear', external_id='JAC-30', external_url=?,
               policy_override_json=? WHERE id=?""",
            (body, url + "/existing-title" if with_url else None, '{"linear_migration":{"state":"In Review","task_number":"DEMO-001"}}', task.id),
        )
    views = ViewModels(ledger)
    assert views.overview()["projects"][0]["pending_tasks"] == 1
    ready = next(column for column in views.board(PROJECT.slug)["columns"] if column["key"] == "ready")
    assert ready["tasks"][0]["linear_identifier"] == "JAC-30"
    assert ready["tasks"][0]["task_number"] == "DEMO-001"
    detail = views.task_detail(public_key(task.id))
    assert detail["description"] == body
    assert detail["due_date"] == "2026-12-10"
    assert detail["source_state"] == "In Review"
    assert "linear" not in detail

    with ledger._write() as db:
        db.execute("UPDATE tasks SET raw_request=? WHERE id=?", ("密码：fixture-only", task.id))
    detail = views.task_detail(public_key(task.id))
    assert detail["description_withheld"] is True
    assert "description" not in detail


def test_legacy_execution_history_explains_failures(ledger):
    task = ledger.create_task("legacy-run-history", PROJECT.id, "核对物流用量")
    missing_usage = {
        "error_stage": "verify_candidate",
        "error_type": "ValueError",
        "missing_user_outcome_evidence": ["usage"],
    }
    legacy_runs = [
        ("builder", "completed", {"startup": {"session_id": "legacy-runner-session"}}),
        ("verifier", "failed", missing_usage),
        ("verifier", "failed", {**missing_usage, "unsupported_review_veto": True}),
        ("verifier", "failed", {"error_stage": "verify_candidate", "error_type": "ValueError"}),
        ("builder", "failed", {}),
        ("verifier", "failed", {
            "failed_assertions": ["门店用量汇总缺少记录", "access_token=fixture-symbolic"],
            "log": "raw log marker",
        }),
    ]
    profile = {"provider": "codex", "model": "native-model", "effort": "high"}
    workspace_attempt = {
        "thread": "prior-native-thread", "run": "prior-native-run", "profile": profile,
        "status": "failed", "reason": "登记检查未通过",
    }
    workspace_run = {
        "thread": "current-native-thread", "run": "current-native-run", "profile": profile,
        "status": "done", "reason": "宿主验收通过",
    }
    policy = {
        "execution_history": [workspace_attempt, {
            "thread": "unstarted-native-thread", "profile": profile,
            "status": "failed", "reason": "启动前缺少运行回执",
        }],
        "workspace_run": workspace_run,
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done', policy_override_json=? WHERE id=?",
                   (json.dumps(policy), task.id))
        db.executemany(
            """INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                dispatch_state, requested_provider, requested_model, requested_effort,
                observed_provider, observed_model, ended_at, summary_json)
               VALUES (?, ?, 1, ?, ?, 'codex', ?, 'codex', 'requested-model', 'high',
                       ?, ?, '2026-12-05T20:00:00+00:00', ?)""",
            [(f"legacy-run-{index}", task.id, index, role, status,
              "codex" if role == "verifier" else None,
              "observed-model" if role == "verifier" else None, json.dumps(summary))
             for index, (role, status, summary) in enumerate(legacy_runs, 1)],
        )
    with running_server(ledger) as port:
        status, detail, _ = request(port, "/api/tasks/" + public_key(task.id))

    assert status == 200
    history = detail["execution_history"]
    assert [(entry["status"], entry["reason"]) for entry in history] == [
        ("completed", ""),
        ("failed", "独立验收缺少用量核对证据"),
        ("failed", "独立验收缺少用量核对证据，否决结论缺少佐证"),
        ("failed", "独立验收失败"),
        ("failed", "历史记录未保留失败明细"),
        ("failed", "验收未通过：门店用量汇总缺少记录、验收条件"),
        ("failed", "登记检查未通过"),
        ("failed", "启动前缺少运行回执"),
    ]
    assert [entry["thread"] for entry in history] == [
        *([None] * len(legacy_runs)), "prior-native-thread", None,
    ]
    assert [entry["agent"] for entry in history[:len(legacy_runs)]] == [
        "builder · codex · requested-model",
        "verifier · codex · observed-model",
        "verifier · codex · observed-model",
        "verifier · codex · observed-model",
        "builder · codex · requested-model",
        "verifier · codex · observed-model",
    ]
    execution = detail["execution"]
    assert (execution["thread_id"], execution["run_id"], execution["status"], execution["issue"]) == (
        "current-native-thread", "current-native-run", "done", "宿主验收通过",
    )


def test_card_editor_updates_fields_once_and_preserves_masked_content(ledger):
    task = ledger.create_task("edit-example", PROJECT.id, "门店任务")
    path = "/api/tasks/" + public_key(task.id)
    payload = {"version": task.version, "changes": {
        "title": "更新门店任务", "description": "## 核对范围", "priority": 2, "due_date": "2026-12-15"
    }}
    with running_server(ledger) as port:
        assert request(port, path + "/update", method="POST", payload=payload)[0] == 400
    with running_server(ledger, approver=OWNER) as port:
        assert request(port, path + "/update", method="POST", payload=payload)[0] == 200
        assert request(port, path + "/update", method="POST", payload=payload)[0] == 409
        detail = request(port, path)[1]
        assert (detail["task"]["title"], detail["description"], detail["priority_value"], detail["due_date"]) == (
            "更新门店任务", "## 核对范围", 2, "2026-12-15"
        )
        with ledger._write() as db:
            db.execute("UPDATE tasks SET raw_request=? WHERE id=?", ("密码：fixture-only", task.id))
        edit = {"version": detail["version"], "changes": {"description": "更新"}}
        assert request(port, path + "/update", method="POST", payload=edit)[0] == 400
        assert request(port, path)[1]["description_withheld"]


def test_completed_linear_display_correction(ledger):
    task = ledger.create_task("a" * 32, PROJECT.id, "迁移脚本 scripts/db-migr…")
    related = ledger.create_task("related-fixture", PROJECT.id, "核对种子数据")
    protected = [
        ("external-only", "Done", None, "linear"),
        ("source-only", "Done", "linear_history", "other"),
        ("in-progress-import", "InProgress", "linear_history", "linear"),
    ]
    for key, *_ in protected:
        ledger.create_task(key, PROJECT.id, "原执行约定")
    policy = {
        "linear_migration": {"state": "Done"},
        "workspace_run": {
            "status": "stopped", "thread": "prior-fixture", "profile": {},
        },
    }
    source_description = "迁移和双租户种子的原始说明。"
    with ledger._write() as db:
        db.execute(
            """UPDATE tasks SET source_type='linear_history', external_source='linear',
               external_id='JAC-26', state='Done', spec_version=3, raw_request=?,
               description='原执行规格', policy_override_json=? WHERE id=?""",
            (source_description, json.dumps(policy), task.id),
        )
        db.executemany(
            "UPDATE tasks SET state=?, source_type=?, external_source=? WHERE id=?",
            [(state, source, external, key) for key, state, source, external in protected],
        )
        db.execute("INSERT INTO task_dependencies VALUES (?, ?, 'related')", (related.id, task.id))
        db.execute(
            """INSERT INTO task_revisions VALUES ('historical-spec', ?, 3, ?, '原规格',
               '{}', '2026-12-01T00:00:00+00:00')""", (task.id, OWNER),
        )
        db.execute(
            """INSERT INTO evidences (id, task_id, spec_version, kind, commit_sha, passed, summary)
               VALUES ('historical-evidence', ?, 3, 'independent_review', 'fixture-head', 1, '原验收')""",
            (task.id,),
        )
        original = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task.id,)).fetchone())
        evidence = db.execute("SELECT * FROM evidences WHERE task_id=?", (task.id,)).fetchall()
        revisions = db.execute("SELECT * FROM task_revisions WHERE task_id=?", (task.id,)).fetchall()
    runner_config = ledger.path.parent / "native-runner.json"
    runner_config.write_text('{"workspace_sessions":true}')
    runner_config.chmod(0o600)

    key = public_key(task.id)
    path = f"/api/tasks/{key}"
    board_path = f"/api/projects/{PROJECT.slug}/board"
    title = "迁移脚本 scripts/db-migrate.mjs"
    description = "执行 `scripts/db-migrate.mjs`。\n\n生成双租户种子。"
    title_edit = {"version": original["version"], "changes": {"title": title}}
    with running_server(ledger) as port:
        assert_error(request(port, path + "/update", method="POST", payload=title_edit), 400)
    with running_server(ledger, approver=OWNER) as port:
        before = request(port, path)[1]
        assert before["can_edit_content"] is True
        assert before["editable_states"] == ["Done"]
        assert before["task"]["title"] == original["title"]
        assert before["description"] == source_description
        graph_before = request(port, board_path)[1]["graph"]

        status, result, _ = request(port, path + "/update", method="POST", payload=title_edit)
        assert (status, result) == (200, {"version": original["version"] + 1})
        partial = request(port, path)[1]
        assert (partial["task"]["title"], partial["description"]) == (title, source_description)
        description_edit = {"version": before["version"], "changes": {"description": description}}
        assert_error(request(port, path + "/update", method="POST", payload=description_edit), 409)
        description_edit["version"] = partial["version"]
        status, result, _ = request(port, path + "/update", method="POST", payload=description_edit)
        version = original["version"] + 2
        assert (status, result) == (200, {"version": version})

        detail = request(port, path)[1]
        assert (detail["task"]["title"], detail["description"], detail["state"], detail["version"]) == (
            title, description, "Done", version,
        )
        board = request(port, board_path)[1]
        done = next(column["tasks"] for column in board["columns"] if column["key"] == "done")
        assert next(card for card in done if card["task_key"] == key)["title"] == title
        graph = board["graph"]
        assert graph["nodes"][key]["title"] == title
        assert graph["nodes"][key]["editable"] is False
        assert graph["links"] == graph_before["links"]
        assert graph["revision"] == graph_before["revision"]
        assert request(port, "/api/tasks/" + related.id)[1]["relations"][0]["label"] == title

        for changes in ({"state": "Backlog"}, {"description": "密码：fixture-only"}):
            assert_error(request(port, path + "/update", method="POST",
                                 payload={"version": version, "changes": changes}), 400)
        for protected_key, *_ in protected:
            protected_path = "/api/tasks/" + protected_key
            other = request(port, protected_path)[1]
            assert other["can_edit_content"] is False
            assert_error(request(port, protected_path + "/update", method="POST", payload={
                "version": other["version"], "changes": {"title": title, "description": description},
            }), 400)

    with closing(ledger._connect()) as db:
        stored = dict(db.execute("SELECT * FROM tasks WHERE id=?", (task.id,)).fetchone())
        assert stored == {**original, "version": version, "updated_at": stored["updated_at"],
                          "policy_override_json": stored["policy_override_json"]}
        assert json.loads(stored["policy_override_json"]) == {
            **policy, "display_correction": {"title": title, "description": description},
        }
        assert db.execute("SELECT * FROM evidences WHERE task_id=?", (task.id,)).fetchall() == evidence
        assert db.execute("SELECT * FROM task_revisions WHERE task_id=?", (task.id,)).fetchall() == revisions


def test_inline_state_edits_and_standard_requirement_fields(ledger):
    task = ledger.create_task("inline-example", PROJECT.id, "整理任务卡字段")
    use_case = {
        "work_goal": "统一任务卡字段",
        "environment": "隔离预览",
        "entry": "项目看板中的任务卡",
        "example": "一张高优先级历史任务",
        "result": "所有项目使用同一套字段",
        "preserve": "执行中的版本校验",
        "acceptance": "状态和优先级原位保存",
    }
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET acceptance_criteria_json=? WHERE id=?",
            (json.dumps([{"use_case": use_case}], ensure_ascii=False), task.id),
        )
    path = "/api/tasks/" + public_key(task.id)
    with running_server(ledger, approver=OWNER) as port:
        detail = request(port, path)[1]
        assert detail["state"] == "Inbox"
        assert detail["editable_states"] == ["Inbox", "Backlog", "Todo"]
        assert detail["requirement"]["entry"] == use_case["entry"]
        assert detail["requirement"]["preserve"] == use_case["preserve"]
        response = request(
            port, path + "/update", method="POST",
            payload={"version": detail["version"], "changes": {"state": "Todo"}},
        )
        assert response[0] == 200
        detail = request(port, path)[1]
        assert detail["state"] == "Todo"
        assert detail["version"] == response[1]["version"]
        assert request(
            port, path + "/update", method="POST",
            payload={"version": detail["version"], "changes": {"state": "Ready"}},
        )[0] == 400
        assert request(
            port, path + "/update", method="POST",
            payload={"version": detail["version"], "changes": {"state": "Done"}},
        )[0] == 400


def test_blocked_card_requires_its_own_evidence_and_preserves_the_failed_run(ledger):
    task = move(ledger, ledger.create_task("blocked-test", PROJECT.id, "已验证的交付"),
                TaskState.READY, TaskState.IN_PROGRESS, TaskState.BLOCKED)
    prior = {"thread": "original-thread", "run": "original-run", "profile": {}, "status": "stopping"}
    path = "/api/tasks/" + public_key(task.id)

    def set_job(status):
        prior["status"] = status
        with ledger._write() as db:
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps({"workspace_run": prior}), task.id))

    with running_server(ledger, approver=OWNER) as port:
        def update(**changes):
            return request(port, path + "/update", method="POST",
                           payload={"version": task.version, "changes": changes})[0]

        set_job("stopping")
        assert update(state="Backlog") == 400
        set_job("failed")
        assert update(state="Done") == 400
        assert update(state="Done", manual_closeout={"note_id": "missing"}) == 400
        status, note, _ = request(port, path + "/notes", method="POST",
                                  payload={"content": "已在正式入口逐项验收。"})
        assert status == 200
        assert update(state="Done", manual_closeout={"note_id": note["id"]}) == 200
        detail = request(port, path)[1]
        assert detail["state"] == "Done"
        assert detail["manual_closeout"]["spec_version"] == task.spec_version
        assert detail["manual_closeout"]["operator"] == OWNER
        assert detail["execution_history"][-1]["status"] == "failed"
        assert detail["execution"]["status"] == "done"
    with closing(ledger._connect()) as db:
        report = json.loads(db.execute("SELECT report_json FROM audit_reports").fetchone()[0])
        assert report["kind"] == "manual_closeout"
        assert report["note_id"] == note["id"]


def test_plain_mappings_and_input_validation():
    assert decision_payload(json.dumps(REPLY).encode()) == REPLY
    for invalid in (
        b'{"option_key":"A","option_key":"B"}',
        b"null",
        b"[]",
        b"\xff",
        json.dumps({**REPLY, "option_key": "unknown"}).encode(),
        json.dumps({**REPLY, "device_id": 42}).encode(),
        json.dumps({**REPLY, "device_id": " "}).encode(),
        json.dumps({**REPLY, "note": "密码：synthetic-value"}).encode(),
        json.dumps({**REPLY, "note": "x" * 2001}).encode(),
        json.dumps({**REPLY, "credential": "synthetic"}).encode(),
        json.dumps({**REPLY, "note": "\ud800"}).encode(),
    ):
        with pytest.raises(ValueError):
            decision_payload(invalid)
    assert (
        request_path("/api/projects/sample/board?source=local")
        == "/api/projects/sample/board"
    )
    for invalid in ("/../a", "/%2e%2e/a", "/a%5cb", "/%ff", "/%00", "/%2Fa"):
        with pytest.raises(ValueError):
            request_path(invalid)
    assert business_text("核对账本结果", "后备文案") == "核对账本结果"
    assert business_text("Review team approvals", "后备文案") == "Review team approvals"
    for invalid in (
        "fencing_epoch",
        "stable_key",
        '{"scope": "raw"}',
        "N/A",
        "Traceback (most recent call last)",
        "sqlite3.OperationalError: database is locked",
        "no such table: approvals",
        "access_token=fixture-symbolic",
        "e43a989b-953b-4b50-969f-afefd73c618f",
    ):
        assert business_text(invalid, "后备文案") == "后备文案"
    assert public_key("TEST-1") == "TEST-1"
    assert public_key("e43a989b-953b-4b50-969f-afefd73c618f").startswith("ref-")


def test_legacy_rows_keep_unknown_times_and_new_transitions_are_recorded(tmp_path):
    path = tmp_path / "v2.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA_SQL)
        db.execute("PRAGMA user_version = 2")
        db.execute(
            """
            INSERT INTO projects (id, slug, name, client_scope, repo_path, default_branch,
                                  integration_branch, max_concurrent)
            VALUES ('project', 'sample', '旧项目', 'test', '/fixture', 'main', 'integration', 1)
            """
        )
        db.executemany(
            "INSERT INTO tasks (id, project_id, title, client_scope, state) VALUES (?, 'project', '旧任务', 'test', ?)",
            [("older-done", "Done"), ("older-waiting", "WaitingHuman")],
        )
        db.execute(
            """
            INSERT INTO decision_gates (
                id, task_id, spec_version, gate_type, action_headline, reason,
                resume_condition, target_resume_state, action_kind, approver_id,
                target_env, scope_json
            ) VALUES ('older-gate', 'older-waiting', 1, 'decision', '检查旧任务',
                      '等待确认', '批准后继续', 'InProgress', 'approve_decision', ?, 'local', '{}')
            """,
            (OWNER,),
        )
    ledger = Ledger(path)
    views = ViewModels(ledger)
    assert views.inbox()["items"][0]["waiting_minutes"] is None
    assert views.overview()["summary"]["done_today"] is None
    assert views.overview()["projects"][0]["done"] == 1
    assert views.activity()["events"] == []
    assert views.task_detail("older-done")["steps"] == []
    assert (
        views.board("sample")["columns"][-1]["tasks"][0]["updated_label"] == "时间未知"
    )
    task = ledger.create_task("TEST-8", PROJECT.id, "新任务")
    move(
        ledger,
        task,
        TaskState.READY,
        TaskState.IN_PROGRESS,
        TaskState.IN_REVIEW,
        TaskState.MERGING,
        TaskState.DONE,
    )
    with closing(ledger._connect()) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute(
            "SELECT completed_at FROM tasks WHERE id = 'TEST-8'"
        ).fetchone()[0]
        assert (
            db.execute(
                "SELECT completed_at FROM tasks WHERE id = 'older-done'"
            ).fetchone()[0]
            is None
        )


def test_rollback_and_read_only_binding(ledger):
    gate(ledger)
    views = ViewModels(ledger)
    with pytest.raises(ApprovalDenied):
        views.decide("confirm", None, REPLY)
    with ledger._write() as db:
        db.execute(
            """
            CREATE TRIGGER abort_receipt BEFORE UPDATE OF decision_key ON decision_gates
            BEGIN
                SELECT RAISE(ABORT, 'synthetic receipt failure');
            END
            """
        )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic receipt failure"):
        views.decide("confirm", OWNER, REPLY)
    with ledger._write() as db:
        assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
        assert db.execute("SELECT status FROM decision_gates").fetchone()[0] == "open"
        db.execute("DROP TRIGGER abort_receipt")
    assert views.decide("confirm", OWNER, REPLY)["status"] == "approved"


@pytest.mark.slow
def test_console_http_contract_static_and_decision_receipts(ledger, monkeypatch):
    scope = gate(ledger)
    diagnostic = "修复审批时报错：sqlite3.OperationalError: no such table: approvals"
    created = Commands(ledger, PROJECT.id).add(diagnostic)
    gate(ledger, gate_id="defer", task=ledger.get_task(created["id"]))
    diagnostic_key = public_key(created["id"])
    gate(ledger, "TEST-3", "identity")
    done = ledger.create_task("TEST-4", PROJECT.id, "已交付项目任务")
    move(
        ledger,
        done,
        TaskState.READY,
        TaskState.IN_PROGRESS,
        TaskState.IN_REVIEW,
        TaskState.MERGING,
        TaskState.DONE,
    )
    ledger.create_task("a" * 32, PROJECT.id, "api_key=synthetic-marker")
    card = next(
        card
        for card in DecisionInbox(ledger).cards(PROJECT.id)
        if card["gate_id"] == "confirm"
    )
    now = datetime.now(UTC)
    with ledger._write() as db:
        db.execute(
            "UPDATE decision_gates SET opened_at = ? WHERE id = 'confirm'",
            ((now - timedelta(minutes=17)).isoformat(),),
        )
        prefix = DecisionInbox._prefix(card)
        db.executemany(
            """
            INSERT INTO delivery_receipts
            (id, project_id, task_id, channel, idempotency_key, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    str(i),
                    PROJECT.id,
                    scope.task_id,
                    channel,
                    prefix + str(i),
                    status,
                    now.isoformat(),
                )
                for i, (channel, status) in enumerate(
                    [
                        ("local", "delivered"),
                        ("local", "delivered"),
                        ("other", "delivered"),
                        ("local", "unknown"),
                    ]
                )
            ],
        )
    # Use the same default build directory that the CLI serves.
    monkeypatch.chdir(ledger.path.parent)
    dist = Path("web/dist")
    dist.mkdir(parents=True)
    (dist / "index.html").write_text("<main>本机控制台</main>", encoding="utf-8")
    (dist / "main.js").write_text("export const count = 1", encoding="utf-8")
    (dist / ".hidden.js").write_text("private fixture", encoding="utf-8")
    Path("outside.js").write_text("outside fixture", encoding="utf-8")
    (dist / "outside.js").symlink_to(Path("outside.js").resolve())
    with running_server(ledger, approver=OWNER) as port:
        status, overview, _ = request(port, "/api/overview")
        assert status == 200 and set(overview) == {
            "generated_at",
            "summary",
            "projects",
        }
        assert datetime.fromisoformat(
            overview["generated_at"]
        ).utcoffset() == timedelta(hours=8)
        assert overview["summary"] == {
            "active_projects": 1,
            "running_tasks": 0,
            "in_review_tasks": 0,
            "pending_decisions": 3,
            "done_today": 1,
        }
        assert overview["projects"] == [
            {
                "slug": "sample",
                "name": "示例项目",
                "running": 0,
                "in_review": 0,
                "pending_decisions": 3,
                "pending_tasks": 1,
                "done": 1,
                "health": "attention",
            }
        ]
        status, inbox, _ = request(port, "/api/inbox")
        assert status == 200 and set(inbox) == {"items"}
        item = next(item for item in inbox["items"] if item["gate_id"] == "confirm")
        assert item == {
            "gate_id": "confirm",
            "project_slug": "sample",
            "project_name": "示例项目",
            "task_key": "TEST-1",
            "task_title": "确认测试结果",
            "summary": "选择本次验证的下一步",
            "why_now": "需要负责人确认是否继续",
            "waiting_minutes": 17,
            "reminder_count": 1,
            "options": [
                {"key": "A", "label": "继续下一轮", "recommended": False},
                {"key": "B", "label": "暂缓处理", "recommended": True},
            ],
        }
        status, board, _ = request(port, "/api/projects/sample/board")
        assert status == 200 and set(board) == {"project", "columns", "graph", "analyses"}
        assert board["project"] == {"slug": "sample", "name": "示例项目"}
        assert [column["key"] for column in board["columns"]] == [
            "waiting_human",
            "in_progress",
            "in_review",
            "ready",
            "done",
        ]
        for column in board["columns"]:
            assert set(column) == {"key", "label", "tasks"}
            for task in column["tasks"]:
                assert set(task) == {
                    "task_key",
                    "title",
                    "status_label",
                    "priority",
                    "updated_label",
                }
        inbox_titles = {item["task_key"]: item["task_title"] for item in inbox["items"]}
        board_titles = {
            task["task_key"]: task["title"]
            for column in board["columns"]
            for task in column["tasks"]
        }
        fallback = "任务名称待补充"
        assert (inbox_titles[diagnostic_key], board_titles[diagnostic_key]) == (
            fallback,
            fallback,
        )
        assert board_titles["TEST-1"] == "确认测试结果"
        status, detail, _ = request(port, f"/api/tasks/{diagnostic_key}")
        assert status == 200 and detail["task"]["title"] == fallback
        assert all(event["task_title"] == fallback for event in detail["recent_events"])
        assert_error(request(port, "/api/tasks/not-present"), 404)
        assert_error(request(port, "/api/activity?project_slug=not-present"), 404)
        assert_error(request(port, "/api/activity", method="POST"), 404)
        assert request(port, "/api/activity?after=stale")[:2] == (
            410,
            {"error": "cursor_expired"},
        )
        sanitized = json.dumps([overview, inbox, board])
        for term in (
            "scope_json",
            "fencing_epoch",
            "rowid",
            "decision_gates",
            "stable_key",
            "synthetic-marker",
            "sqlite3.OperationalError",
            "no such table: approvals",
            "a" * 32,
        ):
            assert term not in sanitized
        status, debug, _ = request(port, "/api/debug/tasks/TEST-1")
        assert status == 200 and debug["task"]["spec_version"] == 1
        assert request(port, "/api/debug/tasks/" + public_key("a" * 32))[0] == 200
        reply = {**REPLY, "note": "合成测试确认"}
        decide = "/api/inbox/confirm/decide"
        assert_error(
            request(port, decide, method="POST", payload={**reply, "option_key": "X"}),
            400,
        )
        assert_error(
            request(
                port,
                decide,
                method="POST",
                payload=reply,
                headers={"Origin": "https://example.invalid"},
            ),
            400,
        )
        assert_error(
            request(
                port,
                decide,
                method="POST",
                payload=reply,
                headers={"Host": "example.invalid"},
            ),
            400,
        )
        assert_error(
            request(
                port,
                decide,
                method="POST",
                payload=reply,
                headers={"Content-Type": "text/plain"},
            ),
            400,
        )
        assert_error(
            request(
                port, decide, method="POST", payload={**reply, "approver_id": "other"}
            ),
            400,
        )
        assert request(port, decide, method="POST", payload=reply)[:2] == (
            200,
            {"gate_id": "confirm", "status": "approved", "replayed": False},
        )
        assert request(port, decide, method="POST", payload=reply)[:2] == (
            200,
            {"gate_id": "confirm", "status": "approved", "replayed": True},
        )
        assert_error(
            request(
                port, decide, method="POST", payload={**reply, "note": "不同的备注"}
            ),
            400,
        )
        assert_error(
            request(port, "/api/inbox/identity/decide", method="POST", payload=reply),
            400,
        )
        assert_error(
            request(
                port,
                decide,
                method="POST",
                payload={**reply, "idempotency_key": "second-confirm"},
            ),
            400,
        )
        deferred = {**reply, "option_key": "B", "idempotency_key": "defer-reply"}
        assert request(
            port, "/api/inbox/defer/decide", method="POST", payload=deferred
        )[:2] == (
            200,
            {"gate_id": "defer", "status": "deferred", "replayed": False},
        )
        assert request(
            port, "/api/inbox/defer/decide", method="POST", payload=deferred
        )[:2] == (
            200,
            {"gate_id": "defer", "status": "deferred", "replayed": True},
        )
        assert [
            item["gate_id"] for item in request(port, "/api/inbox")[1]["items"]
        ] == ["identity"]
        assert_error(
            request(port, "/api/inbox/missing/decide", method="POST", payload=reply),
            404,
        )
        assert_error(request(port, "/api/projects/missing/board"), 404)
        assert_error(request(port, "/api/debug/tasks/missing"), 404)
        assert_error(request(port, "/api/other"), 404)
        assert_error(request(port, "/api"), 404)
        assert request(port, "/")[1] == request(port, "/projects/sample")[1]
        assert request(port, "/main.js")[2].startswith("text/javascript")
        assert_error(request(port, "/missing.js"), 404)
        assert_error(request(port, "/outside.js"), 404)
        assert_error(request(port, "/.hidden.js"), 404)
        assert_error(request(port, "/%2E%2E/outside.js"), 400)
    with closing(ledger._connect()) as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT gate_id, idempotency_key, consumed_at FROM approvals"
            )
        ] == [("confirm", "fixture-reply", None)]
        assert [
            tuple(row)
            for row in db.execute(
                """
            SELECT decision_option, decision_note, decision_device, decision_key
            FROM decision_gates WHERE decision_key IS NOT NULL ORDER BY id
            """
            )
        ] == [
            ("A", "合成测试确认", "fixture-device", "fixture-reply"),
            ("B", "合成测试确认", "fixture-device", "defer-reply"),
        ]


@pytest.mark.slow
def test_http_and_existing_approval_share_the_same_gate_transaction(
    ledger, monkeypatch
):
    now = datetime(2026, 10, 1, 9, tzinfo=UTC)
    monkeypatch.setattr(ledger, "_clock", lambda: now)
    scope = gate(ledger)
    gate(ledger, "TEST-2", "web-only")
    delegated = gate(ledger, "TEST-3", "defer")
    commands = Commands(ledger, PROJECT.id, approver=OWNER)
    original = commands.gate("confirm")
    together = Barrier(2)
    with (
        running_server(ledger, approver=OWNER) as port,
        ThreadPoolExecutor(max_workers=4) as pool,
    ):
        decide = "/api/inbox/confirm/decide"
        expired = {**REPLY, "idempotency_key": "original-web-reply"}
        assert request(port, decide, method="POST", payload=expired)[0] == 200
        assert "confirm" not in {
            item["gate_id"] for item in request(port, "/api/inbox")[1]["items"]
        }
        now += timedelta(minutes=15)
        assert "confirm" in {
            item["gate_id"] for item in request(port, "/api/inbox")[1]["items"]
        }
        assert request(port, decide, method="POST", payload=expired)[1]["replayed"]

        def legacy():
            together.wait(timeout=3)
            try:
                commands.approve(
                    "confirm",
                    action_kind=scope.action_kind,
                    target_env=scope.target_env,
                    exact_version_id=exact_version(original),
                    idempotency_key="legacy-reply",
                )
            except ApprovalDenied:
                return False
            return True

        def web():
            together.wait(timeout=3)
            return request(port, decide, method="POST", payload=REPLY)[0]

        legacy_result = pool.submit(legacy)
        web_result = pool.submit(web)
        assert (legacy_result.result(), web_result.result()) in (
            (True, 400),
            (False, 200),
        )
        assert request(port, decide, method="POST", payload=expired)[1]["replayed"]

        def replay(_):
            return request(
                port,
                "/api/inbox/web-only/decide",
                method="POST",
                payload={**REPLY, "idempotency_key": "same-concurrent"},
            )

        web_responses = list(pool.map(replay, range(4)))
        assert [status for status, _, _ in web_responses] == [200] * 4
        assert sorted(body["replayed"] for _, body, _ in web_responses) == [
            False,
            True,
            True,
            True,
        ]

        deferred = {**REPLY, "option_key": "B", "idempotency_key": "hold-only"}
        assert (
            request(port, "/api/inbox/defer/decide", method="POST", payload=deferred)[0]
            == 200
        )
        with pytest.raises(ApprovalDenied):
            ledger.record_approval(
                "defer",
                delegated,
                idempotency_key="later-legacy",
                expires_at=datetime.now(UTC) + timedelta(minutes=15),
            )
    with closing(ledger._connect()) as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT gate_id, COUNT(*) FROM approvals GROUP BY gate_id ORDER BY gate_id"
            )
        ] == [("confirm", 2), ("web-only", 1)]
        assert (
            db.execute(
                "SELECT status FROM decision_gates WHERE id = 'defer'"
            ).fetchone()[0]
            == "rejected"
        )


def test_preview_reconfirmation_preserves_the_original_receipt_and_exact_scope(
    ledger, monkeypatch
):
    now = datetime(2026, 10, 1, 9, tzinfo=UTC)
    monkeypatch.setattr(ledger, "_clock", lambda: now)
    task = move(
        ledger,
        ledger.create_task("TEST-1", PROJECT.id, "预览候选"),
        TaskState.READY,
        TaskState.IN_PROGRESS,
        TaskState.IN_REVIEW,
    )
    scope = ApprovalScope(
        OWNER,
        PROJECT.id,
        task.id,
        1,
        ActionKind.APPROVE_PREVIEW,
        "local",
        "a" * 40,
        {"target": "fixture-preview"},
    )
    waiting = DecisionInbox(ledger).open(
        "confirm",
        GateType.PREVIEW,
        scope,
        expected_version=task.version,
        headline="确认候选预览",
        reason="预览已准备",
        resume="用当前候选继续",
    )
    assert ViewModels(ledger).decide("confirm", OWNER, REPLY)["status"] == "approved"
    with ledger._write() as db:
        db.execute("ALTER TABLE approvals DROP COLUMN decision_note")
        db.execute("ALTER TABLE approvals DROP COLUMN decision_device")
        for (trigger,) in db.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'trigger' AND name GLOB 'activity_*'"
        ).fetchall():
            db.execute(f"DROP TRIGGER {trigger}")
        db.execute("DROP TABLE activity_events")
        db.execute("DROP TABLE activity_stream")
        db.execute("PRAGMA user_version = 3")
    ledger = Ledger(ledger.path, clock=lambda: now)
    views = ViewModels(ledger)
    now += timedelta(minutes=15)
    fresh = {**REPLY, "idempotency_key": "fresh-preview", "note": "重新确认"}
    for changed in (
        replace(scope, exact_commit_sha="b" * 40),
        replace(scope, scope_json={"target": "different-preview"}),
    ):
        with pytest.raises(ApprovalDenied, match="gate scope"):
            ledger.record_approval(
                "confirm",
                changed,
                idempotency_key=fresh["idempotency_key"],
                expires_at=now + timedelta(minutes=15),
            )
    assert views.decide("confirm", OWNER, fresh)["replayed"] is False
    assert views.decide("confirm", OWNER, REPLY)["replayed"] is True
    with pytest.raises(ApprovalDenied, match="conflicts"):
        views.decide("confirm", OWNER, {**REPLY, "note": "不同的备注"})

    def consume(intent, key):
        return ledger.consume_approval(
            "confirm",
            intent,
            idempotency_key=key,
            expected_version=waiting.version,
        )

    with pytest.raises(ApprovalDenied, match="expired"):
        consume(scope, REPLY["idempotency_key"])
    for changed in (
        replace(scope, exact_commit_sha="b" * 40),
        replace(scope, scope_json={"target": "different-preview"}),
    ):
        with pytest.raises(ApprovalDenied, match="gate scope"):
            consume(changed, fresh["idempotency_key"])
    assert consume(scope, fresh["idempotency_key"]).state == TaskState.IN_PROGRESS
    with pytest.raises(ApprovalDenied, match="active gate"):
        ledger.record_approval(
            "confirm",
            scope,
            idempotency_key="after-consumption",
            expires_at=now + timedelta(minutes=15),
        )
    with pytest.raises(ApprovalDenied, match="active gate"):
        views.decide(
            "confirm", OWNER, {**REPLY, "idempotency_key": "after-consumption"}
        )

    with closing(ledger._connect()) as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT idempotency_key, consumed_at IS NOT NULL FROM approvals ORDER BY created_at"
            )
        ] == [(REPLY["idempotency_key"], 0), (fresh["idempotency_key"], 1)]


def test_conversation_batch_creates_visible_backlog_once(ledger):
    path = f"/api/projects/{PROJECT.slug}/backlog"
    cards = [{"key":"one","title":"确认基础行为"}, {"key":"two","title":"核对结果","after":["one"]}]
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = request(port,path,method="POST",payload={"cards":cards})
        assert status == 200
        assert request(port,path,method="POST",payload={"cards":cards})[1] == result
        key = result["cards"][1]["task_key"]
        detail = request(port,"/api/tasks/"+key)[1]
        assert detail["state"] == "Backlog"
        assert detail["task"]["task_number"] == result["cards"][1]["task_number"]
        assert detail["relations"][0]["key"] == result["cards"][0]["task_key"]
        assert request(port,path,method="POST",payload={"cards":[{"key":"one","title":"不同任务"}]})[0] == 409


def test_graph_counts_active_tasks_and_sorts_group_stats(ledger):
    tasks = [
        ("orders", "Ready", "订单主线"),
        ("payments", "InProgress", "M0 资金"),
        ("blocked", "Blocked", "订单主线"),
        ("done", "Done", "M0 资金"),
        ("closed", "Done", "M1 历史"),
        ("archived", "Cancelled", "已归档"),
        ("ungrouped", "Backlog", None),
        ("placeholder", "Todo", "  INDEPENDENT  "),
    ]
    for task, _, _ in tasks:
        ledger.create_task(task, PROJECT.id, "核对业务任务")
    ledger.create_task("tracking", PROJECT.id, "只跟踪任务", tracking_only=True)
    with ledger._write() as db:
        db.executemany("UPDATE tasks SET state=?,policy_override_json=? WHERE id=?",
                       [(state, json.dumps({"group": group}), task) for task, state, group in tasks])
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = request(port, f"/api/projects/{PROJECT.slug}/graph")
    assert status == 200
    assert result["active_total"] == 5
    assert result["ungrouped_active_count"] == 2
    assert result["nodes"][public_key("placeholder")]["group"] is None
    assert result["groups"] == ["M0 资金", "M1 历史", "订单主线"]
    assert result["group_stats"] == [
        {"group": "M0 资金", "active_count": 1},
        {"group": "M1 历史", "active_count": 0},
        {"group": "订单主线", "active_count": 2},
    ]


def test_single_card_create_and_update_group(ledger):
    project = f"/api/projects/{PROJECT.slug}"
    card = {"key": "one", "title": "核对订单", "group": " 订单主线 "}
    with running_server(ledger, approver=OWNER) as port:
        status, result, _ = request(port, project + "/backlog", method="POST", payload={"cards": [card]})
        assert status == 200
        assert request(port, project + "/backlog", method="POST", payload={"cards": [card]})[:2] == (200, result)
        key = result["cards"][0]["task_key"]
        task = f"/api/tasks/{key}"
        version = request(port, task)[1]["version"]
        before = request(port, project + "/graph")[1]
        assert before["nodes"][key]["group"] == "订单主线"
        for group in (" InDePeNdEnT ", "ungrouped", "None", "NULL", "other", 11):
            payload = {"cards": [{**card, "key": "invalid", "group": group}]}
            assert request(port, project + "/backlog", method="POST", payload=payload)[0] == 400
            update = {"version": version, "changes": {"group": group}}
            assert request(port, task + "/update", method="POST", payload=update)[0] == 400
        assert request(port, project + "/graph")[1] == before

        update = {"version": version, "changes": {"group": " 售后处理 ", "priority": 2}}
        status, updated, _ = request(port, task + "/update", method="POST", payload=update)
        assert status == 200
        after = request(port, project + "/graph")[1]
        assert after["nodes"][key]["group"] == "售后处理"
        assert after["revision"] != before["revision"]
        assert request(port, task)[1]["priority_value"] == 2

        update = {"version": updated["version"], "changes": {"group": None}}
        assert request(port, task + "/update", method="POST", payload=update)[0] == 200
        payload = {"cards": [{**card, "key": "clear", "group": None}]}
        status, created, _ = request(port, project + "/backlog", method="POST", payload=payload)
        assert status == 200
        cleared = request(port, project + "/graph")[1]
        assert cleared["groups"] == [] and cleared["ungrouped_active_count"] == 2
        assert cleared["nodes"][created["cards"][0]["task_key"]]["group"] is None



def test_v6_human_brief_creation_and_refresh_over_http(ledger):
    old = ledger.create_task("older", PROJECT.id, "查看门店库存")
    blocker = ledger.create_task("blocker", PROJECT.id, "准备库存数据")
    description = (
        "【要做什么】在门店页面查看库存。\n"
        "【做完你能看到什么变化】店员可以看到可售数量。\n"
        "【影响范围】门店库存页面。\n"
        "【工程范围与验收】src/stock.py，提交 a4fe2b3。"
    )
    with ledger._write() as db:
        db.execute("UPDATE tasks SET raw_request=?, description=? WHERE id=?", (description, description, old.id))
        db.execute(
            "INSERT INTO task_dependencies(task_id,blocker_task_id,relation_type) VALUES(?,?,'hard_blocks')",
            (old.id, blocker.id),
        )
        db.execute("ALTER TABLE tasks DROP COLUMN human_brief_json")
        db.execute("DROP TABLE task_notes")
        db.execute("PRAGMA user_version = 6")
    upgraded = Ledger(ledger.path)
    Ledger(ledger.path)
    with running_server(upgraded, approver=OWNER) as port:
        path = "/api/tasks/" + public_key(old.id)
        before = request(port, path)[1]
        assert before["human_brief"] is None
        status, refreshed, _ = request(port, path + "/human-brief", method="POST", payload={})
        assert status == 200
        after = request(port, path)[1]
        assert after["human_brief"] == refreshed["human_brief"] == {
            "summary": "在门店页面查看库存。",
            "user_outcome": "店员可以看到可售数量。",
            "scope_plain": "门店库存页面。",
            "human_attention": "暂无额外的人工确认说明。",
            "current_status_plain": after["task"]["status_label"],
        }
        assert after["technical_spec"]["description"] == before["description"] == description
        assert after["relations"] == before["relations"]
        authored = {k: v for k, v in after["human_brief"].items() if k != "current_status_plain"}
        for bad in ("src/stock.py", "a4fe2b3", "write_scope_json"):
            response = request(
                port, path + "/human-brief", method="POST",
                payload={"version": after["version"], "human_brief": {**authored, "summary": bad}},
            )
            assert response[0] == 400
        assert request(port, path + "/human-brief", method="POST", payload={})[1] == refreshed
        status, created, _ = request(
            port, f"/api/projects/{PROJECT.slug}/backlog", method="POST",
            payload={"cards": [{"key": "stock", "title": "查看门店库存", "description": description}]},
        )
        assert status == 200
        new = request(port, "/api/tasks/" + created["cards"][0]["task_key"])[1]
        assert new["human_brief"]["user_outcome"] == "店员可以看到可售数量。"
        assert new["technical_spec"]["description"] == description
    with closing(upgraded._connect()) as db:
        saved = db.execute("""SELECT human_brief_json, required_capabilities_json,
            json_extract(policy_override_json, '$.task_type') AS task_type
            FROM tasks WHERE id=?""", (created["cards"][0]["task_key"],)).fetchone()
        assert json.loads(saved["human_brief_json"])["user_outcome"] == "店员可以看到可售数量。"
        assert json.loads(saved["required_capabilities_json"]) == [saved["task_type"]] == ["backend_logic"]
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT count(*) FROM task_notes").fetchone()[0] == 0
        assert db.execute("SELECT description FROM tasks WHERE id=?", (old.id,)).fetchone()[0] == description


def test_workspace_picker_route(isolated, monkeypatch):
    from test_workspace_delivery import test_workspace_picker_route as check_route

    check_route(isolated, monkeypatch)


def test_correction_backlog_keeps_original_delivery(isolated, monkeypatch):
    from test_workspace_delivery import _integrate_availability_card

    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    submitted = datetime(2026, 1, 1, tzinfo=UTC)
    now = [submitted]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    project_path = "/api/projects/fixture"
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}

    def release(key, candidate):
        with ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (key,)).fetchone()
            record_availability(
                ledger, db, task, target=target, spec_version=1, commit=candidate,
                evidence="fixture-formal-readback.json", available_at=now[0].isoformat(),
            )

    with running_server(ledger, approver=OWNER) as port:
        def create(*cards, project=project_path):
            return request(port, project + "/backlog", method="POST", payload={"cards": cards})

        def detail(key):
            status, result, _ = request(port, "/api/tasks/" + key)
            assert status == 200
            return result

        status, result, _ = create({
            "key": "original", "title": "校正任务展示", "availability_target": target,
        })
        assert status == 200
        original, = result["cards"]
        original_key = original["task_key"]
        now[0] = submitted + timedelta(minutes=3)
        candidate = _integrate_availability_card(ledger, repo, state, original_key, "original-thread")
        before = detail(original_key)
        assert before["state"] == "Done"
        assert before["availability"]["status"] == "waiting_for_availability"
        assert before["availability"]["candidate"] == candidate
        assert before["delivery"]["reworks"] == 0

        now[0] = submitted + timedelta(minutes=4)
        correction = {"key": "correction", "title": "移除多余限制", "correction_of": original["task_number"]}
        ordinary = {"key": "ordinary", "title": "另一项常规任务"}
        status, receipt, _ = create(correction, ordinary)
        assert status == 200
        assert create(correction, ordinary)[1] == receipt
        correction_card, ordinary_card = receipt["cards"]
        correction_key = correction_card["task_key"]
        old, new, plain = map(detail, (original_key, correction_key, ordinary_card["task_key"]))
        assert old["availability"] == before["availability"]
        assert old["execution"]["thread_id"] == "original-thread"
        assert new["state"] == plain["state"] == "Backlog"
        assert new["availability"]["target"] == target
        assert old["delivery"] == new["delivery"] == {
            "elapsed_seconds": 240, "reworks": 1, "first_pass": None,
            "over_budget": False, "completed_at": None,
        }
        assert plain["relations"] == [] and "availability" not in plain
        assert plain["delivery"]["elapsed_seconds"] == plain["delivery"]["reworks"] == 0
        for card, counterpart, outgoing in ((old, correction_card, False), (new, original, True)):
            relation, = card["relations"]
            assert (relation["kind"], relation["key"], relation["label"], relation["outgoing"]) == (
                "related", counterpart["task_key"], counterpart["task_number"], outgoing,
            )

        status, _, _ = request(port, project_path + "/start", method="POST", payload={
            "task": correction_key, "agent": "workspace", "key": "start-correction",
        })
        assert status == 200
        launch, = workspace_runs.poll(ledger)["jobs"]
        assert launch["task"] == correction_key and launch["status"] == "starting"
        assert datetime.fromisoformat(launch["delivery_deadline_at"]) == submitted + timedelta(minutes=10)

        now[0] = submitted + timedelta(minutes=6)
        corrected = _integrate_availability_card(ledger, repo, state, correction_key, launch["thread"])
        assert detail(correction_key)["execution"]["thread_id"] == launch["thread"]
        assert detail(correction_key)["availability"]["candidate"] == corrected != candidate
        release(original_key, candidate)
        assert detail(original_key)["delivery"]["completed_at"] is None
        assert detail(correction_key)["delivery"]["completed_at"] is None
        now[0] = submitted + timedelta(minutes=11)
        release(correction_key, corrected)
        assert create(correction, ordinary)[1] == receipt
        for key in (original_key, correction_key):
            timing = detail(key)["delivery"]
            assert datetime.fromisoformat(timing["completed_at"]) == now[0]
            assert timing["elapsed_seconds"] == 660 and timing["reworks"] == 1
            assert timing["first_pass"] is False and timing["over_budget"] is True
        score = ViewModels(ledger).overview()["delivery_score"]
        assert score["total"] == 2 and score["repaired"] == score["delivered"] == 1

        ledger.create_project(replace(PROJECT, id="other", slug="other", client_scope="synthetic"))
        assert_error(create(correction, project="/api/projects/other"), 400)
        assert_error(create({**correction, "title": "不同内容"}), 409)


def test_correction_deduplicates_across_conversations(isolated, monkeypatch):
    from test_workspace_delivery import _integrate_availability_card

    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    project = "/api/projects/fixture"
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}

    with running_server(ledger, approver=OWNER) as port:
        def submit(card):
            return request(port, project + "/backlog", method="POST", payload={"cards": [card]})

        def create(card):
            status, body, _ = submit(card)
            assert status == 200, body
            result, = body["cards"]
            return result

        def detail(card):
            status, body, _ = request(port, "/api/tasks/" + card["task_key"])
            assert status == 200, body
            return body

        original = create({"key": "original", "title": "校正任务展示", "availability_target": target})
        original_key = original["task_key"]
        candidate = _integrate_availability_card(ledger, repo, state, original_key, "original-run")
        assert detail(original)["availability"]["candidate"] == candidate
        assert detail(original)["availability"]["status"] == "waiting_for_availability"

        first = {"key": "thread-one-correction", "title": "移除多余限制", "description": "恢复编辑入口",
                 "correction_of": original["task_number"]}
        correction = create(first)
        status, body, _ = request(port, project + "/start", method="POST", payload={
            "task": correction["task_key"], "agent": "workspace", "key": "start-correction",
        })
        assert status == 200, body
        launch, = workspace_runs.poll(ledger)["jobs"]
        assert launch["task"] == correction["task_key"]
        before = detail(correction)

        second = {**first, "key": "thread-two-correction", "correction_of": original_key}
        assert create(second) == correction
        assert create(second) == create(first) == correction
        assert create({**second, "correction_of": original["task_number"]}) == correction
        assert_error(submit({**second, "description": "恢复另一个入口"}), 409)
        assert_error(submit({**first, "description": "恢复另一个入口"}), 409)
        assert_error(submit({"key": second["key"], "title": "移除多余限制"}), 409)
        after = detail(correction)
        assert after["version"] == before["version"]
        assert after["execution"] == before["execution"]
        assert after["execution"]["thread_id"] == launch["thread"]
        assert after["availability"]["target"] == target
        source = detail(original)
        assert source["delivery"]["reworks"] == after["delivery"]["reworks"] == 1
        related, = source["relations"]
        assert related["key"] == correction["task_key"] and related["kind"] == "related"

        changed = create({**second, "key": "thread-three-correction", "description": "恢复另一个入口"})
        assert changed != correction
        next_candidate = _integrate_availability_card(ledger, repo, state, original_key, "next-candidate")
        assert next_candidate != candidate
        assert detail(original)["availability"]["candidate"] == next_candidate
        fourth = {**second, "key": "thread-four-correction"}
        status, refusal, _ = submit(fourth)
        assert status == 409 and refusal["kind"] == "recursion_capped"
        assert submit({**fourth, "key": "thread-five-correction"})[0] == 409
        assert create(second) == correction
        assert detail(original)["state"] == "WaitingHuman"
        assert detail(original)["delivery"]["reworks"] == 2

        ordinary = {"key": "ordinary-one", "title": "同一项常规任务"}
        ordinary_card = create(ordinary)
        assert create(ordinary) == ordinary_card
        assert create({**ordinary, "key": "ordinary-two"}) != ordinary_card
        assert_error(submit({**ordinary, "title": "其他常规任务"}), 409)


@pytest.mark.parametrize("needs_target", [False, True])
def test_shape_correction_keeps_approved_original(isolated, monkeypatch, needs_target):
    from test_workspace_delivery import _integrate_availability_card

    from autoloop_engine.planner.target_availability import record_availability
    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    submitted = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=3)
    now = [submitted]
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now[0])
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8770/autoloop"}
    form = {
        "environment": "工作台", "entry": "项目任务", "example": "查看终端入口",
        "preserve": "保留原有项目任务入口", "acceptance": "包含：terminal", "parallel": False,
        "steps": [
            {"title": "记录已有入口", "focus": "docs", "paths": ["source.txt"],
             "intent": "artifact", "output": "入口记录"},
            {"title": "说明如何使用终端", "focus": "docs", "paths": ["source.txt"],
             "intent": "artifact", "output": "终端说明",
             "after": [{"task": "记录已有入口", "reason": "复用已有入口记录"}]},
        ],
    }
    intake_key = "a" * 32
    intake = f"/api/intake/{intake_key}"
    project = "/api/projects/fixture"

    def release(task_id, candidate):
        with ledger._write() as db:
            task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            record_availability(ledger, db, task, target=target, spec_version=task["spec_version"],
                                commit=candidate, evidence="fixture-formal-readback.json",
                                available_at=now[0].isoformat())

    def original_rows():
        with closing(ledger._connect()) as db:
            return [db.execute(sql).fetchall() for sql in (
                "SELECT * FROM tasks WHERE source_type IN ('panel_requirement','panel_intake') ORDER BY id",
                "SELECT * FROM task_revisions ORDER BY rowid",
                "SELECT * FROM approvals ORDER BY rowid",
                "SELECT * FROM decision_gates ORDER BY rowid",
                "SELECT * FROM acceptance_mappings ORDER BY rowid",
                "SELECT * FROM task_dependencies WHERE relation_type<>'related' ORDER BY rowid",
            )]

    def completed_at(task_id):
        with closing(ledger._connect()) as db:
            stamp, = db.execute("SELECT completed_at FROM tasks WHERE id=?", (task_id,)).fetchone()
        return datetime.fromisoformat(stamp)

    with running_server(ledger, approver=OWNER) as port:
        def post(path, body):
            return request(port, path, method="POST", payload=body)

        def ok(response):
            status, result, _ = response
            assert status == 200, result
            return result

        def detail(key):
            return ok(request(port, "/api/tasks/" + key))

        def score():
            return ok(request(port, "/api/overview"))["delivery_score"]

        draft = ok(post("/api/intake", {"key": intake_key, "project": "fixture", "form": form,
                                        "original_request": "说明项目任务如何使用终端"}))
        assert draft["plan"]["can_confirm"], draft["plan"]
        now[0] = submitted + timedelta(minutes=1)
        confirmation = {"key": "b" * 32, "version": 1}
        approved = ok(post(intake + "/confirm", confirmation))["receipt"]
        sibling_key, origin_key = (card["task_key"] for card in approved["tasks"])
        with ledger._write() as db:
            root_id, = db.execute("SELECT id FROM tasks WHERE source_type='panel_requirement'").fetchone()
            request_id, = db.execute("SELECT id FROM tasks WHERE parent_task_id=?", (root_id,)).fetchone()
            sibling_id, origin_id = (row[0] for row in db.execute(
                "SELECT id FROM tasks WHERE parent_task_id=? ORDER BY seq_key", (request_id,)))
            if needs_target:
                db.execute("""UPDATE tasks SET policy_override_json=json_set(
                    policy_override_json,'$.availability_target',json(?)) WHERE id=?""", (json.dumps(target), origin_id))

        now[0] = submitted + timedelta(minutes=2)
        _integrate_availability_card(ledger, repo, state, sibling_id, "terminal-sibling")
        now[0] = submitted + timedelta(minutes=3)
        original_candidate = _integrate_availability_card(ledger, repo, state, origin_id, "terminal-original")
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Done' WHERE id=?", (request_id,))
        now[0] = submitted + timedelta(minutes=4)
        before = detail(origin_key)
        assert before["state"] == detail(sibling_key)["state"] == "Done"
        assert {(edge["kind"], edge["key"]) for edge in before["relations"]} == {
            ("hard_blocks", sibling_key), ("parent_rollup", approved["task_key"]),
        }
        prior_delivery = max(map(completed_at, (sibling_id, origin_id, request_id)))
        elapsed = (now[0] if needs_target else prior_delivery) - submitted
        assert before["delivery"]["elapsed_seconds"] == ceil(elapsed.total_seconds())
        assert score()["delivered"] == (0 if needs_target else 1)

        revision = {"key": "c" * 32, "version": 1, "reason": "拟补充另一种场景", "form": form}
        revised = ok(post(intake + "/revise", revision))
        assert revised["version"] == 2 and revised["receipt"] is None
        saved = original_rows()
        correction = {"key": "shape-correction", "title": "补充终端使用说明", "correction_of": origin_key}
        body = {"cards": [correction]}
        receipt = ok(post(project + "/backlog", body))
        assert ok(post(project + "/backlog", body)) == receipt
        card, = receipt["cards"]
        key = card["task_key"]
        assert original_rows() == saved
        assert ok(post(intake + "/confirm", confirmation))["receipt"] == approved
        with closing(ledger._connect()) as db:
            row, = db.execute("SELECT * FROM tasks WHERE source_type='panel_correction'").fetchall()
            correction_id = row["id"]
            policy = json.loads(row["policy_override_json"])
            assert row["source_ref"] == root_id and row["parent_task_id"] is None
            assert policy["panel_request"] == request_id and policy["correction_of"] == origin_id
            assert datetime.fromisoformat(policy["first_submitted_at"]) == submitted
            assert not {"plan_digest", "start_request", "workspace_run", "delivery_batch"} & policy.keys()
        old, new = detail(origin_key), detail(key)
        assert new["state"] == "Backlog" and "thread_id" not in new.get("execution", {})
        assert old["execution"]["thread_id"] == before["execution"]["thread_id"] == "terminal-original"
        assert old.get("availability") == before.get("availability")
        assert new.get("availability", {}).get("target") == (target if needs_target else None)
        assert old["delivery"] == new["delivery"] == detail(sibling_key)["delivery"] == {
            "elapsed_seconds": 240, "reworks": 1, "first_pass": None,
            "over_budget": False, "completed_at": None,
        }
        assert workspace_runs.poll(ledger)["jobs"] == []
        queued_score = score()
        assert queued_score["total"] == queued_score["pending"] == 1

        queued = ok(post(project + "/start", {"task": key, "agent": "workspace", "key": "start-correction"}))
        assert [entry["status"] for entry in queued["cards"]] == ["queued"]
        launch, = workspace_runs.poll(ledger)["jobs"]
        assert launch["task"] == key and launch["status"] == "starting"
        assert datetime.fromisoformat(launch["delivery_deadline_at"]) == submitted + timedelta(minutes=10)
        with closing(ledger._connect()) as db:
            policy = json.loads(db.execute(
                "SELECT policy_override_json FROM tasks WHERE id=?", (correction_id,)).fetchone()[0])
            assert not policy["start_request"].get("planned") and not policy["workspace_run"].get("planned")

        now[0] = submitted + timedelta(minutes=6)
        corrected = _integrate_availability_card(ledger, repo, state, key, launch["thread"])
        assert corrected != original_candidate
        expected = completed_at(correction_id)
        assert expected >= prior_delivery
        now[0] = submitted + timedelta(minutes=7)
        if needs_target:
            release(correction_id, corrected)
            assert all(detail(k)["delivery"]["completed_at"] is None for k in (origin_key, key, sibling_key))
            assert score()["pending_reasons"] == {"availability": 1}
            now[0] = submitted + timedelta(minutes=8)
            release(origin_id, original_candidate)
            expected = now[0]
        for current_key, counterpart, outgoing, thread in (
            (origin_key, key, False, "terminal-original"), (key, origin_key, True, launch["thread"]),
        ):
            current = detail(current_key)
            related, = (r for r in current["relations"] if r["kind"] == "related")
            assert (related["key"], related["outgoing"]) == (counterpart, outgoing)
            assert detail(related["key"])["execution"]["thread_id"]
            assert current["execution"]["thread_id"] == thread
            timing = current["delivery"]
            assert datetime.fromisoformat(timing["completed_at"]) == expected
            assert timing == detail(sibling_key)["delivery"]
            assert timing["elapsed_seconds"] == ceil((expected - submitted).total_seconds())
            assert timing["reworks"] == 1 and timing["first_pass"] is False
        assert detail(origin_key)["execution"]["head"] == original_candidate
        assert original_rows() == saved
        result = score()
        assert result["total"] == result["repaired"] == result["delivered"] == 1

        ok(post(intake + "/revise", {**revision, "key": "d" * 32, "version": 2}))
        ok(post(intake + "/confirm", {"key": "e" * 32, "version": 3}))
        stale = post(project + "/backlog", {"cards": [{**correction, "key": "stale-origin"}]})
        assert_error(stale, 409)
        assert "第 3 版" in stale[1]["error"]
        assert ok(post(project + "/backlog", body)) == receipt


@pytest.mark.parametrize("state", ["Inbox", "Backlog", "Todo", "Ready", "InReview", "Blocked", "WaitingHuman", "Done"])
def test_archive_keeps_history_and_removes_card_from_active_board(ledger, state):
    key = "archive-example"
    ledger.create_task(key, PROJECT.id, "已过期任务")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state=? WHERE id=?", (state, key))
    path = f"/api/projects/{PROJECT.slug}/tasks/{key}/archive"
    with running_server(ledger, approver=OWNER) as port:
        assert request(port, path, method="POST", payload={"reason": ""})[0] == 400
        assert request(port, path, method="POST", payload={"reason": "过期", "version": 99})[0] == 409
        status, archived, _ = request(port, path, method="POST", payload={"reason": "过期"})
        assert status == 200
        assert archived["state"] == "Cancelled"
        assert archived["archive"]["operator"] == OWNER
        assert archived["archive"]["before"] == state
        assert request(port, path, method="POST", payload={"reason": "再次提交"})[1] == archived
        detail = request(port, f"/api/tasks/{key}")[1]
        assert detail["state"] == "Cancelled"
        assert detail["archive"]["reason"] == "过期"
        board = request(port, f"/api/projects/{PROJECT.slug}/board")[1]
        assert all(not column["tasks"] for column in board["columns"])
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM audit_reports").fetchone()[0] == 1


@pytest.mark.parametrize("state", ["InReview", "InProgress", "Merging"])
def test_archive_denies_running_tasks(ledger, state):
    ledger.create_task("review", PROJECT.id, "运行中的复验")
    with ledger._write() as db:
        policy = {"workspace_run": {"status": "checking"}} if state == "InReview" else {}
        db.execute("""UPDATE tasks SET state=?, policy_override_json=?
                      WHERE id='review'""", (state, json.dumps(policy)))
    with running_server(ledger, approver=OWNER) as port:
        status, _, _ = request(port, f"/api/projects/{PROJECT.slug}/tasks/review/archive",
                               method="POST", payload={"reason": "过期"})
        assert status == 409
    assert ledger.get_task("review").state == state


def test_archive_graph_analysis_requires_exact_id_and_inactive_run(ledger):
    key = "diagnostic-17"
    ledger.create_task(key, PROJECT.id, "恢复诊断")
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET source_type='graph_analysis',state='Blocked',policy_override_json=?
                      WHERE id=?""", (json.dumps({"task_number": "TEST-17", "workspace_run": {"status": "running"}}), key))
    path = f"/api/projects/{PROJECT.slug}/tasks/"
    with running_server(ledger, approver=OWNER) as port:
        assert request(port, path + key + "/archive", method="POST", payload={"reason": "过期"})[0] == 409
        with ledger._write() as db:
            db.execute("UPDATE tasks SET policy_override_json=json_set(policy_override_json,'$.workspace_run.status','stopped') WHERE id=?", (key,))
        assert request(port, path + "TEST-17/archive", method="POST", payload={"reason": "过期"})[0] == 400
        status, result, _ = request(port, path + key + "/archive", method="POST", payload={"reason": "过期"})
        assert status == 200 and result["state"] == "Cancelled"


def finish_reflection(ledger, state, project):
    assert reflect(ledger, state, project)
    _, pending = _REFLECTIONS[(ledger.path, project["id"])]
    pending.result(timeout=5)
    assert reflect(ledger, state, project)
    assert not reflect(ledger, state, project)


@pytest.fixture
def reflection_model_config(tmp_path):
    settings = tmp_path / "native-runner.json"
    settings.write_text(json.dumps({"builder": {
        "provider": "codex", "account": "fixture", "model": "configured-model",
        "effort": "high", "host_account": True,
    }}))
    settings.chmod(0o600)


@pytest.mark.parametrize("decision", ["proposed", "skipped", "fallback", "error"])
def test_reflection_outcome_audit_readback(ledger, tmp_path, monkeypatch, reflection_model_config, decision):
    BotStore(tmp_path / "bots").initialize(PROJECT)
    task = ledger.create_task("audit-fixture", PROJECT.id, "同步会员编号")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (
            json.dumps({"task_number": "TEST-97"}), task.id,
        ))
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    service = memory_service(ledger, tmp_path, project)
    kinds = (FrictionKind.HARNESS_FAILURE, FrictionKind.TASK_BLOCKED)
    failure = "代理连接重置一次。"
    signals = {
        service.record_signal(kind, {"reason": failure}, task_id=task.id): kind for kind in kinds
    }
    secret = "fixture-private-value"
    calls = []

    def complete(*args):
        calls.append(args)
        if decision == "error":
            raise AssertionError(secret)
        return {
            "title": "验收连接短暂中断",
            "root_cause": f"{failure} 密码：{secret}" if decision == "fallback" else failure,
            "actionable_rule": "保留本次失败日志。",
            "should_propose": decision == "proposed",
        }

    monkeypatch.setattr(reflection_model, "_complete", complete)
    finish_reflection(ledger, tmp_path, project)
    assert len(calls) == 1
    with closing(ledger._connect()) as db:
        stored = {
            row["id"]: json.loads(row["details_json"])
            for row in db.execute("SELECT id, details_json FROM friction_signals")
        }
    assert stored.keys() == signals.keys()
    assert all(details["reason"] == failure for details in stored.values())
    assert secret not in json.dumps(stored)
    receipt = next(iter(stored.values()))["reflection_outcome"]
    assert all(details["reflection_outcome"] == receipt for details in stored.values())
    assert receipt["decision"] == decision
    assert receipt["model"] == "configured-model"
    assert receipt["kind"] == ("memory" if decision != "error" else None)
    assert type(receipt["elapsed_ms"]) is int and receipt["elapsed_ms"] >= 0
    assert datetime.fromisoformat(receipt["recorded_at"]).tzinfo == UTC
    if decision == "error":
        assert receipt["title"] is None and receipt["error"] == "AssertionError"
        assert receipt["reason"] == "执行复盘模型失败"
    else:
        assert receipt["title"] and failure in receipt["reason"]
    if decision == "fallback":
        assert receipt["error"] == "PlaintextSecretError" and "校验" in receipt["reason"]

    with running_server(ledger, approver=OWNER) as port:
        path = f"/api/projects/{PROJECT.slug}/memory"
        status, memory, _ = request(port, path)
        assert status == 200
        assert len(memory["proposals"]) == int(decision in {"proposed", "fallback"})
        friction = memory["friction_signals"]
        assert all(friction[kind] == 1 for kind in kinds)
        assert {entry["id"]: entry for entry in friction["reflection_outcomes"]} == {
            signal: {"id": signal, "task_id": task.id, "task_number": "TEST-97",
                     "spec_version": task.spec_version, "kind": kind, "reflection_outcome": receipt}
            for signal, kind in signals.items()
        }
        if decision == "error":
            # Readback must also protect against older or externally written payloads.
            contaminated = {
                **receipt, "reason": f"密码：{secret}", "error": f"password={secret}",
                "model": f"Bearer {secret}", "title": "api_key: short", "extra": secret,
            }
            with ledger._write() as db:
                db.execute(
                    """UPDATE friction_signals SET details_json=json_set(
                       details_json, '$.reflection_outcome', json(?), '$.private_data', ?)
                       WHERE id=?""",
                    (json.dumps(contaminated), secret, next(iter(signals))),
                )
            status, readback, _ = request(port, path)
            assert status == 200 and secret not in json.dumps(readback)
            entries = {row["id"]: row["reflection_outcome"]
                       for row in readback["friction_signals"]["reflection_outcomes"]}
            assert entries[next(iter(signals))] == {
                **receipt, "reason": None, "error": None, "model": None, "title": None,
            }


@pytest.mark.parametrize("review_kind", ["memory", "skill"])
def test_project_reflection_and_drills_survive_refresh(
    ledger, tmp_path, monkeypatch, reflection_model_config, review_kind,
):
    repo = tmp_path / "source"
    repo.mkdir()
    local_git(repo, "init", "--initial-branch=main")
    (repo / "fixture.txt").write_text("test contents\n")
    local_git(repo, "add", "fixture.txt")
    local_git(repo, "commit", "-m", "Create representative file")
    local_git(repo, "branch", "autoloop/integration")
    base = local_git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "fixture.txt").write_text("updated contents\n")
    local_git(repo, "commit", "-am", "Update representative file")
    head = local_git(repo, "rev-parse", "HEAD").decode().strip()
    model = replace(PROJECT, id="drill-project", slug="drill-project", repo_path=str(repo),
                    integration_branch="autoloop/integration")
    ledger.create_project(model)
    bot = BotStore(tmp_path / "bots").initialize(model)
    memory_file = bot.root / "MEMORY.md"
    memory_file.write_text("# Project memory\n\nHuman-authored project facts.\n")
    local_git(bot.root, "commit", "-am", "Preserve project facts")
    task = ledger.create_task("interrupted", model.id, "修复配送回执")
    policy = {"task_number": "TEST-2", "workspace_run": {
        "status": "stopped", "run": "attempt-1", "reason": "stopped by operator", "next_action": "resume",
        "base": base, "head": head,
    }}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Blocked', raw_request=?, policy_override_json=? WHERE id=?",
                   ("保留配送回执编号", json.dumps(policy), task.id))
        project = db.execute("SELECT * FROM projects WHERE id=?", (model.id,)).fetchone()
    review = {
        "title": "配送回执缺少编号",
        "root_cause": "操作员在校验配送回执编号前停止了运行。",
        "actionable_rule": "恢复运行时先比对同一候选上的配送回执编号。",
        "should_propose": True,
        "kind": review_kind,
        "skill_slug": "",
        "skill_title": "",
        "skill_body": "",
    }
    skill_file = bot.root / "skills/delivery-receipt-check/SKILL.md"
    if review_kind == "skill":
        review.update(
            skill_slug="delivery-receipt-check", skill_title="配送回执编号核对",
            skill_body="适用于从中断处恢复配送联调。\n\n1. 读取原候选的配送回执。\n2. 对照恢复后的回执编号。",
        )
    calls = []

    def run_model(adapter, sandbox, target, run_id, prompt, **options):
        calls.append(json.loads(prompt)["context"])
        assert target.model == "configured-model" and target.effort == "low"
        assert options["host_account"] and options["output_schema"]["additionalProperties"] is False
        assert options["output_schema"]["properties"]["kind"]["enum"] == ["memory", "guidance", "skill"]
        assert {"skill_slug", "skill_title", "skill_body"} <= set(options["output_schema"]["required"])
        assert options["timeout"] == 60
        return SimpleNamespace(success=True, events=[{
            "method": "item/completed",
            "params": {"item": {"type": "agentMessage", "text": json.dumps(review)}},
        }])

    with monkeypatch.context() as patch:
        patch.setattr(reflection_model, "shutil", SimpleNamespace(which=lambda _: "/fixture/codex"))
        patch.setattr(reflection_model.CodexCliAdapter, "run", run_model)
        finish_reflection(ledger, tmp_path, project)
    context, = calls
    source, = context["tasks"]
    assert source["request"] == "保留配送回执编号"
    assert source["changed_files"] == ["fixture.txt"]
    assert "stopped by operator" in source["failures"]
    assert "Human-authored project facts." in context["project_context"]["MEMORY.md"]
    assert context["project_context"]["SOUL.md"]

    path = f"/api/projects/{model.slug}"
    reports = {}
    with running_server(ledger, approver=OWNER) as port:
        for kind in ("onboarding", "recovery", "evolution_replay"):
            status, report, _ = request(port, path + "/drill", method="POST", payload={"kind": kind})
            assert status == 200 and report["is_drill"] and report["kind"] == kind
            assert report["passed"] is (kind != "onboarding" or sys.platform == "darwin")
            reports[kind] = report["id"]

    with running_server(Ledger(ledger.path), approver=OWNER) as port:
        status, memory, _ = request(port, path + "/memory")
        assert status == 200
        assert memory["friction_signals"]["task_blocked"] == 1
        proposal, = memory["proposals"]
        assert proposal["status"] == "pending" and proposal["sources"] and proposal["diff"]
        assert proposal["title"] == (review["skill_title"] or review["title"])
        assert proposal["kind"] == ("skill" if review_kind == "skill" else "project_memory")
        assert review["root_cause"] in proposal["summary"]
        assert review["actionable_rule"] in proposal["summary"]
        assert memory["memory"] == memory_file.read_text()
        assert memory["memory"].count("TEST-2") == (1 if review_kind == "memory" else 0)
        assert memory["skills"] == memory["skill_docs"] == [] and not skill_file.exists()
        assert "Human-authored project facts." in memory["memory"]
        assert {item["kind"]: item["id"] for item in memory["drill_reports"]} == reports
        replay = next(item for item in memory["drill_reports"] if item["kind"] == "evolution_replay")
        assert replay["checks"][0]["proposal_id"] == proposal["id"]
        endpoint = path + f"/memory/{proposal['id']}/decide"
        status, adopted, _ = request(port, endpoint, method="POST", payload={"action": "adopt"})
        assert status == 200 and adopted["adopted"]
        if review_kind == "skill":
            service = memory_service(ledger, tmp_path, project)
            persisted, _ = service.get(proposal["id"])
            assert persisted.patch["path"] == "skills/delivery-receipt-check/SKILL.md"
            status, memory, _ = request(port, path + "/memory")
            assert status == 200 and memory["skills"] == [review["skill_slug"]]
            skill, = memory["skill_docs"]
            assert skill["slug"] == review["skill_slug"] and skill["title"] == review["skill_title"]
            assert skill["summary"] == review["actionable_rule"]
            assert skill["content"] == skill_file.read_text() == persisted.patch["after"]
            assert skill["content"].endswith(review["skill_body"] + "\n")
            assert datetime.fromisoformat(skill["updated_at"]).tzinfo is not None
            adopted_file = skill_file
        else:
            adopted_file = bot.root / "memory" / "reflections" / f"{proposal['id']}.md"
            assert review["actionable_rule"] in adopted_file.read_text()
        memory = request(port, path + "/memory")[1]
        assert memory["proposals"][0]["status"] == "adopted"
        status, forgotten, _ = request(port, endpoint, method="POST", payload={"action": "forget"})
        assert status == 200 and forgotten["rolled_back"] and not adopted_file.exists()
        memory = request(port, path + "/memory")[1]
        assert memory["skills"] == memory["skill_docs"] == memory["proposals"] == []
    assert ledger.get_task(task.id).state == TaskState.BLOCKED


def test_reflection_guidance_lifecycle(ledger, tmp_path, monkeypatch, reflection_model_config):
    bot = BotStore(tmp_path / "bots").initialize(PROJECT)
    with closing(ledger._connect()) as db:
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    service = memory_service(ledger, tmp_path, project)
    soul_file, memory_file = bot.root / "SOUL.md", bot.root / "MEMORY.md"
    owner_text = "# Project guidance\n\n保留人工确认的配送口径。\n"
    scope = SCOPE_MARKER + "\n## Approved project scope\n\n- 保留已批准的范围。\n"
    original = owner_text + scope
    soul_file.write_text(original)
    local_git(bot.root, "commit", "-am", "Record owner guidance and scope")
    head = local_git(bot.root, "rev-parse", "HEAD").decode().strip()
    original_memory = memory_file.read_bytes()
    review = {
        "kind": "guidance", "title": "核对配送环境", "root_cause": "联调前缺少测试环境配置。",
        "actionable_rule": "启动配送联调前核对 `DELIVERY_ENV` 是否指向测试环境。",
        "should_propose": True, "skill_slug": "", "skill_title": "", "skill_body": "",
    }
    for rule in ("规则\n- 越权内容", "规则 <!-- open -->", "# 替换标题", "[外部配置](https://example.test)", "规" * 281):
        with pytest.raises(ValueError):
            reflection_model.validate_review({**review, "actionable_rule": rule})
    with pytest.raises(ValueError, match="skill fields"):
        reflection_model.validate_review({**review, "skill_slug": "other-asset"})
    with pytest.raises(ValueError, match="credential detected"):
        reflection_model.validate_review({**review, "actionable_rule": "凭据 password=" + "s" * 14})
    monkeypatch.setattr(reflection_model, "_complete", lambda *_: review.copy())

    def generate():
        signal = service.record_signal(FrictionKind.HARNESS_FAILURE, {"reason": review["root_cause"]})
        finish_reflection(ledger, tmp_path, project)
        return signal

    first_source = generate()
    generate()  # A second source with the same rule adds no pending duplicate.
    path = f"/api/projects/{PROJECT.slug}/memory"
    with running_server(ledger, approver=OWNER) as port:
        def decide(proposal_id, action):
            return request(port, f"{path}/{proposal_id}/decide", method="POST", payload={"action": action})

        status, memory, _ = request(port, path)
        proposal, = memory["proposals"]
        assert status == 200 and proposal["kind"] == "project_guidance" and proposal["status"] == "pending"
        assert proposal["title"] == review["title"] and review["root_cause"] in proposal["summary"]
        assert proposal["sources"][0]["id"] == first_source
        assert memory["soul"] == soul_file.read_text() == original
        assert memory_file.read_bytes() == original_memory
        assert local_git(bot.root, "rev-parse", "HEAD").decode().strip() == head
        first = proposal["id"]
        first_line = f'- {review["actionable_rule"]} <!-- guidance:{first} -->\n'
        with pytest.raises(ApprovalDenied):
            service.adopt(first, approval_id="missing-grant")
        with pytest.raises(ProtectedPolicyError):
            service.propose_change((first_source,), {"version": 2, "op": "add", "card_id": first})
        with pytest.raises(ProtectedPolicyError):
            service.propose((first_source,), "SOUL.md", "覆盖人工规则\n")

        status, adopted, _ = decide(first, "adopt")
        assert status == 200 and adopted["adopted"]
        assert local_git(bot.root, "diff", "--name-only", head, adopted["commit"]) == b"SOUL.md\n"
        assert soul_file.read_text() == owner_text + "\n" + SOUL_BLOCK_START + first_line + SOUL_BLOCK_END + scope
        generate()  # The same text also deduplicates against the adopted line.
        assert [item["id"] for item in request(port, path)[1]["proposals"]] == [first]

        static = service.propose_change((first_source,), {"version": 2, "op": "add", "card_id": "guidance-fixtures"})
        assert decide(static.id, "adopt")[1]["adopted"]
        review["actionable_rule"] = "结算模块向配送模块传递回执编号时沿用字符串类型。"
        second_source = generate()
        second = change_for((second_source,))["card_id"]
        assert decide(second, "adopt")[1]["adopted"]
        before_forget = soul_file.read_text()
        status, forgotten, _ = decide(first, "forget")
        assert status == 200 and forgotten["rolled_back"]
        assert soul_file.read_text() == before_forget.replace(first_line, "", 1)
        assert review["actionable_rule"] in soul_file.read_text()
        assert decide(static.id, "forget")[1]["rolled_back"]
        assert "Use synthetic cart fixtures" not in soul_file.read_text()
        assert review["actionable_rule"] in soul_file.read_text()
        assert decide(second, "forget")[1]["rolled_back"]
        assert soul_file.read_text() == owner_text + "\n" + SOUL_BLOCK_START + SOUL_BLOCK_END + scope
        memory = request(port, path)[1]
        assert memory["proposals"] == [] and memory["soul"] == soul_file.read_text()
        assert memory_file.read_bytes() == original_memory

    # A protected suffix containing an extra boundary cannot be changed by a reflection.
    malformed = soul_file.read_text() + SOUL_BLOCK_END
    soul_file.write_text(malformed)
    local_git(bot.root, "commit", "-am", "Fixture with overlapping guidance marker")
    generate()
    assert soul_file.read_text() == malformed and memory_file.read_bytes() == original_memory
    with closing(ledger._connect()) as db:
        assert {row[0] for row in db.execute("SELECT status FROM evolution_proposals")} == {"rolled_back"}


@pytest.mark.parametrize("transient", [True, False])
def test_reflection_skips_normal_done_and_handles_transient_or_offline(
    ledger, tmp_path, monkeypatch, reflection_model_config, transient,
):
    bot = BotStore(tmp_path / "bots").initialize(PROJECT)
    task = ledger.create_task("reflection-task", PROJECT.id, "同步会员编号")
    path = f"/api/projects/{PROJECT.slug}/memory"
    memory_file = bot.root / "MEMORY.md"
    original = memory_file.read_text()
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id=?", (task.id,))
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    calls = []

    def complete(target, context, host_account):
        calls.append(context)
        if not transient:
            raise TimeoutError
        return {
            "title": "验收连接短暂中断",
            "root_cause": "代理连接重置一次。",
            "actionable_rule": "保留本次失败日志。",
            "should_propose": False,
        }

    monkeypatch.setattr(reflection_model, "_complete", complete)
    assert not reflect(ledger, tmp_path, project)
    assert not calls and memory_file.read_text() == original
    with running_server(ledger, approver=OWNER) as port:
        assert request(port, path)[1]["proposals"] == []
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Blocked', policy_override_json=? WHERE id=?", (
                json.dumps({"execution_blocker": "GET /members 请求被代理重置"}),
                task.id,
            ))
        finish_reflection(ledger, tmp_path, project)
        assert len(calls) == 1
        proposals = request(port, path)[1]["proposals"]
        if transient:
            assert not proposals and memory_file.read_text() == original
        else:
            proposal, = proposals
            receipt, = request(port, path)[1]["friction_signals"]["reflection_outcomes"]
            assert receipt["reflection_outcome"]["decision"] == "fallback"
            assert "超时" in receipt["reflection_outcome"]["reason"]
            assert proposal["title"] == "同步会员编号复盘"
            assert "GET /members 请求被代理重置" in proposal["summary"]
            assert "GET /members 请求被代理重置" in memory_file.read_text()
            line = next(line for line in memory_file.read_text().splitlines() if "<!-- reflection:" in line)
            datetime.strptime(line.split(" · ", 1)[0][2:], "%Y-%m-%d %H:%M")
            endpoint = f'{path}/{proposal["id"]}/decide'
            for action in ("dismiss", "ignore"):
                status, result, _ = request(port, endpoint, method="POST", payload={"action": action})
                assert status == 200 and result["status"] == "dismissed"
            assert request(port, path)[1]["proposals"] == []
            with closing(ledger._connect()) as db:
                assert db.execute("SELECT count(*) FROM decision_gates").fetchone()[0] == 0
                assert db.execute("SELECT status FROM evolution_proposals").fetchone()[0] == "dismissed"


def reflection_git_fixture(tmp_path):
    repo = tmp_path / "reflection-source"
    repo.mkdir()
    local_git(repo, "init", "--initial-branch=main")
    (repo / "members.txt").write_text("old\n")
    local_git(repo, "add", ".")
    local_git(repo, "commit", "-m", "Original member import")
    base = local_git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "members.txt").write_text("new\n")
    local_git(repo, "commit", "-am", "Fix member import")
    single = local_git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "verification.txt").write_text("verify member count\n")
    local_git(repo, "add", ".")
    local_git(repo, "commit", "-m", "Add member count check")
    return repo, base, single, local_git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.mark.parametrize("trigger", ["plan_revised", "recheck"])
def test_reflection_done_closes_the_loop(ledger, tmp_path, monkeypatch, reflection_model_config, trigger):
    repo, base, _, head = reflection_git_fixture(tmp_path)
    model = replace(PROJECT, id="closeout-project", slug="closeout-project", repo_path=str(repo))
    ledger.create_project(model)
    BotStore(tmp_path / "bots").initialize(model)
    task = ledger.create_task("recovered-closeout", model.id, "恢复会员导入")
    job = {"base": base, "head": head, "status": "done"}
    policy = {"workspace_run": job}
    stamp = "2026-12-08T00:00:00+00:00"
    secret = "ghp_" + "x" * 30
    with ledger._write() as db:
        if trigger == "plan_revised":
            failure = {"status": "failed", "failure_kind": "plan", "spec_version": 1,
                       "reason": "未指定会员导入的验收口径"}
            db.execute("UPDATE tasks SET state='Blocked', policy_override_json=? WHERE id=?",
                       (json.dumps({"workspace_run": failure}), task.id))
            # The earlier blocker has already been reflected on its own.
            db.execute("UPDATE friction_signals SET details_json=json_set(details_json,'$.reflection_logged',1)"
                       " WHERE task_id=?", (task.id,))
            db.execute("UPDATE tasks SET spec_version=2 WHERE id=?", (task.id,))
            policy["execution_history"] = [failure]
            version = 2
        else:
            job["rechecks"] = [{"reason": "会员数量复验前缺少凭据",
                                "outcome": {"status": "failed"}}]
            version = 1
        job["candidate_spec_version"] = version
        job["handoff"] = {"spec_version": version, "candidate": head, "receipt": "accepted-check",
                          "summary": "已修正导入并提交会员数量验证"}
        db.execute("INSERT INTO delivery_receipts (id,project_id,task_id,channel,idempotency_key,status,"
                   "external_ref,created_at) VALUES ('delivered',?,?,'local','delivery-fixture','delivered',?,?)",
                   (model.id, task.id, secret, stamp))
        db.execute("INSERT INTO evidences (id,task_id,spec_version,kind,commit_sha,passed,summary)"
                   " VALUES ('acceptance',?,?,'independent_review',?,1,'宿主通过会员数量检查')",
                   (task.id, version, head))
        if trigger == "plan_revised":
            db.executemany(
                """INSERT INTO task_notes (id,task_id,author_type,kind,content,created_at)
                   VALUES (?,?,'human','note',?,?)""",
                [("public-note", task.id, "验收时核对导入前后的会员数量" + "。" * 420, stamp),
                 ("private-note", task.id, secret, stamp)],
            )
        db.execute("UPDATE tasks SET state='Done', policy_override_json=? WHERE id=?",
                   (json.dumps(policy), task.id))
        project = db.execute("SELECT * FROM projects WHERE id=?", (model.id,)).fetchone()
    calls = []

    def complete(target, context, host_account):
        calls.append(context)
        return {"title": "会员导入闭环", "root_cause": "修正导入后通过会员数量检查。",
                "actionable_rule": "验收前记录预期会员数量，并和导入结果比对。", "should_propose": True}

    monkeypatch.setattr(reflection_model, "_complete", complete)
    if trigger == "recheck":
        service_type = type(memory_service(ledger, tmp_path, project))
        with monkeypatch.context() as patch:
            def interrupted_write(*args):
                raise RuntimeError("restart before writing project memory")

            patch.setattr(service_type, "write_reflection", interrupted_write)
            assert reflect(ledger, tmp_path, project)
            key = (ledger.path, project["id"])
            _REFLECTIONS[key][1].result(timeout=5)
            assert reflect(ledger, tmp_path, project)
            assert key not in _REFLECTIONS
            with closing(ledger._connect()) as db:
                receipt = db.execute(
                    """SELECT json_extract(details_json, '$.reflection_outcome.error')
                       FROM friction_signals WHERE kind='task_closeout'""",
                ).fetchone()[0]
            assert receipt == "RuntimeError"
        assert reflect(ledger, tmp_path, project)
        assert not reflect(ledger, tmp_path, project)
        with closing(ledger._connect()) as db:
            assert db.execute("SELECT memory_written FROM reflection_sources").fetchone()[0] == 1
    else:
        finish_reflection(ledger, tmp_path, project)
    context, = calls
    source, = context["tasks"]
    assert source["event"] == "task_closeout" and source["spec_version"] == version
    if trigger == "plan_revised":
        assert any(item["spec_version"] == 1 and "plan" in item["details"]
                   for item in source["historical_failures"])
        assert any("未指定会员导入的验收口径" in item["details"]
                   for item in source["historical_failures"])
        note, = [item["content"] for item in source["task_notes"] if item.get("content")]
        assert note.startswith("验收时核对导入前后的会员数量") and len(note) == 400
    else:
        assert "会员数量复验前缺少凭据" in source["failures"]
    assert source["delivery_receipts"][0]["status"] == "delivered"
    assert source["handoff"]["summary"] == "已修正导入并提交会员数量验证"
    assert source["passed_evidences"][0]["summary"] == "宿主通过会员数量检查"
    assert "2 files changed" in source["diff_stat"]
    assert source["commit_subject"] == "Add member count check"
    assert secret not in json.dumps(context)
    with running_server(ledger, approver=OWNER) as port:
        proposal, = request(port, f"/api/projects/{model.slug}/memory")[1]["proposals"]
        assert proposal["title"] == "会员导入闭环"


def test_reflection_closeout_gate(ledger, tmp_path):
    repo, base, single, head = reflection_git_fixture(tmp_path)
    model = replace(PROJECT, id="gate-project", slug="gate-project", repo_path=str(repo))
    ledger.create_project(model)
    old_events = ["task_blocked", "independent_review_rejection", "human_correction", "done_reopened"]
    eligible = ["history", "spec", "note", "multi", *old_events]
    simple = ["plain", "single", "no_receipt", "no_acceptance"]
    for key in eligible + simple:
        ledger.create_task(key, model.id, key)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=2 WHERE id='spec'")
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='history'",
                   (json.dumps({"execution_history": [{"status": "failed"}]}),))
        db.execute("INSERT INTO task_notes (id,task_id,author_type,kind,content,created_at)"
                   " VALUES ('note','note','human','note','补充验收口径','now')")
        for key in old_events:
            db.execute("INSERT INTO friction_signals VALUES (?, ?, ?, 1, ?, ?, 'now')",
                       (key, model.id, key, key, '{"reflection_logged":1}'))
        for key in ("multi", "single", "no_receipt", "no_acceptance"):
            candidate = single if key == "single" else head
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps({"workspace_run": {"base": base, "head": candidate}}), key))
            if key != "no_receipt":
                db.execute("INSERT INTO delivery_receipts (id,project_id,task_id,channel,idempotency_key,status,"
                           "created_at) VALUES (?,?,?,'local',?,'delivered','now')", (key, model.id, key, key))
            if key != "no_acceptance":
                db.execute("INSERT INTO evidences (id,task_id,spec_version,kind,commit_sha,passed,summary)"
                           " VALUES (?,?,1,'independent_review',?,1,'验收通过')", (key, key, candidate))
        db.execute("UPDATE tasks SET state='Done' WHERE project_id=?", (model.id,))
        ready = list(batches(db, model.id, model.client_scope))
        assert all(len(batch) == 1 for batch in ready)
        selected = {db.execute("SELECT task_id FROM friction_signals WHERE id=?", batch).fetchone()[0]
                    for batch in ready}
        assert selected == set(eligible)


def test_reflection_skill_paths_protect_other_assets(ledger, tmp_path):
    bot = BotStore(tmp_path / "bots").initialize(PROJECT)
    with closing(ledger._connect()) as db:
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    service = memory_service(ledger, tmp_path, project)
    signals = (service.record_signal(FrictionKind.HARNESS_FAILURE, {"fingerprint": "fixture_missing"}),)
    change = change_for(signals)
    review = {
        "kind": "skill", "title": "缺少样本", "root_cause": "没有找到样本文件。",
        "actionable_rule": "先核对样本目录。", "should_propose": True,
        "skill_title": "样本核对", "skill_body": "1. 核对目录。\n2. 读取文件。",
    }
    for slug in ("", "..", "../memory", "/tmp", "a\\b", "a/b", "A-b", "a\n", "a" * 65):
        with pytest.raises(ValueError, match="invalid reflection skill slug"):
            service.propose_reflection(signals, change, {**review, "skill_slug": slug})
    with closing(ledger._connect()) as db:
        assert not db.execute("SELECT 1 FROM evolution_proposals").fetchone()

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = elsewhere / "SKILL.md"
    target.write_text("# Original\n")
    (bot.root / "skills" / "proxy-route-check").symlink_to(elsewhere, target_is_directory=True)
    for slug in ("cart-fixture-check", "proxy-route-check"):
        proposal = service.propose_reflection(signals, change, {**review, "skill_slug": slug})
        assert proposal.layer == "project_memory"
        signals = (service.record_signal(FrictionKind.HARNESS_FAILURE, {"fingerprint": "selector_missing"}),)
        change = change_for(signals)
    assert target.read_text() == "# Original\n"


def test_memory_filters_proposals_before_limit_and_reports_no_drill_samples(ledger, tmp_path):
    BotStore(tmp_path / "bots").initialize(PROJECT)
    path = f"/api/projects/{PROJECT.slug}"
    with running_server(ledger, approver=OWNER) as port:
        for kind, reason in (("recovery", "no_replayable_recovery_receipt"),
                             ("evolution_replay", "no_friction_or_proposal")):
            status, result, _ = request(port, path + "/drill", method="POST", payload={"kind": kind})
            assert status == 200 and not result["passed"]
            assert result["status"] == "no_sample" and result["reason"] == reason
            with closing(ledger._connect()) as db:
                raw = db.execute("SELECT summary_json FROM drill_reports WHERE id=?", (result["id"],)).fetchone()[0]
            assert json.loads(raw)["checks"][0]["status"] == "no_sample"

        with ledger._write() as db:
            db.executemany(
                """INSERT INTO evolution_proposals (id, project_id, kind, diff_json, status, created_at)
                   VALUES (?, ?, 'project_memory', '{}', ?, ?)""",
                ((f"{status}-{index}", PROJECT.id, status, f"2026-01-{day:02d}T00:00:00+00:00")
                 for status, day, count in (("pending", 1, 13), ("adopted", 2, 13), ("dismissed", 3, 30))
                 for index in range(count)),
            )
        status, result, _ = request(port, path + "/memory")
        assert status == 200 and len(result["proposals"]) == 25
        assert {item["status"] for item in result["proposals"]} == {"pending", "adopted"}
        assert all(item["status"] == "no_sample" for item in result["drill_reports"])
        assert len(result["drill_reports"]) == 2


def test_reflection_requires_two_review_rejections_with_same_reason(ledger, tmp_path):
    BotStore(tmp_path / "bots").initialize(PROJECT)
    ledger.create_task("review-task", PROJECT.id, "核对回执")
    with closing(ledger._connect()) as db:
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    service = memory_service(ledger, tmp_path, project)
    records = []
    for reason in ("业务金额不符", "目标页面无法读取", "业务金额不符"):
        records.append(service.record_signal(
            FrictionKind.INDEPENDENT_REVIEW_REJECTION, {"reason": reason}, task_id="review-task",
        ))
    with closing(ledger._connect()) as db:
        assert list(batches(db, PROJECT.id, PROJECT.client_scope)) == [(records[0], records[2])]


def test_reflection_cross_task_aggregation(ledger, tmp_path, monkeypatch, reflection_model_config):
    BotStore(tmp_path / "bots").initialize(PROJECT)
    with closing(ledger._connect()) as db:
        project = db.execute("SELECT * FROM projects WHERE id=?", (PROJECT.id,)).fetchone()
    calls = []
    review = {
        "title": "开工前核对宿主检查",
        "root_cause": "多张卡在启动前缺少原验收项对应的宿主检查。",
        "actionable_rule": "代码任务排队前，逐项核对原验收与当前规格已登记的宿主检查。",
        "should_propose": True,
        "kind": "guidance",
        "skill_slug": "",
        "skill_title": "",
        "skill_body": "",
    }

    def complete(target, context, host_account):
        calls.append(context)
        return {**review, "should_propose": context.get("batch_mode") == "cross_task"}

    monkeypatch.setattr(reflection_model, "_complete", complete)

    def block(number, criterion, *, failure_kind="plan", age=0, retry=False, legacy=False):
        key = f"TEST-{number}"
        if not retry:
            ledger.create_task(key, PROJECT.id, f"交付 {criterion}")
        policy = {"task_number": key, "workspace_run": {
            "key": f"{key}-{retry}", "status": "failed", "failure_kind": failure_kind,
            "reason": f"{key}（规格 1）缺少可交回的宿主检查。尚无可执行的原卡验收：{criterion}。",
        }}
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Blocked', policy_override_json=? WHERE id=?",
                       (json.dumps(policy), key))
            signal = db.execute(
                "SELECT id, details_json FROM friction_signals WHERE task_id=? ORDER BY rowid DESC LIMIT 1", (key,),
            ).fetchone()
            assert json.loads(signal["details_json"])["reason"] == policy["workspace_run"]["reason"]
            if legacy:
                db.execute("UPDATE friction_signals SET details_json=json_remove(details_json,'$.reason') WHERE id=?",
                           (signal["id"],))
            if age:
                db.execute("UPDATE friction_signals SET created_at=? WHERE id=?",
                           ((ledger._clock() - timedelta(days=age)).isoformat(), signal["id"]))
        return signal["id"]

    old = block(101, "历史检查", age=8)
    finish_reflection(ledger, tmp_path, project)
    first = block(102, "会员交付")
    retry = block(102, "会员交付", retry=True, legacy=True)
    finish_reflection(ledger, tmp_path, project)
    other_failure = block(103, "独立验收", failure_kind="business")
    finish_reflection(ledger, tmp_path, project)
    assert len(calls) == 3 and all("batch_mode" not in context for context in calls)

    second = block(104, "配送交付")
    third = block(105, "统计交付")
    finish_reflection(ledger, tmp_path, project)
    context = calls[-1]
    assert len(calls) == 4
    assert context["batch_mode"] == "cross_task" and context["task_count"] == 3
    assert context["common_pattern"] == {
        "kind": "task_blocked", "failure_kind": "plan", "normalized_reason": "缺少可交回的宿主检查",
    }
    assert {task["title"] for task in context["tasks"]} == {"交付 会员交付", "交付 配送交付", "交付 统计交付"}

    # Reopen the ledger and add more matching cards within the same window.
    ledger = Ledger(ledger.path)
    for number in (106, 107):
        block(number, f"检查 {number}")
        finish_reflection(ledger, tmp_path, project)
    assert len(calls) == 6 and sum(context.get("batch_mode") == "cross_task" for context in calls) == 1
    with running_server(ledger, approver=OWNER) as port:
        status, memory, _ = request(port, f"/api/projects/{PROJECT.slug}/memory")
    assert status == 200
    proposal, = memory["proposals"]
    assert proposal["kind"] == "project_guidance" and proposal["status"] == "pending"
    assert {source["id"]: source["task_id"] for source in proposal["sources"]} == {
        first: "TEST-102", retry: "TEST-102", second: "TEST-104", third: "TEST-105",
    }
    receipts = {item["id"]: item["reflection_outcome"]
                for item in memory["friction_signals"]["reflection_outcomes"]}
    for signal in (first, retry, second, third):
        assert receipts[signal] == receipts[first]
    assert receipts[first]["decision"] == "proposed"
    assert receipts[first]["batch_mode"] == "cross_task" and receipts[first]["task_count"] == 3
    assert receipts[old]["decision"] == receipts[other_failure]["decision"] == "skipped"
    with closing(ledger._connect()) as db:
        originals = dict(db.execute(
            """SELECT id, json_extract(details_json,'$.single_task_reflection_outcome.decision')
               FROM friction_signals WHERE id IN (?, ?, ?, ?)""", (first, retry, second, third),
        ))
    assert originals == {first: "skipped", retry: "skipped", second: None, third: None}


def test_graph_dependency_decisions_match_workspace_dispatch_and_rerun(isolated, monkeypatch, tmp_path):
    import os

    from autoloop_engine.web_api import workspace_runs

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True, "builder": {
        "provider": "codex", "model": "fixture", "effort": "high",
    }}))
    config.chmod(0o600)
    check = state / "check.sh"

    def configure(passed):
        result = "" if passed else '<failure message="refresh lost the value"/>'
        check.write_text(f"""printf '%s' '<testsuite><testcase name="test_refresh[D01]">{result}</testcase></testsuite>' > "$AUTOLOOP_JUNIT"
exit {0 if passed else 1}
""")
        with ledger._write() as db:
            db.execute("UPDATE projects SET max_concurrent=3, policy_json=?", (json.dumps({
                "verification_profiles": {"refresh": {"probe": ["/usr/bin/true"],
                    "command": ["/bin/sh", str(check)], "revision": "2" if passed else "1",
                    "scenarios": ["D01"], "host_only": True}},
            }),))

    configure(False)
    claims = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, task, thread: claims.append((task, thread)))
    evidence = Path(os.environ.get("AUTOLOOP_ROUND_TWO_EVIDENCE", tmp_path))

    with running_server(ledger, approver=OWNER) as port:
        project = "/api/projects/fixture"

        def call(path, body=None):
            status, result, _ = request(port, path, method="GET" if body is None else "POST", payload=body)
            assert status == 200, (path, result)
            return result

        report, = call(project + "/backlog", {"cards": [
            {"key": "refresh-report", "title": "刷新验证报告", "deliverable": "text",
             "verification_profile": "refresh", "intent": "verify"},
        ]})["cards"]
        delivery, behavior = call(project + "/backlog", {"cards": [
            {"key": "read-report", "title": "读取已交付报告", "deliverable": "text",
             "requires": [{"task": report["task_key"], "reason": "读取报告内容", "input": "delivery"}]},
            {"key": "require-pass", "title": "业务验证通过后再启动", "deliverable": "text",
             "requires": [{"task": report["task_key"], "reason": "依赖刷新验证通过", "input": "behavior"}]},
        ]})["cards"]

        def start(card, key):
            return call(project + "/start", {"key": key, "agent": "workspace", "task": card["task_key"]})

        def poll_jobs():
            return call("/api/workspace/poll", {"project_roots": [str(repo)]})["jobs"]

        def verify_report():
            jobs = poll_jobs()
            assert len(claims) == 1, (jobs, call("/api/tasks/" + report["task_key"])["execution"])
            task, thread = claims.pop()
            assert task == report["task_key"]
            workspace_runs._reconcile_delivery(ledger, task, thread)

        start(report, "report-first")
        verify_report()
        start(delivery, "delivery-first")
        start(behavior, "behavior-first")
        stages = {}
        for stage, expected_card, expected in [
            ("failed", delivery, ("satisfied", "behavior_unverified")),
            ("passed", behavior, ("satisfied", "satisfied")),
        ]:
            if stage == "passed":
                configure(True)
                graph = call(project + "/graph")
                proposal = call("/api/intake/board-proposal", {
                    "project": "fixture", "key": "e" * 32, "revision": graph["revision"],
                    "report": "复验刷新时能否读到原值。",
                    "actions": [{"op": "reopen_task", "task": report["task_key"], "reason": "复验原行为"}],
                })
                applied = call(project + "/graph/apply-proposal", {"proposal_key": proposal["key"],
                               "key": "apply-rerun", "revision": graph["revision"], "selected_indices": [0]})
                assert applied["applied"][0]["state"] == "Backlog"
                with closing(ledger._connect()) as db:
                    row = db.execute("SELECT spec_version, policy_override_json FROM tasks WHERE id=?",
                                     (report["task_key"],)).fetchone()
                reopened = json.loads(row["policy_override_json"])
                assert row["spec_version"] == 2 and reopened["lane"] == "roadmap"
                assert not reopened.get("deferred_scope")
                assert reopened["execution_history"][-1]["outcome"]["status"] == "failed"
                queued, = start(report, "report-second")["cards"]
                assert queued["status"] == "queued"
                verify_report()

            jobs = poll_jobs()
            graph = call(project + "/graph")
            board = call(project + "/board")
            edges = {edge["to"]: edge for edge in graph["links"] if edge["from"] == report["task_key"]}
            assert graph["nodes"][report["task_key"]]["state"] == "Done"
            assert tuple(edges[card["task_key"]]["decision"] for card in (delivery, behavior)) == expected
            assert board["graph"]["links"] == graph["links"]
            assert [job["task"] for job in jobs] == [expected_card["task_key"]]
            stages[stage] = {"jobs": [{"task": job["task"], "attempt": job["attempt"]} for job in jobs],
                             "board": board, "graph": graph,
                             "upstream": call("/api/tasks/" + report["task_key"])}
            for job in jobs:
                callback = {
                    **{key: job[key] for key in ("task", "thread", "attempt", "fencing_epoch")},
                    "run": "test-" + stage, "status": "running",
                }
                assert call("/api/workspace/report", callback)["status"] == "running"
            with closing(ledger._connect()) as db, closing(sqlite3.connect(tmp_path / f"{stage}.sqlite3")) as copy:
                db.backup(copy)
            if stage == "failed":
                outcome = "已读取上游报告，刷新丢失了原值"
                assert call("/api/workspace/report", {
                    **callback, "status": "review", "delivery": {"message": {
                        "id": "report-output", "preview": outcome,
                    }},
                })["status"] == "checking"
                workspace_runs._reconcile_delivery(ledger, *claims.pop(0))
        (evidence / "dispatch-edge-receipts.json").write_text(
            json.dumps(stages, ensure_ascii=False, indent=2) + "\n"
        )

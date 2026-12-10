import json
from contextlib import nullcontext
from subprocess import TimeoutExpired
from types import SimpleNamespace

import pytest
from test_web_api import request, running_server

from autoloop_engine.daemon.queued_starts import prepare_next
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.merge.worktree import _git
from autoloop_engine.models import ProjectBot
from autoloop_engine.planner.delivery_contract import chat_delivery_cohort, intent_for
from autoloop_engine.planner.target_availability import integration_binding
from autoloop_engine.web_api.backlog import create_cards
from autoloop_engine.web_api.graph import project_tasks, resolve_task
from autoloop_engine.web_api.starts import preflight, request_start
from autoloop_engine.web_api.task_edits import archive_card
from autoloop_engine.web_api.viewmodels import ViewModels

TARGET = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8765/api/projects"}
HISTORICAL_TARGET = {"environment": "old", "entrypoint": "http://localhost:8000/old"}


@pytest.fixture
def ledger(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    project = ProjectBot("project", "sample", "Sample", "test", str(tmp_path), "main", "integration")
    ledger.create_project(project, policy={"panel_checks": [{"paths": [], "argv": ["test", "-f", "README.md"]}]})
    return ledger


def add_task(db, task_id, state, policy):
    db.execute(
        """INSERT INTO tasks(id, project_id, title, client_scope, state, policy_override_json)
           VALUES (?, 'project', '账本核验', 'test', ?, ?)""",
        (task_id, state, json.dumps(policy)),
    )


def test_task_detail_reads_local_integration_only_when_requested(ledger, tmp_path, monkeypatch):
    _git(tmp_path, "init", "-b", "main")

    def commit(message):
        _git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
             "commit", "--allow-empty", "--no-gpg-sign", "-m", message)
        return _git(tmp_path, "rev-parse", "HEAD").stdout.strip()

    original_head = commit("base")
    _git(tmp_path, "branch", "integration", original_head)
    candidate = commit("candidate")
    with ledger._write() as db:
        add_task(db, "candidate", "InReview", {"workspace_run": {
            "status": "review", "thread": "fixture", "profile": {}, "head": candidate,
            "candidate_spec_version": 1,
        }})
        add_task(db, "no-candidate", "Ready", {})
        add_task(db, "stale-candidate", "InReview", {"workspace_run": {
            "status": "review", "thread": "fixture", "profile": {}, "head": candidate,
            "candidate_spec_version": 2,
        }})
    endpoint = "/api/tasks/candidate"
    with running_server(ledger, approver="test-owner") as port:
        before = request(port, endpoint + "?integration=1")[1]["execution"]
        assert before["integration_readback"] == {
            "branch": "integration", "candidate": candidate, "branch_head": original_head,
            "contains_candidate": False,
        }
        integrated = commit("integration follow-up")
        _git(tmp_path, "branch", "-f", "integration", integrated)
        after = request(port, endpoint + "?integration=1")[1]["execution"]
        assert after["integration_readback"] == {
            "branch": "integration", "candidate": candidate, "branch_head": integrated,
            "contains_candidate": True,
        }
        assert after["status"] == "review"
        assert {"receipt", "integration"}.isdisjoint(after)

        _git(tmp_path, "branch", "-D", "integration")
        status, detail, _ = request(port, endpoint + "?integration=1")
        assert status == 200 and detail["execution"]["head"] == candidate
        assert "integration_readback" not in detail["execution"]

        calls = []

        def timed_out(*args, **kwargs):
            calls.append(args)
            raise TimeoutExpired("git", kwargs["timeout"])

        monkeypatch.setattr("autoloop_engine.web_api.integration_readback._git", timed_out)
        for suffix in ("", "?integration=0", "?integration=1&integration=0"):
            status, detail, _ = request(port, endpoint + suffix)
            assert status == 200
            assert "integration_readback" not in detail["execution"]
        assert request(port, "/api/tasks/no-candidate?integration=1")[0] == 200
        assert request(port, "/api/tasks/stale-candidate?integration=1")[0] == 200
        assert calls == []
        status, detail, _ = request(port, endpoint + "?integration=1")
        assert status == 200 and detail["execution"]["head"] == candidate
        assert "integration_readback" not in detail["execution"]
        assert len(calls) == 1


def test_board_dependencies_and_card_allocation_read_task_columns(ledger):
    views = ViewModels(ledger)
    with ledger._write() as db:
        add_task(db, "upstream", "Done", {
            "task_number": "OLD-110", "linear_migration": {"task_number": "OLD-120"},
            "group": "历史分组", "availability_target": HISTORICAL_TARGET,
        })
        add_task(db, "dependent", "Backlog", {
            "task_number": "OLD-130", "group": "历史分组", "availability_target": HISTORICAL_TARGET,
        })
        db.execute("UPDATE tasks SET task_number='SAMPLE-007', availability_target=?, "
                   "\"group\"='账本核验' WHERE id='upstream'", (json.dumps(TARGET),))
        db.execute("UPDATE tasks SET task_number=NULL, availability_target=NULL, "
                   "\"group\"=NULL WHERE id='dependent'")
        db.execute("INSERT INTO task_dependencies(task_id,blocker_task_id,relation_type) "
                   "VALUES ('dependent','upstream','hard_blocks')")
        tasks = project_tasks(db, "project")
        assert resolve_task(tasks, "SAMPLE-007")["id"] == "upstream"
        assert resolve_task(tasks, "upstream")["id"] == "upstream"
        for old_number in ("OLD-110", "OLD-120", "OLD-130"):
            with pytest.raises(ValueError, match="无法定位"):
                resolve_task(tasks, old_number)
        assert integration_binding(db, "upstream", ledger._clock())["target"] == TARGET

    board = views.board("sample")
    cards = {card["task_key"]: card for column in board["columns"] for card in column["tasks"]}
    assert cards["upstream"]["task_number"] == "SAMPLE-007"
    assert "task_number" not in cards["dependent"]
    assert board["graph"]["nodes"]["upstream"]["group"] == "账本核验"
    assert board["graph"]["nodes"]["dependent"]["group"] is None
    assert views.task_detail("upstream")["availability"]["target"] == TARGET
    detail = views.task_detail("dependent")
    assert "availability" not in detail
    assert detail["relations"][0]["label"] == "SAMPLE-007"
    assert "SAMPLE-007" in detail["waiting_reason"]
    assert TARGET["entrypoint"] in detail["waiting_reason"]
    [new_card] = create_cards(views, "sample", {"cards": [
        {"key": "next", "title": "后续核验", "requires": [{"task": "SAMPLE-007", "reason": "需要正式账本"}]},
    ]}, "test-owner")["cards"]
    assert new_card["task_number"] == "SAMPLE-008"


def test_archive_and_delivery_cohort_read_columns(ledger):
    with ledger._write() as db:
        add_task(db, "archived", "Cancelled", {"archive": {"reason": "历史原因"}})
        db.execute("UPDATE tasks SET archive=? WHERE id='archived'", (json.dumps({"reason": "账本原因"}),))
        for task_id, batch in (("first", "old-group"), ("other", "old-group"), ("peer", "another-group")):
            add_task(db, task_id, "Backlog", {
                "chat_signature": task_id, "delivery_batch": batch, "first_submitted_at": "2026-12-08T10:00:00+00:00",
            })
        db.execute("UPDATE tasks SET delivery_batch='column-group' WHERE id IN ('first','peer')")
        task = db.execute("SELECT * FROM tasks WHERE id='first'").fetchone()
        cohort = chat_delivery_cohort(db, task, json.loads(task["policy_override_json"]))
        assert {row["id"] for row in cohort} == {"first", "peer"}

    views = ViewModels(ledger)
    assert views.task_detail("archived")["archive"] == {"reason": "账本原因"}
    archived = archive_card(views, "sample", "archived", {"reason": "重复请求"}, "test-owner")
    assert archived["archive"] == {"reason": "账本原因"}


def test_exact_start_and_queued_preparation_read_columns(ledger, tmp_path):
    with ledger._write() as db:
        add_task(db, "regression", "Backlog", {
            "task_number": "OLD-009", "execution_mode": "implementation", "lane": "run_queue",
            "task_type": "frontend_visual",
        })
        db.execute("UPDATE tasks SET task_number='SAMPLE-009', execution_mode='regression', "
                   "task_type='quick_fix' WHERE id='regression'")
        task = db.execute("SELECT * FROM tasks WHERE id='regression'").fetchone()
        assert intent_for(task, json.loads(task["policy_override_json"])) == "verify"
    views = ViewModels(ledger)
    config = tmp_path / "native-runner.json"
    [card] = preflight(views, "sample", config)["cards"]
    assert (card["task_number"], card["mode"]) == ("SAMPLE-009", "regression")
    request = {"key": "regression", "agent": "local-checks"}
    with pytest.raises(KeyError, match="OLD-009"):
        request_start(views, "sample", {**request, "task": "OLD-009"}, "test-owner", config)
    [queued] = request_start(views, "sample", {**request, "task": "SAMPLE-009"}, "test-owner", config)["cards"]
    assert (queued["task_number"], queued["status"], queued["agent"]["model"]) == (
        "SAMPLE-009", "queued", "registered-checks",
    )
    with ledger._write() as db:
        task = db.execute("SELECT * FROM tasks WHERE id='regression'").fetchone()
        assert task["task_type"] == "quick_fix"
        db.execute("UPDATE tasks SET execution_mode='regression' WHERE id='regression'")
    worktrees = SimpleNamespace(lock=nullcontext, _hold_verified_base=nullcontext)
    assert prepare_next(ledger, "project", worktrees, lambda: ())
    assert ledger.get_task("regression").state == "Ready"

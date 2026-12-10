import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from autoloop_engine.db import Ledger
from autoloop_engine.db.automatic_budget import budget_reason, record_workspace_attempt
from autoloop_engine.db.ledger import _timestamp
from autoloop_engine.memory.signals import harness_failure
from autoloop_engine.models import ProjectBot, TaskState
from autoloop_engine.planner.replan import allow_derivation, observe_harness_failure
from autoloop_engine.web_api import workspace_runs

NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def setup(tmp_path):
    clock = [NOW]
    store = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: clock[0])
    for slug in ("product", "autoloop-engine"):
        store.create_project(ProjectBot(slug, slug, slug, "tenant", str(tmp_path), "main", "main"))
    for task in ("first", "second", "third"):
        store.create_task(task, "product", task)
    return store, clock


def row(db, task="first"):
    return db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()


def child(db, key, origin):
    db.execute("""INSERT INTO tasks(id,project_id,client_scope,title,origin_task_id,recursion_depth)
                  VALUES(?,'product','tenant',?,?,1)""", (key, key, origin))


def test_recursion_limit_is_persistent_and_moves_origin_to_human(setup):
    store, _ = setup
    with store._write() as db:
        child(db, "fix-1", "first")
        child(db, "fix-2", "first")
        db.execute("UPDATE tasks SET state='Cancelled' WHERE id='fix-1'")
        with pytest.raises(sqlite3.IntegrityError, match="fanout capped"):
            child(db, "fix-3", "first")
        with pytest.raises(sqlite3.IntegrityError, match="invalid automatic task lineage"):
            child(db, "grandchild", "fix-2")
        assert not allow_derivation(db, row(db, "fix-2"), now=_timestamp(NOW))
        assert not allow_derivation(db, row(db), now=_timestamp(NOW))
        assert db.execute("SELECT kind FROM friction_signals").fetchall()[0][0] == "recursion_capped"
    assert store.get_task("first").state == TaskState.WAITING_HUMAN
    assert store.get_task("fix-2").recursion_depth == 1


def test_platform_proposals_filter_repeats_and_keep_queue_isolated(setup):
    store, _ = setup
    with store._write() as db:
        def observe(task, code, source):
            observe_harness_failure(db, row(db, task), code, source=source, now=_timestamp(NOW))

        observe("first", "fixture_missing", "fixture")
        observe("first", "dependency_service_unavailable", "first")
        observe("first", "dependency_service_unavailable", "second")
        assert not db.execute("SELECT 1 FROM tasks WHERE project_id='autoloop-engine'").fetchone()
        child(db, "fix", "second")
        observe("fix", "missing_platform_api", "derived")
        assert not db.execute("SELECT 1 FROM tasks WHERE project_id='autoloop-engine'").fetchone()
        observe("second", "dependency_service_unavailable", "other-card")
        observe("third", "dependency_service_unavailable", "third")
        observe("third", "dependency_service_unavailable", "third")
        observe("first", "missing_platform_api", "explicit")
        proposals = db.execute("SELECT * FROM tasks WHERE project_id='autoloop-engine' ORDER BY rowid").fetchall()
        assert len(proposals) == 2
        assert all(p["state"] == "Inbox" and p["recursion_depth"] == 1 for p in proposals)
        assert json.loads(proposals[0]["policy_override_json"])["platform_occurrences"] == 2
        with pytest.raises(sqlite3.IntegrityError, match="invalid automatic task lineage"):
            db.execute("""INSERT INTO tasks (id,project_id,client_scope,title,state,origin_task_id,recursion_depth)
                        VALUES('escape','autoloop-engine','tenant','escape','Ready','third',1)""")
    assert workspace_runs.poll(store) == {"jobs": []}


@pytest.mark.parametrize("seconds, attempts, reason", [(20, 2, "2 次"), (1800, 1, "1800 秒")])
def test_workspace_budget_trips_before_another_launch(setup, seconds, attempts, reason):
    store, clock = setup
    with store._write() as db:
        for i in range(attempts):
            job = {"key": str(i), "status": "running"}
            record_workspace_attempt(db, row(db), job, _timestamp(NOW))
            record_workspace_attempt(db, row(db), {**job, "status": "failed"},
                                     _timestamp(NOW + timedelta(seconds=seconds)))
        policy = {"workspace_run": {"status": "queued", "thread": "new", "profile": {"provider": "codex"}}}
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=? WHERE id='first'", (json.dumps(policy),))
    clock[0] += timedelta(seconds=seconds)
    assert workspace_runs.poll(store) == {"jobs": []}
    assert store.get_task("first").state == TaskState.WAITING_HUMAN
    with closing(store._connect()) as db:
        hold = json.loads(row(db)["policy_override_json"])["automation_hold"]
        assert reason in hold["reason"]
        assert hold["options"] == ["换模型重试", "人工带证收口", "暂缓"]
        assert db.execute("SELECT kind FROM friction_signals").fetchone()[0] == "budget_exceeded"


def test_project_budget_override_and_harness_review_bypasses_code_repair(setup):
    store, _ = setup
    job = {"status": "checking", "key": "check", "run": "run", "thread": "thread", "head": "candidate",
           "profile": {"provider": "codex"}}
    policy = {"workspace_run": job, "start_request": {"key": "start"}}
    with store._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id='product'",
                   (json.dumps({"automatic_execution_budget": {"max_attempts": 1, "max_wall_seconds": 5}}),))
        record_workspace_attempt(db, row(db), {**job, "status": "running"}, _timestamp(NOW))
        assert "5 秒" in budget_reason(db, row(db), policy, NOW + timedelta(seconds=5))
        db.execute("UPDATE tasks SET state='InReview',policy_override_json=? WHERE id='first'", (json.dumps(policy),))
        task = row(db)
    assert harness_failure({"reason": "Observed page value does not match"}) is None
    workspace_runs._publish_delivery(store, task, job, {
        "status": "failed", "failure_kind": "business", "reason": "fixture 'catalog' not found",
    }, "baseline")
    assert store.get_task("first").state == TaskState.BLOCKED
    with closing(store._connect()) as db:
        saved = json.loads(row(db)["policy_override_json"])
        assert saved["workspace_run"]["failure_kind"] == "harness_failure"
        assert saved["workspace_run"]["next_action"] == "manual_closeout"
        assert "repair_attempt" not in saved
        assert db.execute("SELECT kind FROM friction_signals").fetchone()[0] == "harness_failure"

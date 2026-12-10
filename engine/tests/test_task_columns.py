import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

from autoloop_engine.db.ledger import Ledger
from autoloop_engine.models import ProjectBot
from autoloop_engine.web_api.backlog import create_cards
from autoloop_engine.web_api.task_edits import archive_card, update_card
from autoloop_engine.web_api.viewmodels import ViewModels

PROJECT = ProjectBot("project", "sample", "Sample", "test", "/fixture", "main", "integration")
TARGET = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8765/api/projects"}
POLICY = {
    "task_number": "SAMPLE-001",
    "group": "账本迁移",
    "archive": {"reason": "保留历史记录"},
    "availability_target": TARGET,
    "delivery_batch": "batch-1",
    "execution_mode": "implementation",
    "task_type": "code",
    "linear_migration": {"task_number": "OLD-001"},
}
FIELDS = tuple(key for key in POLICY if key != "linear_migration")
SELECT_FIELDS = ", ".join(f'"{field}"' for field in FIELDS)
SELECT_HISTORY = "SELECT id, policy_override_json, version, updated_at FROM tasks ORDER BY id"
CHECK_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_task_columns.py"


def _ledger(path):
    ledger = Ledger(path)
    ledger.create_project(PROJECT)
    return ledger


def _check(path):
    return subprocess.run([sys.executable, str(CHECK_SCRIPT), str(path)], capture_output=True, text=True)


def test_existing_ledger_is_backed_up_and_backfilled_once(tmp_path):
    ledger = _ledger(tmp_path / "ledger.sqlite3")
    assert not list(tmp_path.glob("*.before-task-columns-*.sqlite3"))
    with closing(sqlite3.connect(ledger.path, autocommit=True)) as old:
        old.execute("DROP TRIGGER task_columns_insert")
        old.execute("DROP TRIGGER task_columns_update")
        for field in FIELDS:
            old.execute(f'ALTER TABLE tasks DROP COLUMN "{field}"')
        policies = {
            "current": POLICY,
            "legacy": {"task_number": None, "linear_migration": {"task_number": "OLD-002"}},
            "empty": {"group": None},
        }
        old.executemany(
            "INSERT INTO tasks (id, project_id, title, client_scope, policy_override_json) "
            "VALUES (?, 'project', '历史任务', 'test', ?)",
            [(key, json.dumps(value)) for key, value in policies.items()],
        )
        before = old.execute(SELECT_HISTORY).fetchall()
        assert _check(ledger.path).returncode == 2
        Ledger(ledger.path)
        Ledger(ledger.path)
        [backup] = tmp_path.glob("*.before-task-columns-*.sqlite3")
        assert backup.stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(backup)) as saved:
            assert saved.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert not set(FIELDS) & {row[1] for row in saved.execute("PRAGMA table_info(tasks)")}
            assert saved.execute(SELECT_HISTORY).fetchall() == before
        assert old.execute(SELECT_HISTORY).fetchall() == before
        rows = {key: values for key, *values in old.execute(f"SELECT id, {SELECT_FIELDS} FROM tasks")}
        current = dict(zip(FIELDS, rows["current"], strict=True))
        for field in ("archive", "availability_target"):
            current[field] = json.loads(current[field])
        assert current == {field: POLICY[field] for field in FIELDS}
        assert rows["legacy"] == ["OLD-002"] + [None] * 6
        assert rows["empty"] == [None] * 7


def test_workbench_writes_keep_policy_and_columns_in_sync(tmp_path):
    ledger = _ledger(tmp_path / "ledger.sqlite3")
    views = ViewModels(ledger)
    [card] = create_cards(views, PROJECT.slug, {"cards": [{
        "key": "test-1", "title": "迁移历史账本", "group": "数据核验", "availability_target": TARGET,
    }]}, "test-owner")["cards"]
    with closing(ledger._connect()) as db:
        row = db.execute(f"SELECT {SELECT_FIELDS}, policy_override_json FROM tasks").fetchone()
        policy = json.loads(row["policy_override_json"])
        assert row["task_number"] == card["task_number"] == policy["task_number"]
        assert row["group"] == policy["group"] == "数据核验"
        assert json.loads(row["availability_target"]) == policy["availability_target"] == TARGET
        assert row["archive"] is None
        for field in ("delivery_batch", "execution_mode", "task_type"):
            assert row[field] and row[field] == policy[field]
        update_card(ledger, card["task_key"], {"version": 1, "changes": {"group": None}}, "test-owner")
        group = db.execute('''SELECT "group", json_extract(policy_override_json, '$.group') FROM tasks''')
        assert group.fetchone()[:] == (None, None)
        archived = archive_card(views, PROJECT.slug, card["task_key"], {"reason": "测试结束"}, "test-owner")
        row = db.execute("SELECT archive, policy_override_json FROM tasks").fetchone()
        assert json.loads(row["archive"]) == json.loads(row["policy_override_json"])["archive"] == archived["archive"]
        db.execute("BEGIN")
        db.execute("""
            UPDATE tasks SET policy_override_json = json_set(
                json_remove(policy_override_json, '$.delivery_batch', '$.task_number'),
                '$.linear_migration.task_number', 'OLD-003')
        """)
        assert db.execute("SELECT delivery_batch, task_number FROM tasks").fetchone()[:] == (None, "OLD-003")
        db.execute("ROLLBACK")
    assert _check(ledger.path).returncode == 0


def test_checker_reports_drift_without_changing_the_ledger(tmp_path):
    ledger = _ledger(tmp_path / "ledger.sqlite3")
    ledger.create_task("task", PROJECT.id, "一致性检查")
    with closing(ledger._connect()) as db:
        db.execute("UPDATE tasks SET task_number = 'DRIFT', task_type = 'code'")
    result = _check(ledger.path)
    assert result.returncode == 1
    assert "task: task_number, task_type" in result.stdout
    assert "Checked 1 tasks; 2 column mismatches." in result.stdout
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT task_number, task_type, policy_override_json FROM tasks").fetchone()[:] == ("DRIFT", "code", "{}")
    missing = tmp_path / "missing.sqlite3"
    assert _check(missing).returncode == 2
    assert not missing.exists()

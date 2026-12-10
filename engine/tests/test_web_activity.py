import sqlite3
from contextlib import closing

import pytest

from autoloop_engine.db.activity import ACTIVITY_SQL
from autoloop_engine.db.schema import SCHEMA_SQL, WEB_DECISION_COLUMNS, WEB_DECISION_SQL
from autoloop_engine.web_api.activity import CursorExpired, read_page
from autoloop_engine.web_api.server import activity_parameters

STAMP = "2026-12-04T16:20:00.123+00:00"


@pytest.fixture
def ledger_rows():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(SCHEMA_SQL)
        for table, definitions in WEB_DECISION_COLUMNS.items():
            for definition in definitions:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")
        for statement in WEB_DECISION_SQL:
            db.execute(statement)
        db.executemany(
            """
            INSERT INTO projects (id, slug, name, client_scope, repo_path, default_branch,
                                  integration_branch, max_concurrent)
            VALUES (?, ?, '示例项目', 'test', '/fixture', 'main', 'integration', 1)
            """,
            [("p1", "one"), ("p2", "two")],
        )
        db.executemany(
            """
            INSERT INTO tasks (id, project_id, title, client_scope, state, completed_at)
            VALUES (?, ?, '示例任务', 'test', 'Done', ?)
            """,
            [("dated", "p1", STAMP), ("undated", "p2", None)],
        )
        for statement in ACTIVITY_SQL:
            db.execute(statement)
        yield db


def _add(db, task, stamp=STAMP):
    return db.execute(
        """
        INSERT INTO activity_events
            (task_id, spec_version, source, source_id, kind, occurred_at, priority)
        VALUES (?, 1, 'task', ?, 'completed', ?, 3)
        RETURNING public_id
        """,
        (task, task, stamp),
    ).fetchone()[0]


def _page(db, *, scope=None, project_id=None, limit=1, before=None, after=None):
    rows, cursors = read_page(
        db, scope=scope, project_id=project_id, limit=limit, before=before, after=after
    )
    return [row["public_id"] for row in rows], cursors


def test_same_time_history_and_late_increment_with_project_scopes(ledger_rows):
    db = ledger_rows
    original = db.execute("SELECT public_id FROM activity_events").fetchone()[0]
    second = _add(db, "undated")
    third = _add(db, "dated")
    page, initial = _page(db)
    assert page == [third] and initial["has_more"]
    assert _page(db, scope="one", project_id="p1")[0] == [third]
    project_mark = _page(db, scope="two", project_id="p2")[1]["next_after"]

    # The old history snapshot stays fixed even when a late receipt sorts in it.
    late = _add(db, "dated", "2026-12-03T01:01:00.123+00:00")
    later = _add(db, "undated")
    earlier_page, earlier = _page(db, before=initial["next_before"])
    assert earlier_page == [second] and earlier["next_after"] is None
    oldest, last = _page(db, before=earlier["next_before"])
    assert oldest == [original] and not last["has_more"] and last["next_before"] is None
    assert _page(db, limit=10)[0] == [later, third, second, original, late]

    resume = initial["next_after"]
    delta, pending = _page(db, after=resume)
    assert delta == [late] and pending["has_more"] and pending["next_before"] is None
    assert _page(db, after=resume) == (delta, pending)
    delta, drained = _page(db, after=pending["next_after"])
    assert delta == [later] and not drained["has_more"]
    assert _page(db, after=drained["next_after"])[0] == []
    assert _page(db, scope="two", project_id="p2", after=project_mark)[0] == [later]

    with pytest.raises(CursorExpired):
        _page(db, scope="one", project_id="p1", after=resume)
    with pytest.raises(CursorExpired):
        _page(db, before=resume)
    with pytest.raises(CursorExpired):
        _page(db, after="stale")


def test_migration_keeps_only_dated_facts_and_rolls_back_new_events(ledger_rows):
    db = ledger_rows
    assert [
        tuple(row)
        for row in db.execute("SELECT task_id, occurred_at FROM activity_events")
    ] == [("dated", STAMP)]
    db.commit()
    db.execute("UPDATE tasks SET state = 'InReview' WHERE id = 'undated'")
    assert db.execute("SELECT count(*) FROM activity_events").fetchone()[0] == 2
    db.rollback()
    assert db.execute("SELECT count(*) FROM activity_events").fetchone()[0] == 1


def test_activity_query_rejects_ambiguous_or_unbounded_reads():
    assert activity_parameters("project_slug=sample&after=cursor&limit=100") == {
        "project_slug": "sample",
        "after": "cursor",
        "limit": 100,
    }
    for query in (
        "limit=0",
        "limit=101",
        "limit=2&limit=3",
        "before=a&after=b",
        "unknown=1",
        "project_slug=",
        "limit",
    ):
        with pytest.raises(ValueError):
            activity_parameters(query)

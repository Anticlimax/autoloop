"""Durable activity ordering for lifecycle facts in the ledger."""

from .schema import _EVENT_TIME

_TASK_EVENTS = {
    "InReview": "review_pending",
    "Merging": "merging",
    "Done": "completed",
    "WaitingHuman": "waiting_human",
}
_TASK_KIND = (
    "CASE NEW.state "
    + " ".join(f"WHEN '{state}' THEN '{kind}'" for state, kind in _TASK_EVENTS.items())
    + " END"
)
_RUN_OUTCOME = (
    "CASE NEW.dispatch_state WHEN 'completed' THEN 'result' ELSE 'failed' END"
)
_MERGE_OUTCOME = "CASE NEW.passed WHEN 1 THEN 'merged' ELSE 'merge_failed' END"
_COLUMNS = "task_id, spec_version, source, source_id, kind, occurred_at, priority"


def record_dispatch_wait(db, task, attempt, reason, stamp):
    db.execute(f"""
        INSERT INTO activity_events ({_COLUMNS})
        SELECT ?, ?, 'dispatch_wait', ?, ?, ?, ?
        WHERE NOT EXISTS (
            SELECT 1 FROM activity_events WHERE task_id=? AND spec_version=?
              AND source='dispatch_wait' AND source_id=? AND kind=?
        )
    """, (task["id"], task["spec_version"], attempt, reason, stamp, task["priority"],
          task["id"], task["spec_version"], attempt, reason))


def _record(task_id, source, source_id, spec, kind, stamp):
    # Capture the receipt in its own write transaction, even when the caller
    # updates the underlying state directly or recovery replays the operation.
    return f"""
        INSERT INTO activity_events ({_COLUMNS})
        SELECT id, {spec}, '{source}', {source_id}, {kind}, {stamp}, priority
        FROM tasks WHERE id = {task_id};
    """


def _receipt(source, kind, stamp):
    return _record("NEW.task_id", source, "NEW.id", "NEW.spec_version", kind, stamp)


def _utc(stamp):
    return f"strftime('%Y-%m-%dT%H:%M:%f+00:00', {stamp})"


ACTIVITY_SQL = (
    """
    CREATE TABLE activity_stream (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        cursor_key BLOB NOT NULL
    ) STRICT
    """,
    "INSERT INTO activity_stream VALUES (1, randomblob(32))",
    """
    CREATE TABLE activity_events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        public_id TEXT NOT NULL UNIQUE DEFAULT ('evt-' || lower(hex(randomblob(16)))),
        task_id TEXT NOT NULL REFERENCES tasks(id),
        spec_version INTEGER NOT NULL,
        source TEXT NOT NULL,
        source_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        priority INTEGER NOT NULL
    ) STRICT
    """,
    "CREATE INDEX activity_task ON activity_events(task_id, occurred_at DESC, sequence DESC)",
    "CREATE INDEX activity_time ON activity_events(occurred_at DESC, sequence DESC)",
    # Import only dated facts that still have an identifiable receipt. A latest
    # heartbeat or generic task update cannot recover a lost transition time.
    f"""
    INSERT INTO activity_events ({_COLUMNS})
    SELECT task_id, spec_version, source, source_id, kind, {_utc("stamp")}, priority
    FROM (
        SELECT t.id AS task_id, t.spec_version, 'task' AS source, t.id AS source_id,
               'completed' AS kind, t.completed_at AS stamp, t.priority
        FROM tasks t WHERE t.state = 'Done'
        UNION ALL
        SELECT r.task_id, r.spec_version, 'run', r.id, 'started', r.started_at, t.priority
        FROM runs r JOIN tasks t ON t.id = r.task_id WHERE r.is_drill = 0
        UNION ALL
        SELECT r.task_id, r.spec_version, 'run', r.id,
               CASE r.dispatch_state WHEN 'completed' THEN 'result' ELSE 'failed' END,
               r.ended_at, t.priority
        FROM runs r JOIN tasks t ON t.id = r.task_id
        WHERE r.is_drill = 0 AND r.dispatch_state IN ('completed', 'failed')
        UNION ALL
        SELECT g.task_id, g.spec_version, 'gate', g.id, 'waiting_human', g.opened_at, t.priority
        FROM decision_gates g JOIN tasks t ON t.id = g.task_id
    )
    WHERE {_utc("stamp")} IS NOT NULL
      AND (substr(stamp, -1) = 'Z' OR substr(stamp, -6, 1) IN ('+', '-'))
    ORDER BY {_utc("stamp")}, task_id, source_id, kind
    """,
    f"""
    CREATE TRIGGER activity_run_claim AFTER INSERT ON runs
    WHEN NEW.is_drill = 0 AND NEW.dispatch_state = 'intent_written'
    BEGIN
        {_receipt("run", "'claimed'", _EVENT_TIME)}
    END
    """,
    f"""
    CREATE TRIGGER activity_run_start AFTER UPDATE OF started_at ON runs
    WHEN NEW.is_drill = 0 AND OLD.started_at IS NULL AND {_utc("NEW.started_at")} IS NOT NULL
    BEGIN
        {_receipt("run", "'started'", _utc("NEW.started_at"))}
    END
    """,
    f"""
    CREATE TRIGGER activity_run_progress AFTER UPDATE OF heartbeat_at ON runs
    WHEN NEW.is_drill = 0 AND OLD.heartbeat_at IS NULL
      AND NEW.started_at IS NOT NULL AND {_utc("NEW.heartbeat_at")} IS NOT NULL
      AND NEW.dispatch_state IN ('spawned', 'running')
    BEGIN
        {_receipt("run", "'running'", _utc("NEW.heartbeat_at"))}
    END
    """,
    f"""
    CREATE TRIGGER activity_run_end AFTER UPDATE OF dispatch_state ON runs
    WHEN NEW.is_drill = 0 AND NEW.dispatch_state <> OLD.dispatch_state
      AND NEW.dispatch_state IN ('completed', 'failed') AND {_utc("NEW.ended_at")} IS NOT NULL
    BEGIN
        {_receipt("run", _RUN_OUTCOME, _utc("NEW.ended_at"))}
    END
    """,
    f"""
    CREATE TRIGGER activity_task_state AFTER UPDATE OF state ON tasks
    WHEN NEW.state <> OLD.state AND ({_TASK_KIND}) IS NOT NULL
      AND (NEW.state <> 'WaitingHuman' OR NOT EXISTS (
          SELECT 1 FROM decision_gates
          WHERE task_id = NEW.id AND spec_version = NEW.spec_version
      ))
    BEGIN
        {_record("NEW.id", "task", "NEW.id", "NEW.spec_version", _TASK_KIND, _EVENT_TIME)}
    END
    """,
    f"""
    CREATE TRIGGER activity_human_gate AFTER INSERT ON decision_gates
    BEGIN
        {_receipt("gate", "'waiting_human'", f"coalesce({_utc('NEW.opened_at')}, {_EVENT_TIME})")}
    END
    """,
    f"""
    CREATE TRIGGER activity_refinery_result AFTER UPDATE OF summary ON evidences
    WHEN NEW.kind = 'refinery' AND json_extract(OLD.summary, '$.status') = 'pending'
      AND json_extract(NEW.summary, '$.status') <> 'pending'
    BEGIN
        {_receipt("refinery", _MERGE_OUTCOME, _EVENT_TIME)}
    END
    """,
)

"""Read the Engine's check events and the bound T3 runs, without copying transcripts."""

import re
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime

# Count explicit permission complaints in assistant messages separately from actual host requests.
_PERMISSION_CLAIM = re.compile(
    r"(?:未获(?:得)?授权|没有权限(?:执行|运行)|需要(?:你|您)(?:先|重新|额外)?授权|"
    r"I (?:do not|don't) have permission to (?:run|execute)|I need your (?:permission|approval) to)", re.I
)
_TREE = """WITH RECURSIVE family(id) AS (
    SELECT id FROM tasks WHERE id=? AND project_id=?
    UNION SELECT t.id FROM tasks t JOIN family f ON t.parent_task_id=f.id WHERE t.project_id=?
) """


def _readonly(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    db.execute("BEGIN")
    return db


def read_check_audit(ledger, sessions, project, root):
    with closing(_readonly(ledger)) as db, closing(_readonly(sessions)) as host:
        args = (root, project, project)
        if not db.execute("SELECT 1 FROM tasks WHERE id=? AND project_id=?", args[:2]).fetchone():
            raise ValueError("unknown task in project")
        since = db.execute("SELECT started_at FROM workspace_check_capture").fetchone()[0]
        events = [dict(row) for row in db.execute(_TREE + """
            SELECT e.* FROM family JOIN workspace_check_events e ON e.task_id=family.id
            ORDER BY e.occurred_at,e.rowid""", args)]
        runs = list(db.execute(_TREE + """
            SELECT r.task_id,r.spec_version,r.host_handle AS run,json_extract(r.allowed_policy_json,'$.thread') AS thread,
                   r.started_at,r.ended_at FROM family JOIN runs r ON r.task_id=family.id
            WHERE r.runner_type='workspace' AND r.is_drill=0 AND r.host_handle IS NOT NULL""", args))
        counts = Counter({name: 0 for name in (
            "engine_refused", "waiting_environment", "check_failed", "passed", "model_reported_permission", "host_request")})
        counts.update(e["outcome"] for e in events)
        attempts = []
        for run in runs:
            identity = (run["thread"], run["run"])
            loaded = host.execute("SELECT 1 FROM orchestration_v2_projection_runs WHERE thread_id=? AND run_id=?",
                                  identity).fetchone()
            attempt = {**dict(run), "host_record_found": bool(loaded)}
            attempts.append(attempt)
            if not loaded:
                continue
            for message in host.execute("""SELECT message_id,json_extract(payload_json,'$.text') AS text,created_at FROM orchestration_v2_projection_messages
                    WHERE thread_id=? AND run_id=? AND role='assistant' AND streaming=0""", identity):
                if _PERMISSION_CLAIM.search(message["text"] or ""):
                    counts["model_reported_permission"] += 1
                    events.append({**dict(run), "outcome": "model_reported_permission", "id": message["message_id"],
                                   "occurred_at": message["created_at"]})
            for request in host.execute("""SELECT q.runtime_request_id,q.kind,q.created_at,q.resolved_at
                    FROM orchestration_v2_projection_runtime_requests q JOIN orchestration_v2_projection_nodes n
                      ON n.node_id=q.node_id AND n.thread_id=q.thread_id
                    WHERE q.thread_id=? AND n.run_id=?""", identity):
                counts["host_request"] += 1
                events.append({**dict(run), "outcome": "host_request", "id": request["runtime_request_id"],
                               "kind": request["kind"], "occurred_at": request["created_at"], "resolved_at": request["resolved_at"]})
        # Repeated environment failures keep the original wait open. Sum per attempt.
        events.sort(key=lambda e: datetime.fromisoformat(e["occurred_at"]))
        now = datetime.now(UTC)
        for attempt in attempts:
            waiting = None
            duration = 0.0
            for event in events:
                if (event["thread"], event["run"]) != (attempt["thread"], attempt["run"]):
                    continue
                stamp = datetime.fromisoformat(event["occurred_at"])
                if event["outcome"] == "waiting_environment":
                    waiting = waiting or stamp
                elif waiting and event["outcome"] in ("check_failed", "passed"):
                    duration += (stamp - waiting).total_seconds()
                    waiting = None
            if waiting:
                end = datetime.fromisoformat(attempt["ended_at"]) if attempt["ended_at"] else now
                duration += max(0, (end - waiting).total_seconds())
            attempt["environment_wait_seconds"] = duration
    totals = dict(counts)
    capture = datetime.fromisoformat(since)
    for attempt in attempts:
        if not attempt["started_at"] or datetime.fromisoformat(attempt["started_at"]) < capture:
            for name in ("engine_refused", "waiting_environment", "check_failed", "passed"):
                totals[name] = None
        if not attempt["host_record_found"]:
            totals["model_reported_permission"] = totals["host_request"] = None
    return {"root_task": root, "engine_capture_since": since, "counts": totals, "observed_counts": dict(counts),
            "runs": attempts, "events": events}

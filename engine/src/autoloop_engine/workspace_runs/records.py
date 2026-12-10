"""Persist T3 reservations, observations and rejected callbacks in the ledger."""

from datetime import datetime
from uuid import uuid4

from ..db.ledger import _json

_PROFILE_FIELDS = ("provider", "model", "effort")
_TERMINAL_STATE = {
    "done": "completed",
    "review": "completed",
    "failed": "failed",
    "stopped": "superseded",
}


def _profile(value):
    if not isinstance(value, dict):
        return (None, None, None)
    return tuple(
        text.strip() if isinstance(text := value.get(field), str) and text.strip() else None
        for field in _PROFILE_FIELDS
    )


def reserve(db, task, job, *, scope, repository, stamp):
    attempt = job.get("key", job["thread"])
    epoch = latest_epoch(db, task["id"]) + 1
    requested = tuple(value or "" for value in _profile(job["profile"]))
    # The runs row replaces the timer for this attempt, so budgets count it once.
    prior = db.execute(
        "DELETE FROM workspace_automatic_attempts WHERE task_id=? AND attempt_key=? RETURNING started_at",
        (task["id"], attempt),
    ).fetchone()
    db.execute(
        """INSERT INTO runs (
            id, task_id, spec_version, fencing_epoch, role, runner_type, base_commit,
            requested_provider, requested_model, requested_effort, allowed_policy_json, started_at
        ) VALUES (?, ?, ?, ?, ?, 'workspace', ?, ?, ?, ?, ?, ?)""",
        (f"workspace:{uuid4().hex}", task["id"], task["spec_version"], epoch,
         "fix" if job.get("repair_head") else "builder", job.get("repair_head") or job.get("base"),
         *requested, _json({"thread": job["thread"], "attempt": attempt,
                           "dispatch_write_scope": scope or [], "dispatch_repository": str(repository)}),
         prior["started_at"] if prior else stamp),
    )
    job["fencing_epoch"] = epoch


def latest_epoch(db, task_id):
    return db.execute(
        "SELECT coalesce(max(fencing_epoch), 0) FROM runs WHERE task_id=?", (task_id,),
    ).fetchone()[0]


def record_for(db, task, job):
    if "fencing_epoch" not in job:
        return None
    return db.execute(
        """SELECT * FROM runs WHERE task_id=? AND fencing_epoch=? AND runner_type='workspace'
           AND json_extract(allowed_policy_json, '$.thread')=?
           AND json_extract(allowed_policy_json, '$.attempt')=?""",
        (task["id"], job["fencing_epoch"], job["thread"], job.get("key", job["thread"])),
    ).fetchone()


def historical_record(db, thread, run):
    return db.execute(
        """SELECT * FROM runs WHERE runner_type='workspace' AND host_handle=?
           AND json_extract(allowed_policy_json, '$.thread')=? ORDER BY fencing_epoch DESC LIMIT 1""",
        (run, thread),
    ).fetchone()


def sync(db, record, job, stamp):
    terminal = _TERMINAL_STATE.get(job["status"])
    state = terminal or ("running" if job.get("run") else "intent_written")
    db.execute(
        """UPDATE runs SET dispatch_state=CASE WHEN ended_at IS NULL THEN ? ELSE dispatch_state END,
               ended_at=coalesce(ended_at, ?), host_handle=coalesce(host_handle, ?),
               worktree_path=coalesce(?, worktree_path), head_commit=coalesce(?, head_commit),
               summary_json=json_set(summary_json,'$.workspace_status',?, '$.phase',?)
           WHERE id=?""",
        (state, stamp if terminal else None, job.get("run"), job.get("worktree") or job.get("check_worktree"),
         job.get("head"), job["status"], job.get("phase"), record["id"]),
    )


def heartbeat(db, record, data, stamp):
    if not record or record["ended_at"] or not data.get("run"):
        return
    actual = data.get("actual_profile")
    selected = data.get("selected_profile")
    provided = _profile(actual or (data.get("profile") if selected is None else None))
    if isinstance(selected, dict) and any(_profile(selected)):
        db.execute("UPDATE runs SET summary_json=json_set(summary_json, '$.selected_profile', json(?)) WHERE id=?",
                   (_json(dict(zip(_PROFILE_FIELDS, _profile(selected), strict=True))), record["id"]))
    if actual and data.get("actual_profile_source"):
        db.execute("UPDATE runs SET summary_json=json_set(summary_json, '$.actual_profile_source', ?) WHERE id=?",
                   (data["actual_profile_source"], record["id"]))
    observed = tuple(
        value if value is not None else record[f"observed_{field}"]
        for field, value in zip(_PROFILE_FIELDS, provided)
    )
    requested = tuple(record[f"requested_{field}"] for field in _PROFILE_FIELDS)
    if any(wanted and actual and wanted != actual for wanted, actual in zip(requested, observed)):
        status = "mismatch"
    elif requested[1] and requested[1] == observed[1] and all(
        not wanted or wanted == actual for wanted, actual in zip(requested, observed)
    ):
        status = "verified"
    else:
        status = "unobservable"
    db.execute(
        """UPDATE runs SET host_handle=coalesce(host_handle, ?), dispatch_state='running',
               heartbeat_at=?, observed_provider=?, observed_model=?, observed_effort=?, observation_status=?
           WHERE id=?""",
        (data["run"], stamp, *observed, status, record["id"]),
    )


def record_execution_interval(db, record, data):
    interval = data.get("execution_interval")
    if (not record or data["status"] not in ("review", "failed", "stopped")
            or not data.get("run") or record["host_handle"] not in (None, data["run"])
            or not isinstance(interval, dict)):
        return
    try:
        start, end = (datetime.fromisoformat(interval[key]) for key in ("started_at", "ended_at"))
    except (KeyError, TypeError, ValueError):
        return
    if start.utcoffset() is None or end.utcoffset() is None or start > end:
        return
    db.execute(
        """UPDATE runs SET summary_json=json_insert(summary_json, '$.execution_interval', json(?))
           WHERE id=?""",
        (_json({"started_at": start.isoformat(), "ended_at": end.isoformat()}), record["id"]),
    )


def valid_epoch(data):
    if "fencing_epoch" not in data:
        return True
    epoch = data["fencing_epoch"]
    return type(epoch) is int and 0 < epoch <= 2**63 - 1


def stale_reason(db, task, record, data):
    if "fencing_epoch" not in data and record is None:
        return None
    current = latest_epoch(db, task["id"])
    if record is None or record["fencing_epoch"] != current or data.get("fencing_epoch", current) != current:
        return "stale_epoch"
    if record["spec_version"] != task["spec_version"]:
        return "stale_spec"
    return None


def reject(db, task_id, operation, data, reason, stamp):
    expected = latest_epoch(db, task_id) if task_id else None
    db.execute(
        """INSERT INTO workspace_run_rejections (
               task_id, operation, thread, run, attempt, received_epoch, expected_epoch, reason, rejected_at
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (task_id, operation, data["thread"], data.get("run"), data.get("attempt"),
         data.get("fencing_epoch"), expected or None, reason, stamp),
    )

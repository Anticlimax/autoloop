"""Carry previously authorized starts into the workspace queue."""

import json

from ..db.ledger import _json, _timestamp
from ..planner.replan import _digest
from .execution_mode import (
    LOCAL_RUNNER_RETIRED,
    uses_workspace,
    workspace_request,
)

TRIAGE = ("Inbox", "Backlog", "Todo")


def content_key(task):
    return _digest(task["title"], task["raw_request"], task["description"])


def _authorized_for_preparation(policy):
    if policy["start_request"].get("scope") != "project":
        return True
    from ..web_api.workspace_checks import pickup_issue

    return not pickup_issue(policy)


def migrate_authorized_queue(ledger, project_id, runtime):
    """Move eligible board starts and reject retired local authorizations."""
    from ..web_api.workspace_checks import backfill_pickup_lanes

    eligible = """
        t.project_id=? AND t.state IN ('Inbox','Backlog','Todo','Ready')
        AND json_extract(t.policy_override_json,'$.workspace_run') IS NULL
        AND json_extract(t.policy_override_json,'$.start_request.status') IN ('queued','prepared')
        AND NOT EXISTS (SELECT 1 FROM runs r WHERE r.task_id=t.id AND r.is_drill=0)
    """
    with ledger._write() as db:
        backfill_pickup_lanes(db, project_id)
        rows = db.execute(f"""SELECT t.*,p.policy_json AS project_policy FROM tasks t
                            JOIN projects p ON p.id=t.project_id WHERE {eligible}""",
                          (project_id,)).fetchall()
    updates = []
    for row in rows:
        policy = json.loads(row["policy_override_json"])
        start = policy["start_request"]
        profile = start.get("profile")
        legacy_checks = isinstance(profile, dict) and (
            profile.get("provider"), profile.get("model")
        ) == ("local", "registered-checks")
        if policy.get("sandbox_level") == "L0" or legacy_checks:
            start.update(status="unavailable", issue=LOCAL_RUNNER_RETIRED)
            updates.append((row, _json(policy)))
            continue
        if not _authorized_for_preparation(policy):
            continue
        if row["source_type"] == "panel_intake" or start.get("planned"):
            continue  # Confirmed steps are admitted by the daemon on their dependency baseline.
        if (not uses_workspace(runtime, policy, row["project_policy"])
                or start.get("content") != content_key(row)
                or not start.get("authorized_at") or not start.get("key")):
            continue
        if not isinstance(profile, dict) or not profile.get("provider") or not profile.get("model"):
            continue
        policy["workspace_run"] = workspace_request(row, project_id, start["key"], profile)
        start["status"] = "queued"
        updates.append((row, _json(policy)))
    migrated = []
    if updates:
        with ledger._write() as db:
            for row, updated in updates:
                changed = db.execute(f"""UPDATE tasks AS t SET policy_override_json=?,updated_at=?,
                    version=version+1 WHERE {eligible} AND t.id=? AND t.version=?""",
                    (updated, _timestamp(ledger._clock()), project_id, row["id"], row["version"]))
                if changed.rowcount:
                    migrated.append(row["id"])
    return migrated


def prepare_next(ledger, project_id, worktrees, available):
    """Reconcile legacy starts using the same runtime settings as workspace polling."""
    from .local import config

    path = ledger.path.parent / "native-runner.json"
    runtime = config(path) if path.exists() else {}
    return bool(migrate_authorized_queue(ledger, project_id, runtime))

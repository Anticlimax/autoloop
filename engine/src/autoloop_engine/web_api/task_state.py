"""Workflow states available to the workbench operator."""

import json

from ..models import TaskState
from ..planner.write_scope import WORKSPACE_OCCUPIED

_TRIAGE_OPTIONS = {
    TaskState.INBOX: (TaskState.INBOX, TaskState.BACKLOG, TaskState.TODO),
    TaskState.BACKLOG: (TaskState.BACKLOG, TaskState.TODO),
    TaskState.TODO: (TaskState.TODO, TaskState.BACKLOG),
}


def is_completed_linear_import(task) -> bool:
    return (
        task["state"] == TaskState.DONE
        and task["source_type"] == "linear_history"
        and task["external_source"] == "linear"
    )


def editable_states(db, task, *, with_closeout=False) -> tuple[str, ...]:
    current = TaskState(task["state"])
    if current == TaskState.WAITING_HUMAN and json.loads(task["policy_override_json"]).get("automation_hold"):
        workspace = json.loads(task["policy_override_json"]).get("workspace_run") or {}
        allowed = (current, TaskState.DONE) if with_closeout and workspace.get("status") not in WORKSPACE_OCCUPIED else (current,)
    elif current == TaskState.BLOCKED:
        workspace = json.loads(task["policy_override_json"]).get("workspace_run") or {}
        if workspace.get("status") in (*WORKSPACE_OCCUPIED, "queued"):
            return (current.value,)
        allowed = (current, TaskState.BACKLOG)
        if with_closeout:
            allowed += (TaskState.DONE,)
    elif task["archetype"] or task["source_type"] not in (None, "linear_history", "platform_proposal"):
        return (current.value,)
    else:
        allowed = _TRIAGE_OPTIONS.get(current)
    if not allowed:
        return (current.value,)
    active = db.execute(
        """SELECT 1 FROM runs WHERE task_id = ?
        AND dispatch_state IN ('intent_written', 'spawned', 'running', 'frozen_unreconciled')
        LIMIT 1""",
        (task["id"],),
    ).fetchone()
    return (current.value,) if active else tuple(state.value for state in allowed)

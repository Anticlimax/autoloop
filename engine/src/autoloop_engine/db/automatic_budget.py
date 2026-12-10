"""Measure and enforce a task's automatic execution allowance across retries."""

import json

from ..planner.replan import hold_automation
from .ledger import _timestamp


def budget_reason(db, task, policy, now, *, new_attempt=False):
    project_policy = db.execute("SELECT policy_json FROM projects WHERE id=?", (task["project_id"],)).fetchone()[0]
    settings = json.loads(project_policy).get("automatic_execution_budget")
    settings = settings if isinstance(settings, dict) else {}
    attempts = settings.get("max_attempts")
    seconds = settings.get("max_wall_seconds")
    attempts = attempts if type(attempts) is int and attempts > 0 else 2
    seconds = seconds if type(seconds) is int and seconds > 0 else 1800
    reset = policy.get("automatic_budget_reset_at")
    stamp = _timestamp(now)
    count, elapsed = _consumption(db, [task["id"]], stamp, reset)
    if round(elapsed, 3) >= seconds:
        return f"单卡累计自动运行已达 {seconds} 秒，请选择后续处理方式。"
    if new_attempt and count >= attempts:
        return f"单卡已用完 {attempts} 次自动执行尝试，请选择后续处理方式。"
    root_attempts = settings.get("max_root_attempts")
    root_seconds = settings.get("max_root_wall_seconds")
    if task["source_type"] == "panel_intake" and task["source_ref"] and (
        type(root_attempts) is int and root_attempts > 0 or type(root_seconds) is int and root_seconds > 0
    ):
        members = [row[0] for row in db.execute(
            "SELECT id FROM tasks WHERE source_type='panel_intake' AND source_ref=? AND project_id=?",
            (task["source_ref"], task["project_id"]),
        )]
        count, elapsed = _consumption(db, members, stamp, None)
        if type(root_seconds) is int and root_seconds > 0 and round(elapsed, 3) >= root_seconds:
            return f"原需求累计自动运行已达 {root_seconds} 秒，请选择后续处理方式。"
        if type(root_attempts) is int and root_attempts > 0 and new_attempt and count >= root_attempts:
            return f"原需求已用完 {root_attempts} 次自动执行尝试，请选择后续处理方式。"
    return None


def _consumption(db, task_ids, stamp, reset):
    members = json.dumps(task_ids)
    return db.execute("""
        SELECT coalesce(sum(is_attempt),0),
               coalesce(sum(max(0, (julianday(coalesce(ended_at, ?)) - julianday(started_at)) * 86400)), 0)
        FROM (
            SELECT 1 AS is_attempt, started_at, ended_at FROM workspace_automatic_attempts
            WHERE task_id IN (SELECT value FROM json_each(?))
            UNION ALL
            SELECT role IN ('builder','fix'), coalesce(started_at,ended_at), ended_at FROM runs
            WHERE task_id IN (SELECT value FROM json_each(?)) AND is_drill=0
              AND coalesce(started_at,ended_at) IS NOT NULL
              AND role IN ('builder','fix','verifier','browser_qa')
        ) WHERE ? IS NULL OR julianday(started_at) >= julianday(?)
    """, (stamp, members, members, reset, reset)).fetchone()


def trip_budget(db, task, policy, reason, now):
    hold_automation(db, task, policy, kind="budget_exceeded", reason=reason,
                    now=_timestamp(now), source=policy.get("automatic_budget_reset_at"))


def record_workspace_attempt(db, task, job, stamp):
    key = job.get("key") or job.get("thread")
    if not key:
        return
    status = job["status"]
    active = status in ("starting", "running", "waiting", "stopping", "checking")
    if status in ("starting", "running", "waiting") or (
        status == "checking" and job.get("profile", {}).get("provider") == "host"
    ):
        db.execute("INSERT OR IGNORE INTO workspace_automatic_attempts VALUES(?,?,?,NULL)",
                   (task["id"], key, stamp))
    if not active:
        db.execute("UPDATE workspace_automatic_attempts SET ended_at=? "
                   "WHERE task_id=? AND attempt_key=? AND ended_at IS NULL", (stamp, task["id"], key))

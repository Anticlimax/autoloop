"""Enforce effective project scope at each plan and revision entry."""

import json

from ..governance.rules import effective, matches_step, records
from .validator import InvalidPlan


def project_scope(db, project_id):
    history = records(db, project_id)
    if any("assets" in record for record in history):
        raise InvalidPlan("project scope memory publication requires recovery")
    return effective(history)


def check_scope_step(rules, step, *, text=(), tags=()):
    for rule in rules:
        if not (matches_step(rule, step) or rule.matches(text, tags)):
            continue
        if rule.kind == "deprecate":
            raise InvalidPlan(f"step {step.key} matches deprecated project scope")
        if rule.kind == "invariant" and rule.criterion() not in [
            item.model_dump(mode="json") for item in step.acceptance
        ]:
            raise InvalidPlan(f"step {step.key} needs its project invariant checkpoint")


def check_plan_scope(db, project_id, task_id, plan):
    rules = project_scope(db, project_id)
    task = db.execute(
        "SELECT title, raw_request, description, policy_override_json "
        "FROM tasks WHERE id = ? AND project_id = ?",
        (task_id, project_id),
    ).fetchone()
    if task is None:
        raise KeyError("project task not found")
    policy = json.loads(task["policy_override_json"])
    if policy.get("deprecated_scope") or policy.get("deferred_scope"):
        raise InvalidPlan("project scope parked this task")
    check_scope_step(
        rules,
        plan.parent,
        text=(task["title"], policy.get("execution_request") or task["raw_request"], task["description"]),
        tags=policy.get("scope_tags", ()),
    )
    for step in plan.children:
        check_scope_step(rules, step)

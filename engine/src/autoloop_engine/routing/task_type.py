"""Classify board work and rank the models T3 actually offers."""

import json
import re
from collections import Counter
from fractions import Fraction

LABELS = {
    "frontend_visual": "前端视觉",
    "backend_logic": "后端逻辑",
    "browser_verification": "浏览器验收",
    "quick_fix": "快修",
}
PREFERENCES = {
    "frontend_visual": r"opus|sonnet|gemini.*pro|astra",
    "browser_verification": r"terra",
    "quick_fix": r"haiku|flash|mini|luna",
    "backend_logic": r"codex|gpt-",
}


def classify(title, description="", policy=None):
    policy = policy or {}
    text = f"{title}\n{description}"
    if policy.get("deliverable") in ("browser", "computer") or any(
        item.get("method") in ("browser", "computer") for item in policy.get("observations", ())
    ) or re.search(r"浏览器.{0,8}(验收|回归|复验)|playwright|browser verification", title, re.I):
        return "browser_verification"
    if re.search(r"快修|小修|错别字|typo|quick.fix", title, re.I):
        return "quick_fix"
    if policy.get("focus") == "interface" or re.search(
        r"视觉|前端|布局|样式|组件|frontend|\.tsx\b|\.css\b", text, re.I
    ):
        return "frontend_visual"
    return "backend_logic"


def task_type(row, policy):
    return classify(
        row["title"], row["raw_request"] or row["description"], policy
    )


def route_history(db, project_id):
    history = Counter()
    for row in db.execute(
        """SELECT title,raw_request,description,policy_override_json FROM tasks
           WHERE project_id=? AND json_type(policy_override_json,'$.workspace_run')='object'""",
        (project_id,),
    ):
        policy = json.loads(row["policy_override_json"])
        for attempt in (*policy.get("execution_history", ()), policy["workspace_run"]):
            profile = attempt.get("profile", {})
            status = attempt.get("status")
            if attempt.get("run") and status in ("done", "failed"):
                identity = tuple(profile.get(field, "") for field in ("provider", "model", "effort"))
                kind = attempt.get("task_type") or policy.get("task_type") or task_type(row, policy)
                history[kind, identity, status] += 1
    return history


def rank(pin, kind, history, capabilities, bias):
    identity = (pin.provider, pin.model, pin.effort)
    passed = history[kind, identity, "done"]
    total = passed + history[kind, identity, "failed"]
    preferred = next((label for label, pattern in PREFERENCES.items() if re.search(pattern, pin.model, re.I)), None)
    fit = kind in capabilities or kind == preferred
    # Two neutral prior observations keep a single result from dominating the ranking.
    return fit, Fraction(passed + 1, total + 2), bias, passed, total

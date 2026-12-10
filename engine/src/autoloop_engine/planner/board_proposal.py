"""Shared input protocol for proposing changes to an existing project board."""

import re

MAX_ACTIONS = 200
PROPOSAL_KEY = r"[A-Za-z0-9_-]{1,100}"
ACTION_ALIASES = {
    "add": "add_edge",
    "add_dep": "add_edge",
    "remove": "remove_edge",
    "remove_dep": "remove_edge",
    "archive": "archive_task",
    "reopen": "reopen_task",
}


def validate_board_proposal(body):
    if (not isinstance(body, dict)
            or not {"key", "project", "revision", "actions"} <= body.keys()
                <= {"key", "project", "revision", "actions", "report"}
            or any(not isinstance(body[field], str) or not re.fullmatch(PROPOSAL_KEY, body[field])
                   for field in ("project", "key", "revision"))
            or not isinstance(body.get("report", ""), str)
            or len(body.get("report", "")) > 16000
            or not isinstance(body["actions"], list) or len(body["actions"]) > MAX_ACTIONS
            or any(not isinstance(action, dict) for action in body["actions"])):
        raise ValueError("invalid board proposal")


def normalize_action(item):
    action = dict(item) if isinstance(item, dict) else {}
    if "op" not in action and isinstance(action.get("action"), str):
        action["op"] = action.pop("action")
    op = action.get("op")
    if isinstance(op, str) and op in ACTION_ALIASES:
        action["op"] = ACTION_ALIASES[op]
        if op == "remove":
            action.setdefault("reason", "移除已不需要的前置关系")
    action.pop("applicable", None)
    action.pop("blocked_reason", None)
    return action

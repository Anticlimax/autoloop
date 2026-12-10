"""Literal write paths and shared reservations for task admission."""

import json
import re

from ..review_policy._scope import out_of_scope
from .delivery_contract import intent_for
from .validator import scopes_overlap

WORKSPACE_OCCUPIED = ("starting", "running", "waiting", "stopping", "checking")
NATIVE_OCCUPIED = ("intent_written", "spawned", "running", "frozen_unreconciled")


def write_paths(value):
    if not isinstance(value, list) or any(not isinstance(path, str) for path in value):
        raise ValueError("修改范围须为仓库相对路径列表")
    out_of_scope((), value)
    return list(dict.fromkeys(value))


def described_write_scope(description):
    """Accept an explicit list in chat clients that only send a description."""
    match = re.search(r"^(?:修改范围|写入范围|write_scope)[：:] *(.+)$",
                      description, re.MULTILINE)
    if match is None:
        return []
    value = match[1].strip()
    quoted = re.findall(r"`([^`]+)`", value)
    if quoted and not re.search(r"[^、,，\s]", re.sub(r"`[^`]+`", "", value)):
        return write_paths(quoted)
    paths = re.split(r"[、,， ]+", value)
    if all(re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in paths):
        return write_paths(paths)
    return []


def task_write_scope(task, policy):
    """None means an unknown writer, while an empty tuple means read-only."""
    paths = tuple(json.loads(task["write_scope_json"]))
    if paths:
        return paths
    if resolution := policy.get("workspace_run", {}).get("conflict_resolution"):
        return tuple(resolution["write_paths"])
    if task["execution_mode"] == "import":
        return tuple(policy.get("builder_sources", ())) or None
    # Use the effective intent so legacy code implementation cards reserve writes.
    intent = intent_for(task, policy)
    if (task["source_type"] == "graph_analysis"
            or intent == "verify"
            or task["execution_mode"] == "regression"
            or policy.get("deliverable") in ("text", "computer", "readback")
            or (policy.get("deliverable") == "browser" and intent != "change_behavior")
            or task["source_type"] == "panel_intake" and policy.get("plan_step")):
        return ()
    return None


def wait_for_scope(group, scope, reservations):
    for other_group, other_scope in reservations:
        if group and group == other_group:
            return "serial_group"
        if scope == () or other_scope == ():
            continue
        if scope is None:
            return "write_scope"
        if other_scope is None:
            return "other_write_scope"
        if scopes_overlap(scope, other_scope):
            return "scope_overlap"
    return None

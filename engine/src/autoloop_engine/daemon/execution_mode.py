"""Use the project’s registered checks for deterministic board tasks."""

import json
from hashlib import sha256

from ..db.ledger import _json
from ..planner.validator import scopes_overlap

LOCAL_RUNNER_RETIRED = "旧本机运行器已下线，无法启动 L0 沙箱任务。请按工作区会话的权限要求重新确认任务。"
WORKSPACE_UNAVAILABLE = "当前环境还没有连接工作台会话执行器，无法启动任务。"

def registered_checks(project_policy):
    return tuple(
        (tuple(check["paths"]), tuple(check["argv"]))
        for check in json.loads(project_policy).get("panel_checks", ())
    )


def regression_commands(project_policy, paths=()):
    checks = registered_checks(project_policy)
    return tuple(
        dict.fromkeys(
            argv for scope, argv in checks if not paths or scopes_overlap(paths, scope)
        )
    )


def workspace_start_issue(runtime, policy):
    if policy.get("sandbox_level") == "L0":
        return LOCAL_RUNNER_RETIRED
    if not runtime.get("workspace_sessions"):
        return WORKSPACE_UNAVAILABLE
    return None


def uses_workspace(runtime, policy, project_policy):
    return workspace_start_issue(runtime, policy) is None


def dispatch_paused(project_policy, task_policy):
    pause = json.loads(project_policy).get("dispatch_paused")
    start = task_policy.get("start_request", {})
    return bool(pause and (start.get("scope") != "task" or start.get("pause_override") != pause))


def workspace_request(task, project, key, profile):
    identity = _json([project, task["id"], task["spec_version"], key])
    return {
        "thread": sha256(identity.encode()).hexdigest(),
        "status": "queued",
        "profile": profile,
        "key": key,
    }

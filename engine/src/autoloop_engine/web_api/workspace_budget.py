"""Diagnose elapsed delivery time from the bound workspace attempt."""

from datetime import datetime

from ..db.ledger import _timestamp
from ..planner.delivery_contract import DELIVERY_BUDGET_SECONDS, original_submission
from .recovery import recovery_action

TAIL_SECONDS = 8 * 60

_PHASES = {"queued": "queue", "waiting": "external", "model": "model", "tool": "tool"}
_STAGES = {
    "queue": ("任务正在排队", "按现有队列等待调度"),
    "model": ("T3 模型正在生成输出", "继续原会话"),
    "tool": ("T3 工具调用尚未结束", "等待原工具回执并继续原会话"),
    "external": ("T3 会话正在等待外部输入", "等待原会话的输入或授权"),
    "unknown": ("当前等待阶段未知", "继续核对原会话和运行回执"),
}
_ACTIONS = {
    "environment": "等待原验收环境恢复，沿用现有复验入口",
    "repair": "按原断言修正未通过项",
    "integration": "通过现有入口复验集成结果",
    "plan": "按原失败回执修订计划",
    "evidence": "补齐原场景的缺失证据",
    "report": "查看原验证报告",
    "resume": "从原任务的恢复入口继续",
}


def budget_tail(db, task, policy, now, *, submitted=None):
    saved = policy.get("budget_tail")
    job = policy.get("workspace_run") or {}
    status = job.get("status")
    first = policy.get("first_delivery") or {}
    if (status not in ("queued", "starting", "running", "waiting", "stopping", "failed", "stopped")
            or task["state"] == "Done" or job.get("pending_delivery") or job.get("repair_head")
            or (job.get("head") and job["head"] != job.get("base"))
            or (first.get("head") and first["head"] != job.get("base"))):
        return saved
    start = submitted or original_submission(db, task, policy)
    try:
        elapsed = (now - datetime.fromisoformat(start)).total_seconds() if start else 0
    except (TypeError, ValueError):
        return saved
    if elapsed < TAIL_SECONDS:
        return saved

    if status in ("failed", "stopped"):
        stage = status
        action = job.get("next_action") or recovery_action(task, policy, job)
        label = "执行已失败" if status == "failed" else "执行已停止"
        next_step = _ACTIONS.get(action, "查看原执行回执")
    else:
        # Lifecycle status takes precedence when the run has not started or is waiting for input.
        phase = status if status in ("queued", "waiting") else job.get("phase")
        stage = _PHASES.get(phase, "unknown") if isinstance(phase, str) else "unknown"
        label, next_step = _STAGES[stage]
        if status == "stopping":
            next_step = "等待原运行的停止回执"

    over_budget = elapsed > DELIVERY_BUDGET_SECONDS
    prefix = "已超过十分钟" if over_budget else "已进入交付预算尾段"
    current = {
        "stage": stage,
        "message": f"{prefix}，尚无候选。{label}。",
        "action": next_step,
        "over_budget": over_budget,
    }
    if status in ("failed", "stopped") and job.get("reason"):
        current["reason"] = job["reason"]
    if saved and saved == {**current, "observed_at": saved.get("observed_at")}:
        return saved
    return {**current, "observed_at": _timestamp(now)}

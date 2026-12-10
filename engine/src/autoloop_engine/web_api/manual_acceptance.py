"""A human confirms only the exact workspace candidate and original criteria."""

import json
from contextlib import closing

from ..daemon.inbox import DecisionInbox
from ..db.ledger import ApprovalDenied, InvalidTransition, VersionConflict, _timestamp
from ..models import ActionKind, ApprovalScope, GateType
from ..planner.replan import _digest


def human_gate(ledger, task, job, head, contract, criteria):
    scope = {"workspace_manual_acceptance": True, "run": job.get("run"),
             "criteria": contract["criteria"]}
    key = _digest(task["id"], task["spec_version"], head, contract, scope)
    stamp = _timestamp(ledger._clock())
    with closing(ledger._connect()) as db:
        grant = db.execute(
            """SELECT a.id FROM approvals a JOIN decision_gates g ON g.id=a.gate_id
               WHERE g.id=? AND g.status='approved' AND a.consumed_at IS NULL
                 AND a.created_at<=? AND a.expires_at>?
               ORDER BY a.created_at DESC LIMIT 1""",
            (key, stamp, stamp),
        ).fetchone()
    if grant:
        return None
    lines = [f"{item['id']} · {item.get('target', '')} · {item['expected']}"
             for item in criteria if item["id"] in contract["criteria"]]
    return {
        "status": "review",
        "reason": "等待项目指定验收人确认：" + "、".join(contract["criteria"]),
        "manual_acceptance_gate": {
            "id": key, "owner": contract["approver"], "scope": scope,
            "assertions": lines, "candidate": head,
        },
    }


def open_pending_gate(ledger, task_id):
    with closing(ledger._connect()) as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not task or task["state"] != "InReview":
        return
    job = json.loads(task["policy_override_json"]).get("workspace_run", {})
    gate = job.get("manual_acceptance_gate")
    if job.get("status") != "review" or not gate or gate["candidate"] != job.get("head"):
        return
    try:
        DecisionInbox(ledger).open(
            gate["id"], GateType.ACCEPTANCE,
            ApprovalScope(gate["owner"], task["project_id"], task["id"], task["spec_version"],
                          ActionKind.APPROVE_ACCEPTANCE_CLOSE, "workspace-candidate",
                          gate["candidate"], gate["scope"]),
            expected_version=task["version"], headline="确认原卡人工验收项",
            reason="\n".join(gate["assertions"]),
            resume="同一候选继续执行宿主检查，通过后再合并发布。",
            business_context="核对当前候选的人工验收项",
            why_you_now="你是项目登记的验收人。",
            options_and_default={"A": "确认原卡人工验收项通过", "B": "打回当前候选", "default": "B"},
            why_not_automated="项目为本规格明确登记了人工验收项。",
        )
    except (ApprovalDenied, InvalidTransition, VersionConflict):
        # A concurrent decision, revision, or closed dependency owns the next step.
        return

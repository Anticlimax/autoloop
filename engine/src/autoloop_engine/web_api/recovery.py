"""Choose a recovery action from recorded facts, once per eligible failure."""

import json

from ..planner.delivery_contract import docs_only, intent_for


def recovery_action(row, policy, job):
    status = job.get("status")
    if status not in ("review", "failed", "stopped"):
        return None
    if status == "stopped":
        return "integration" if job.get("conflict_resolution") else "resume"
    kind = job.get("failure_kind")
    if kind == "harness_failure":
        return "environment" if job.get("harness_code") == "dependency_service_unavailable" else "manual_closeout"
    if kind == "plan":
        return "plan"
    if kind == "write_scope":
        return "plan"
    if kind == "business":
        if intent_for(row, policy) == "verify":
            return "report"
        if job.get("repair_limit") or policy.get("repair_attempt"):
            return "technical_followup"
        paths = json.loads(row["write_scope_json"])
        if docs_only(paths) or job.get("conflict_resolution"):
            return "plan"
        return "repair"
    if kind == "environment":
        return "environment"
    if kind == "integration" or job.get("conflict_resolution"):
        return "integration"
    if kind == "evidence":
        return "evidence"
    if not job.get("delivery_checked_at") and status == "failed":
        return "resume"
    return None


def already_repaired(db, row, policy):
    if policy.get("repair_attempt"):
        return True
    return bool(row["source_type"] == "panel_intake" and row["source_ref"] and db.execute(
        """SELECT 1 FROM tasks WHERE project_id=? AND source_ref=?
           AND source_type IS NOT 'panel_correction'
           AND json_extract(policy_override_json,'$.repair_attempt') IS NOT NULL LIMIT 1""",
        (row["project_id"], row["source_ref"]),
    ).fetchone())


def recovery_analysis_id(row):
    from ..planner.replan import _digest

    return _digest("task-recovery", row["id"], row["spec_version"])


def queue_diagnosis(ledger, db, row, policy, job, *, review_conflicts=None):
    """Plan once per specification from an authorized job or an attested native review."""
    from ..daemon.execution_mode import workspace_request
    from ..db.ledger import _json, _timestamp
    from ..planner.replan import allow_derivation

    task_id = recovery_analysis_id(row)
    if policy.get("recovery_analysis") == task_id:
        return
    if review_conflicts is None and not policy.get("start_request"):
        return
    if not job.get("profile", {}).get("provider"):
        return
    if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        return
    if not allow_derivation(db, row, now=_timestamp(ledger._clock()), policy=policy):
        return
    analysis = workspace_request({"id": task_id, "spec_version": 1}, row["project_id"], task_id, job["profile"])
    if job.get("fallback"):
        analysis["fallback"] = job["fallback"]
    title = "恢复方案 · " + row["title"]
    receipt = {
        "task": row["title"], "goal": row["raw_request"] or row["description"] or row["title"],
        "scope": json.loads(row["write_scope_json"]), "acceptance": json.loads(row["acceptance_criteria_json"]),
        "reason": job.get("reason"), "candidate": job.get("head"), "outcome": job.get("outcome"),
        "verification_profile": policy.get("verification_profile"),
        "repair_used": already_repaired(db, row, policy),
    }
    if review_conflicts is not None:
        receipt.update(task_id=row["id"], spec_version=row["spec_version"],
                       review_conflicts=review_conflicts, repair_used=len(review_conflicts) > 1)
    request = (
        "只分析原任务下一步。阅读项目代码、原卡和以下失败回执。"
        "回复先用两三句大白话说清卡在什么业务问题、建议下一步怎么做，以及是否需要用户拍板；"
        "再简要说明原目标、实际缺口、最小可行改动、受影响的验收和下一步责任；"
        "文件路径、提交号和报错原文统一放最后，不写排查弯路。"
        "已经补正过的任务，分析交付后保留失败和候选。只有确实需要改变原授权或业务口径才列出用户决策。"
        "只读项目。不要发起新的执行、应用计划、改变验收、修改卡片或提交文件。\n"
        + _json(receipt)
    )
    db.execute(
        """INSERT OR IGNORE INTO tasks(id,project_id,title,raw_request,client_scope,source_type,source_ref,
                                       state,updated_at,policy_override_json,origin_task_id,recursion_depth)
           VALUES(?,?,?,?,?,'graph_analysis',?,'Ready',?,?,?,1)""",
        (task_id, row["project_id"], title, request, row["client_scope"], row["id"],
         _timestamp(ledger._clock()), _json({"deliverable": "text", "workspace_run": analysis}), row["id"]),
    )
    policy["recovery_analysis"] = task_id


def link_failed_scenarios(ledger, db, row, policy, result, *, checked_at):
    """Keep a completed verification report and its unresolved behavior connected."""
    from ..db.ledger import _json, _timestamp
    from ..planner.replan import _digest, allow_derivation

    outcome = result.get("outcome") or {}
    failures = [item for item in outcome.get("scenarios", []) if item.get("status") == "failed"]
    if result.get("status") != "done" or intent_for(row, policy) != "verify" or not failures:
        return
    task_id = _digest("verification-defect", row["id"], row["spec_version"])
    if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        return
    if not allow_derivation(db, row, now=_timestamp(ledger._clock()), policy=policy):
        return
    title = "修复「" + row["title"] + "」未达标场景"
    report = (f"由原验证报告确认的未达标场景：{', '.join(item['id'] for item in failures)}。\n"
              f"目标环境：{policy.get('target_environment') or outcome['profile']}。\n"
              + "\n".join(f"{item['id']} 实测：{item.get('actual', '')}" for item in failures)
              + f"\n原始目标与预期：\n{row['raw_request'] or row['description']}")
    settings = {
        "intent": "change_behavior",
        "verification_profile": outcome["profile"],
        "target_environment": policy.get("target_environment", ""),
        "failure_scenarios": [item["id"] for item in failures],
        "verification_origin": {
            "checked_at": checked_at, "evidence": result.get("evidence"),
            "tree": result.get("reviewed_tree"), "profile_key": result.get("profile_key"),
        },
        "dependency_reasons": {row["id"]: "复用原场景的宿主验收报告及候选证据"},
    }
    db.execute(
        """INSERT OR IGNORE INTO tasks(id,project_id,title,raw_request,description,client_scope,source_type,source_ref,
                                       state,updated_at,policy_override_json,origin_task_id,recursion_depth)
           VALUES(?,?,?,?,?,?,'verification_defect',?,'Backlog',?,?,?,1)""",
        (task_id, row["project_id"], title, report, report, row["client_scope"], row["id"],
         _timestamp(ledger._clock()), _json(settings), row["id"]),
    )
    db.execute("INSERT OR IGNORE INTO task_dependencies VALUES(?,?,'related')", (task_id, row["id"]))

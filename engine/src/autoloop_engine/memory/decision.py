"""Explain the exact stored project rule and its approval choices."""

import json
import re
from collections import Counter

from .policy import CORRECTION_CARD, FOCUS_CARD, REOPENED_CARD, REVIEW_CARD

_RULE_CONTEXT = {
    FOCUS_CARD: ("按受影响的行为安排复验", "安排验收或返工复验的任务"),
    REVIEW_CARD: ("按原业务要求复验", "业务验收失败后返工的任务"),
    CORRECTION_CARD: ("接手时沿用已确认的任务要求", "交接或按新要求返工的任务"),
    REOPENED_CARD: ("补正时复验原交付", "已交付后需要补正的任务"),
}
_FOCUS_TEXT = (
    "Use the original user acceptance criteria. Run checks tied to changed behavior. "
    "Reuse a passing receipt when the tree and environment match."
)
_SOURCE_EVENTS = {
    "independent_review_rejection": "验收驳回",
    "human_correction": "人工确认任务纠偏",
    "done_reopened": "交付后补正",
    "slow_test": "验收耗时较长",
}


def project_rule_proposal(db, project_id, client_scope, proposal_id):
    row = db.execute(
        """SELECT diff_json FROM evolution_proposals WHERE id = ? AND project_id = ?
           AND kind = 'project_guidance'
           AND json_extract(diff_json, '$.client_scope') = ?
           AND json_extract(diff_json, '$.path') = 'SOUL.md'""",
        (proposal_id, project_id, client_scope),
    ).fetchone()
    return json.loads(row["diff_json"]) if row else None


def rule_source_tasks(db, project_id, client_scope, patch):
    return db.execute(
        """SELECT DISTINCT t.id, t.title, t.state, t.source_type, t.external_source,
                  t.policy_override_json, p.slug,
                  COALESCE(json_extract(t.policy_override_json, '$.task_number'),
                           json_extract(t.policy_override_json, '$.linear_migration.task_number')) AS number
           FROM json_each(?, '$.sources') source
           JOIN tasks t ON t.id = json_extract(source.value, '$.task_id')
           JOIN projects p ON p.id = t.project_id
           WHERE t.project_id = ? AND t.client_scope = ?
             AND json_extract(t.policy_override_json, '$.inbox.tracking_only') IS NOT 1
           ORDER BY number, t.id""",
        (json.dumps(patch), project_id, client_scope),
    ).fetchall()


def rule_decision(patch, source_tasks, operation):
    change = patch.get("change", {})
    review = patch.get("reflection") or {}
    reflected = review.get("kind") == "guidance"
    topic, applies = _RULE_CONTEXT.get(
        change.get("card_id"), ("更新项目约定", "读取项目约定的任务")
    )
    entry_tag = f" <!-- guidance:{change.get('card_id')} -->" if reflected else ""
    if reflected:
        topic = review["title"]
    edits = {
        marker: [
            line[1:].strip().removeprefix("- ").removesuffix(entry_tag) for line in patch.get("diff", [])
            if line.startswith(marker) and not line.startswith(marker * 3)
            and line[1:].strip() and not line[1:].lstrip().startswith(("#", "<!--"))
        ]
        for marker in ("+", "-")
    }
    if operation == "rollback":
        edits["+"], edits["-"] = edits["-"], edits["+"]
    for marker, lines in edits.items():
        edits[marker] = [
            "按原验收要求复验受影响的行为，受验树与环境相同时沿用通过回执。"
            if line == _FOCUS_TEXT else line for line in lines
        ]
    rule = " ".join(edits["+"])
    removed = " ".join(edits["-"])
    if removed:
        rule = " ".join(filter(None, (f"移除规则「{removed}」。", rule)))
    rule = rule or "按项目记忆中展示的原文更新项目规则。"

    numbers = [
        match[1] for row in source_tasks
        if (match := re.fullmatch(r"[A-Z][A-Z0-9]+-(\d+)", row["number"] or ""))
    ]
    sources = Counter(
        _SOURCE_EVENTS.get(source.get("kind"), "类型未确认的事件")
        for source in patch.get("sources", [])
    )
    counts = "、".join(f"{count} 次{label}" for label, count in sources.items())
    context = "关联任务" if source_tasks else "来源记录"
    if numbers:
        context = f"任务 {'、'.join(numbers)}"
        if len(numbers) != len(source_tasks):
            context += "及其他关联任务"
    reason = f"{context}共记录了 {counts}。" if counts else "这条提案没有可核对的来源记录。"
    if reflected:
        reason += review["root_cause"]
    elif "验收驳回" in sources:
        reason += "记录未说明驳回是由业务结果、验收入口还是控件定位导致。"
    if len(rule) > 40:
        reason += rule
    applies = f"适用范围为本项目后续{applies}。"
    if operation == "rollback":
        title = f"恢复改动前的项目规则：{topic}"
        approve, decline = "恢复此前规则", "保留当前规则"
        effects = "「恢复此前规则」会撤回 SOUL.md 中的这条改动。「保留当前规则」会关闭本次确认并保留当前内容。"
        recommendation = "建议保留当前规则，直到确认后续任务需要恢复此前约定。"
    else:
        title = f"拟写入项目规则：{topic}"
        approve, decline = "写入项目规则", "沿用现有规则"
        if removed and not edits["+"]:
            title = f"拟移除项目规则：{topic}"
            approve = "移除这条规则"
        effects = f"「{approve}」会按原文更新 SOUL.md。「沿用现有规则」会关闭本次提案并保留当前约定。"
        recommendation = (
            "请确认来源和适用范围后决定是否采纳。" if reflected
            else "建议沿用现有规则，现有来源不足以说明后续任务需要统一改用这条规则。"
        )
    return {
        "title": title,
        "business_context": rule,
        "why_you_now": reason + applies + effects + recommendation
        + "原文见「记忆与演习」，来源可在项目内打开本提案的任务关系。",
        "options_and_default": {"A": approve, "B": decline, "default": "B"},
    }

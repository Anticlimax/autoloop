"""Read consistent ledger snapshots and project them into business fields."""

import json
import re
from collections import Counter
from contextlib import closing, nullcontext
from datetime import datetime
from hashlib import sha256
from math import ceil

from ..daemon.api import scan_input
from ..daemon.inbox import SHANGHAI, DecisionInbox
from ..db.ledger import Ledger
from ..db.task_notes import safe_context
from ..human_brief import display_brief, stored_brief
from ..inbox.anti_noise import WaitingState
from ..memory.decision import project_rule_proposal, rule_source_tasks
from ..models import ActionKind, GateType, TaskState
from ..planner.delivery_contract import (
    DELIVERY_BUDGET_SECONDS,
    LATEST_PANEL_REQUEST,
    PANEL_DELIVERY_MEMBER,
    chat_delivery_cohort,
    current_wait,
    original_submission,
    outstanding,
)
from ..planner.replan import _digest
from ..planner.target_availability import PENDING_LABEL, delivered_at, task_availability
from ..release.drain import WAIT_REASON, active_drain
from ..sandbox.scanner import PlaintextSecretError, SecretScanner
from ..ux_gate.contract import DeliverableType, UxContract
from ..ux_gate.scanner import RenderedView, ScanConfig, scan_main_views
from ..workspace_runs.service import analysis_report
from .activity import EVENT_ROWS, read_page
from .task_state import editable_states, is_completed_linear_import
from .workspace_budget import budget_tail

_WAIT_LABELS = {
    "approval_required": "等待所需授权",
    "credentials_missing": "所选执行服务需要确认登录",
    "live_readback_host_required": "真实回执需要从工作台宿主验收",
    "environment_unavailable": "等待执行服务恢复",
    "missing_write_scope": "需补充修改范围",
    "missing_write_scope_on_blocker": "等待其他任务释放工作区",
    "plan_incomplete": "等待可执行的验收条件",
    "waiting_start": "任务已重开，等待手动启动",
    "prereq_missing": "等待前置任务或文件",
    "rate_limited": "执行服务暂时限流",
    "dispatch_paused": "项目已暂停领单",
    "repository_capacity": "等待可用执行名额",
    "stale_worktree_lock": "等待工作区可以安全接手",
    "write_scope_conflict": "等待同一部分的修改完成",
    "serial_group": "等待同一计划的前一项工作释放",
}

_COHORT_WAIT_LABELS = {
    "availability": "原需求还有子任务等待发布或目标回读。",
    "queued": "原需求还有子任务正在排队。",
    "starting": "原需求还有子任务正在启动。",
    "running": "原需求还有子任务正在执行。",
    "waiting": "原需求还有子任务等待输入或授权。",
    "stopping": "原需求还有子任务等待停止回执。",
    "checking": "原需求还有子任务正在验收。",
    "review": "原需求还有子任务待验收。",
    "merging": "原需求还有子任务正在集成。",
    "failed": "原需求还有子任务执行失败。",
    "stopped": "原需求还有子任务已停止。",
    "environment": "原需求还有子任务等待验收环境恢复。",
    "plan": "原需求还有子任务需要修订计划。",
    "evidence": "原需求还有子任务需要补齐验收证据。",
    "report": "原需求还有子任务需要查看验证报告。",
    "integration": "原需求还有子任务需要复验集成结果。",
    "repair": "原需求还有子任务需要修正未通过项。",
    "resume": "原需求还有子任务需要恢复执行。",
    "unconfirmed": "原需求仍在等待，当前原因尚未确认。",
}

_CONTRACT = UxContract(deliverable_type=DeliverableType.USER_FACING_UI)
_SCAN = ScanConfig(
    extra_blacklist=(
        "fencing_epoch",
        "write_scope_json",
        "rowid",
        "decision_gates",
        "delivery_receipts",
        "policy_override_json",
        "scope_json",
        "sqlite3.OperationalError",
        "no such table:",
    ),
)
_PLACEHOLDERS = {value.casefold() for value in _SCAN.placeholder_values}
_PUBLIC_KEY = re.compile(r"[a-zA-Z0-9_-]{1,100}\Z")
_INTERNAL_ID = re.compile(
    r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I
)
_LINEAR_URL = re.compile(
    r"(https://linear\.app/[a-zA-Z0-9_-]+/issue/([A-Z][A-Z0-9]*-[1-9][0-9]*))(?:/[^?#]*)?\Z"
)
_TASK_NUMBER = re.compile(r"[A-Z][A-Z0-9]{1,19}-[0-9]{3,8}\Z")

_COLUMNS = {
    "waiting_human": "待人工确认",
    "in_progress": "进行中",
    "in_review": "待复验",
    "ready": "待推进",
    "done": "已完成",
}
_STATES = {
    TaskState.WAITING_HUMAN: ("waiting_human", "待人工确认"),
    TaskState.IN_PROGRESS: ("in_progress", "进行中"),
    TaskState.IN_REVIEW: ("in_review", "待复验"),
    TaskState.MERGING: ("in_review", "正在合并"),
    TaskState.READY: ("ready", "可以开始"),
    TaskState.TODO: ("ready", "待安排"),
    TaskState.INBOX: ("ready", "待整理"),
    TaskState.BACKLOG: ("ready", "待排期"),
    TaskState.BLOCKED: ("ready", "遇到阻碍"),
    TaskState.DONE: ("done", "已完成"),
    TaskState.CANCELLED: (None, "已归档"),
}
_PRIORITIES = {1: "紧急", 2: "高", 3: "普通", 4: "低"}
_ACTIVITY_TEXT = {
    "queued": ("任务已入队", "工作台已收到启动请求"),
    "resumed": ("任务请求恢复", "工作台已收到恢复请求"),
    "needs_input": ("任务缺启动条件", "打开任务卡查看所缺材料"),
    "claimed": ("已领取任务", "执行席位已预留"),
    "started": ("已启动执行", "已确认执行进程启动"),
    "running": ("正在执行", "已收到执行进程的活动回执"),
    "result": ("已收到执行结果", "本次执行已成功返回结果"),
    "failed": ("执行失败", "本次执行未能成功结束"),
    "review_pending": ("等待复验", "任务已进入复验阶段"),
    "merging": ("正在合并", "任务已进入合并阶段"),
    "merged": ("合并完成", "本次结果已合入"),
    "merge_failed": ("合并未完成", "本次合并未能合入结果"),
    "completed": ("任务已完成", "任务已进入完成状态"),
    "delivery_reopened": ("原交付重新打开", "原需求新增了回归断言，首轮交付记为未通过"),
    "waiting_human": ("等待人工确认", "任务需要负责人确认后继续"),
}
_APPROVE_LABELS = {
    GateType.PLAN: "批准当前计划",
    GateType.DECISION: "批准当前方案",
    GateType.ACCEPTANCE: "确认验收通过",
    GateType.RELEASE: "批准本次发布",
    GateType.PREVIEW: "批准本次预览",
}


def business_text(value: object, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    try:
        scan_input(value)
    except (PlaintextSecretError, UnicodeError):
        return fallback
    clean = " ".join(value.split())
    if (
        not clean
        or not clean.isprintable()
        or clean.casefold() in _PLACEHOLDERS
        or scan_main_views(
            _CONTRACT, (RenderedView(location="web", texts=(value, clean)),), _SCAN
        )
    ):
        return fallback
    return clean


def prerequisite_issue(db, task_id, *, target_only=False):
    blockers = db.execute(f"""
        SELECT b.title, b.task_number, b.waiting_for_target, b.availability_target, b.decision
        FROM ({outstanding(alias=None)}) b
        WHERE NOT ? OR b.waiting_for_target ORDER BY b.waiting_for_target DESC, b.rowid LIMIT 4
    """, (task_id, target_only)).fetchall()
    if not blockers:
        return None
    labels = []
    for row in blockers:
        label = business_text(row["task_number"] or row["title"], "前置任务")
        if row["waiting_for_target"]:
            target = json.loads(row["availability_target"])
            entrypoint = business_text(target["entrypoint"], "已声明入口")
            environment = business_text(target["environment"], "已声明环境")
            label += f"（等待 {environment} 的 {entrypoint} 可用）"
        elif row["decision"] == "behavior_unverified":
            label += "（业务验证尚未通过）"
        labels.append(label)
    return "等待前置任务：" + "、".join(labels)


def public_key(value: str) -> str:
    if (
        _PUBLIC_KEY.fullmatch(value)
        and not _INTERNAL_ID.fullmatch(value)
        and not value.startswith("ref-")
        and business_text(value, "") == value
    ):
        return value
    return "ref-" + sha256(value.encode()).hexdigest()


def _time(value: str | None) -> datetime | None:
    if value is not None:
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.utcoffset() is not None:
            return parsed.astimezone(SHANGHAI)
    return None


def _updated_label(value: str | None) -> str:
    updated = _time(value)
    return updated.strftime("%Y-%m-%d %H:%M") if updated else "时间未知"


def _project(row) -> dict:
    return {
        "slug": public_key(row["slug"]),
        "name": business_text(row["name"], "项目名称待补充"),
    }


def _title(row, field: str) -> str:
    return business_text(row[field], "任务名称待补充")


def _display_correction(task, policy=None):
    if not is_completed_linear_import(task):
        return {}
    if policy is None:
        policy = json.loads(task["policy_override_json"])
    return policy.get("display_correction", {})


def task_display_title(task, policy=None) -> str:
    title = _display_correction(task, policy).get("title", task["title"])
    return business_text(title, "任务名称待补充")


def _queue_label(db, task):
    policy = json.loads(task["policy_override_json"])
    job = policy.get("workspace_run", {})
    if task["state"] == "Done":
        return None
    queued = job.get("status") == "queued" or task["start_status"] == "queued"
    if (queued or task["state"] == TaskState.TODO) and prerequisite_issue(db, task["id"]):
        return "等待前置任务"
    if queued:
        if job.get("conflict_resolution"):
            return "等待接续合并冲突"
        if job.get("queue_wait") == "model_capacity":
            return job.get("routing_receipt", {}).get("reason")
        return {
            "paused": "项目已暂停领单",
            "project_slots": "等待项目执行名额",
            "scope_overlap": "等待相同修改范围释放",
            "serial_group": "等待同一计划的前一项工作释放",
            "write_scope": "需补充修改范围，等待在途修改完成",
            "other_write_scope": "等待在途任务明确修改范围",
        }.get(job.get("queue_wait"))
    if job.get("failure_kind") == "write_scope":
        return "需补充修改范围"
    if job.get("integration_conflict") or job.get("conflict_resolution"):
        return "正在接续合并冲突" if job.get("status") in (
            "starting", "running", "checking"
        ) else "合并冲突待处理"
    return None


def _task_card(task, awaiting_reply, *, pending_availability=False, queue_label=None) -> dict:
    _, label = _STATES[task["state"]]
    if pending_availability:
        label = PENDING_LABEL
    if task["state"] == TaskState.WAITING_HUMAN and task["id"] not in awaiting_reply:
        label = {
            "approved": "已批准，待执行",
            "awaiting_execution": "已批准，待执行",
            "rejected": "已暂缓，待重新确认",
        }.get(task["gate_status"], label)
    start_status = task["start_status"]
    if task["state"] in {"Inbox", "Backlog", "Todo"}:
        label = {"queued": "待 Agent 领取", "needs_input": "待补充执行条件"}.get(start_status, label)
    key = public_key(task["id"])
    linear = _linear_reference(task)
    number = task["task_number"]
    return {
        "task_key": key,
        "title": task_display_title(task),
        "status_label": queue_label or label,
        "priority": _PRIORITIES[task["priority"]],
        "updated_label": _updated_label(task["updated_at"]),
        **({"linear_identifier": linear["identifier"]} if linear else {}),
        **({"task_number": number} if isinstance(number, str) and _TASK_NUMBER.fullmatch(number) else {}),
    }


def _linear_reference(task) -> dict | None:
    if task["external_source"] != "linear":
        return None
    if not task["external_url"] and re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", task["external_id"] or ""):
        return {"identifier": task["external_id"]}
    match = _LINEAR_URL.fullmatch(task["external_url"] or "")
    if match and match[2] == task["external_id"]:
        return {"url": match[1], "identifier": match[2]}
    return None


def editable_content(row):
    return is_completed_linear_import(row) or (
        row["state"] in {"Inbox", "Backlog", "Todo"}
        and row["source_type"] in (None, "linear_history")
        and not row["archetype"]
    )


def _run_failure_detail(summary: dict) -> str | None:
    route_reasons = {
        "rate_limited": "Agent 服务限流",
        "unavailable": "所选执行 Agent 暂时无法启动",
        "missing_capability": "所选执行 Agent 缺少这张卡要求的能力",
        "unauthorized": "所选执行 Agent 的现有账号无法运行",
    }
    route_status = summary.get("route_status")
    if isinstance(route_status, str) and route_status in route_reasons:
        return route_reasons[route_status]
    if summary.get("failed_assertions"):
        return "验收未通过：" + "、".join(
            business_text(value, "验收条件") for value in summary["failed_assertions"][:4]
        )
    return {
        "PlaintextSecretError": "输入或产物包含疑似凭据，执行已拦截",
        "WorkerReplyInvalid": "Agent 返回格式无效，未生成可用产物",
        "BuilderNeedsInput": "Agent 缺少生成产物所需的输入，未修改文件",
    }.get(summary.get("error_type")) or {
        "prepare_context": "执行材料准备失败",
        "runner_start": "Agent 启动或运行失败",
        "publish_candidate": "产物未能写入隔离工作树",
        "verify_candidate": "独立验收失败",
    }.get(summary.get("error_stage"))


def _legacy_run_reason(run) -> str:
    if run["dispatch_state"] != "failed":
        return ""
    summary = json.loads(run["summary_json"])
    if not isinstance(summary, dict):
        return "历史记录未保留失败明细"
    if summary.get("operator_stopped") is True:
        return "执行已停止"
    if not summary.get("failed_assertions"):
        missing = summary.get("missing_user_outcome_evidence")
        if isinstance(missing, list) and missing:
            reason = (
                "独立验收缺少用量核对证据" if "usage" in missing else "独立验收缺少用户结果证据"
            )
            if summary.get("unsupported_review_veto") is True:
                reason += "，否决结论缺少佐证"
            return reason
        if summary.get("unsupported_review_veto") is True:
            return "独立验收的否决结论缺少佐证"
    detail = _run_failure_detail(summary)
    if detail:
        return detail
    if summary.get("error_stage") == "parse_final_reply":
        return "Agent 返回结果解析失败"
    return "历史记录未保留失败明细"


def _task_content(task, db, analysis_state=None) -> dict:
    from ..planner.delivery_contract import intent_for
    from .recovery import recovery_action, recovery_analysis_id
    details = {}
    state = business_text(task["linear_state"], "")
    if state:
        details["source_state"] = state
    details["version"] = task["version"]
    details["spec_version"] = task["spec_version"]
    details["priority_value"] = task["priority"]
    details["state"] = task["state"]
    details["origin_task_id"] = public_key(task["origin_task_id"]) if task["origin_task_id"] else None
    details["recursion_depth"] = task["recursion_depth"]
    details["editable_states"] = list(editable_states(db, task))
    details["can_edit_content"] = editable_content(task)
    run = db.execute("""SELECT id, role, dispatch_state, summary_json, base_commit, head_commit
        FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0
        ORDER BY fencing_epoch DESC, rowid DESC LIMIT 1""", (task["id"], task["spec_version"])).fetchone()
    if task["start_request"] or run:
        start = json.loads(task["start_request"] or "{}")
        summary = json.loads(run["summary_json"]) if run else {}
        blocker = json.loads(task["policy_override_json"]).get("execution_blocker")
        failure = None
        if run and run["dispatch_state"] == "failed":
            if summary.get("missing_user_outcome_evidence"):
                failure = "缺少用户结果的复验证据，候选提交已保留"
            else:
                failure = _run_failure_detail(summary) or "执行失败，已保留运行记录"
        if run and run["dispatch_state"] == "frozen_unreconciled":
            failure = "无法确认旧进程已退出，仍保留其改动范围"
        issue = business_text(blocker, "") if task["state"] == "Blocked" else ""
        if run and summary.get("operator_stopped"):
            issue = "执行已停止，运行记录及现有工作树已保留"
        issue = issue or failure or start.get("issue")
        if not issue and start.get("status") == "queued":
            issue = prerequisite_issue(db, task["id"])
        profile = start.get("profile")
        if not profile and run:
            profile = {field: summary.get("startup", {}).get(field, "") for field in ("provider","model","effort")}
        status = start.get("status", "prepared")
        if task["state"] in ("Blocked", "Done", "InReview", "Merging"):
            status = {"Blocked": "blocked", "Done": "done", "InReview": "review", "Merging": "merging"}[task["state"]]
        elif run and task["state"] == "InProgress":
            status = run["dispatch_state"]
        details["execution"] = {
            "status": status,
            "scope": start.get("scope", "task"),
            **(profile or {}),
            **({"selection_reason": start["selection_reason"]} if start.get("selection_reason") else {}),
            **({"issue": issue} if issue else {}),
            **({"run_id": public_key(run["id"]), "run_status": run["dispatch_state"],
                "run_role": run["role"]} if run else {}),
        }
    failed_review = None
    if task["state"] == "Blocked" and run:
        failed_review = db.execute("""
            SELECT commit_sha,artifact_path FROM evidences
            WHERE task_id=? AND spec_version=? AND run_id=? AND kind='independent_review' AND passed=0
              AND json_extract(CASE WHEN json_valid(summary) THEN summary END,'$.source')='workspace_host'
            ORDER BY rowid DESC LIMIT 1
        """, (task["id"], task["spec_version"], run["id"])).fetchone()
        if failed_review:
            details["execution"].update(head=failed_review["commit_sha"], evidence=failed_review["artifact_path"])
    policy = json.loads(task["policy_override_json"])
    workspace = policy.get("workspace_run")
    if task["state"] == TaskState.CANCELLED and task["archive"]:
        archive = json.loads(task["archive"])
        details["archive"] = {key: value for key, value in archive.items() if key != "task_id"}
    if hold := policy.get("automation_hold"):
        details["automation_hold"] = hold
    if task["source_type"] == "platform_proposal":
        details["platform_proposal"] = {"fingerprint": policy.get("platform_fingerprint"),
                                        "occurrences": policy.get("platform_occurrences")}
    if task["state"] == "Done" and (closeout := policy.get("manual_closeout")):
        details["manual_closeout"] = closeout
        details["execution"] = {"status": "done", "scope": "task", "issue": "负责人已核验并结单"}
    details["delivery_contract"] = {
        "intent": intent_for(task, policy),
        "environment": policy.get("target_environment") or "",
        "profile": policy.get("verification_profile") or "",
    }
    if (reference := policy.get("recovery_analysis")) and reference == recovery_analysis_id(task):
        analysis = db.execute("SELECT policy_override_json FROM tasks WHERE id=? AND source_ref=?",
                              (reference, task["id"])).fetchone()
        if analysis:
            entry = json.loads(analysis[0])["workspace_run"]
            details["recovery_analysis"] = {"key": public_key(reference), "state": entry["status"],
                                            "reason": business_text(entry.get("reason"), "")}
    history = policy.get("execution_history", [])
    if run:
        # Native Engine runs predate T3 conversations. Keep their actual receipts visible.
        details["execution_history"] = [
            {"thread": None, "agent": " · ".join(filter(None, (r["role"], r["provider"], r["model"]))),
             "status": r["dispatch_state"], "reason": _legacy_run_reason(r)}
            for r in db.execute("""SELECT role, COALESCE(observed_provider,requested_provider) provider,
                COALESCE(observed_model,requested_model) model, dispatch_state, summary_json FROM runs
                WHERE task_id=? AND is_drill=0 ORDER BY rowid""", (task["id"],))
        ]
    if history:
        details.setdefault("execution_history", []).extend([
            {"thread": entry["thread"] if entry.get("run") else None,
             "agent": " · ".join(filter(None, (entry.get("profile") or {}).values())),
             "status": entry["status"], "reason": entry.get("reason") or ""}
            for entry in history
        ])
    if not workspace and failed_review and failed_review["commit_sha"]:
        details["execution"]["issue"] = ("对候选提交 " + failed_review["commit_sha"][:8] +
            " 的验收失败。 " + (details["execution"].get("issue") or ""))

    if workspace:
        details["execution"] = {
            "scope": "project" if task["source_type"] == "graph_analysis" else "task",
            **details.get("execution", {}), **workspace["profile"],
            "status": workspace["status"], "thread_id": workspace["thread"],
            "run_id": workspace.get("run"), "run_status": workspace["status"],
            "issue": ((prerequisite_issue(db, task["id"]) or _queue_label(db, task))
                      if workspace["status"] == "queued" else None)
                      or workspace.get("reason") or details.get("execution", {}).get("issue"),
            "next_action": workspace.get("next_action") or recovery_action(task, policy, workspace),
            "phase": workspace.get("phase"),
            "outcome": ({**workspace["outcome"], "scenarios": [
                {**item, "actual": business_text(item.get("actual"), "")}
                for item in workspace["outcome"]["scenarios"]
            ]} if workspace.get("outcome") else None),
            **{key: workspace[key] for key in (
                "worktree", "head", "integration", "evidence", "message", "observations", "assertions",
                "artifact_dir", "artifacts",
                "integration_conflict", "integration_recheck", "conflict_resolution", "scope_outside",
                "routing_receipt", "startup_quota_failures", "repair_limit",
            ) if key in workspace},
            **({"environment_failures": policy["environment_failures"]} if policy.get("environment_failures") else {}),
        }
    if task["state"] == "Done" and "execution" in details:
        reviewed = db.execute("""
            SELECT r.commit_sha AS integration, v.artifact_path, v.summary
            FROM evidences r JOIN evidences v ON v.id =
              json_extract(CASE WHEN json_valid(r.summary) THEN r.summary END,'$.review_evidence_id')
            WHERE r.task_id=? AND r.spec_version=? AND r.kind='refinery' AND r.passed=1
              AND v.kind='independent_review' AND v.passed=1 AND
              json_extract(CASE WHEN json_valid(v.summary) THEN v.summary END,'$.source')='workspace_host'
            ORDER BY r.rowid DESC LIMIT 1""", (task["id"], task["spec_version"])).fetchone()
        if reviewed:
            proof = json.loads(reviewed["summary"])
            execution = details["execution"]
            execution.update(status="done", run_status="completed", head=proof["builder_head"],
                             integration=reviewed["integration"], evidence=reviewed["artifact_path"],
                             receipt=proof["receipt"], issue=proof.get("reason") or "宿主验收已通过，已合入集成提交 " + reviewed["integration"][:12])
            if proof.get("outcome"):
                execution["outcome"] = proof["outcome"]
            if proof.get("message"):
                execution["message"] = proof["message"]
            if not workspace:
                execution.pop("run_id", None)
    criteria = json.loads(task["acceptance_criteria_json"])
    use_case = next(
        (criterion["use_case"] for criterion in criteria
         if isinstance(criterion, dict) and isinstance(criterion.get("use_case"), dict)),
        {},
    ) if isinstance(criteria, list) else {}
    requirement = {}
    for key in (
        "work_goal", "original_request", "environment", "entry", "example",
        "result", "preserve", "tolerance", "acceptance", "clarification",
    ):
        value = use_case.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        try:
            scan_input(value)
        except (PlaintextSecretError, UnicodeError):
            continue
        requirement[key] = value.strip()
    if requirement:
        details["requirement"] = requirement
    if task["due_at"]:
        try:
            details["due_date"] = datetime.fromisoformat(task["due_at"]).date().isoformat()
        except ValueError:
            pass
    if task["source_type"] == "graph_analysis":
        body = analysis_report(workspace or {}, analysis_state)
    else:
        body = _display_correction(task, policy).get("description", task["raw_request"]).strip()
    if body:
        try:
            scan_input(body)
        except (PlaintextSecretError, UnicodeError):
            details["description_withheld"] = True
            if redacted := _redact_task_description(body):
                details["description"] = redacted
        else:
            details["description"] = body
    return details


def _redact_task_description(body: str) -> str:
    # Withhold the whole value if the credential scanner finds a key or token.
    try:
        SecretScanner().check(body.encode())
        original_lines = body.splitlines()
        lines = []
        for line in original_lines:
            try:
                scan_input(line)
            except PlaintextSecretError:
                lines.append("［此行含敏感字段，已隐藏］")
            else:
                lines.append(line)
        if lines == original_lines or not any(
            line.strip() and line == original
            for line, original in zip(lines, original_lines, strict=True)
        ):
            return ""
        redacted = "\n".join(lines)
        scan_input(redacted)
        return redacted
    except (PlaintextSecretError, UnicodeError):
        return ""


def _activity_step(row) -> dict:
    return {
        "type": row["kind"],
        "title": _ACTIVITY_TEXT[row["kind"]][0],
        "occurred_at": row["occurred_at"],
    }


def _activity_item(row, *, notify=False) -> dict:
    project = public_key(row["project_slug"])
    task = public_key(row["task_id"])
    return {
        **_activity_step(row),
        "event_id": row["public_id"],
        "project_slug": project,
        "project_name": business_text(row["project_name"], "项目名称待补充"),
        "task_key": task,
        "task_title": _title(row, "task_title"),
        "summary": _ACTIVITY_TEXT[row["kind"]][1],
        "urgency": "urgent" if row["priority"] == 1 else "normal",
        "notify_eligible": notify,
    }


def _relation(row, *, kind, outgoing):
    number = row["number"]
    return {
        "kind": kind,
        "outgoing": outgoing,
        "slug": public_key(row["slug"]),
        "key": public_key(row["id"]),
        "label": number if isinstance(number, str) and _TASK_NUMBER.fullmatch(number)
        else task_display_title(row),
    }


def _rule_relations(db, task):
    if task["source_type"] != "memory_review":
        return []
    gate = db.execute(
        """SELECT json_extract(scope_json, '$.proposal_id') AS proposal_id
           FROM decision_gates WHERE task_id = ? AND spec_version = ? AND action_kind = ?
           ORDER BY rowid DESC LIMIT 1""",
        (task["id"], task["spec_version"], ActionKind.APPROVE_EVOLUTION_PATCH),
    ).fetchone()
    if gate is None:
        return []
    patch = project_rule_proposal(db, task["project_id"], task["client_scope"], gate["proposal_id"])
    if patch is None:
        return []
    sources = rule_source_tasks(db, task["project_id"], task["client_scope"], patch)
    return [_relation(row, kind="related", outgoing=True) for row in sources]


def _inbox_item(card, project, opened_at, reminders, now) -> dict:
    gate_type = GateType(card["gate_type"])
    options = card.get("options_and_default", {})
    opened = _time(opened_at)
    key = public_key(card["task_id"])
    action = _APPROVE_LABELS[gate_type]
    return {
        "gate_id": public_key(card["gate_id"]),
        "project_slug": project["slug"],
        "project_name": project["name"],
        "task_key": key,
        "task_title": _title(card, "title"),
        "summary": business_text(card.get("business_context", card["action"]), action),
        "why_now": business_text(
            card.get("why_you_now", card["reason"]), "任务正在等待你的决定"
        ),
        **({"business_choice": True} if card.get("business_choice") else {}),
        "options": [
            {"key": option["value"], "label": option["label"],
             "recommended": card["recommended"] == option["value"]}
            for option in card["options"]
        ] if card.get("business_choice") else [
            {
                "key": key,
                "label": business_text(options.get(key), label),
                "recommended": options.get("default", "B") == key,
            }
            for key, label in (("A", action), ("B", "暂缓处理"))
        ],
        "waiting_minutes": max(0, int((now - opened).total_seconds() // 60))
        if opened
        else None,
        "reminder_count": reminders,
    }


class ViewModels:
    def __init__(self, ledger: Ledger, *, analysis_state=None):
        self.ledger = ledger
        self.analysis_state = analysis_state
        self.inbox_service = DecisionInbox(ledger)

    def _projects(self, db):
        return db.execute(
            """SELECT id, slug, name, paused,
                      json_extract(policy_json, '$.dispatch_paused') AS dispatch_paused,
                      json_extract(policy_json, '$.pause_mode') AS pause_mode FROM projects ORDER BY slug"""
        ).fetchall()

    def _project_row(self, db, slug):
        for row in self._projects(db):
            if public_key(row["slug"]) == slug:
                return row
        raise KeyError(slug)

    def _tasks(self, db, project_id=None, *, task_key=None):
        if task_key is None:
            match, param = "t.project_id = ? AND t.state != 'Cancelled' AND t.source_type IS NOT 'graph_analysis'", project_id
            details = ""
        else:
            db.create_function("web_public_key", 1, public_key, deterministic=True)
            match, param = "web_public_key(t.id) = ?", task_key
            details = """t.human_brief_json, t.description AS stored_description,
                t.prerequisites_json, t.raw_request, t.client_scope, t.due_at, t.version, t.archetype,
                t.acceptance_criteria_json, t.write_scope_json, t.archive, t.execution_mode, t.delivery_batch,
                json_extract(t.policy_override_json, '$.start_request') AS start_request,
                json_extract(t.policy_override_json, '$.linear_migration.state') AS linear_state,"""
        return db.execute(
            f"""
            SELECT t.id, t.project_id, t.spec_version, t.title, t.state,
                   t.priority, t.updated_at, t.completed_at, t.policy_override_json, t.origin_task_id, t.recursion_depth,
                   json_extract(t.policy_override_json, '$.start_request.status') AS start_status,
                   t.source_type, t.external_source, t.external_id, t.external_url, {details}
                   t.task_number, t.availability_target,
                   (SELECT g.status FROM decision_gates g
                    WHERE g.task_id = t.id AND g.spec_version = t.spec_version
                    ORDER BY g.rowid DESC LIMIT 1) AS gate_status
            FROM tasks t WHERE {match}
              AND json_extract(t.policy_override_json, '$.inbox.tracking_only') IS NOT 1
            ORDER BY t.priority, t.updated_at DESC, t.id
            """,
            (param,),
        )

    def _pending(self, db, project_id):
        return [
            entry["card"]
            for entry in self.inbox_service._entries(db, project_id, show_expired=True)
            if entry["card"]["waiting_state"] == WaitingState.HUMAN
            and entry["card"]["gate_type"] != GateType.CREDENTIAL
        ]

    def _decision_item(self, db, project, project_id, card, now):
        opened = db.execute(
            "SELECT opened_at FROM decision_gates WHERE id = ?", (card["gate_id"],)
        ).fetchone()[0]
        deliveries = db.execute(
            """
            SELECT COUNT(*) FROM delivery_receipts
            WHERE project_id = ? AND status = 'delivered' AND idempotency_key LIKE ?
            GROUP BY channel
            """,
            (project_id, self.inbox_service._prefix(card) + "%"),
        )
        reminders = sum(count - 1 for (count,) in deliveries)
        return _inbox_item(card, project, opened, reminders, now)

    def overview(self, *, delivery_cohort: int | None = None) -> dict:
        from ..planner.delivery_contract import scorecard
        now = self.ledger._clock().astimezone(SHANGHAI)
        baseline = self.ledger.path.parent / "delivery-cohort-since"
        since = baseline.read_text().strip() if baseline.is_file() else None
        projects = []
        totals = Counter()
        done_unknown = False
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            for row in self._projects(db):
                pending = len(self._pending(db, row["id"]))
                states = Counter()
                for task in self._tasks(db, row["id"]):
                    state = task["state"]
                    if state == TaskState.DONE:
                        target = task_availability(db, task, json.loads(task["policy_override_json"]))
                        if target and target["status"] != "available":
                            states[TaskState.IN_REVIEW] += 1
                            continue
                        completed = _time(target["available_at"] if target else task["completed_at"])
                        done_unknown |= completed is None
                        totals["done_today"] += bool(
                            completed and completed.date() == now.date()
                        )
                    states[state] += 1
                running = states[TaskState.IN_PROGRESS]
                review = states[TaskState.IN_REVIEW] + states[TaskState.MERGING]
                health = (
                    "attention" if pending or states[TaskState.BLOCKED] else "healthy"
                )
                paused = bool(row["paused"] or row["dispatch_paused"])
                projects.append(
                    {
                        **_project(row),
                        "running": running,
                        "in_review": review,
                        "pending_decisions": pending,
                        "pending_tasks": sum(
                            states[state]
                            for state, (column, _) in _STATES.items()
                            if column == "ready"
                        ),
                        "done": states[TaskState.DONE],
                        "health": "paused" if paused else health,
                    }
                )
                totals["active_projects"] += not paused
                totals["running_tasks"] += running
                totals["in_review_tasks"] += review
                totals["pending_decisions"] += pending
            delivery_score = scorecard(db, now, since, cohort=delivery_cohort)
        return {
            "generated_at": now.isoformat(timespec="seconds"),
            "delivery_score": delivery_score,
            "summary": {
                "active_projects": totals["active_projects"],
                "running_tasks": totals["running_tasks"],
                "in_review_tasks": totals["in_review_tasks"],
                "pending_decisions": totals["pending_decisions"],
                "done_today": None if done_unknown else totals["done_today"],
                **({"done_today_verified": totals["done_today"]} if done_unknown else {}),
            },
            "projects": projects,
        }

    def inbox(self) -> dict:
        items = []
        now = self.ledger._clock().astimezone(SHANGHAI)
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            for row in self._projects(db):
                project = _project(row)
                for card in self._pending(db, row["id"]):
                    items.append(self._decision_item(db, project, row["id"], card, now))
        return {"items": items}

    def graph(self, slug: str) -> dict:
        from .graph import analyses, snapshot

        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            project = self._project_row(db, slug)["id"]
            graph = snapshot(db, project)
            return {**graph, "analyses": analyses(db, project, graph["revision"], self.analysis_state)}

    def board(self, slug: str, *, db=None, include_analyses=True) -> dict:
        from .graph import analyses, snapshot

        columns = {key: [] for key in _COLUMNS}
        with (closing(self.ledger._connect()) if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            row = self._project_row(db, slug)
            project = {**_project(row), "paused": bool(row["paused"] or row["dispatch_paused"]),
                       "pause_mode": row["pause_mode"]}
            decisions = {card["task_id"]: card for card in self._pending(db, row["id"])}
            pending_keys = []
            for task in self._tasks(db, row["id"]):
                column, _ = _STATES[task["state"]]
                target = task_availability(db, task, json.loads(task["policy_override_json"])) if column == "done" else None
                pending = bool(target and target["status"] != "available")
                card = _task_card(task, decisions, pending_availability=pending,
                                  queue_label=_queue_label(db, task))
                decision = decisions.get(task["id"], {})
                if decision.get("project_rule_review"):
                    card["title"] = _title(decision, "title")
                if pending:
                    column = "in_review"
                    pending_keys.append(card["task_key"])
                columns[column].append(card)
            graph = snapshot(db, row["id"])
            for key in pending_keys:
                if key in graph["nodes"]:
                    graph["nodes"][key]["state"] = TaskState.IN_REVIEW
            reports = analyses(db, row["id"], graph["revision"], self.analysis_state) if include_analyses else []
        return {
            "graph": graph,
            "analyses": reports,
            "project": project,
            "columns": [
                {"key": key, "label": label, "tasks": columns[key]}
                for key, label in _COLUMNS.items()
            ],
        }

    def activity(self, *, project_slug=None, limit=25, before=None, after=None) -> dict:
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            project_id = (
                self._project_row(db, project_slug)["id"] if project_slug else None
            )
            rows, paging = read_page(
                db,
                scope=project_slug,
                project_id=project_id,
                limit=limit,
                before=before,
                after=after,
            )
            pending_by_project = {}
            events = []
            for row in rows:
                notify = False
                if after is not None and row["priority"] == 1:
                    notify = row["kind"] in {"failed", "merge_failed"}
                    if row["source"] == "gate":
                        project_id = row["project_id"]
                        if project_id not in pending_by_project:
                            pending_by_project[project_id] = {
                                card["gate_id"]
                                for card in self._pending(db, project_id)
                            }
                        notify = row["source_id"] in pending_by_project[project_id]
                events.append(_activity_item(row, notify=notify))
        return {"events": events, **paging}

    @staticmethod
    def _waiting_reason(db, task_id, project_id) -> str | None:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'watchdog_state'"
        ).fetchone():
            return None
        waiting = db.execute(
            """
            SELECT json_extract(value, '$.code'),
                   json_extract(value, '$.blockers[0]') FROM watchdog_state w
            JOIN json_each(w.payload, '$.waiting') stored
            JOIN tasks t ON t.project_id = w.project_id AND t.id = stored.key
            WHERE w.project_id = ? AND t.id = ?
              AND json_extract(stored.value, '$.version') = t.version
              AND t.state NOT IN ('Done', 'Merging')
            """,
            (project_id, task_id),
        ).fetchone()
        if waiting and waiting[0] == "write_scope_conflict" and waiting[1]:
            path = business_text(waiting[1], "")
            return f"等待同一文件的改动完成（{path}）" if path else _WAIT_LABELS[waiting[0]]
        return _WAIT_LABELS.get(waiting[0]) if waiting else None

    def task_detail(self, task_key: str, *, db=None, integration: bool = False) -> dict:
        from .plan_execution import approved_plan_execution

        now = self.ledger._clock().astimezone(SHANGHAI)
        integration_source = None
        with (closing(self.ledger._connect()) if db is None else nullcontext(db)) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            task = self._tasks(db, task_key=task_key).fetchone()
            if task is None:
                raise KeyError(task_key)
            project_id = task["project_id"]
            project = _project(
                db.execute(
                    "SELECT slug, name FROM projects WHERE id = ?", (project_id,)
                ).fetchone()
            )
            pending_decisions = [
                card
                for card in self._pending(db, project_id)
                if card["task_id"] == task["id"]
            ]
            recent = db.execute(
                EVENT_ROWS
                + " AND e.task_id = ? ORDER BY e.occurred_at DESC, e.sequence DESC LIMIT 3",
                (task["id"],),
            ).fetchall()
            steps = db.execute(
                """
                SELECT kind, occurred_at FROM activity_events
                WHERE sequence IN (
                    SELECT max(sequence) FROM activity_events
                    WHERE task_id = ? AND spec_version = ?
                      AND source <> 'dispatch_wait'
                      AND NOT (source='task' AND kind='completed' AND ?)
                    GROUP BY kind
                )
                ORDER BY occurred_at, sequence
                """,
                (task["id"], task["spec_version"], bool(
                    json.loads(task["policy_override_json"]).get("workspace_release_managed")
                )),
            ).fetchall()
            timing = db.execute(
                f"""SELECT request.id AS request_id,
                          root.spec_version = COALESCE(approved.spec_version, request.spec_version) AS current_version,
                          (SELECT count(*) FROM runs r JOIN tasks member ON member.id = r.task_id
                           WHERE member.source_ref = root.id
                             AND member.project_id = task.project_id
                             AND member.source_type IS NOT 'panel_correction'
                             AND r.is_drill = 0 AND r.started_at IS NOT NULL
                             AND json_type(r.allowed_policy_json, '$.repair_head') = 'text'
                             AND json_type(r.allowed_policy_json, '$.rate_limit_retry') IS NULL)
                          + (SELECT COALESCE(SUM(json_extract(member.policy_override_json,'$.workspace_reworks')),0)
                             FROM tasks member WHERE member.source_ref=root.id
                               AND member.source_type IS NOT 'panel_correction') AS reworks,
                          (SELECT count(*) FROM tasks member WHERE member.source_ref=root.id
                             AND member.source_type IS NOT 'panel_correction'
                             AND json_extract(member.policy_override_json,'$.first_delivery.status') IN ('failed','review')) AS first_failures,
                          (SELECT count(*) FROM tasks member WHERE member.source_ref=root.id
                             AND member.source_type IS NOT 'panel_correction'
                             AND json_type(member.policy_override_json,'$.first_delivery') IS NOT NULL) AS first_samples,
                          EXISTS(SELECT 1 FROM tasks t JOIN activity_events e ON e.task_id=t.id
                             WHERE ({PANEL_DELIVERY_MEMBER}) AND e.kind='delivery_reopened') AS reopened
                   FROM tasks task
                   JOIN tasks root ON root.id = task.source_ref AND root.project_id = task.project_id
                   JOIN tasks request ON request.id = CASE WHEN task.source_type='panel_correction'
                       THEN json_extract(task.policy_override_json,'$.panel_request') ELSE ({LATEST_PANEL_REQUEST}) END
                   LEFT JOIN task_revisions approved ON approved.task_id=root.id
                     AND json_extract(approved.diff_json,'$.receipt.task_id')=request.id
                   WHERE task.id = ? AND task.source_type IN ('panel_intake', 'panel_correction')
                     AND root.source_type = 'panel_requirement' AND json_valid(request.description)""",
                (task["id"],),
            ).fetchone()
            card_policy = json.loads(task["policy_override_json"])
            target = task_availability(db, task, card_policy)
            pending = bool(task["state"] == TaskState.DONE and target and target["status"] != "available")
            cohort = chat_delivery_cohort(db, task, card_policy)
            submitted_at = original_submission(db, task, card_policy, cohort=cohort)
            panel_cohort = ()
            if timing:
                timing = dict(timing)
                timing["completed_at"] = None
                panel_cohort = db.execute(f"""
                    SELECT t.id,t.spec_version,t.state,t.completed_at,t.policy_override_json,
                           t.source_type,t.availability_target
                    FROM tasks request JOIN tasks root ON root.id=request.parent_task_id
                    JOIN tasks t ON ({PANEL_DELIVERY_MEMBER}) WHERE request.id=?
                """, (timing["request_id"],)).fetchall()
            else:
                timing = {
                    "completed_at": task["completed_at"], "reworks": card_policy.get("workspace_reworks", 0),
                    "first_samples": int("first_delivery" in card_policy),
                    "first_failures": int((card_policy.get("first_delivery") or {}).get("status") in ("review", "failed")),
                    "reopened": db.execute(
                        "SELECT 1 FROM activity_events WHERE task_id=? AND kind='delivery_reopened' LIMIT 1",
                        (task["id"],),
                    ).fetchone() is not None,
                }
            cohort_wait = None
            panel_corrections = False
            if members := panel_cohort or cohort:
                policies = [card_policy if m["id"] == task["id"] else json.loads(m["policy_override_json"])
                            for m in members]
                if panel_cohort:
                    corrections = [p for m, p in zip(members, policies, strict=True)
                                   if m["source_type"] == "panel_correction"]
                    panel_corrections = bool(corrections)
                    timing["reworks"] += sum(p.get("workspace_reworks", 0) for p in corrections)
                elif any(p.get("correction_of") for p in policies):
                    timing["reworks"] = sum(p.get("workspace_reworks", 0) for p in policies)
                targets = [target if m["id"] == task["id"] else task_availability(db, m, p)
                           for m, p in zip(members, policies, strict=True)]
                completion = [delivered_at(m, t) for m, t in zip(members, targets, strict=True)]
                timing["completed_at"] = None
                if all(completion) and (not panel_cohort or panel_corrections or timing["current_version"]):
                    timing["completed_at"] = max(completion).isoformat()
                if (cohort or panel_corrections or any(targets)) and len(members) > 1 and task["state"] == TaskState.DONE:
                    cohort_wait = current_wait(db, members, policies, targets, completion)
            elif target:
                completed = delivered_at(task, target)
                timing["completed_at"] = completed.isoformat() if completed else None
            delivery = {}
            content = _task_content(task, db, self.analysis_state)
            if comparison := approved_plan_execution(db, task, public_key, business_text):
                content["plan_execution"] = comparison
            if (content.get("execution", {}).get("status") == "queued"
                    and (held := card_policy.get("workspace_release_drain"))
                    and held == active_drain(self.ledger, now)
                    and not prerequisite_issue(db, task["id"])):
                content["execution"]["issue"] = WAIT_REASON
            if target:
                content["availability"] = target
            if pending:
                stage = target.get("release", {}).get("status")
                issue = {
                    "awaiting_assertions": "已合入，等待登记正式入口的原始断言",
                    "preparing": "已合入，发布宿主正在准备发布包",
                    "waiting_for_sessions": "发布包已就绪，等待现有会话结束",
                    "publishing": "独立发布宿主正在切换正式版本",
                    "prepare_failed": "发布准备失败，正式入口继续服务",
                    "readback_unverified": "发布版本已读回，原始断言尚缺实测证据",
                    "assertion_failed": "正式入口的原始断言未通过",
                    "rollback_pending": "发布宿主正在确认回退",
                    "rolled_back": "发布已回退，并已读回恢复版本",
                }.get(stage, PENDING_LABEL)
                content.setdefault("execution", {}).update(status="review", issue=issue, next_action=None)
            if submitted_at:
                submitted = datetime.fromisoformat(submitted_at)
                result_at = (
                    datetime.fromisoformat(timing["completed_at"])
                    if timing["completed_at"] else now
                )
                elapsed = max(0, (result_at - submitted).total_seconds())
                delivery = {
                    "delivery": {
                        "elapsed_seconds": ceil(elapsed),
                        "reworks": timing["reworks"],
                        "first_pass": False if timing["reopened"] else (
                            not timing["first_failures"] and not timing["reworks"]
                            if timing["completed_at"] and (timing["first_samples"] or panel_corrections) else None
                        ),
                        "over_budget": elapsed > DELIVERY_BUDGET_SECONDS or timing["reworks"] > 1,
                        **({"completed_at": timing["completed_at"]} if cohort or target or panel_corrections else {}),
                    }
                }
                if diagnosis := budget_tail(db, task, card_policy, now, submitted=submitted_at):
                    delivery["delivery"]["budget_tail"] = diagnosis
                    execution = content.get("execution")
                    if execution is not None and execution["status"] not in ("done", "review", "checking"):
                        issue = execution.get("issue")
                        note = diagnosis["message"] + diagnosis["action"] + "。"
                        reason = diagnosis.get("reason")
                        if reason and reason != issue:
                            note += " 原执行回执：" + reason
                        execution["issue"] = "\n".join(filter(None, (issue, note)))
                if cohort_wait:
                    execution = content.setdefault("execution", {"status": "done", "scope": "task"})
                    execution["issue"] = "\n".join(filter(None, (execution.get("issue"), _COHORT_WAIT_LABELS[cohort_wait])))
            relations = db.execute(
                """SELECT d.relation_type, d.task_id = ? AS outgoing, t.id, t.title,
                          t.state, t.source_type, t.external_source, t.policy_override_json,
                          p.slug, t.task_number AS number
                   FROM task_dependencies d
                   JOIN tasks t ON t.id = CASE WHEN d.task_id = ? THEN d.blocker_task_id ELSE d.task_id END
                   JOIN projects p ON p.id = t.project_id
                   WHERE (d.task_id = ? OR d.blocker_task_id = ?) AND t.client_scope = ?
                     AND json_extract(t.policy_override_json, '$.inbox.tracking_only') IS NOT 1
                   ORDER BY d.relation_type, number, t.title""",
                (task["id"], task["id"], task["id"], task["id"], task["client_scope"]),
            )
            waiting_reason = (prerequisite_issue(db, task["id"])
                              if task["state"] in ("Inbox", "Backlog", "Todo", "Ready", "Blocked") else None)
            waiting_reason = waiting_reason or self._waiting_reason(db, task["id"], project_id)
            card = _task_card(task, {item["task_id"] for item in pending_decisions}, pending_availability=pending,
                              queue_label=_queue_label(db, task))
            for decision in pending_decisions:
                if decision.get("project_rule_review"):
                    card["title"] = _title(decision, "title")
                    break
            brief = None
            if task["human_brief_json"] is not None:
                brief = display_brief(stored_brief(task["human_brief_json"]))
                brief["current_status_plain"] = card["status_label"]
            technical_spec = {"description": content.get("description", "")}
            for field, value in (
                ("planned_description", task["stored_description"]),
                ("write_scope", json.loads(task["write_scope_json"])),
                ("prerequisites", json.loads(task["prerequisites_json"])),
                ("acceptance", json.loads(task["acceptance_criteria_json"])),
            ):
                if not value or (field == "planned_description" and value == technical_spec["description"]):
                    continue
                try:
                    scan_input(value)
                except (PlaintextSecretError, UnicodeError):
                    continue
                technical_spec[field] = value
            if execution := content.get("execution"):
                consultation_fields = (
                    "issue", "next_action", "phase", "head", "integration", "worktree",
                    "evidence", "receipt", "outcome",
                )
                execution.update(safe_context({
                    key: execution[key] for key in consultation_fields if key in execution
                }))
                if integration and (candidate := execution.get("head")):
                    workspace = card_policy.get("workspace_run") or {}
                    if (workspace.get("head") != candidate
                            or workspace.get("candidate_spec_version", task["spec_version"]) == task["spec_version"]):
                        repo = db.execute(
                            "SELECT repo_path, integration_branch FROM projects WHERE id=?", (project_id,),
                        ).fetchone()
                        integration_source = (repo["repo_path"], repo["integration_branch"], candidate)
            detail = {
                "project": project,
                "human_brief": brief,
                "technical_spec": technical_spec,
                **delivery,
                **content,
                "relations": [
                    _relation(row, kind=row["relation_type"], outgoing=bool(row["outgoing"]))
                    for row in relations
                ] + _rule_relations(db, task),
                **({"waiting_reason": waiting_reason} if waiting_reason else {}),
                "task": card,
                "steps": [_activity_step(row) for row in steps],
                "recent_events": [_activity_item(row) for row in recent],
                "pending_decisions": [
                    self._decision_item(db, project, project_id, card, now)
                    for card in pending_decisions
                ],
            }
        if integration_source:
            from .integration_readback import integration_readback

            if result := integration_readback(*integration_source):
                detail["execution"]["integration_readback"] = result
        return detail

    def debug_task(self, task_key: str) -> dict:
        with closing(self.ledger._connect()) as db:
            db.create_function("web_public_key", 1, public_key, deterministic=True)
            db.execute("BEGIN")
            task = db.execute(
                """
                SELECT id, state, version, spec_version, verification_tier
                FROM tasks WHERE web_public_key(id) = ?
                """,
                (task_key,),
            ).fetchone()
            if task is None:
                raise KeyError(task_key)
            runs = db.execute(
                """
                SELECT role, dispatch_state, observation_status, fencing_epoch, spec_version
                FROM runs WHERE task_id = ? ORDER BY rowid
                """,
                (task["id"],),
            ).fetchall()
        return {
            "task_key": task_key,
            "task": {
                key: task[key]
                for key in ("state", "version", "spec_version", "verification_tier")
            },
            "runs": [dict(run) for run in runs],
        }

    def decide(self, gate_key: str, host_approver: str | None, payload: dict) -> dict:
        with closing(self.ledger._connect()) as db:
            db.create_function("web_public_key", 1, public_key, deterministic=True)
            gate = db.execute(
                """SELECT g.id, g.scope_json, g.task_id, p.slug FROM decision_gates g
                   JOIN tasks t ON t.id=g.task_id JOIN projects p ON p.id=t.project_id
                   WHERE web_public_key(g.id)=?""",
                (gate_key,),
            ).fetchone()
        if gate is None:
            raise KeyError(gate_key)
        status, replayed = self.inbox_service.decide(
            gate["id"],
            host_approver=host_approver,
            approver_id=payload["approver_id"],
            option=payload["option_key"],
            note=payload.get("note", ""),
            device=payload["device_id"],
            key=payload["idempotency_key"],
        )
        if status == "approved" and json.loads(gate["scope_json"]).get("workspace_manual_acceptance"):
            from .workspace_runs import recheck

            recheck(self, public_key(gate["slug"]), public_key(gate["task_id"]), "manual-" + _digest(gate["id"], payload["idempotency_key"]))
        return {
            "gate_id": gate_key,
            "status": "deferred" if status == "rejected" else status,
            "replayed": replayed,
        }

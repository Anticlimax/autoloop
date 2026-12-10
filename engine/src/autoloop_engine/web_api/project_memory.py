"""Read the host's paired scenario receipts without modifying Project Bot assets."""

import json
import re
from contextlib import closing
from datetime import datetime
from pathlib import Path
from xml.etree.ElementTree import ParseError

from ..db.ledger import _json
from ..planner.delivery_contract import intent_for, verification_profile
from ..planner.replan import _digest
from ..planner.validator import scopes_overlap
from .verification_profiles import _read_report, profile_key
from .viewmodels import _TASK_NUMBER, business_text, public_key

MAX_CANDIDATES = 24
MAX_FACTS = 6
MAX_FACT_BYTES = 8 * 1024
_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\Z")
_STAGE = re.compile(r"[0-9a-f]{32}\Z")
_HEADING = (
    "## 自动验收事实（宿主账本）\n"
    "按记录日期、验收环境和受验树适用。规则、发布和签署权限以各自的审批记录为准。"
)


def _card_ref(row, policy):
    key = public_key(row["id"])
    number = policy.get("task_number") or policy.get("linear_migration", {}).get("task_number")
    label = f"{number}（卡片引用 {key}）" if isinstance(number, str) and _TASK_NUMBER.fullmatch(number) else key
    return f"{label} v{row['spec_version']}"


def _checked(job, profile, key, status):
    outcome = job.get("outcome") or {}
    if (not isinstance(outcome, dict) or job.get("status") != "done" or job.get("failure_kind")
            or job.get("profile_key") != key or outcome.get("revision") != profile["revision"]
            or outcome.get("status") != status
            or not all(isinstance(job.get(field), str) and _SHA.fullmatch(job[field])
                       for field in ("head", "reviewed_tree"))):
        return None
    try:
        date = datetime.fromisoformat(job["delivery_checked_at"])
    except (KeyError, TypeError, ValueError):
        return None
    cases = outcome.get("scenarios") or []
    if (date.tzinfo is None or not isinstance(cases, list)
            or any(not isinstance(item, dict) or item.get("status") not in ("passed", "failed")
                   for item in cases)
            or [item.get("id") for item in cases] != profile["scenarios"]):
        return None
    return date, {item["id"]: item["status"] for item in cases}


def _scenario_source(db, state, job, cases, *, cached=False):
    log = job.get("evidence")
    if cached and job.get("receipt"):
        receipt = db.execute(
            """SELECT evidence_path, env_fingerprint FROM verification_receipts
               WHERE id=? AND git_tree_sha=? AND suite_name=?""",
            (job["receipt"], job["reviewed_tree"], job["profile_key"]),
        ).fetchone()
        if (not receipt or job.get("profile_environment", receipt["env_fingerprint"])
                != receipt["env_fingerprint"]):
            return None
        log = receipt["evidence_path"]
    if not log:
        return None
    path = Path(log)
    root = state / "workspace-reviews"
    if (path.name != "checks.log" or path.parent.parent != root
            or not _STAGE.fullmatch(path.parent.name)):
        return None
    report = path.with_name("scenarios.xml")
    try:
        if not path.is_file() or path.resolve() != path or not report.is_file() or report.resolve() != report:
            return None
        readback = _read_report(report, set(cases))
    except (OSError, ValueError, ParseError):
        return None
    if {key: case["status"] for key, case in readback.items()} == cases:
        return str(report.relative_to(state))
    return None


def _integrated_review(db, fix, job):
    return db.execute(
        """SELECT v.id FROM evidences r JOIN evidences v ON v.id =
             json_extract(CASE WHEN json_valid(r.summary) THEN r.summary END,'$.review_evidence_id')
           WHERE r.task_id=? AND r.spec_version=? AND r.commit_sha=?
             AND r.kind='refinery' AND r.passed=1
             AND v.task_id=r.task_id AND v.spec_version=r.spec_version
             AND v.kind='independent_review' AND v.passed=1 AND v.artifact_path=? AND json_valid(v.summary)
             AND json_extract(v.summary,'$.source')='workspace_host'
             AND json_extract(v.summary,'$.builder_head')=?
             AND json_extract(v.summary,'$.tree')=?
             AND json_extract(v.summary,'$.outcome')=json(?) LIMIT 1""",
        (fix["id"], fix["spec_version"], job.get("integration"), job.get("evidence"),
         job["head"], job["reviewed_tree"], _json(job["outcome"])),
    ).fetchone()


def _paired_fact(db, state, fix, original, project_policy, task, task_policy):
    previous = json.loads(original["policy_override_json"])
    repair = json.loads(fix["policy_override_json"])
    name = previous.get("verification_profile")
    environment = previous.get("target_environment") or ""
    if (not name or repair.get("verification_profile") != name
            or (repair.get("target_environment") or "") != environment
            or intent_for(original, previous) != "verify"
            or intent_for(fix, repair) != "change_behavior"):
        return None
    if task is not None:
        requested_profile = task_policy.get("verification_profile")
        requested_env = task_policy.get("target_environment")
        if (requested_env and requested_env != environment
                or requested_profile and requested_profile != name):
            return None
        if (not requested_profile and task["id"] not in (original["id"], fix["id"])
                and not scopes_overlap(json.loads(task["write_scope_json"]),
                                       json.loads(original["write_scope_json"])
                                       + json.loads(fix["write_scope_json"]))):
            return None
    profile = verification_profile(project_policy, name)
    if not profile:
        return None
    key = profile_key(name, profile)
    first, later = previous.get("workspace_run", {}), repair.get("workspace_run", {})
    origin = repair.get("verification_origin")
    if origin is not None:
        if origin != {"checked_at": first.get("delivery_checked_at"), "evidence": first.get("evidence"),
                      "tree": first.get("reviewed_tree"), "profile_key": first.get("profile_key")}:
            return None
    else:
        # Existing defects predate the explicit source binding. Match the original
        # execution lineage, allowing earlier delivery attempts that ran no scenarios.
        initial = previous.get("first_delivery") or {}
        if ((initial.get("run"), initial.get("head")) != (first.get("run"), first.get("head"))
                or any(item.get("outcome") for item in previous.get("execution_history", []))):
            return None
    if (first.get("profile_environment") and later.get("profile_environment")
            and first["profile_environment"] != later["profile_environment"]):
        return None
    before, after = _checked(first, profile, key, "failed"), _checked(later, profile, key, "passed")
    if not before or not after or before[0] > after[0]:
        return None
    if any(job["outcome"].get("profile") != name for job in (first, later)):
        return None
    failed = [case for case, status in before[1].items() if status == "failed"]
    if (not failed or failed != repair.get("failure_scenarios")
            or any(status != "passed" for status in after[1].values())):
        return None
    review = _integrated_review(db, fix, later)
    if review is None:
        return None
    initial_source = _scenario_source(db, state, first, before[1])
    repair_source = _scenario_source(db, state, later, after[1], cached=True)
    if not initial_source or not repair_source:
        return None

    total = len(before[1])
    first_passes = total - len(failed)
    config = business_text(name, "已登记配置")[:100]
    revision = business_text(profile["revision"], "已登记版本")[:100]
    env = business_text(environment, "配置探针确认的环境")[:240]
    cases = "、".join(failed[:16]) + (" 等" if len(failed) > 16 else "")
    return (
        f"- {_card_ref(original, previous)} → 修复 {_card_ref(fix, repair)}。"
        f"{before[0].isoformat(timespec='seconds')} 首次 {first_passes}/{total} 通过，"
        f"{after[0].isoformat(timespec='seconds')} 修复复验 {total}/{total} 通过。"
        f"修复场景 {cases}。环境 {env}，配置 {config}（{revision}）。\n"
        f"  宿主来源（相对账本目录） {initial_source}，受验树 {first['reviewed_tree']}；"
        f"{repair_source}，受验树 {later['reviewed_tree']}，独验 {review['id']}。"
    )


def receipt_facts(ledger, project_id, client_scope, *, task=None):
    """Project a bounded snapshot of current, matched original and repair receipts."""
    policy = json.loads(task["policy_override_json"]) if task is not None else {}
    if task is not None and (task["project_id"] != project_id or task["client_scope"] != client_scope
            or not (policy.get("verification_profile") or json.loads(task["write_scope_json"])
                    or task["source_type"] == "verification_defect")):
        return ""
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        project = db.execute("SELECT policy_json FROM projects WHERE id=? AND client_scope=?",
                             (project_id, client_scope)).fetchone()
        if project is None:
            return ""
        fixes = db.execute(
            """SELECT * FROM tasks WHERE project_id=? AND client_scope=?
               AND source_type='verification_defect' AND state='Done'
               ORDER BY completed_at DESC,id LIMIT ?""",
            (project_id, client_scope, MAX_CANDIDATES + 1),
        ).fetchall()
        lines = [_HEADING]
        limited = len(fixes) > MAX_CANDIDATES
        for fix in fixes[:MAX_CANDIDATES]:
            original = db.execute(
                """SELECT t.* FROM tasks t JOIN task_dependencies d ON d.blocker_task_id=t.id
                   WHERE t.id=? AND t.project_id=? AND t.client_scope=? AND t.state='Done'
                     AND d.task_id=? AND d.relation_type='related'""",
                (fix["source_ref"], project_id, client_scope, fix["id"]),
            ).fetchone()
            if original is None or fix["id"] != _digest("verification-defect", original["id"], original["spec_version"]):
                continue
            fact = _paired_fact(db, ledger.path.parent, fix, original, project["policy_json"], task, policy)
            if fact:
                if len(lines) > MAX_FACTS or len("\n".join([*lines, fact]).encode()) > MAX_FACT_BYTES:
                    limited = True
                    break
                lines.append(fact)
    if len(lines) == 1:
        return ""
    if limited:
        lines.append("仅显示近期可匹配回执，完整历史见原卡和修复卡。")
    return "\n".join(lines)

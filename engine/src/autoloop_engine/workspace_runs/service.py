"""Reserve workspace runs and reconcile delivery in the task ledger."""

import json
import logging
import os
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Thread
from uuid import uuid4

from ..bots.storage import BotStore
from ..daemon.api import scan_input
from ..daemon.execution_mode import dispatch_paused, uses_workspace, workspace_request
from ..daemon.local import config, wake
from ..db.activity import record_dispatch_wait
from ..db.automatic_budget import budget_reason, record_workspace_attempt, trip_budget
from ..db.ledger import _json, _timestamp
from ..db.task_notes import pinned_notes
from ..execution_profiles import HOST_VERIFICATION_PROFILE
from ..live_test.browser import CONSOLE_ERROR
from ..memory.signals import FrictionKind, harness_failure, record_friction
from ..merge.refinery import suite_identity
from ..merge.worktree import DetachedCheckoutError, WorktreeManager
from ..onboarding.verification import project_verification
from ..planner.delivery_contract import (
    DELIVERY_BUDGET_SECONDS,
    dispatch_note,
    host_only_verification,
    intent_for,
    manual_closeout_sql,
    original_submission,
    outstanding,
    verification_profile,
    workspace_check_entry,
    workspace_code_implementation,
    workspace_contract,
    workspace_host_check,
    workspace_host_check_note,
    workspace_release_target,
)
from ..inbox.business import apply_runtime_question, validate_question
from ..planner.replan import observe_harness_failure
from ..planner.target_availability import availability, delivered_at
from ..planner.write_scope import (
    NATIVE_OCCUPIED,
    WORKSPACE_OCCUPIED,
    task_write_scope,
    wait_for_scope,
)
from ..release.drain import active_drain
from ..review_policy._scope import out_of_scope
from ..routing.task_type import route_history, task_type
from ..routing.workspace import decide
from ..sandbox.scanner import PlaintextSecretError
from . import records
from .recheck_queue import claim_lock, listen_for_rechecks
from .retained_recheck import stopped_environment_candidate
from .retry import retry_at, transient_error

_LOG = logging.getLogger(__name__)

ACTIVE = WORKSPACE_OCCUPIED[:-1]
STATES = {
    "queued": "Ready",
    "starting": "InProgress",
    "running": "InProgress",
    "waiting": "WaitingHuman",
    "checking": "InReview",
    "done": "Done",
    "stopping": "InProgress",
    "review": "InReview",
    "failed": "Blocked",
    "stopped": "Blocked",
}


# Retry a temporarily unavailable host observation once. A conclusive mismatch
# is handled by the business recovery policy.
_RETRYABLE_READ = f"""EXISTS (
    SELECT 1 FROM json_each(t.policy_override_json,'$.workspace_run.observed') receipt
    WHERE json_extract(receipt.value,'$.issue') IN ('浏览器没有返回页面读数','{CONSOLE_ERROR}')
       OR json_extract(receipt.value,'$.issue') LIKE '读取目标失败（%')"""

_LEGACY_MISSING_THREAD = "已绑定的任务会话已不存在"
_LEGACY_MISSING_PROJECT = "工作台中找不到这张卡绑定的项目"
_LEGACY_PROJECTION_FAILURE = f"""
    json_extract(t.policy_override_json,'$.workspace_run.status')='failed'
    AND json_extract(t.policy_override_json,'$.workspace_run.failure_kind')='startup'
    AND json_extract(t.policy_override_json,'$.workspace_run.handoff') IS NULL
    AND json_extract(t.policy_override_json,'$.workspace_run.delivery_checked_at') IS NULL
    AND ((json_extract(t.policy_override_json,'$.workspace_run.reason')='{_LEGACY_MISSING_THREAD}'
          AND json_extract(t.policy_override_json,'$.workspace_run.run') IS NOT NULL)
         OR (json_extract(t.policy_override_json,'$.workspace_run.reason')='{_LEGACY_MISSING_PROJECT}'
             AND json_extract(t.policy_override_json,'$.workspace_run.run') IS NULL
             AND json_extract(t.policy_override_json,'$.workspace_run.head') IS NULL))"""

_BROWSER_RECOVERY = """json_extract(t.policy_override_json,'$.deliverable')='browser'
    AND json_extract(t.policy_override_json,'$.workspace_run.status')='review'
    AND json_extract(t.policy_override_json,'$.workspace_run.head') IS NOT NULL
    AND (json_extract(t.policy_override_json,'$.workspace_run.missing_browser_contract')=1
         OR json_extract(t.policy_override_json,'$.workspace_run.reason')='缺少对应的原始业务验收断言')"""

_ENVIRONMENT_RECOVERY = """json_extract(t.policy_override_json,'$.workspace_run.status') IN ('failed','review')
    AND json_extract(t.policy_override_json,'$.workspace_run.failure_kind')='environment'
    AND json_extract(t.policy_override_json,'$.workspace_run.profile_key') IS NOT NULL"""

_COMMAND_RECOVERY = """json_extract(t.policy_override_json,'$.workspace_run.status') IN ('failed','review')
    AND json_extract(t.policy_override_json,'$.workspace_run.head') IS NOT NULL
    AND (json_extract(t.policy_override_json,'$.workspace_run.command_recovery') IS NOT NULL
         OR json_extract(t.policy_override_json,'$.workspace_run.reason') LIKE '原卡命令未匹配%'
         OR json_extract(t.policy_override_json,'$.workspace_run.reason') LIKE '缺少对应的原始业务验收断言%'
         OR json_extract(t.policy_override_json,'$.workspace_run.reason') LIKE '尚无可执行的原卡验收%'
         OR json_extract(t.policy_override_json,'$.workspace_run.reason') LIKE '%缺少可交回的宿主检查%')"""

_POLLABLE = f"""json_extract(t.policy_override_json,'$.workspace_run.status')
                IN ('queued','starting','running','waiting','stopping','checking')
               OR (json_extract(t.policy_override_json,'$.workspace_run.status')='review'
                   AND json_extract(t.policy_override_json,'$.workspace_run.delivery_checked_at') IS NULL
                   AND json_extract(t.policy_override_json,'$.workspace_run.run') IS NOT NULL)
               OR (json_extract(t.policy_override_json,'$.workspace_run.status')='review'
                   AND json_extract(t.policy_override_json,'$.workspace_run.host_read_retry_at') IS NULL
                   AND {_RETRYABLE_READ})
               OR (json_extract(t.policy_override_json,'$.workspace_run.status')='failed'
                   AND json_extract(t.policy_override_json,'$.workspace_run.failure_kind')='plan'
                   AND json_extract(t.policy_override_json,'$.workspace_run.blocked_before_start')=1
                   AND (json_extract(t.policy_override_json,'$.verification_profile') IS NOT NULL
                        OR json_extract(t.policy_override_json,'$.deliverable')='browser'))
               OR ({_ENVIRONMENT_RECOVERY})
               OR ({_COMMAND_RECOVERY})
               OR (json_extract(t.policy_override_json,'$.workspace_run.status')='failed'
                   AND json_extract(t.policy_override_json,'$.workspace_run.integration_conflict') IS NOT NULL
                   AND json_extract(t.policy_override_json,'$.workspace_run.conflict_resolution') IS NULL
                   AND json_extract(t.policy_override_json,'$.workspace_run.conflict_examined') IS NULL)
               OR (json_extract(t.policy_override_json,'$.workspace_run.status')='review'
                   AND json_extract(t.policy_override_json,'$.workspace_run.scope_confirmed')=1)
               OR ({_LEGACY_PROJECTION_FAILURE})
               OR ({_BROWSER_RECOVERY})"""


def legacy_projection_failure(job):
    if (job.get("status") != "failed" or job.get("failure_kind") != "startup"
            or job.get("handoff") or job.get("delivery_checked_at")):
        return False
    if job.get("run"):
        return job.get("reason") == _LEGACY_MISSING_THREAD
    return job.get("reason") == _LEGACY_MISSING_PROJECT and not job.get("head")


def _retain_projection_failure(job, row):
    job["projection_recovery"] = {"reason": job["reason"], "at": row["updated_at"]}
    job.pop("failure_kind", None)


def _workspace_base(root, integration_branch):
    for ref in ("refs/heads/" + integration_branch, "HEAD"):
        result = subprocess.run(["git", "-C", root, "rev-parse", "--verify", ref + "^{commit}"],
                                capture_output=True, text=True)
        if result.returncode == 0:
            return result.stdout.strip()
    return None


def _dispatch_base(row, job, baselines):
    if job.get("repair_head") or job.get("continuation"):
        return job.get("base")  # Keep the original comparison base for recovery.
    project = row["project_id"]
    if project not in baselines:
        baselines[project] = _workspace_base(row["repo_path"], row["integration_branch"])
    latest = baselines[project]
    if job.get("planned") and (base := job.get("base")):
        if not latest or subprocess.run(
            ["git", "-C", row["repo_path"], "merge-base", "--is-ancestor", base, latest],
            capture_output=True,
        ).returncode:
            return base
        # A prior write to the same files has merged. Start from its result.
    return latest


def _delivery_deadline(db, row, policy):
    try:
        submitted = original_submission(db, row, policy)
        return _timestamp(datetime.fromisoformat(submitted) + timedelta(seconds=DELIVERY_BUDGET_SECONDS))
    except (TypeError, ValueError, OverflowError):
        return None


def _request_text(adapters, db, row, job, policy, *, deadline):
    scoped_request = policy.get("execution_request")
    text = scoped_request or row["raw_request"] or row["description"] or row["title"]

    step = policy.get("plan_step")
    if step:
        context = "本期执行范围：" if scoped_request else "原需求（上下文）："
        text = ("本次工作项：" + step["title"] + "\n本卡交付：" + step["output"] +
                "\n项目判断：" + step["architecture"] + "\n" + context + text +
                "\n用途与验收：" + _json(step["usage"]))
    if intent_for(row, policy) == "verify":
        text += "\n交付逐项验证报告。记录原始场景、预期、实测、环境以及未执行项。"
    if name := policy.get("verification_profile"):
        text += "\n目标验收配置：" + name + "。宿主按这一配置独立核对。"
    if observations := policy.get("observations"):
        text += "\n按原始断言调用 autoloop_tasks(action=observe, observation=...) 取得本轮宿主读回：" + _json(observations)
    if target := policy.get("availability_target"):
        text += "\n交付目标：" + _json(target) + "。集成后由发布或验收宿主回读实际可用结果。"
    resolution = job.get("conflict_resolution")
    if resolution:
        text = (
            "接续原任务的合并冲突。原候选 " + resolution["head"] + "，已验证的集成基线 "
            + resolution["baseline"] + "。在当前独立工作树以原候选为 HEAD，"
            "将上述基线合并进来并保留两边修改。只解决这些文件中的冲突："
            + "、".join(resolution["paths"])
            + "。提交合并结果并保留原候选为祖先。保持原卡的业务断言，"
              "保留原回执，报告受这次冲突影响的原断言和实际结果。交付后由宿主复验。"
            + "\n原任务：" + text
        )
    if job.get("integration_check"):
        text += "\n这是整合验收。只在原用户入口核对所有步骤合成后的结果。"
    scope = None if resolution else task_write_scope(row, policy)
    if scope:
        text += "\n允许修改的仓库路径：" + ", ".join(scope)
    elif scope == ():
        text += "\n本步只读取仓库。"
    dependencies = policy.get("dependency_reasons", {})
    if dependencies:
        inputs = []
        for blocker, reason in dependencies.items():
            upstream = db.execute(
                f"""SELECT b.title,b.policy_override_json,({manual_closeout_sql('b')}) AS closeout
                    FROM tasks b WHERE b.id=?""",
                (blocker,),
            ).fetchone()
            previous = json.loads(upstream["policy_override_json"])
            receipt = previous.get("workspace_run", {})
            closeout = json.loads(upstream["closeout"]) if upstream["closeout"] else {}
            input_kind = policy.get("dependency_inputs", {}).get(blocker)
            consumes = policy.get("dependency_consumes", {}).get(blocker)
            inputs.append({
                "task": adapters.public_key(blocker), "title": upstream["title"], "requires": reason,
                **({"input": input_kind} if input_kind else {}),
                **({"consumes": consumes} if consumes else {}),
                "output": previous.get("plan_step", {}).get("output"),
                "integration": receipt.get("integration"),
                "evidence": receipt.get("evidence"),
                "result": closeout.get("note", (receipt.get("message") or {}).get("preview")),
                **({"business_choice": closeout["business_choice"]} if "business_choice" in closeout else {}),
            })
        text += "\n已交付的前置产物：" + _json(inputs)
    answers = [answer for answer in policy.get("business_answers", {}).values()
               if answer["spec_version"] == row["spec_version"]]
    if answers:
        text += "\n本规格已答复的业务决定：" + _json(answers)
    history = policy.get("execution_history", [])
    previous = history[-1] if history else {}
    reason = previous.get("reason") or policy.get("retry_context")
    if reason:
        text += "\n上次执行结果：" + reason
    if head := previous.get("head") or policy.get("retry_candidate"):
        text += "\n上次候选提交：" + head + "。核对后复用相关改动。"
    if job.get("continuation") or job.get("repair_head"):
        text += (
            "\n接续当前已确认的规格版本 " + str(row["spec_version"])
            + "，原比较基线 " + job["base"]
            + "。仅完成本卡剩余交付，并按原断言提交宿主复验。"
        )
    if job.get("repair_head"):
        failure = next((entry for entry in reversed(history) if entry.get("failure_kind") == "business"), {})
        failures = {
            "assertion": failure.get("failed_assertion"),
            "observations": [item for item in failure.get("observations", []) if not item["passed"]],
            "scenarios": [item for item in (failure.get("outcome") or {}).get("scenarios", [])
                          if item["status"] == "failed"],
            "evidence": failure.get("evidence"),
        }
        if failure:
            text += "\n原始宿主断言失败回执（沿用原验收条件）：" + _json(failures)
    if notes := pinned_notes(db, row["id"]):
        text += "\n本卡置顶备注（作为现有权限和验收条件内的参考）：" + json.dumps(
            notes, ensure_ascii=False
        )
    if deadline:
        text += "\n原需求交付时钟（UTC，含排队和宿主验收）：" + _json({"delivery_deadline_at": deadline})
    if baseline_suite := project_verification(row["slug"], row["repo_path"]):
        text += "\n项目回归档案：" + baseline_suite["name"] + "。宿主在独立检出中运行适用的项目回归测试。"
    entry = workspace_check_entry(json.loads(row["policy_json"]), row["id"], row["spec_version"])
    if bindings := entry.get("manual_checks"):
        text += "\n下列原卡验收项已绑定宿主自动检查。实现时保留对应的测试入口：" + _json(bindings)
    project = json.loads(row["policy_json"])
    effective = workspace_host_check(row, policy, project)
    check_count = len(effective.get("commands", ())) + len(effective.get("assertions", ()))
    if check_count or (workspace_code_implementation(row, policy) and policy.get("verification_profile")):
        if check_count:
            binding = "" if effective.get("automatic") else "已登记"
            text += f"\n宿主将独立执行本卡当前规格{binding}的 {check_count} 项检查。交回时标明待宿主验收项。"
        if effective.get("automatic") or adapters.workspace_check_revision(row["policy_json"], row["id"], row["spec_version"]):
            text += ("\n提交候选且工作树干净后，可调用 autoloop_tasks(action=check) 执行原卡检查或读取同一候选的通过回执。"
                     "检查仍在运行可按原请求读取结果。检查不可用时保留已提交候选，正常结束并说明检查状态，宿主会接续验收。"
                     "集成及目标入口可用性由宿主另行验收。")
    text += (
        "\n交回条件：复用同一候选、同一断言在有效环境中的通过证据。"
        "按原卡断言给出最小可验证结果后立即交回。"
        "仅在有具体受影响的用户行为及未覆盖的断言时追加检查，先指出两者，再补最小检查。"
        "证据不足或已超预算时，如实记录当前状态，继续完成原业务验证。"
    )
    return text


def continuation_delivered(ledger, thread, run):
    """Read the current run binding and its delivery receipt in one snapshot."""
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        matches = db.execute(
            """SELECT id, state, spec_version, completed_at, policy_override_json
               FROM tasks WHERE state='Done'
                 AND json_extract(policy_override_json,'$.workspace_run.thread')=?
                 AND json_extract(policy_override_json,'$.workspace_run.run')=?""",
            (thread, run),
        )
        for task in matches:
            target = availability(db, task, json.loads(task["policy_override_json"]))
            if delivered_at(task, target) is not None:
                return True
        return False


def _project_context_text(snapshot):
    if snapshot.commit is None:
        return ""
    sections = {
        "项目约定（SOUL）": {},
        "项目事实（MEMORY，按来源和适用范围核对）": {},
        "项目技能（按任务范围匹配）": {},
    }
    guidance, facts, skills = sections.values()
    for asset in snapshot.assets:
        if asset.path == "SOUL.md":
            guidance[asset.path] = asset.text
        elif asset.path.startswith("skills/"):
            skills[asset.path] = asset.text
        else:
            facts[asset.path] = asset.text
    if not snapshot.assets and not snapshot.truncated:
        return ""
    text = f"\n项目资料 Git 版本（Project Bot assets）：{snapshot.commit}"
    if snapshot.truncated:
        text += "。部分资料超出上下文读取上限。"
    text += "\n按本卡已有权限和写入范围使用项目资料，按原卡验收条件完成交付，保留宿主独立验收。"
    return text + "".join(
        f"\n{label}：{json.dumps(items, ensure_ascii=False)}"
        for label, items in sections.items() if items
    )


def _still_starting(ledger, reserved, request):
    with closing(ledger._connect()) as db:
        current = db.execute(
            """SELECT t.*, p.slug, p.repo_path, p.client_scope AS project_client_scope
               FROM tasks t JOIN projects p ON p.id=t.project_id WHERE t.id=?""",
            (reserved["id"],),
        ).fetchone()
    if current is None or any(current[key] != reserved[key] for key in (
        "project_id", "slug", "repo_path", "client_scope", "project_client_scope",
        "spec_version", "write_scope_json",
    )):
        return False
    job = json.loads(current["policy_override_json"]).get("workspace_run", {})
    return (job.get("status") == "starting" and job.get("thread") == request["thread"]
            and job.get("key", job.get("thread")) == request["attempt"]
            and job.get("fencing_epoch") == request.get("fencing_epoch"))


def _queue_wait(db, row, policy, reason, now):
    job = policy["workspace_run"]
    if job.get("queue_wait") != reason:
        if reason:
            job["queue_wait"] = reason
            record_dispatch_wait(db, row, job.get("key", job["thread"]), reason, _timestamp(now))
        else:
            job.pop("queue_wait", None)
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (_json(policy), row["id"]))


def _continue_conflict(adapters, ledger, db, row, policy):
    job = policy["workspace_run"]
    conflicts = adapters.integration_conflicts(job, row["spec_version"], job.get("head"))
    if not conflicts or not (baseline := adapters.current_integration_base(row)):
        return
    receipt = next((item for item in reversed(conflicts) if item["baseline"] == baseline), None)
    if receipt is None:
        # Try the immutable original on the new baseline before requesting edits.
        if job.get("integration_recheck", {}).get("current") != baseline:
            job.update(status="checking", recheck_head=job["head"], reason=_integration_recheck(job, conflicts, baseline))
            _save(ledger, db, row, policy)
        return
    try:
        resolution = adapters.resolution_for(row, job, receipt)
    except (OSError, ValueError, subprocess.SubprocessError):
        return
    if resolution is None:
        job["conflict_examined"] = {"head": job["head"], "baseline": baseline}
        _save(ledger, db, row, policy)
        return
    policy.setdefault("execution_history", []).append({
        field: job[field] for field in ("thread", "run", "profile", "status", "reason", "head",
                                        "worktree", "message", "outcome", "handoff", "evidence", "task_type") if field in job
    })
    policy["workspace_reworks"] = policy.get("workspace_reworks", 0) + 1
    for field in ("run", "fencing_epoch", "handoff", "failure_kind", "pending_delivery", "delivery_checked_at",
                  "next_action", "preflight_passed", "verification_retry"):
        job.pop(field, None)
    job.update(
        key="resolve-" + job.get("key", job["thread"]), status="queued", phase=None,
        resume_worktree=job["worktree"], repair_head=job["head"], conflict_resolution=resolution,
        reason="已保留原候选和回执，等待接续解决合并冲突",
    )
    _save(ledger, db, row, policy)


def _auto_candidates(policy):
    start = policy.get("start_request", {})
    job = policy["workspace_run"]
    if (start.get("agent") != "auto" or job.get("run") or job.get("resume_worktree")
            or (job.get("repair_head") and not job.get("continuation"))
            or job["profile"]["provider"] in ("workspace", "host")):
        return ()
    # Older starts saved only the initial selection. The original identities of
    # their other authorized candidates cannot be recovered from the request hash.
    candidates = start.get("auto_candidates") or ({**job["profile"], "index": 0},)
    if interruption := job.get("continuation"):
        old = interruption["profile"]
        alternatives = [candidate for candidate in candidates if not candidate.get("excluded")
                        and (candidate["provider"], candidate["model"]) != (old["provider"], old["model"])]
        if alternatives:
            return alternatives
    return candidates


def _changed_environment(adapters, row, policy, contract):
    job = policy["workspace_run"]
    if (job["status"] not in ("failed", "review") or job.get("failure_kind") != "environment"
            or not job.get("profile_key") or job.get("recheck_profile_key")
            or row["paused"] or dispatch_paused(row["policy_json"], policy)):
        return None
    name = contract.get("verification_profile")
    profile = verification_profile(row["policy_json"], name) if name else None
    if profile and adapters.profile_key(name, profile) != job["profile_key"]:
        return name, profile
    return None


def _candidate_recovery_key(adapters, row, policy, now):
    job = policy["workspace_run"]
    if (job["status"] not in ("failed", "review") or not job.get("head") or not job.get("thread")
            or row["state"] in ("Done", "Cancelled") or row["archive"] or row["paused"]
            or dispatch_paused(row["policy_json"], policy)
            or job.get("candidate_spec_version", row["spec_version"]) != row["spec_version"]
            or (job.get("handoff") and job["handoff"].get("spec_version") != row["spec_version"])
            or job.get("failure_kind") in ("business", "integration", "write_scope", "budget_exceeded")
            or job.get("manual_acceptance_gate") or job.get("live_readback_gate")
            or job.get("missing_browser_contract")):
        return None
    previous = job.get("command_recovery")
    if not previous and not (job.get("reason") or "").startswith((
        "原卡命令未匹配", "缺少对应的原始业务验收断言", "尚无可执行的原卡验收",
    )) and "缺少可交回的宿主检查" not in (job.get("reason") or ""):
        return None
    if not (environment := adapters.candidate_check_environment(row, policy)):
        return None
    if previous and previous.get("environment") == environment:
        if not previous.get("next_at") or previous["next_at"] > _timestamp(now):
            return None
        cycle = previous["next_at"]
    else:
        cycle = "environment"
    return suite_identity("host-recovery", [row["id"], row["spec_version"], job["head"], environment, cycle])


def _needs_usage_snapshot(adapters, db, project_roots=None):
    rows = db.execute(f"""SELECT t.id,t.spec_version,t.policy_override_json,p.policy_json,p.paused,p.repo_path FROM tasks t
        JOIN projects p ON p.id=t.project_id
        WHERE json_extract(t.policy_override_json,'$.start_request.agent')='auto'
          AND (json_extract(t.policy_override_json,'$.workspace_run.status')='queued'
               OR ({_ENVIRONMENT_RECOVERY}))""")
    for row in rows:
        policy = json.loads(row["policy_override_json"])
        job = policy["workspace_run"]
        if (row["paused"] or dispatch_paused(row["policy_json"], policy) or policy.get("automation_hold")
                or (project_roots is not None and row["repo_path"] not in project_roots)
                or not _auto_candidates(policy)):
            continue
        if job["status"] == "queued":
            return True
        contract = workspace_contract(row, policy, row["policy_json"])
        if not job.get("head") and _changed_environment(adapters, row, policy, contract):
            return True
    return False


def poll(adapters, ledger, *, project_roots=None, usage_snapshot=None):
    """Reserve capacity before returning a launch. Reconcile only bound attempts."""
    enabled = "json_extract(p.policy_json,'$.auto_pickup.enabled')=1"
    with closing(ledger._connect()) as db:
        auto = any(project_roots is None or row["repo_path"] in project_roots for row in db.execute(
            f"""SELECT p.repo_path FROM projects p WHERE {enabled} AND NOT p.paused
                AND json_extract(p.policy_json,'$.dispatch_paused') IS NULL
                AND json_extract(p.policy_json,'$.auto_pickup.agent')='auto'
                AND EXISTS (SELECT 1 FROM tasks t WHERE t.project_id=p.id
                    AND t.state IN ('Backlog','Todo','Ready') AND t.archetype IS NULL
                    AND json_extract(t.policy_override_json,'$.workspace_run') IS NULL
                    AND json_extract(t.policy_override_json,'$.start_request') IS NULL
                    AND json_extract(t.policy_override_json,'$.inbox.tracking_only') IS NOT 1
                    AND COALESCE(json_extract(t.policy_override_json,'$.lane'),'run_queue')='run_queue')"""
        ))
        read_usage = bool(usage_snapshot and (auto or _needs_usage_snapshot(adapters, db, project_roots)))
        snapshot = usage_snapshot() if read_usage else None
        live_wait = db.execute("""SELECT 1 FROM tasks WHERE state='InReview'
            AND json_extract(policy_override_json,'$.workspace_run.live_readback_gate') IS NOT NULL LIMIT 1""").fetchone()
    if live_wait:
        _listen_for_live_evidence(adapters, ledger)
    runtime_path = ledger.path.parent / "native-runner.json"
    runtime, fallback = None, None
    with ledger._write() as db:
        adapters.backfill_pickup_lanes(db)
        for row in db.execute(_LIVE_RECHECKS).fetchall():
            _claim_live_recheck(adapters, ledger, db, row)
        rows = db.execute(f"""
            SELECT t.*,p.slug,p.client_scope AS project_client_scope,p.repo_path,p.integration_branch,
                   p.default_branch,p.paused,p.policy_json,p.policy_json AS project_policy,p.max_concurrent FROM tasks t
            JOIN projects p ON p.id=t.project_id
            WHERE t.state != 'Cancelled' AND (({_POLLABLE}) OR (
                {enabled} AND NOT p.paused AND json_extract(p.policy_json,'$.dispatch_paused') IS NULL
                AND t.state IN ('Backlog','Todo','Ready') AND t.archetype IS NULL
                AND json_extract(t.policy_override_json,'$.workspace_run') IS NULL
                AND json_extract(t.policy_override_json,'$.start_request') IS NULL
            ))
            ORDER BY ({_POLLABLE}) DESC,t.priority,t.rowid""").fetchall()
        usage, active, repositories = {}, {}, {}

        def repository(row):
            root = Path(row["repo_path"]).resolve()
            if root not in repositories:
                try:
                    repositories[root] = WorktreeManager._common_dir(root)
                except (OSError, subprocess.SubprocessError):
                    repositories[root] = root
            return repositories[root]

        for native in db.execute(f"""SELECT t.*, r.allowed_policy_json, p.repo_path FROM runs r
            JOIN tasks t ON t.id=r.task_id JOIN projects p ON p.id=t.project_id
            WHERE r.runner_type <> 'workspace'
              AND r.dispatch_state IN ({','.join('?' for _ in NATIVE_OCCUPIED)})""", NATIVE_OCCUPIED):
            project = native["project_id"]
            usage[project] = usage.get(project, 0) + 1
            settings = json.loads(native["policy_override_json"])
            scope = task_write_scope(native, settings)
            reserved = json.loads(native["allowed_policy_json"]).get("dispatch_write_scope")
            if scope is not None and reserved:
                scope = tuple(dict.fromkeys((*scope, *reserved)))
            active.setdefault(repository(native), []).append((settings.get("serial_group"), scope))
        for row in rows:
            policy = json.loads(row["policy_override_json"])
            job = policy.get("workspace_run", {})
            if job.get("status") in WORKSPACE_OCCUPIED or (
                project_roots is not None and job.get("run") and legacy_projection_failure(job)
            ):
                active.setdefault(repository(row), []).append(
                    (policy.get("serial_group"), task_write_scope(row, policy))
                )
                project = row["project_id"]
                usage[project] = usage.get(project, 0) + 1
        result = []
        preflight = {}
        starting = {}
        missing_project = False
        baselines = {}
        baseline_lags = {}
        histories = {}
        project_settings = {}
        now = ledger._clock()
        drain = active_drain(ledger, now)
        drain_expires = datetime.fromisoformat(drain["expires_at"]) if drain else None
        for row in rows:
            policy = json.loads(row["policy_override_json"])
            job = policy.get("workspace_run")
            fresh_pickup = job is None
            project = row["project_id"]
            if project in project_settings:
                updated = _json(project_settings[project])
                row = {**dict(row), "policy_json": updated, "project_policy": updated}
            else:
                project_settings[project] = json.loads(row["policy_json"])
            settings = project_settings[project]
            if fresh_pickup:
                if (usage.get(project, 0) >= row["max_concurrent"]
                        or not adapters.project_pickup_candidate(row, policy)
                        or dispatch_paused(row["policy_json"], policy)
                        or db.execute(f"SELECT 1 FROM tasks t WHERE t.id=? AND EXISTS ({outstanding()})",
                                      (row["id"],)).fetchone()):
                    continue
                if reason := budget_reason(db, row, policy, now, new_attempt=True):
                    trip_budget(db, row, policy, reason, now)
                    continue
                if runtime is None:
                    try:
                        runtime = config(runtime_path) if runtime_path.exists() else {}
                    except (OSError, ValueError):
                        runtime = {}
                    fallback = adapters.agents(runtime_path).get("default")
                if ((row["source_type"] == "panel_intake" and row["parent_task_id"])
                        or not uses_workspace(runtime, policy, row["policy_json"])):
                    continue
                activation = settings["auto_pickup"]
                start = adapters.project_pickup_request(db, row, policy, activation, runtime, row["policy_json"], now)
                if not start or not uses_workspace(runtime, policy, row["policy_json"]):
                    continue
                if start["agent"] == "auto" and usage_snapshot and not read_usage and start.get("auto_candidates"):
                    continue
                policy["start_request"] = start
                job = policy["workspace_run"] = workspace_request(row, project, start["key"], start["profile"])
                job["task_type"] = policy["task_type"] = task_type(row, policy)
                if job["profile"]["provider"] == "workspace":
                    job["fallback"] = fallback
            project_pickup = (policy.get("start_request") or {}).get("scope") == "project"
            if project_pickup and job["status"] == "queued" and adapters.pickup_issue(policy):
                continue
            repo = repository(row)
            contract = workspace_contract(row, policy, row["policy_json"])
            if (project_roots is not None and row["repo_path"] not in project_roots
                    and job["status"] != "checking"
                    and not job.get("command_recovery")
                    and not host_only_verification(row, contract, row["policy_json"])):
                missing_project = True
                continue
            legacy_failure = legacy_projection_failure(job)
            if legacy_failure and project_roots is None:
                continue
            if not policy.get("automation_hold") and (reason := budget_reason(
                db, row, policy, now, new_attempt=job["status"] == "queued" or legacy_failure
            )):
                if job["status"] == "checking":
                    job.update(status="stopping", stop_host_check=True)
                elif job["status"] in ("starting", "running", "waiting"):
                    job["status"] = "stopping"
                trip_budget(db, row, policy, reason, now)
                if job["status"] != "stopping":
                    continue
            if policy.get("automation_hold") and job["status"] != "stopping":
                continue
            diagnosis = adapters.budget_tail(db, row, policy, now)
            if drain and ledger._clock() >= drain_expires:
                drain = None
            stale_drain = policy.get("workspace_release_drain") and (
                job["status"] != "queued" or policy["workspace_release_drain"] != drain
            )
            if not fresh_pickup and (diagnosis != policy.get("budget_tail") or stale_drain):
                if diagnosis != policy.get("budget_tail"):
                    policy["budget_tail"] = diagnosis
                if stale_drain:
                    del policy["workspace_release_drain"]
                # A diagnostic does not change the task version used to fence verification.
                db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                           (_json(policy), row["id"]))
            was_checking = job["status"] == "checking"
            group = policy.get("serial_group")
            scope = task_write_scope(row, policy)
            can_check = (usage.get(project, 0) < row["max_concurrent"]
                         and not wait_for_scope(group, scope, active.get(repo, ())))
            if can_check and not drain and (recovery_key := _candidate_recovery_key(adapters, row, policy, now)):
                # Use the same transactional reservation as explicit recheck.
                _, review = _reserve_recheck(adapters, ledger, db, row, policy, recovery_key, None, automatic=True)
                if review:
                    job = policy["workspace_run"]
            if (job["status"] == "review" and job.get("head") and job.get("run")
                    and job.get("candidate_spec_version") == row["spec_version"]
                    and (job.get("missing_browser_contract") or job.get("reason") == "缺少对应的原始业务验收断言")
                    and can_check
                    and not dispatch_note(row, contract, row["policy_json"])):
                job.pop("missing_browser_contract", None)
                job.update(status="checking", failure_kind=None, next_action=None,
                           recheck_head=job["head"], reason="验收断言已补齐，复验原候选",
                           retry_observations=[check["id"] for check in contract.get("observations", [])])
                _save(ledger, db, row, policy)
            if (job["status"] == "review" and job.get("delivery_checked_at")
                    and not job.get("host_read_retry_at") and can_check):
                failed = [obs["id"] for obs in job.get("observed", []) if obs.get("issue") in ("浏览器没有返回页面读数", CONSOLE_ERROR)
                          or str(obs.get("issue", "")).startswith("读取目标失败（")]
                if failed:
                    job.update(status="checking", host_read_retry_at=_timestamp(ledger._clock()),
                               retry_observations=failed, previous_observations=job["observed"],
                               pending_delivery={k:job[k] for k in ("message","worktree") if k in job})
                    _save(ledger, db, row, policy)
            if job["status"] == "review" and job.get("scope_confirmed"):
                if not can_check:
                    continue
                job.pop("scope_confirmed")
                job.update(status="checking", recheck_head=job["head"], reason="修改范围已补齐，复验原候选")
                _save(ledger, db, row, policy)
            if job["status"] == "failed" and job.get("failure_kind") == "integration":
                if row["paused"] or dispatch_paused(row["policy_json"], policy) or not can_check:
                    continue
                if not job.get("conflict_resolution") and not job.get("conflict_examined"):
                    _continue_conflict(adapters, ledger, db, row, policy)
                if job["status"] == "failed":
                    continue
            if job["status"] == "failed" and job.get("failure_kind") == "plan":
                # Verification configuration never holds a card back. Resume it and
                # let verification report honestly on whatever it can run.
                job.update(status="queued", reason="验收条件已补齐，恢复原任务", failure_kind=None, next_action=None)
                _save(ledger, db, row, policy)
            if can_check and (changed := _changed_environment(adapters, row, policy, contract)):
                name, profile = changed
                if (job.get("run") and not job.get("head")) or (
                    job.get("head") and job.get("candidate_spec_version", row["spec_version"]) != row["spec_version"]
                ):
                    continue
                if usage_snapshot and not read_usage and not job.get("head") and _auto_candidates(policy):
                    # The effective contract changed while this poll was reading its inputs.
                    continue
                conflicts = adapters.integration_conflicts(job, row["spec_version"], job.get("head"))
                baseline = adapters.current_integration_base(row) if conflicts else None
                if failure := adapters.retained_integration_failure(conflicts, baseline, adapters.integration_assertion_key(row)):
                    job.update(failure, next_action="integration")
                    _save(ledger, db, row, policy)
                    continue
                previous_failure = {field: job[field] for field in (
                    "thread", "key", "run", "head", "status", "failure_kind", "profile", "profile_key", "reason",
                    "routing_receipt", "evidence",
                ) if field in job}
                if not job.get("run") and job.get("repair_head"):
                    history = policy.get("execution_history", [])
                    previous = history[-1] if history else {}
                    prior_outcome = previous.get("outcome", {})
                    if (not job.get("resume_worktree") or previous.get("head") != job["repair_head"]
                            or previous.get("thread") != job["thread"]
                            or not previous.get("run") or prior_outcome.get("profile") != name
                            or prior_outcome.get("revision") == profile["revision"]
                            or [case["id"] for case in prior_outcome.get("scenarios", [])] != profile["scenarios"]):
                        continue
                    job.update(run=previous["run"], head=job.pop("repair_head"),
                               worktree=job.pop("resume_worktree"), candidate_spec_version=row["spec_version"])
                    if "message" in previous:
                        job["message"] = previous["message"]
                reason = (_integration_recheck(job, conflicts, baseline) if conflicts
                          else "验收配置已更新，恢复原任务")
                policy.setdefault("environment_failures", []).append({**previous_failure, "at": row["updated_at"]})
                job.pop("profile_key", None)
                job.pop("browser_unverified", None)
                job.update(status="checking" if job.get("head") else "queued", phase=None,
                           recheck_head=job.get("head"), reason=reason, failure_kind=None, next_action=None)
                _save(ledger, db, row, policy)
            if job["status"] == "failed" and not legacy_failure:
                continue
            if job["status"] == "checking" or job.get("stop_host_check"):
                if job["status"] == "checking" and not was_checking:
                    usage[project] = usage.get(project, 0) + 1
                    active.setdefault(repo, []).append((group, scope))
                if job.get("stop_host_check") or not _review_backing_off(row, job, now):
                    adapters._schedule_review(ledger, row["id"], job["thread"])
                continue
            retry_projection = legacy_failure and not job.get("run")
            if job["status"] == "queued" or retry_projection:
                # Legacy lane backfill parks cards for project pickup, but an
                # exact start request can still launch them.
                if (policy.get("lane") in ("external_wait", "roadmap")
                        and (project_pickup or policy.get("manual_gate") or policy.get("deferred_scope")
                             or row["archetype"] == "human")):
                    continue
                if project_pickup:
                    if adapters.pickup_issue(policy):
                        continue
                    if project not in baseline_lags:
                        baseline_lags[project] = adapters.project_pickup_lag(row)
                    if baseline_lags[project] > 0:
                        continue
                if reason := budget_reason(db, row, policy, now, new_attempt=True):
                    trip_budget(db, row, policy, reason, now)
                    continue
                if row["paused"] or dispatch_paused(row["policy_json"], policy):
                    if not fresh_pickup:
                        _queue_wait(db, row, policy, "paused", now)
                    continue
                if db.execute(
                    f"SELECT 1 FROM tasks t WHERE t.id=? AND EXISTS ({outstanding()})", (row["id"],)
                ).fetchone():
                    if not fresh_pickup:
                        _queue_wait(db, row, policy, "prerequisite", now)
                    continue
                if usage.get(project, 0) >= row["max_concurrent"]:
                    if not fresh_pickup:
                        _queue_wait(db, row, policy, "project_slots", now)
                    continue
                host_entry = (workspace_host_check(row, policy, settings)
                              if workspace_code_implementation(row, policy) else {})
                # Command and check registration is advisory here. A card always
                # starts; the review records what verification could not cover.
                note = (workspace_host_check_note(row, policy, settings, entry=host_entry)
                        or dispatch_note(row, policy, row["policy_json"]) or None)
                if note:
                    job["verification_note"] = note
                if target := workspace_release_target(row, policy, row["policy_json"]):
                    policy["availability_target"] = target
                    policy["workspace_release_managed"] = True
                    contract = {**contract, "availability_target": target}
                scope = task_write_scope(row, policy)
                if reason := wait_for_scope(group, scope, active.get(repo, ())):
                    if not fresh_pickup:
                        _queue_wait(db, row, policy, reason, now)
                    continue
                host_only = host_only_verification(row, policy, row["policy_json"])
                base = (job.get("base") if retry_projection else
                        _dispatch_base(row, job, baselines) if host_only or not drain else None)
                if host_only and base:
                    # An approved exact suite is the work for report-only cards.
                    # Persist the candidate before scheduling so a restart can resume it.
                    policy.pop("workspace_release_drain", None)
                    job.pop("queue_wait", None)
                    job["base"] = base
                    job.update(status="checking", phase="host_verification", run=None,
                               recheck_head=base, reason="宿主正在执行已登记的原始场景",
                               profile=HOST_VERIFICATION_PROFILE)
                    _save(ledger, db, row, policy)
                    usage[project] = usage.get(project, 0) + 1
                    active.setdefault(repo, []).append((group, scope))
                    adapters._schedule_review(ledger, row["id"], job["thread"])
                    continue
                if job["profile"] == HOST_VERIFICATION_PROFILE:
                    # This request authorized host verification without a model.
                    # Leave it queued until its candidate becomes available.
                    continue
                if drain:
                    if not fresh_pickup and policy.get("workspace_release_drain") != drain:
                        policy["workspace_release_drain"] = drain
                        db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                                   (_json(policy), row["id"]))
                    continue
                start = policy.get("start_request", {})
                if not retry_projection and (candidates := _auto_candidates(policy)):
                    if project not in histories:
                        histories[project] = route_history(db, project)
                    selected, receipt = decide(row, policy, candidates, histories[project], snapshot, now)
                    previous_receipt = job.get("routing_receipt")
                    job["routing_receipt"] = receipt
                    start["selection_reason"] = receipt["reason"]
                    if selected is None:
                        if fresh_pickup:
                            continue
                        if previous_receipt != receipt and job.get("queue_wait") == "model_capacity":
                            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                                       (_json(policy), row["id"]))
                        _queue_wait(db, row, policy, "model_capacity", now)
                        continue
                    job["profile"] = selected
                job.pop("queue_wait", None)
                if not job.get("repair_head"):
                    job["base"] = base
                if retry_projection:
                    _retain_projection_failure(job, row)
                active.setdefault(repo, []).append((group, scope))
                job["status"] = "starting"
                if host_entry.get("automatic"):
                    if assertions := host_entry.pop("assertions", []):
                        from ..daemon.local import LocalHost
                        from ..planner.validator import Criterion

                        host_settings = config(runtime_path) if runtime_path.exists() else {}
                        host = LocalHost(ledger.path.parent, ledger, host_settings, project)
                        checks = [Criterion.model_validate_json(_json(c)) for c in assertions]
                        host_entry["commands"].extend(map(list, host.protected_assertions(checks)))
                    settings.setdefault("workspace_checks", {})[row["id"]] = host_entry
                    updated = _json(settings)
                    db.execute("UPDATE projects SET policy_json=? WHERE id=?", (updated, project))
                    row = {**dict(row), "policy_json": updated, "project_policy": updated}
                    contract = workspace_contract(row, policy, updated)
                records.reserve(db, row, job, scope=scope, repository=repo, stamp=_timestamp(now))
                _save(ledger, db, row, policy)
                usage[project] = usage.get(project, 0) + 1
            if job["status"] == "starting" and (name := contract.get("verification_profile")):
                profile = verification_profile(row["policy_json"], name)
                if not profile:
                    # An unregistered profile is skipped, never a reason to stop the run.
                    job.pop("profile_key", None)
                    job["verification_note"] = f"项目尚未登记可用的验收配置 {name}，本次执行已跳过该配置"
                    contract = {key: value for key, value in contract.items() if key != "verification_profile"}
                    _save(ledger, db, row, policy)
                else:
                    key = adapters.profile_key(name, profile)
                    if job.get("preflight_passed") != key:
                        preflight[row["id"]] = (name, key, profile)
            deadline = _delivery_deadline(db, row, policy)
            if job["status"] == "starting":
                starting[row["id"]] = row
            result.append(
                {
                    "run": job.get("run"),
                    "attempt": job.get("key", job["thread"]),
                    "resume_worktree": job.get("resume_worktree"),
                    "check_worktree": job.get("check_worktree"),
                    "task": row["id"],
                    "thread": job["thread"],
                    "status": job["status"],
                    "phase": job.get("phase"),
                    "base": job.get("repair_head") or job.get("base"),
                    "fallback": job.get("fallback"),
                    "root": row["repo_path"],
                    "profile": job["profile"],
                    "title": " · ".join(filter(None, (
                        policy.get("task_number") or policy.get("linear_migration", {}).get("task_number"),
                        row["title"], ("第 " + str(len(policy["execution_history"]) + 1) + " 次执行")
                        if policy.get("execution_history") else None,
                    ))),
                    "observations": contract.get("observations", []),
                    "mode": policy.get("execution_mode", "implementation"),
                    "sources": policy.get("builder_sources", {}),
                    "acceptance": json.loads(row["acceptance_criteria_json"]),
                    **({"fencing_epoch": job["fencing_epoch"]} if "fencing_epoch" in job else {}),
                    **({"delivery_deadline_at": deadline} if deadline else {}),
                    "request": _request_text(adapters, db, row, job, contract, deadline=deadline),
                    "analysis": row["source_type"] == "graph_analysis",
                    **({"business_answer": job["business_answer"]}
                       if job["status"] == "waiting" and job.get("business_answer")
                       and not row["paused"] and not dispatch_paused(row["policy_json"], policy) else {}),
                }
            )
    jobs = []
    snapshots = {}
    for request in result:
        if request["task"] in preflight:
            name, key, profile = preflight[request["task"]]
            if failure := adapters.probe_profile(profile, request["root"], subprocess.DEVNULL):
                report(adapters, ledger, {**request, "status": "failed", "failure_kind": "environment",
                                "profile_key": key,
                                "reason": f"未进入要求的验收环境（{name}）：{failure}，Agent 尚未启动"})
                continue
            with ledger._write() as db:
                row = db.execute("SELECT * FROM tasks WHERE id=?", (request["task"],)).fetchone()
                policy = json.loads(row["policy_override_json"])
                job = policy.get("workspace_run", {})
                if (job.get("thread") != request["thread"] or job.get("status") != "starting"
                        or job.get("fencing_epoch") != request.get("fencing_epoch")
                        or job.get("key", job["thread"]) != request["attempt"]):
                    continue
                job["preflight_passed"] = key
                _save(ledger, db, row, policy)
        if reserved := starting.get(request["task"]):
            # Existing memory writers acquire the Bot lock before the ledger writer.
            # Only load for launch attempts, after committing the reservation.
            try:
                if reserved["client_scope"] != reserved["project_client_scope"]:
                    raise PermissionError("task does not belong to the project's client scope")
                scope = json.loads(reserved["write_scope_json"])
                if type(scope) is not list:
                    raise ValueError("expected task write scope paths")
                asset_key = (reserved["project_id"], reserved["slug"], reserved["repo_path"],
                             reserved["client_scope"], tuple(scope))
                if asset_key not in snapshots:
                    snapshots[asset_key] = adapters.project_assets(
                        BotStore(ledger.path.parent / "bots"), reserved["slug"],
                        project_id=reserved["project_id"], client_scope=reserved["client_scope"],
                        repo_path=reserved["repo_path"], write_scope=tuple(scope),
                    )
                snapshot = snapshots[asset_key]
                facts = adapters.receipt_facts(
                    ledger, reserved["project_id"], reserved["client_scope"], task=reserved
                )
            except (OSError, ValueError, subprocess.SubprocessError):
                if _still_starting(ledger, reserved, request):
                    report(adapters, ledger, {**request, "status": "failed", "failure_kind": "environment",
                                    "reason": "无法读取此项目的已提交 Bot 资料，Agent 尚未启动"})
                continue
            if not _still_starting(ledger, reserved, request):
                continue
            request["request"] += _project_context_text(snapshot)
            if facts:
                request["request"] += "\n" + facts
        jobs.append(request)
    return {"jobs": jobs, **({"diagnostic": "project_projection_missing"} if missing_project else {})}


def _save(ledger, db, row, policy):
    job = policy["workspace_run"]
    status = job["status"]
    if start := policy.get("start_request"):
        start["status"] = status
        start["profile"] = job["profile"]
    stamp = _timestamp(ledger._clock())
    if record := records.record_for(db, row, job):
        records.sync(db, record, job, stamp)
    else:
        record_workspace_attempt(db, row, job, stamp)
    state = "WaitingHuman" if policy.get("automation_hold") else STATES[status]
    db.execute(
        """UPDATE tasks SET policy_override_json=?,state=?,updated_at=?,version=version+1,
           completed_at=CASE WHEN ?='done' THEN COALESCE(completed_at,?) ELSE completed_at END WHERE id=?""",
        (_json(policy), state, stamp, status, stamp, row["id"]),
    )


def _listen_for_live_evidence(adapters, ledger):
    def consume():
        with ledger._write() as db:
            reviews = [_claim_live_recheck(adapters, ledger, db, row) for row in db.execute(_LIVE_RECHECKS).fetchall()]
        for review in filter(None, reviews):
            adapters._schedule_review(ledger, *review)

    try:
        listen_for_rechecks(ledger, lambda: _retry_ledger_write(adapters, consume))
    except OSError:
        _LOG.warning("Workspace evidence wake unavailable; queued receipts will be resumed by polling")


def _schedule_review(adapters, ledger, task, thread):
    # The ledger owns review progress. The OS lock only fences concurrent
    # workers and is released if the console exits during a check.
    locks = ledger.path.with_suffix(".workspace-review-locks")
    locks.mkdir(mode=0o700, exist_ok=True)
    fd = claim_lock(locks / (sha256(task.encode()).hexdigest() + ".lock"))
    if fd is None:
        return

    def current_job():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()
        return json.loads(row[0]).get("workspace_run", {}) if row else {}

    def cancelled():
        job = current_job()
        return job.get("thread") != thread or job.get("stop_host_check", False)

    def verify():
        context = adapters.cancel_check.set(cancelled)
        try:
            if not cancelled():
                adapters._reconcile_delivery(ledger, task, thread)
        finally:
            adapters.cancel_check.reset(context)
            try:
                if cancelled():
                    with ledger._write() as db:
                        row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
                        if row:
                            policy = json.loads(row["policy_override_json"])
                            job = policy.get("workspace_run", {})
                            if job.get("thread") == thread and job.pop("stop_host_check", False):
                                job.update(status="stopped", reason=policy.get("automation_hold", {}).get("reason", "项目急停，宿主验收已停止"))
                                _save(ledger, db, row, policy)
            finally:
                os.close(fd)
        if current_job().get("live_readback_gate"):
            _listen_for_live_evidence(adapters, ledger)

    try:
        Thread(target=verify, daemon=True, name="workspace-review").start()
    except RuntimeError:
        os.close(fd)
        raise


def handoff(adapters, ledger, data):
    unavailable = {"status": "unavailable", "candidate": None}
    fields = {"thread", "run", "worktree", "summary"}
    if (not isinstance(data, dict) or data.keys() - {"fencing_epoch"} != fields
            or any(not isinstance(data[key], str) or not data[key].strip() or "\0" in data[key] for key in fields)
            or not Path(data["worktree"]).is_absolute() or len(data["summary"]) > 500):
        return {**unavailable, "reason": "需要 thread、run、绝对路径 worktree 和 500 字以内的 summary"}
    if not records.valid_epoch(data):
        return {**unavailable, "reason": "fencing_epoch 必须是正整数"}
    scan_input(data["summary"])
    thread, run = data["thread"], data["run"]
    try:
        worktree = Path(data["worktree"]).resolve()
        # Serialize acceptance with T3 completion and other copies of this request.
        with ledger._write() as db:
            row = adapters.bound_workspace_run(db, thread, run)
            if row:
                policy = json.loads(row["policy_override_json"])
                job = policy["workspace_run"]
                record = records.record_for(db, row, job)
                rejection = records.stale_reason(db, row, record, data)
                if row["state"] == "Cancelled" or (
                    record and record["host_handle"] != run
                ):
                    rejection = rejection or "stale_attempt"
                task_id = row["id"]
            else:
                prior = records.historical_record(db, thread, run)
                rejection = "stale_attempt" if prior or "fencing_epoch" in data else None
                task_id = prior["task_id"] if prior else None
            if rejection:
                records.reject(db, task_id, "handoff", data, rejection, _timestamp(ledger._clock()))
                return {**unavailable, "reason": "执行纪元或任务规格已过期，未登记为当前执行",
                        "diagnostic": "stale_epoch"}
            if row is None:
                history = db.execute(
                    """SELECT attempt.value FROM tasks t,
                       json_each(t.policy_override_json,'$.execution_history') AS attempt
                       WHERE json_extract(attempt.value,'$.thread')=?
                         AND json_extract(attempt.value,'$.run')=?
                         AND json_extract(attempt.value,'$.handoff.spec_version')=t.spec_version LIMIT 2""",
                    (thread, run),
                ).fetchall()
                if len(history) != 1:
                    raise ValueError("当前会话和运行未绑定唯一的执行中任务")
                return _accepted_handoff(json.loads(history[0][0]), worktree)
            if accepted := job.get("handoff"):
                if accepted["spec_version"] != row["spec_version"]:
                    raise ValueError("任务规格已更新")
                return _accepted_handoff(job, worktree)
            if not workspace_code_implementation(row, policy):
                raise ValueError("仅代码实现任务支持提前交回")
            if not job.get("base"):
                raise ValueError("当前运行缺少已绑定的启动基线")
            _, head, key, _, _ = adapters.builder_candidate(row, job, worktree)
            if head == job["base"]:
                raise ValueError("任务工作树尚无相对本次任务基线的新提交")
            if (receipt := adapters.builder_pass(ledger, key, db=db)) is None:
                raise ValueError("当前候选缺少有效的宿主检查通过回执")
            job.update(status="checking", phase="host_verification", next_action=None,
                       reason="已接收候选，宿主正在独立验收", head=head, worktree=str(worktree),
                       handoff={"candidate": head, "spec_version": row["spec_version"], "worktree": str(worktree),
                                "receipt": receipt.id, "summary": data["summary"].strip(),
                                "accepted_at": _timestamp(ledger._clock())})
            _save(ledger, db, row, policy)
    except ValueError as exc:
        return {**unavailable, "reason": str(exc)}
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {**unavailable, "reason": "宿主无法读取任务工作树或检查回执"}
    adapters._schedule_review(ledger, row["id"], thread)
    return _accepted_handoff(job, worktree)


def _accepted_handoff(job, worktree):
    accepted = job["handoff"]
    if accepted["worktree"] != str(worktree):
        raise ValueError("目录与已交回的任务工作树不匹配")
    return {"status": job["status"], "accepted": True, "candidate": accepted["candidate"]}


def _integration_recheck(job, conflicts, baseline):
    change = {
        "previous": conflicts[-1]["baseline"], "current": baseline,
        "expected": "原候选应能合入新基线，并通过原验收项",
    }
    job["integration_recheck"] = change
    return (f"集成基线已从 {change['previous'][:12]} 变为 {baseline[:12]}。"
            f"正在复验原候选，预期：{change['expected']}")


def _finish_interruption(adapters, row, job):
    terminal = job["terminated_projection"]
    policy = json.loads(row["policy_override_json"])
    scope = task_write_scope(row, policy)
    if not scope:
        return {"status": "stopped", "reason": "原任务没有已确认的写域，保留中断回执"}
    comparison = job["base"]
    checkout_base = job.get("repair_head") or comparison
    candidate = None
    if bound_tree := job.get("check_worktree") or job.get("resume_worktree"):
        try:
            head, dirty = adapters.terminal_candidate(row, job, bound_tree)
            if head and not dirty:
                if not out_of_scope(adapters.changed_paths(Path(row["repo_path"]), comparison, head), scope):
                    candidate = head
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
            # A missing or unverifiable checkout leaves the bound starting commit as the input.
            pass
    return {
        "status": "stopped", "reason": terminal["reason"],
        "interruption": terminal["interruption"], "continuation_base": candidate or checkout_base,
        **({"head": candidate, "candidate_spec_version": row["spec_version"]} if candidate else {}),
    }


def _finish_terminated_projection(adapters, ledger, row, job):
    terminal = job["terminated_projection"]
    if terminal.get("interruption"):
        return _finish_interruption(adapters, row, job)
    try:
        head, dirty = adapters.terminal_candidate(row, job, terminal.get("worktree"))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"status": "review", "failure_kind": "environment",
                "reason": "无法核对已终止原运行的候选：" + str(exc)[:280],
                **({"transient_retry": True} if transient_error(exc) else {})}
    if dirty:
        return {"status": "review", "failure_kind": "environment",
                "reason": "原运行已终止，工作树仍有改动，等待核对原交付物",
                **({"head": head, "candidate_spec_version": row["spec_version"]} if head else {})}
    if head:
        candidate = {"head": head, "candidate_spec_version": row["spec_version"]}
        try:
            result = adapters.verify_workspace_candidate(ledger, row["id"], head, row["version"])
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result = {"status": "review", **_delivery_environment_error(ledger, exc, None)}
            if transient_error(exc):
                result["transient_retry"] = True
        return {**candidate, **result}
    return {"status": terminal["status"], "reason": terminal["reason"]}


_REVIEW_TASK = """SELECT t.*,p.repo_path,p.default_branch,p.paused,p.policy_json AS project_policy
                  FROM tasks t JOIN projects p ON t.project_id=p.id"""
_LIVE_RECHECKS = _REVIEW_TASK + """ WHERE t.state='InReview'
    AND json_extract(t.policy_override_json,'$.workspace_run.live_recheck_request') IS NOT NULL"""


def _claim_live_recheck(adapters, ledger, db, row):
    policy = json.loads(row["policy_override_json"])
    job = policy.get("workspace_run", {})
    if not (request := job.get("live_recheck_request")) or row["paused"]:
        return

    gate = request["gate"]
    # The accepted receipt can outlive its specification. Only resume the
    # review that asked for it, with the normal recheck guards in place.
    if (row["state"] == "InReview" and job["status"] == "review"
            and not job.get("superseded_spec_version") and not job.get("emergency_stop")
            and not policy.get("automation_hold")
            and request["spec_version"] == row["spec_version"] and gate == job.get("live_readback_gate")
            and _live_receipt_ready(db, row, job, gate)):
        try:
            _, review = _reserve_recheck(adapters, ledger, db, row, policy, gate, None)
        except ValueError:
            review = None
        if review:
            return review
    job.pop("live_recheck_request", None)
    db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (_json(policy), row["id"]))


def _live_receipt_ready(db, row, job, gate):
    candidate = job.get("head") or job.get("base") or "readback"
    return db.execute("""SELECT 1 FROM evidences WHERE id=? AND task_id=? AND spec_version=?
        AND commit_sha=? AND kind='live_test_readback' AND passed=1""",
        (gate, row["id"], row["spec_version"], candidate)).fetchone()


def _review_backing_off(row, job, now):
    retry = job.get("review_retry", {})
    return retry.get("spec_version") == row["spec_version"] and retry["next_at"] > _timestamp(now)


def _reconcile_delivery(adapters, ledger, task_id, thread):
    query = _REVIEW_TASK + " WHERE t.id=?"
    with closing(ledger._connect()) as db:
        row = db.execute(query, (task_id,)).fetchone()
    if row is None:
        return
    job = json.loads(row["policy_override_json"]).get("workspace_run", {})
    if job.get("thread") == thread and job.get("live_recheck_request"):
        with ledger._write() as db:
            current = db.execute(query, (task_id,)).fetchone()
            if current and json.loads(current["policy_override_json"]).get("workspace_run", {}).get("thread") == thread:
                _claim_live_recheck(adapters, ledger, db, current)
            row = db.execute(query, (task_id,)).fetchone()
        if row is None:
            return
        job = json.loads(row["policy_override_json"]).get("workspace_run", {})
    if job.get("thread") != thread or job.get("status") != "checking":
        return
    if _review_backing_off(row, job, ledger._clock()):
        return
    evidence = {}
    head = job.get("recheck_head") or job.get("handoff", {}).get("candidate")
    retry_head = job.get("review_retry", {}).get("head")
    try:
        if (job.get("candidate_spec_version", row["spec_version"]) != row["spec_version"]
                or job.get("handoff") and job["handoff"]["spec_version"] != row["spec_version"]):
            result = {"status": "review", "reason": "任务规格已更新，等待当前规格的候选交付"}
        elif row["state"] == "Done":
            # Refinery committed successfully before the broker restarted.
            result = adapters.promoted_workspace_result(ledger, row, job, head)
        else:
            if job.get("retry_observations"):
                for identifier in job["retry_observations"]:
                    receipt = adapters.recheck_observation(ledger, thread, identifier)
                    job["observed"] = [r for r in job.get("observed", []) if r["id"] != identifier] + [receipt]
            if job.get("terminated_projection"):
                result = _finish_terminated_projection(adapters, ledger, row, job)
            elif head:
                result = adapters.verify_workspace_candidate(ledger, task_id, head, row["version"], evidence=evidence)
            else:
                delivery = job["pending_delivery"]
                matches = True
                if retry_head and delivery.get("worktree"):
                    current_head, dirty = adapters.terminal_candidate(row, job, delivery["worktree"])
                    matches = not dirty and (current_head or job.get("base")) == retry_head
                if matches:
                    result = adapters.finish_delivery(ledger, row, job, {
                        "thread": thread, "run": job["run"], "delivery": delivery,
                    }, evidence=evidence)
                else:
                    result = {"status": "review", "failure_kind": "environment", "head": retry_head,
                              "candidate_spec_version": row["spec_version"],
                              "reason": "任务工作树在复验前已更改，原候选提交已保留"}
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        result = {
            "status": "review",
            "reason": "无法核验本次会话交付：" + str(exc)[:280],
            **evidence,
        }
        if head or evidence.get("head"):
            result.update(_delivery_environment_error(ledger, exc, evidence.get("evidence")))
        if transient_error(exc):
            result.update(failure_kind="environment", transient_retry=True)
    if evidence.get("head"):
        # The run already carries its thread and run IDs. Bind the selected
        # worktree and commit to the same specification for later rechecks.
        result["candidate_spec_version"] = row["spec_version"]

    if result.pop("command_failure", False) and (candidate := result.get("head") or head or evidence.get("head")):
        environment = adapters.candidate_check_environment(row, json.loads(row["policy_override_json"]))
        if environment:
            previous = job.get("command_recovery") or {}
            failures = previous.get("failures", 0) + 1 if previous.get("environment") == environment else 1
            retry = result.pop("transient_retry", False)
            timeout = result.pop("next_command_timeout", previous.get("timeout_seconds", 300))
            result.update(head=candidate, candidate_spec_version=row["spec_version"],
                          command_recovery={"environment": environment, "failures": failures,
                                            "next_at": retry_at(ledger._clock(), failures) if retry else None,
                                            "timeout_seconds": timeout})

    if result["status"] in ("failed", "review"):
        failed = [item for item in result.get("observations", []) if not item["passed"]]
        if (failed and all(item.get("retryable") for item in failed)
                and job.get("review_retry", {}).get("failures", 0) < 5):
            result.update(transient_retry=True, failure_kind="environment",
                          retry_observations=[item["id"] for item in failed],
                          evidence=next((item["evidence"] for item in failed if item.get("evidence")), None))

    baseline = None
    if (result.get("failure_kind") == "integration"
            and (result.get("profile_key") or job.get("profile_key"))
            and not job.get("verification_retry")
            and (result.get("integration_conflict") or adapters.integration_conflicts(
                job, row["spec_version"], result.get("head", job.get("head"))))):
        baseline = adapters.current_integration_base(row)

    # Keep the computed result across contention. A fresh transaction reruns
    # the spec/run/attempt fence, including when a previous transaction rolled back.
    _retry_ledger_write(adapters, adapters._publish_delivery, ledger, row, job, result, baseline)
    if result.get("manual_acceptance_gate"):
        adapters.open_pending_gate(ledger, task_id)


def _ledger_is_busy(exc):
    return getattr(exc, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _retry_ledger_write(adapters, write, *args, **kwargs):
    for delay in (0.1, 0.25, None):
        try:
            return write(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if delay is None or not _ledger_is_busy(exc):
                raise
            adapters.sleep(delay)


def _delivery_environment_error(ledger, exc, evidence_path):
    reason = "宿主无法完成候选验收"
    if isinstance(exc, DetachedCheckoutError) and isinstance(exc.__cause__, subprocess.TimeoutExpired):
        reason = f"独立验收工作树检出超时（{exc.__cause__.timeout:g} 秒）"
    elif isinstance(exc, subprocess.TimeoutExpired):
        subject = "独立验收工作树检出" if "worktree" in exc.cmd and "add" in exc.cmd else "宿主验收命令"
        reason = f"{subject}超时（{exc.timeout:g} 秒）"
    else:
        reason += "：" + str(exc)[:160]
    result = {"failure_kind": "environment", "reason": reason}
    log = Path(evidence_path) if evidence_path else (
        ledger.path.parent / "workspace-reviews" / uuid4().hex / "checks.log"
    )
    try:
        log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with log.open("ab") as stream:
            stream.write((str(exc) + "\n").encode("utf-8", errors="backslashreplace"))
        result["evidence"] = str(log)
    except OSError:
        pass
    return result


def _publish_delivery(adapters, ledger, row, job, result, baseline):
    with ledger._write() as db:
        current = db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
        if current is None:
            return
        policy = json.loads(current["policy_override_json"])
        active = policy.get("workspace_run", {})
        if (active.get("status") != "checking" or current["spec_version"] != row["spec_version"]
                or any(active.get(field) != job.get(field) for field in (
                    "thread", "run", "key", "fencing_epoch", "head", "handoff", "recheck_head",
                ))):
            return
        if result.get("transient_retry"):
            now = ledger._clock()
            previous = active.get("review_retry", {})
            failures = previous.get("failures", 0) + 1 if previous.get("spec_version") == row["spec_version"] else 1
            retry = {"spec_version": row["spec_version"], "failures": failures, "at": _timestamp(now),
                     "next_at": retry_at(now, failures), "reason": result["reason"]}
            if result.get("evidence"):
                retry["evidence"] = result["evidence"]
            if retry_head := result.get("head") or previous.get("head") or job.get("recheck_head"):
                retry["head"] = retry_head
            active.update(review_retry=retry, reason="宿主验收暂时失败，将退避重试：" + result["reason"])
            if observations := result.get("retry_observations"):
                active["retry_observations"] = observations
            _save(ledger, db, current, policy)
            return
        if retry := active.pop("review_retry", None):
            active["last_review_retry"] = retry
        active.pop("pending_delivery", None)
        active.pop("terminated_projection", None)
        active.pop("retry_observations", None)
        active.pop("recheck_head", None)
        if "command_recovery" not in result:
            active.pop("command_recovery", None)
        revised_profile = active.get("recheck_profile_key")
        if result.get("outcome", {}).get("status") in ("passed", "failed") or result["status"] == "done":
            active.pop("recheck_profile_key", None)
        conflict = result.get("integration_conflict")
        if (not active.get("delivery_checked_at") or not conflict
                or conflict not in active.get("integration_conflicts", [])):
            active["delivery_checked_at"] = _timestamp(ledger._clock())
        if active.pop("integration_conflict", None) or active.get("failure_kind") == "write_scope":
            active["failure_kind"] = None
            active.pop("scope_outside", None)
            active.pop("scope_changed_paths", None)
        if result["status"] == "done":
            active["failure_kind"] = None
            active.pop("repair_limit", None)
            active.pop("failed_assertion", None)
        active.pop("browser_unverified", None)
        for field in ("live_readback_gate", "live_readback_required", "live_readback_decision"):
            active.pop(field, None)
        gate = active.get("manual_acceptance_gate")
        if result["status"] == "done" and gate:
            active.pop("manual_acceptance_gate", None)
            stamp = _timestamp(ledger._clock())
            db.execute("""UPDATE approvals SET consumed_at=? WHERE gate_id=? AND consumed_at IS NULL
                       AND created_at<=? AND expires_at>?""", (stamp, gate["id"], stamp, stamp))
            db.execute("""UPDATE decision_gates SET status='resolved', resolved_approval_id=(
                       SELECT id FROM approvals WHERE gate_id=? AND consumed_at=? LIMIT 1
                       ) WHERE id=? AND status='approved'""", (gate["id"], stamp, gate["id"]))
        active.update(result)
        now = ledger._clock()
        if current["state"] == "Done" and result["status"] != "done":
            # An older completion may have no bound promotion to reconstruct.
            # Keep its historical workflow state and report the missing receipt.
            db.execute("""UPDATE tasks SET policy_override_json=?,version=version+1
                          WHERE id=?""", (_json(policy), current["id"]))
            return
        if (result["status"] in ("failed", "review") and not active.get("command_recovery")
                and (code := harness_failure(active))):
            active.update(status="failed", failure_kind="harness_failure", harness_code=code,
                          reason=f"验收工具故障（{code}）：{active.get('reason', '')}", next_action="manual_closeout")
            observe_harness_failure(db, current, code, source=[active.get("run"), active.get("head"), baseline],
                                    now=_timestamp(now), policy=policy)
            _save(ledger, db, current, policy)
            return
        if result.get("interruption") and result.get("continuation_base") and policy.get("start_request"):
            if record := records.record_for(db, current, active):
                records.sync(db, record, active, _timestamp(now))
            policy.setdefault("execution_history", []).append(dict(active))
            key = "continue-" + active["key"]
            policy["start_request"].setdefault("initial_profile", active["profile"])
            continuation = workspace_request(current, current["project_id"], key, active["profile"])
            for field in ("planned", "integration_check", "task_type", "fallback"):
                if field in active:
                    continuation[field] = active[field]
            continuation.update(
                base=active["base"],
                continuation={"cause": result["interruption"], "profile": active["profile"],
                              "run": active["run"], "attempt": active["key"]},
                reason="原运行已意外结束，等待按原授权接续",
            )
            if result["continuation_base"] != active["base"]:
                continuation["repair_head"] = result["continuation_base"]
            policy["workspace_run"] = continuation
            _save(ledger, db, current, policy)
            return
        if conflict:
            history = active.setdefault("integration_conflicts", [])
            if conflict not in history:
                history.append(conflict)
                active.pop("conflict_examined", None)
        adapters.link_failed_scenarios(ledger, db, current, policy, result, checked_at=active.get("delivery_checked_at"))
        if active.get("status") != "done" and active.get("failure_kind") is None:
            failed_observations = [item for item in active.get("observations", []) if item.get("passed") is False]
            if failed_observations:
                active["failure_kind"] = ("business" if any(
                    item.get("failure_kind") == "business" or not item.get("issue") for item in failed_observations
                ) else "environment")
        if active.get("failure_kind") == "environment" and not result.get("profile_key"):
            active.pop("profile_key", None)
        failed_checks = [
            item for item in (*result.get("observations", []), *result.get("assertions", []))
            if item.get("passed") is False
            and item.get("issue") in (None, "观察结果与原卡验收条件不符")
        ]
        if result["status"] in ("failed", "review") and (
            result.get("failure_kind") == "business" or failed_checks
        ):
            record_friction(
                db, task_id=current["id"], spec_version=current["spec_version"],
                kind=FrictionKind.INDEPENDENT_REVIEW_REJECTION,
                source=[active.get("run"), active.get("head"), baseline],
                details={"reason": "host_assertion_failed", "failed_checks": len(failed_checks)},
                created_at=_timestamp(ledger._clock()),
            )
        if (active.get("failure_kind") == "integration" and active.get("head")
                and not active.get("conflict_resolution")
                and active.get("profile_key")
                and not active.get("verification_retry")):
            conflicts = adapters.integration_conflicts(active, current["spec_version"], active["head"])
            if failure := adapters.retained_integration_failure(conflicts, baseline, adapters.integration_assertion_key(row)):
                active.update(failure)
            else:
                active.update(status="checking", recheck_head=active["head"], verification_retry=True)
                if conflicts:
                    active["reason"] = _integration_recheck(active, conflicts, baseline)
        active["next_action"] = adapters.recovery_action(current, policy, active)
        if active["next_action"] == "technical_followup" and policy.get("repair_attempt"):
            active.setdefault("repair_limit", "原卡已使用一次自动修复")
        if revised_profile and active["next_action"] == "repair":
            active["next_action"] = "plan"
        if active["next_action"] == "repair" and (reason := budget_reason(db, current, policy, now, new_attempt=True)):
            active["repair_limit"] = reason.removesuffix("，请选择后续处理方式。")
            active["next_action"] = "technical_followup"
        if (active["next_action"] == "repair" and active.get("head") and active.get("base")
                and policy.get("start_request") and task_write_scope(current, policy)
                and not adapters.already_repaired(db, current, policy)):
            # A candidate only gets one correction. Keep the same run lineage and verify
            # the exact failing assertions before considering the repair complete.
            if record := records.record_for(db, current, active):
                records.sync(db, record, active, _timestamp(now))
            key = "repair-" + active.get("key", active["thread"])
            policy.setdefault("execution_history", []).append(dict(active))
            policy["repair_attempt"] = key
            policy["workspace_reworks"] = policy.get("workspace_reworks", 0) + 1
            repair = workspace_request(current, current["project_id"], key, active["profile"])
            # The partial candidate is the new base only for T3 worktree preparation.
            # Engine keeps the original base to check the entire change.
            repair.update(planned=active.get("planned", False), base=active["base"],
                          repair_head=active["head"], integration_check=active.get("integration_check", False))
            for field in ("task_type", "fallback", "routing_receipt"):
                if field in active:
                    repair[field] = active[field]
            if active.get("worktree"):
                repair.update(thread=active["thread"], resume_worktree=active["worktree"])
            policy["workspace_run"] = repair
        if active["next_action"] == "repair" and adapters.already_repaired(db, current, policy) and policy["workspace_run"] is active:
            active["repair_limit"] = "原需求已使用一次自动修复"
            active["next_action"] = "technical_followup"
        if (not revised_profile and active["next_action"] in ("plan", "evidence") and active.get("failure_kind") != "write_scope"
                and not active.get("live_readback_required")):
            adapters.queue_diagnosis(ledger, db, current, policy, active)
        if (current["source_type"] != "graph_analysis"
                and active.get("failure_kind") != "environment"
                and not active.get("missing_browser_contract")
                and not active.get("browser_unverified")
                and not (active.get("status") == "review" and any(
                    obs.get("issue") and obs.get("failure_kind") != "business"
                    for obs in active.get("observations", []) if not obs.get("passed")
                ))):
            policy.setdefault("first_delivery", {
                "at": active["delivery_checked_at"],
                "status": "failed" if conflict or active.get("failure_kind") == "business" else active["status"],
                "run": active.get("run"), "head": active.get("head"),
            })
        _save(ledger, db, current, policy)
    if result["status"] == "done":
        wake(ledger.path.parent)


_STARTUP_QUOTA = re.compile(
    r"\b(?:QUOTA_EXHAUSTED|USAGE_LIMIT_REACHED|INSUFFICIENT_QUOTA|RATE_LIMIT_EXCEEDED)\b"
    r"|^(?:(?:HTTP )?429[ :]+)?(?:insufficient[_ ]quota|quota exhausted|usage limit reached"
    r"|rate limit (?:reached|exceeded)|too many requests)\b",
    re.IGNORECASE,
)


def _requeue_startup_quota(ledger, db, row, policy, data):
    job = policy["workspace_run"]
    start = policy.get("start_request", {})
    if (job["status"] != "starting" or job.get("run") or data.get("run")
            or data.get("worktree") or job.get("resume_worktree") or job.get("check_worktree")
            or job.get("emergency_stop") or start.get("agent") != "auto"
            or not start.get("auto_candidates") or data.get("attempt") != job.get("key")
            or not _STARTUP_QUOTA.search(data.get("reason") or "")):
        return False
    failures = job.setdefault("startup_quota_failures", [])
    failures.append({"profile": job["profile"], "at": _timestamp(ledger._clock()),
                     "thread": job["thread"], "attempt": job["key"],
                     "reason": "T3 明确报告启动前额度失败", "routing_receipt": job.get("routing_receipt")})
    stamp = _timestamp(ledger._clock())
    failed = {**job, "status": "failed"}
    if record := records.record_for(db, row, job):
        records.sync(db, record, failed, stamp)
        job.pop("fencing_epoch")
    else:
        record_workspace_attempt(db, row, failed, stamp)
    attempt = f'{start["key"]}-quota-{len(failures)}'
    # T3 deduplicates the launch and its initial message by thread, so a
    # confirmed refusal needs a new identity. Retransmits of either attempt
    # still use their original identity and the Engine's same authorization.
    job.update(workspace_request(row, row["project_id"], attempt, job["profile"]),
               phase=None, reason="启动前额度失败，等待重新选择适用候选")
    _save(ledger, db, row, policy)
    return True


def _verified_analysis_text(text, message):
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        raw = text.encode()
        if ("bytes" in message and message["bytes"] != len(raw)
                or "sha256" in message and message["sha256"] != sha256(raw).hexdigest()):
            return None
        scan_input(text)
    except (PlaintextSecretError, UnicodeError):
        return None
    return text


def analysis_report(job, state_db=None, *, complete_only=False):
    message = job.get("message") or {}
    if not isinstance(message, dict):
        return ""
    preview = message.get("preview")
    for value in (job.get("analysis_report"), message.get("text"), preview):
        if text := _verified_analysis_text(value, message):
            return text

    identity = (job.get("thread"), job.get("run"), message.get("id"))
    if state_db and all(isinstance(value, str) and value for value in identity):
        # The bridge sends the identity and hash of its final answer. Read only
        # from the projection belonging to the server's configured owner.
        try:
            uri = state_db.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                for (value,) in db.execute(
                    """SELECT json_extract(payload_json,'$.text')
                       FROM orchestration_v2_projection_turn_items
                       WHERE thread_id=?1 AND run_id=?2 AND type='assistant_message'
                         AND status='completed' AND json_extract(payload_json,'$.messageId')=?3
                       UNION ALL
                       SELECT json_extract(payload_json,'$.text')
                       FROM orchestration_v2_projection_messages
                       WHERE thread_id=?1 AND run_id=?2 AND message_id=?3
                         AND role='assistant' AND streaming=0""",
                    identity,
                ):
                    # Match JavaScript's trim of the final answer before hashing.
                    if isinstance(value, str):
                        value = value.strip().strip("\ufeff").strip()
                    if text := _verified_analysis_text(value, message):
                        return text
        except (OSError, sqlite3.Error):
            pass
    if not complete_only:
        return _verified_analysis_text(preview, {}) or ""
    return ""


def report(adapters, ledger, data, *, analysis_state=None, approver=None):
    business = data.get("business_question")
    if business is not None:
        if (data.get("status") != "waiting" or not data.get("run") or not approver
                or not isinstance(business, dict) or set(business) != {"request", "question_id", "choice"}
                or any(not isinstance(business[key], str) or not 0 < len(business[key]) <= 1024
                       or not business[key].isprintable() for key in ("request", "question_id"))):
            raise ValueError("business question requires a bound waiting run and request")
        validate_question(business["choice"])
    response = data.get("business_response")
    if response is not None:
        if (not data.get("run") or not approver or not isinstance(response, dict)
                or set(response) != {"request", "value"}
                or not isinstance(response["request"], str) or not 0 < len(response["request"]) <= 1024
                or not response["request"].isprintable()
                or (response["value"] is not None and (not isinstance(response["value"], str)
                    or not 0 < len(response["value"]) <= 150 or not response["value"].isprintable()))):
            raise ValueError("business reply requires a bound run and request")
        scan_input(response)
    if data.get("status") == "unavailable":
        issue = data.get("issue")
        if issue not in ("project_projection_missing", "thread_projection_missing", "run_projection_missing"):
            raise ValueError("unknown workspace projection diagnostic")
        return {"status": "unavailable", "diagnostic": issue}
    if not records.valid_epoch(data):
        raise ValueError("fencing_epoch must be a positive integer")
    if any(data.get(field) is not None and (
        not isinstance(data[field], str) or not data[field] or "\0" in data[field]
    ) for field in ("thread", "run", "attempt")):
        raise ValueError("invalid workspace execution identity")
    if "interruption" in data and (data["interruption"] not in ("provider_exit", "host_restart")
                                   or data.get("status") not in ("stopped", "failed") or not data.get("run")):
        raise ValueError("invalid workspace interruption")
    if "actual_profile_source" in data and data["actual_profile_source"] != "provider_turn":
        raise ValueError("invalid actual profile source")
    if "actual_profile" in data:
        actual = data["actual_profile"]
        if (not isinstance(actual, dict) or actual.keys() - {"provider", "model", "effort"}
                or "model" not in actual or any(
                    not isinstance(value, str) or not value.strip() or "\0" in value
                    for value in actual.values()
                )):
            raise ValueError("actual_profile requires model and string profile fields")
        scan_input(actual)
    with ledger._write() as db:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (data["task"],)).fetchone()
        if not row:
            raise KeyError(data["task"])
        policy = json.loads(row["policy_override_json"])
        job = policy.get("workspace_run", {})
        status = data["status"]
        if status not in ("running", "waiting", "stopped", "review", "failed"):
            raise ValueError("unknown task run")
        stamp = _timestamp(ledger._clock())
        record = records.record_for(db, row, job)
        attempt = job.get("key", job.get("thread"))
        thread_matches = job.get("thread") == data["thread"]
        identity_matches = (thread_matches
                            and (not job.get("resume_worktree") or data.get("attempt"))
                            and data.get("attempt", attempt) == attempt
                            and (not job.get("run") or data.get("run") == job["run"]))
        rejection = records.stale_reason(db, row, record, data)
        if row["state"] == "Cancelled":
            if record or "fencing_epoch" in data:
                records.reject(db, row["id"], "report", data, rejection or "cancelled", stamp)
            return {"status": "cancelled"}
        if rejection or not identity_matches:
            prior = (not thread_matches and data.get("run")
                     and records.historical_record(db, data["thread"], data["run"]))
            if record or prior or rejection:
                records.reject(db, row["id"], "report", data, rejection or "stale_attempt", stamp)
            if rejection == "stale_spec" and identity_matches:
                # A terminal signal can acknowledge physical stop after a spec
                # edit. Its model, heartbeat and delivery remain fenced.
                if job["status"] == "stopping" and status in ("stopped", "review", "failed"):
                    job.update(status="stopped", phase=None, next_action="resume")
                    _save(ledger, db, row, policy)
            if "fencing_epoch" in data:
                return {"status": "stale_epoch"}
            quota_replay = status == "failed" and not data.get("run") and any(
                (item["thread"], item["attempt"]) == (data["thread"], data.get("attempt"))
                for item in job.get("startup_quota_failures", ())
            )
            if thread_matches or prior or quota_replay or (record and job):
                return {"status": job.get("status", "stale_epoch")}
            raise ValueError("unknown task run")
        if job.get("superseded_spec_version") is not None:
            # A bridge may finish before it sees the stop request. Acknowledge
            # the terminal run without submitting its old candidate for review.
            if job["status"] == "stopping" and status in ("stopped", "review", "failed"):
                job.update(status="stopped", phase=None, next_action="resume")
                _save(ledger, db, row, policy)
            return {"status": job["status"]}
        records.record_execution_interval(db, record, data)
        if job.get("handoff") or job.get("stop_host_check"):
            records.heartbeat(db, record, data, stamp)
            return {"status": job["status"]}
        recover = (
            job["status"] == "review"
            and not job.get("delivery_checked_at")
            and job.get("run")
            and status in ("review", "failed")
        )
        reconnect = job.get("run") and legacy_projection_failure(job)
        if (job["status"] not in ACTIVE and not (recover or reconnect)) or (
            job["status"] == "stopping"
            and status not in ("stopped", "review", "failed")
        ):
            return {"status": job["status"]}
        records.heartbeat(db, record, data, stamp)
        if policy.get("automation_hold") and job["status"] == "stopping":
            status = "stopped"
            data = {**data, "reason": policy["automation_hold"]["reason"]}
        if job.get("emergency_stop"):
            status = "stopped"
            data = {**data, "reason": "项目急停，执行已结束"}
        if status == "failed" and _requeue_startup_quota(ledger, db, row, policy, data):
            return {"status": "queued"}
        if status == "review" and "delivery" in data:
            if not data.get("run") or not isinstance(data["delivery"], dict):
                raise ValueError("completion requires a bound run")
            status = "checking"
            job["pending_delivery"] = data["delivery"]
            if row["source_type"] == "graph_analysis":
                message = data["delivery"].get("message")
                if text := analysis_report(
                    {"thread": data["thread"], "run": data["run"], "message": message},
                    analysis_state, complete_only=True,
                ):
                    job["analysis_report"] = text
                    # Existing text verification uses the preview as a presence
                    # check, including when a bridge can send the body directly.
                    if not message.get("preview"):
                        job["pending_delivery"] = {
                            **data["delivery"], "message": {**message, "preview": text[:2600]},
                        }
        interruption = data.get("interruption") if (
            job["status"] in ("starting", "running", "waiting") and not policy.get("automation_hold")
            and not job.get("emergency_stop") and record and data.get("fencing_epoch") == record["fencing_epoch"]
            and policy.get("start_request") and not job.get("integration_check")
        ) else None
        if interruption and not job.get("run"):
            job["run"] = data["run"]
        if (status in ("failed", "stopped") and (interruption or reconnect or job.get("projection_recovery"))
                and job.get("run") and job.get("base")):
            worktree = data.get("worktree")
            if worktree is not None and (
                not isinstance(worktree, str) or not worktree.startswith("/") or "\0" in worktree
            ):
                raise ValueError("invalid task worktree")
            job["terminated_projection"] = {"status": status, "worktree": worktree,
                                            "reason": (data.get("reason") or "")[:500]}
            if interruption:
                job["terminated_projection"]["interruption"] = interruption
            status = "checking"
        bound_worktree = False
        if status in ("running", "waiting") and data.get("run") and (path := data.get("worktree")) is not None:
            if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
                raise ValueError("invalid task worktree")
            if not job.get("check_worktree") and path == (job.get("resume_worktree") or path):
                job["check_worktree"] = path
                bound_worktree = True
        business_changed = apply_runtime_question(
            db, row, policy, job, status, data, business, response, approver, stamp,
        )
        if business_changed or reconnect or bound_worktree or (job["status"], job.get("run"), job.get("phase")) != (status, data.get("run"), data.get("phase")):
            if reconnect:
                _retain_projection_failure(job, row)
            job.update(
                status=status, phase=data.get("phase"),
                run=data.get("run"),
                reason=(data.get("reason") or "")[:500],
            )
            if status == "failed":
                job["failure_kind"] = data.get("failure_kind", "startup")
                if data.get("profile_key"):
                    job["profile_key"] = data["profile_key"]
                elif job["failure_kind"] == "environment":
                    job.pop("profile_key", None)
            if status == "failed" and (code := harness_failure(job)):
                job.update(failure_kind="harness_failure", harness_code=code)
                observe_harness_failure(db, row, code, source=[job.get("run"), job.get("key")],
                                        now=_timestamp(ledger._clock()), policy=policy)
            job["next_action"] = adapters.recovery_action(row, policy, job)
            if isinstance(data.get("profile"), dict) and data["profile"]:
                job["profile"] = data["profile"]
            if diagnosis := adapters.budget_tail(db, row, policy, ledger._clock()):
                policy["budget_tail"] = diagnosis
            _save(ledger, db, row, policy)
    if status == "checking":
        adapters._schedule_review(ledger, row["id"], job["thread"])
    return {"status": job["status"]}


def _cancelled_repair_candidate(row, policy, stopped):
    history = policy.get("execution_history", [])
    if (row["state"] != "Blocked" or stopped.get("status") != "stopped"
            or stopped.get("reason") != "已取消排队" or stopped.get("run") or stopped.get("head")
            or not stopped.get("base") or not stopped.get("resume_worktree") or not history):
        raise ValueError("当前没有已取消修复排队的原候选")
    original = history[-1]
    start_key = policy.get("start_request", {}).get("key")
    if (not start_key or stopped.get("key") != policy.get("repair_attempt")
            or stopped.get("key") != "repair-" + original.get("key", start_key)
            or original.get("status") != "failed" or not original.get("head") or not original.get("run")
            or original["head"] != stopped.get("repair_head") or original.get("thread") != stopped.get("thread")
            or original.get("base", stopped["base"]) != stopped["base"]
            or original.get("worktree", stopped["resume_worktree"]) != stopped["resume_worktree"]):
        raise ValueError("取消的修复排队与原候选或运行不匹配")
    legacy = "candidate_spec_version" not in original and "key" not in original
    if legacy:
        # Older repair slots retained the outcome but dropped the evidence path and spec.
        # Verify the original spec-bound dispatch identity and immutable first delivery.
        dispatch = workspace_request(row, row["project_id"], start_key, original["profile"])
        delivery = policy.get("first_delivery", {})
        if original["thread"] != dispatch["thread"] or any(delivery.get(field) != original[field]
                                                            for field in ("status", "run", "head")):
            raise ValueError("历史候选无法绑定当前规格和原交付回执")
    elif original.get("candidate_spec_version") != row["spec_version"] or original.get("failure_kind") != "business":
        raise ValueError("历史候选不属于当前规格的业务验收")
    return {"base": stopped["base"], "worktree": stopped["resume_worktree"], "key": start_key,
            "planned": stopped.get("planned", False), "integration_check": stopped.get("integration_check", False),
            **original, "candidate_spec_version": row["spec_version"], "failure_kind": "business"}, legacy


def _revised_business_profile(adapters, ledger, row, policy, job, revision, *, legacy=False):
    project_policy = row["project_policy"]
    name = workspace_contract(row, policy, project_policy).get("verification_profile")
    profile = verification_profile(project_policy, name) if name else None
    prior = job.get("outcome") or {}
    if (not profile or profile.get("channel") != "browser" or profile["revision"] != revision
            or prior.get("profile") != name or not prior.get("revision") or prior["revision"] == revision
            or not job.get("head") or not job.get("run") or not job.get("thread")
            or job.get("candidate_spec_version") != row["spec_version"]):
        raise ValueError("原候选、当前规格与已更新的宿主验收配置无法绑定")
    revised_key = adapters.profile_key(name, profile)
    cases = prior.get("scenarios", [])
    valid_legacy_outcome = (legacy and prior.get("status") == "failed"
                            and [case["id"] for case in cases] == profile["scenarios"]
                            and any(case["status"] == "failed" for case in cases)
                            and all(case["status"] in ("passed", "failed") for case in cases))
    if (revised_key == job.get("profile_key") or any(
        attempt.get("head") == job["head"] and attempt.get("spec_version") == row["spec_version"]
        and attempt.get("verification_revision") == revision for attempt in job.get("rechecks", [])
    ) or not (valid_legacy_outcome or (job.get("profile_key") and
              adapters.retained_business_report(ledger, job, profile["scenarios"])))):
        raise ValueError("缺少相同场景的原业务证据，或该配置已复验")
    return revised_key


def recheck(adapters, ledger, lookup, key, *, verification_revision=None, original_candidate=None):
    """Retry host verification of an immutable candidate without another model run."""

    def reserve():
        with ledger._write() as db:
            row = lookup(db)
            policy = json.loads(row["policy_override_json"])
            return _reserve_recheck(adapters, ledger, db, row, policy, key, verification_revision,
                                    original_candidate=original_candidate)

    try:
        result, review = _retry_ledger_write(adapters, reserve)
    except sqlite3.OperationalError as exc:
        if not _ledger_is_busy(exc):
            raise
        return {"status": "unavailable", "reason": "宿主账本写锁繁忙，本次复验尚未排队，请以原请求重试"}
    if review:
        adapters._schedule_review(ledger, *review)
    return result


def _reserve_recheck(adapters, ledger, db, row, policy, key, verification_revision, *, automatic=False,
                     original_candidate=None):
    stopped = policy.get("workspace_run", {})
    job, legacy = stopped, False
    if original_candidate is not None:
        if automatic or verification_revision is not None:
            raise ValueError("原候选复验需要单独的宿主请求")
        project = db.execute("SELECT paused,policy_json FROM projects WHERE id=?", (row["project_id"],)).fetchone()
        if project["paused"] or dispatch_paused(project["policy_json"], policy) or policy.get("automation_hold"):
            raise ValueError("项目或任务仍处于暂停状态")
        if stopped.get("head") == original_candidate and any(
            attempt["key"] == key for attempt in stopped.get("rechecks", [])
        ):
            return {"status": stopped["status"], "run": stopped.get("run")}, None
        job = stopped_environment_candidate(ledger, row, policy, original_candidate)
    elif stopped.get("status") == "stopped" and verification_revision is not None:
        job, legacy = _cancelled_repair_candidate(row, policy, stopped)
    if gate := job.get("manual_acceptance_gate"):
        stamp = _timestamp(ledger._clock())
        if not db.execute("""SELECT 1 FROM approvals a JOIN decision_gates g ON g.id=a.gate_id
            WHERE a.gate_id=? AND g.status='approved' AND a.consumed_at IS NULL
              AND a.created_at<=? AND a.expires_at>?""", (gate["id"], stamp, stamp)).fetchone():
            raise ValueError("请由项目登记的验收人先处理原卡人工验收")
    if job.get("failure_kind") == "write_scope" and not job.get("scope_confirmed"):
        raise ValueError("请补齐候选实际修改范围，再复验同一候选")
    if job.get("failure_kind") == "business" and verification_revision is None:
        raise ValueError("业务断言已明确失败；修正候选后由 Engine 核对受影响的结果")
    if job.get("candidate_spec_version", row["spec_version"]) != row["spec_version"]:
        raise ValueError("任务规格已更新，等待当前规格的候选交付")
    if (gate := job.get("live_readback_gate")) and not _live_receipt_ready(db, row, job, gate):
        return {"status": job["status"], "run": job.get("run"), "reason": job["reason"]}, None
    history = job.get("rechecks", [])
    if any(attempt["key"] == key and attempt.get("verification_revision") == verification_revision
           for attempt in history):
        return {"status":job["status"], "run":job.get("run")}, None
    revised_key = job.get("recheck_profile_key")
    if job.get("failure_kind") == "business":
        revised_key = _revised_business_profile(adapters, ledger, row, policy, job, verification_revision,
                                               legacy=legacy)
    elif verification_revision is not None:
        raise ValueError("当前没有可用新验收配置复验的业务失败候选")
    conflicts = adapters.integration_conflicts(job, row["spec_version"], job.get("head"))
    if (job.get("status") == "checking" and job.get("head") == job.get("recheck_head")
            and (conflicts or job.get("head") and history)):
        return {"status": "checking", "run": job.get("run"), "reason": job["reason"]}, None
    failed = [a["id"] for a in job.get("observations", []) if not a["passed"]]
    handoff = job.get("handoff", {})
    bound_handoff = (handoff.get("candidate") == job.get("head")
                     and handoff.get("spec_version") == row["spec_version"])
    if job.get("status") not in ("failed", "review") or not (
        failed or job.get("head") and (job.get("evidence") or job.get("candidate_spec_version") or bound_handoff)
        or job.get("live_readback_required") or automatic and job.get("head")
    ):
        raise ValueError("当前没有可复验的交付物")
    baseline = adapters.current_integration_base(row) if conflicts else None
    if failure := adapters.retained_integration_failure(conflicts, baseline, adapters.integration_assertion_key(row)):
        if any(job.get(field) != value for field, value in failure.items()):
            job.update(failure, next_action="integration")
            _save(ledger, db, row, policy)
        return {**failure, "run": job.get("run")}, None
    attempt = {"key":key, "head":job.get("head"), "evidence":job.get("evidence"),
               "observations":job.get("observations"), "reason":job.get("reason"),
               "at":_timestamp(ledger._clock())}
    if verification_revision is not None:
        attempt.update(spec_version=row["spec_version"], verification_revision=verification_revision,
                       profile_key=job.get("profile_key"), outcome=job["outcome"])
    history.append(attempt)
    job.pop("live_recheck_request", None)
    if job.get("live_readback_required") and not job.get("head"):
        job["pending_delivery"] = {k: job[k] for k in ("message", "worktree") if k in job}
    elif failed and not conflicts and not revised_key:
        job.update(retry_observations=failed, pending_delivery={k:job[k] for k in ("message","worktree") if k in job})
        if job.get("candidate_spec_version"):
            job["recheck_head"] = job["head"]
    else:
        job["recheck_head"] = job["head"]
    if revised_key:
        job.update(recheck_profile_key=revised_key, next_action=None)
        reason = "宿主验收配置已修订，正在复验原候选"
    elif any(item["baseline"] == baseline for item in conflicts):
        reason = "原宿主验收条件已更新，正在复验原候选"
    else:
        reason = _integration_recheck(job, conflicts, baseline) if conflicts else "正在复验原交付物"
    job.pop("scope_confirmed", None)
    job.update(rechecks=history, status="checking", phase="host_verification", reason=reason)
    if job is not stopped:
        policy["execution_history"].append(stopped)
        policy["workspace_run"] = job
    _save(ledger, db, row, policy)
    return {"status":"checking", "run":job.get("run"), "reason":reason}, (row["id"], job["thread"])


def stop(ledger, lookup):
    with ledger._write() as db:
        row = lookup(db)
        policy = json.loads(row["policy_override_json"])
        job = policy.get("workspace_run")
        if not job:
            return None
        if job["status"] == "queued":
            job.update(status="stopped", reason="已取消排队")
        elif job["status"] in ACTIVE:
            if job["status"] == "checking":
                job["stop_host_check"] = True
            job["status"] = "stopping"
        else:
            return {"accepted": False, "status": job["status"]}
        _save(ledger, db, row, policy)
        return {"accepted": True, "status": job["status"]}

"""Delivery semantics shared by planning, dispatch and the task board."""

import hashlib
import json
import re
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from .check_commands import resolve_check
from .target_availability import (
    declared_target,
    delivered_at,
    task_availability,
    validate_target,
    waiting_for_target,
)

PROFILE_NAME = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z")
INPUTS = ("delivery", "behavior")
BLOCKING = "'hard_blocks','contract_then_parallel'"
DELIVERY_BUDGET_SECONDS = 600
_DELIVERY_COHORT_SIZE = 20
CHAT_CARD = """json_extract(t.policy_override_json,'$.chat_signature') IS NOT NULL
    AND t.source_type IS NOT 'panel_intake' AND t.source_type IS NOT 'panel_correction'"""

# Plan versions belong to the requirement. A member can revise its own spec
# without moving into another approved batch.
LATEST_PANEL_REQUEST = """
    SELECT p.id FROM tasks p
    LEFT JOIN task_revisions r ON r.task_id=p.parent_task_id
        AND json_extract(r.diff_json,'$.receipt.task_id')=p.id
    WHERE p.parent_task_id=root.id AND p.source_type='panel_intake'
    ORDER BY COALESCE(r.spec_version,p.spec_version) DESC LIMIT 1
"""

# Corrections belong to the delivery group without joining the planner's task tree.
PANEL_DELIVERY_MEMBER = """t.source_ref=root.id AND t.project_id=root.project_id AND (
    (t.source_type='panel_intake' AND (t.id=request.id OR t.parent_task_id=request.id))
    OR (t.source_type='panel_correction'
        AND json_extract(t.policy_override_json,'$.panel_request')=request.id))"""


def chat_delivery_cohort(db, task, policy):
    batch = task["delivery_batch"]
    if task["source_type"] in ("panel_intake", "panel_correction") or policy.get("chat_signature") is None or not batch:
        return ()
    return db.execute(f"""
        SELECT t.id,t.spec_version,t.state,t.completed_at,t.policy_override_json,t.availability_target,
               json_extract(t.policy_override_json,'$.first_submitted_at') AS submitted
        FROM tasks t WHERE {CHAT_CARD} AND t.delivery_batch=?
    """, (batch,)).fetchall()


def original_submission(db, task, policy, *, cohort=None):
    if task["source_type"] == "panel_intake":
        if (policy.get("lane") in ("external_wait", "roadmap")
                and (policy.get("manual_gate") or policy.get("deferred_scope"))):
            return None
        request = db.execute(f"""
            SELECT json_extract(request.description, '$.first_submitted_at')
            FROM tasks t
            JOIN tasks root ON root.id=t.source_ref AND root.project_id=t.project_id
            JOIN tasks request ON request.id=({LATEST_PANEL_REQUEST})
            WHERE t.id=? AND root.source_type='panel_requirement'
              AND json_valid(request.description)
        """, (task["id"],)).fetchone()
        if request and request[0]:
            return request[0]
    if cohort is None:
        cohort = chat_delivery_cohort(db, task, policy)
    return min((m["submitted"] for m in cohort if m["submitted"]), key=datetime.fromisoformat,
               default=policy.get("first_submitted_at"))


def normalize_delivery_intent(intent, *, deliverable, mode):
    """Code implementation changes the repository even when it adds only tests."""
    if intent == "verify" and deliverable == "code" and mode in (None, "implementation"):
        return "change_behavior"
    return intent


def intent_for(row, policy):
    intent = policy.get("intent") or policy.get("plan_step", {}).get("intent")
    if intent in ("verify", "change_behavior", "artifact"):
        return normalize_delivery_intent(
            intent, deliverable=policy.get("deliverable"), mode=row["execution_mode"]
        )
    if row["execution_mode"] == "regression":
        return "verify"
    if row["source_type"] == "graph_analysis" or policy.get("deliverable") in ("text", "file"):
        return "artifact"
    if policy.get("deliverable") in ("browser", "computer", "readback"):
        return "verify"
    return "implementation"


def docs_only(paths):
    return bool(paths) and all(PurePosixPath(path).suffix.lower() in (".md", ".rst", ".txt") for path in paths)


def workspace_check_entry(project_policy, task_id, spec_version):
    entry = project_policy.get("workspace_checks", {}).get(task_id)
    if not isinstance(entry, dict) or entry.get("spec_version") != spec_version:
        return {}
    return entry


def workspace_code_implementation(row, policy):
    planned_code = (not policy.get("deliverable") and row["source_type"] == "panel_intake"
                    and policy.get("plan_step", {}).get("intent") in ("implementation", "change_behavior")
                    and bool(json.loads(row["write_scope_json"])))
    return ((policy.get("deliverable") == "code" or planned_code)
            and row["execution_mode"] in (None, "implementation")
            and intent_for(row, policy) != "verify")


def _host_argv(argv):
    return (isinstance(argv, list) and bool(argv)
            and all(isinstance(arg, str) and "\0" not in arg for arg in argv)
            and bool(argv[0]))


def workspace_host_commands(project, entry):
    commands = entry.get("commands", [])
    if not isinstance(commands, list) or not all(_host_argv(argv) for argv in commands):
        return ()
    return tuple(map(tuple, commands))


def _trusted_host_commands(project):
    # panel_checks is the policy source behind execution_mode.registered_checks.
    commands = {}
    for check in project.get("panel_checks", ()):
        if _host_argv(check["argv"]):
            commands.setdefault(tuple(check["argv"]), []).append(check["paths"])
    return commands


def workspace_host_revision(project, entry):
    revision = project.get("verification_environment")
    if entry.get("automatic") and not revision:
        revision = "workspace-builder-host-v1"
    if entry.get("reuse_pass") is True and isinstance(revision, str) and revision.strip():
        return revision
    return None


def automatic_policy_key(project):
    policy = {k: project.get(k) for k in ("panel_checks", "panel_check_rules", "panel_check_runtimes", "verification_profiles")}
    policy["command_execution"] = 2
    return hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest()


def workspace_host_check(row, policy, project):
    """Resolve a host check for the current spec without mutating project policy."""
    from .validator import scopes_overlap

    registered = workspace_check_entry(project, row["id"], row["spec_version"])
    if registered and not registered.get("automatic"):
        return registered
    trusted = _trusted_host_commands(project)
    scope = json.loads(row["write_scope_json"])
    requested = {
        tuple(check["argv"]) for check in json.loads(row["acceptance_criteria_json"])
        if check.get("method") == "command" and _host_argv(check.get("argv"))
    }
    commands = [list(argv) for argv, scopes in trusted.items()
                if argv in requested
                or any(not paths or scopes_overlap(scope, paths) for paths in scopes)]
    for check in json.loads(row["acceptance_criteria_json"]):
        if (check.get("method") == "command" and check.get("operator") == "exit_code"
                and type(check.get("expected")) is int and check["expected"] == 0):
            raw = check.get("argv", [])
            argv = resolve_check(raw)
            if argv and list(argv) not in commands:
                commands.append(list(argv))
    name = policy.get("verification_profile")
    if not name and not commands and verification_profile(project, "default"):
        name = "default"
    deferred = []
    for check in json.loads(row["acceptance_criteria_json"]):
        if check.get("method") != "command" or not _host_argv(check.get("argv")):
            continue
        if check.get("operator") == "exit_code" and type(check.get("expected")) is int and check["expected"] == 0:
            continue
        argv = resolve_check(check["argv"])
        if argv:
            deferred.append({**check, "argv": list(argv)})
    if not commands and not name and not deferred:
        return {}
    return {"spec_version": row["spec_version"], "commands": commands, "reuse_pass": True,
            "automatic": True, "policy_key": automatic_policy_key(project), **({"assertions": deferred} if deferred else {}), **({"verification_profile": name} if name else {})}


def workspace_host_check_note(row, policy, project, *, entry=None):
    """Describe host verification this card cannot cover yet.

    Advisory only. Command and check registration never gates execution: a card
    always starts, runs and hands back, and verification reports honestly what it
    could not run once the candidate exists.
    """
    if not workspace_code_implementation(row, policy):
        return ""
    try:
        if entry is None:
            entry = workspace_host_check(row, policy, project)
        from ..daemon.assertions import acceptance_checks

        contract = workspace_contract(row, policy, project)
        name = entry.get("verification_profile") or contract.get("verification_profile")
        profile = verification_profile(project, name) if name else None
        commands = workspace_host_commands(project, entry)
        exact = (*_trusted_host_commands(project), *commands)
        registered = workspace_check_entry(project, row["id"], row["spec_version"])
        covered = {item["id"] for item in contract.get("observations", [])}
        covered.update((profile or {}).get("scenarios", []))
        covered.update(registered.get("human_acceptance", {}).get("criteria", []))
        _, missing = acceptance_checks(
            row["acceptance_criteria_json"], exact, project=project,
            manual_checks=registered.get("manual_checks"), covered=covered,
        )
    except (TypeError, ValueError):
        # An unreadable criterion is reported at verification time, not at dispatch.
        return ""
    number = row["task_number"] or row["id"]
    if missing:
        return (f"{number}（规格 {row['spec_version']}）尚无可执行的原卡验收：" + "、".join(missing)
                + "。执行不受影响，宿主会在验收时如实记录。")
    if (workspace_host_revision(project, entry)
            and (not name or verification_profile(project, name))
            and (commands or name or entry.get("assertions"))):
        return ""
    return (f"{number}（规格 {row['spec_version']}）尚未绑定可复用的宿主检查回执。"
            "执行不受影响，宿主会在验收时如实记录。")


def workspace_contract(row, policy, project_policy):
    """Resolve the current specification's host-owned verification contract."""
    if policy.get("deliverable") not in ("browser", "code") or policy.get("verification_profile"):
        return policy
    if policy.get("deliverable") == "browser" and policy.get("observations"):
        return policy
    project = json.loads(project_policy) if isinstance(project_policy, str) else project_policy
    registered = workspace_check_entry(project, row["id"], row["spec_version"])
    if name := registered.get("verification_profile"):
        if isinstance(name, str) and verification_profile(project, name):
            return {**policy, "verification_profile": name}
    if policy.get("deliverable") == "browser" and (observations := registered.get("observations")):
        from ..web_api.workspace_evidence import validate_observations

        try:
            validate_observations(observations)
        except (TypeError, ValueError):
            return policy
        if any(check["method"] == "browser" for check in observations):
            return {**policy, "observations": observations}
    return policy


def missing_browser_contract(policy):
    return policy.get("deliverable") == "browser" and not (
        policy.get("verification_profile")
        or any(check.get("method") == "browser" for check in policy.get("observations", []))
    )


def browser_contract_note(row, policy):
    number = row["task_number"] or row["id"]
    return (
        f"{number}（规格 {row['spec_version']}）缺少可执行的原卡浏览器断言。"
        "执行不受影响；如已保留候选，补齐后复验原会话。"
    )


def dispatch_note(row, policy, project_policy):
    """Report what a card's verification contract cannot cover yet.

    Advisory only: nothing here may stop a card from being dispatched or run.
    """
    try:
        policy = workspace_contract(row, policy, project_policy)
        intent = intent_for(row, policy)
        if missing_browser_contract(policy):
            return browser_contract_note(row, policy)
        if intent == "change_behavior" and docs_only(json.loads(row["write_scope_json"])):
            return "原目标要求修改业务行为。当前写入范围只有说明文档。"
        # Typed verification promises an observable result, including when a check
        # fails. A free-form assistant answer alone cannot satisfy that promise.
        if (policy.get("intent") == intent == "verify" and not policy.get("verification_profile")
                and not policy.get("observations") and not json.loads(row["acceptance_criteria_json"])):
            return "原任务需要逐项实测，尚未绑定验收配置或原始断言。"
        name = policy.get("verification_profile")
        if name and not verification_profile(project_policy, name):
            return f"项目尚未登记可用的验收配置 {name}，本次执行将跳过该配置。"
    except (TypeError, ValueError):
        return ""
    return ""


def workspace_release_target(row, policy, project_policy):
    """Opt in workspace implementation through an explicit project registration."""
    if (row["source_type"] in ("linear_history", "graph_analysis")
            or row["execution_mode"] not in (None, "implementation")
            or intent_for(row, policy) not in ("change_behavior", "implementation")):
        return None
    target = json.loads(project_policy).get("workspace_release_target")
    if target is not None:
        validate_target(target)
    bound = declared_target(row)
    return target if bound is None or bound == target else None


def verification_profile(project_policy, name):
    profiles = (json.loads(project_policy) if isinstance(project_policy, str) else project_policy).get(
        "verification_profiles", {}
    )
    profile = profiles.get(name)
    if not isinstance(profile, dict):
        return None
    command = profile.get("command")
    probe = profile.get("probe")
    scenarios = profile.get("scenarios")
    if not (isinstance(profile.get("revision"), str) and profile["revision"]
            and isinstance(scenarios, list) and scenarios and all(
                isinstance(case, str) and PROFILE_NAME.fullmatch(case) for case in scenarios)
            and len(set(scenarios)) == len(scenarios)):
        return None
    if not all(isinstance(argv, list) and argv and all(isinstance(arg, str) for arg in argv)
               and argv[0].startswith("/") for argv in (probe, command)):
        return None
    return profile


def host_only_verification(row, policy, project_policy):
    if intent_for(row, policy) != "verify":
        return False
    name = policy.get("verification_profile")
    if name:
        profile = verification_profile(project_policy, name)
        return bool(profile and profile.get("host_only") is True)
    job = policy.get("workspace_run", {})
    if not (job.get("integration_check") and job.get("base") and policy.get("plan_children")):
        return False
    from ..live_test.readback import requires_live
    from .validator import Criterion, criterion_executable

    if policy.get("observations") or requires_live(row["id"], policy, project_policy):
        return False

    try:
        criteria = [
            Criterion.model_validate_json(json.dumps(raw))
            for raw in json.loads(row["acceptance_criteria_json"])
        ]
    except (TypeError, ValueError):
        return False
    return bool(criteria) and all(
        criterion.method == "command" and criterion_executable(criterion)
        for criterion in criteria
    )


def validate_input(edge):
    if (not isinstance(edge, dict) or not {"task", "reason"} <= edge.keys() <= {"task", "reason", "input"}
            or edge.get("input", "delivery") not in INPUTS):
        raise ValueError("invalid task prerequisite")


def dependency_input_sql(downstream="t"):
    return f"""COALESCE((SELECT value FROM json_each({downstream}.policy_override_json,'$.dependency_inputs') WHERE key=b.id),
        CASE WHEN json_extract(b.policy_override_json,'$.workspace_run.outcome.status') IS NOT NULL
             THEN 'behavior' ELSE 'delivery' END)"""


def manual_closeout_sql(alias):
    """Select the operator receipt only while it belongs to the completed spec."""
    receipt = f"{alias}.policy_override_json"
    return f"""CASE WHEN {alias}.state='Done'
        AND json_extract({receipt},'$.manual_closeout.kind')='manual_closeout'
        AND json_extract({receipt},'$.manual_closeout.task_id')={alias}.id
        AND json_extract({receipt},'$.manual_closeout.spec_version')={alias}.spec_version
        AND json_extract({receipt},'$.manual_closeout.after')='Done'
        AND length(trim(json_extract({receipt},'$.manual_closeout.note')))>0
        THEN json_extract({receipt},'$.manual_closeout') END"""


def dependency_decision_sql(downstream="t", *, input_sql=None):
    # b is the prerequisite. Drafts can bind the proposed input without a task row.
    if input_sql is None:
        input_sql = dependency_input_sql(downstream)
    return f"""CASE
        WHEN b.state <> 'Done' THEN 'upstream_incomplete'
        WHEN {waiting_for_target('b')} THEN 'target_unavailable'
        WHEN {input_sql}='behavior'
          AND COALESCE(json_extract(b.policy_override_json,'$.workspace_run.outcome.status'),
            CASE WHEN json_extract(b.policy_override_json,'$.workspace_run.business_checks')=1
                      OR (b.state='Done' AND EXISTS(SELECT 1 FROM evidences e WHERE e.task_id=b.id
                           AND e.spec_version=b.spec_version AND e.passed=1 AND e.kind='independent_review'
                           AND json_extract(CASE WHEN json_valid(e.summary) THEN e.summary END,'$.business_checks')=1))
                 THEN 'passed' ELSE '' END)<>'passed' THEN 'behavior_unverified'
        WHEN (json_extract(b.policy_override_json,'$.lane')='external_wait'
              OR json_extract(b.policy_override_json,'$.manual_closeout') IS NOT NULL)
          AND ({manual_closeout_sql('b')}) IS NULL THEN 'upstream_incomplete'
        ELSE 'satisfied' END"""


def outstanding(alias="t", *, relations=BLOCKING):
    task_id = f"{alias}.id" if alias else "?"
    return f"""SELECT * FROM (
        SELECT b.*, b.rowid AS rowid, {waiting_for_target('b')} AS waiting_for_target,
               {dependency_decision_sql("dependent")} AS decision
        FROM task_dependencies d JOIN tasks b ON b.id=d.blocker_task_id
        JOIN tasks dependent ON dependent.id=d.task_id
        WHERE d.task_id={task_id} AND d.relation_type IN ({relations})
    ) WHERE decision <> 'satisfied'"""


_RECOVERY_ACTIONS = ("environment", "plan", "evidence", "report", "integration", "repair", "resume")
_EXECUTION_STATUSES = ("running", "checking", "review", "merging", "starting", "waiting", "stopping",
                       "queued", "failed", "stopped")


def _execution_wait(db, member, policy):
    state = member["state"]
    if state == "Done":
        return None
    job = policy.get("workspace_run") or {}
    status = job.get("status")
    if status in ("review", "failed", "stopped") and job.get("next_action") in _RECOVERY_ACTIONS:
        return job["next_action"]
    if status in _EXECUTION_STATUSES and (status != "running" or job.get("run")):
        return status
    if state == "InReview":
        return "review"
    if state == "Merging":
        return "merging"
    if state == "InProgress" and db.execute("""SELECT 1 FROM runs
        WHERE task_id=? AND spec_version=? AND is_drill=0 AND started_at IS NOT NULL
          AND ended_at IS NULL AND dispatch_state IN ('spawned', 'running') LIMIT 1
    """, (member["id"], member["spec_version"])).fetchone():
        return "running"
    if state in ("Backlog", "Todo", "Ready") and (policy.get("start_request") or {}).get("status") in (
        "queued", "prepared"
    ):
        return "queued"
    return None


def current_wait(db, members, deliveries, targets, completion):
    """Explain what the original request is waiting for in this ledger snapshot."""
    remaining = [(m, p, t) for m, p, t, completed in zip(members, deliveries, targets, completion, strict=True)
                 if completed is None]
    if not remaining:
        return None
    execution = [_execution_wait(db, m, p) for m, p, t in remaining
                 if not t or t["status"] != "waiting_for_availability"]
    if not execution:
        return "availability"
    return next((reason for reason in (*_RECOVERY_ACTIONS, *_EXECUTION_STATUSES) if reason in execution),
                "unconfirmed")


def _timeout_stage(deliveries, targets, completion, deadline):
    undelivered = waiting_for_availability = 0
    tails = []
    for delivery, target, completed in zip(deliveries, targets, completion, strict=True):
        if completed and completed <= deadline:
            continue
        undelivered += 1
        if target and target.get("integrated_at") and datetime.fromisoformat(target["integrated_at"]) <= deadline:
            waiting_for_availability += 1
            continue
        tail = delivery.get("budget_tail") or {}
        if not tail.get("stage"):
            continue
        tails.append(tail)
    if undelivered and waiting_for_availability == undelivered:
        return "availability"
    # Prefer observations recorded after the budget expired, then the latest available tail.
    saved = max(tails, key=lambda tail: (tail.get("over_budget", False), tail.get("observed_at") or "", tail["stage"]),
                default=None)
    return saved["stage"] if saved else "unknown"


def scorecard(db, now, since=None, *, cohort: int | None = None):
    """Use original requests as the denominator, including drafts and open work."""
    offset = 0
    if cohort is not None:
        if cohort < 1 or not since:
            raise ValueError("delivery cohort requires a positive number and a baseline")
        datetime.fromisoformat(since)
        # SQLite offsets are signed 64-bit. Larger offsets also have no rows.
        offset = min((cohort - 1) * _DELIVERY_COHORT_SIZE, 2**63 - 1)
    order = "ASC" if since else "DESC"
    rows = db.execute(f"""
        WITH groups AS (
          SELECT t.id AS key, json_extract(r.diff_json,'$.first_submitted_at') AS submitted
          FROM tasks t JOIN task_revisions r ON r.task_id=t.id AND r.spec_version=1
          WHERE t.source_type='panel_requirement'
            AND (
              COALESCE((SELECT json_extract(current.diff_json,'$.proposal.parked_only')
                        FROM task_revisions current
                        WHERE current.task_id=t.id AND current.spec_version=t.spec_version), 0) = 0
              OR EXISTS (SELECT 1 FROM tasks approved
                         WHERE approved.parent_task_id=t.id AND approved.source_type='panel_intake')
            )
          UNION ALL
          SELECT COALESCE(t.delivery_batch,t.id), min(json_extract(t.policy_override_json,'$.first_submitted_at'))
          FROM tasks t WHERE {CHAT_CARD}
          GROUP BY 1
        )
        SELECT key,submitted FROM groups WHERE submitted IS NOT NULL
          AND (? IS NULL OR julianday(submitted) >= julianday(?))
        ORDER BY julianday(submitted) {order}, key LIMIT ? OFFSET ?
    """, (since, since, _DELIVERY_COHORT_SIZE, offset)).fetchall()
    result = dict(total=len(rows), first_on_time=0, delivered=0, pending=0,
                  over_budget=0, repaired=0, pending_reasons={}, over_budget_reasons={})
    if since:
        result.update(since=since, target=_DELIVERY_COHORT_SIZE)
    if cohort is not None:
        result["cohort"] = cohort
    for key, submitted in rows:
        members = db.execute(f"""
            SELECT t.id,t.spec_version,t.state,t.completed_at,t.policy_override_json,t.availability_target,
                   EXISTS(SELECT 1 FROM runs r WHERE r.task_id=t.id AND r.is_drill=0
                          AND r.role='fix' AND r.started_at IS NOT NULL) AS fixed,
                   EXISTS(SELECT 1 FROM activity_events e WHERE e.task_id=t.id
                          AND e.kind='delivery_reopened') AS reopened
            FROM tasks t LEFT JOIN tasks root ON root.id=?
            LEFT JOIN tasks request ON request.id=({LATEST_PANEL_REQUEST})
            WHERE ({PANEL_DELIVERY_MEMBER})
            OR COALESCE(t.delivery_batch,t.id)=? AND {CHAT_CARD}
        """, (key, key)).fetchall()
        deliveries = [json.loads(m["policy_override_json"]) for m in members]
        targets = [task_availability(db, m, p) for m, p in zip(members, deliveries, strict=True)]
        completion = [delivered_at(m, target) for m, target in zip(members, targets, strict=True)]
        done = bool(completion) and all(completion)
        when = max(completion) if done else now
        started = datetime.fromisoformat(submitted)
        elapsed = (when - started).total_seconds()
        first = done and any(d.get("first_delivery", {}).get("status") == "done" for d in deliveries) and all(
            d.get("first_delivery", {}).get("status", "done") == "done" and not d.get("workspace_reworks")
            for d in deliveries) and not any(m["fixed"] or m["reopened"] for m in members)
        repaired = sum(d.get("workspace_reworks", 0) for d in deliveries) + sum(m["fixed"] for m in members)
        result["repaired"] += done and repaired == 1
        if not done:
            reason = current_wait(db, members, deliveries, targets, completion) or "unconfirmed"
            counts = result["pending_reasons"]
            counts[reason] = counts.get(reason, 0) + 1
        if elapsed > DELIVERY_BUDGET_SECONDS:
            result["over_budget"] += 1
            stage = _timeout_stage(deliveries, targets, completion, started + timedelta(seconds=DELIVERY_BUDGET_SECONDS))
            counts = result["over_budget_reasons"]
            counts[stage] = counts.get(stage, 0) + 1
        result["delivered"] += done
        result["pending"] += not done
        result["first_on_time"] += first and elapsed <= DELIVERY_BUDGET_SECONDS
    return result

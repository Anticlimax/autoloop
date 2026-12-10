"""Authorize project pick-up or an exact card without executing in an HTTP request."""

import json
import re
from dataclasses import asdict
from graphlib import TopologicalSorter
from hashlib import sha256
from heapq import heapify, heappop, heappush
from pathlib import Path
from subprocess import SubprocessError
from uuid import uuid4

from ..daemon.agents import builder_profile, builder_routes
from ..daemon.execution_mode import (
    LOCAL_RUNNER_RETIRED,
    workspace_request,
    workspace_start_issue,
)
from ..daemon.local import config
from ..daemon.queued_starts import TRIAGE, content_key
from ..db.ledger import ApprovalDenied, VersionConflict, _json, _timestamp
from ..execution_profiles import HOST_VERIFICATION_PROFILE
from ..merge.worktree import WorktreeManager
from ..onboarding.verification import project_verification
from ..planner.delivery_contract import (
    BLOCKING,
    dispatch_note,
    host_only_verification,
    workspace_host_check_note,
)
from ..routing.router import ModelPin
from ..routing.task_type import LABELS, rank, route_history, task_type
from ..routing.workspace import authorized_candidates
from ..workspace_runs.service import ACTIVE, _save, legacy_projection_failure
from .recovery import recovery_action, recovery_analysis_id
from .viewmodels import business_text, prerequisite_issue, public_key
from .workspace_checks import backfill_pickup_lanes, import_assertions, pickup_issue


class StartUnavailable(ValueError):
    pass


def agents(path):
    try:
        routes = builder_routes(config(path))
        result = {}
        seen = set()
        for name, route in routes.items():
            profile = builder_profile(route)
            if profile not in seen:
                fields = asdict(profile)
                fields.pop("role")
                result[name] = fields
                seen.add(profile)
        return result
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        return {}


def _candidate_profiles(value):
    if not isinstance(value, list):
        raise ValueError("expected an array of workspace candidates")
    profiles = {}
    for candidate in value:
        if not isinstance(candidate, dict) or not {"provider", "model"} <= candidate.keys() <= {
            "provider", "model", "effort",
        }:
            raise ValueError("expected provider, model and optional effort in each workspace candidate")
        provider, model, effort = candidate["provider"], candidate["model"], candidate.get("effort", "")
        if (provider == "workspace" or any(
            not isinstance(field, str) or not field.strip() for field in (provider, model)
        )):
            raise ValueError("expected a workspace candidate provider and model")
        if not isinstance(effort, str):
            raise ValueError("expected a workspace candidate effort string")
        profiles.setdefault(ModelPin(provider, model, effort), len(profiles))
    return profiles


def _registered_candidates(candidates, configured):
    return {
        allowed: index
        for requested, index in candidates.items()
        for allowed in configured
        if (allowed.provider, allowed.model) == (requested.provider, requested.model)
        and (not requested.effort or requested.effort == allowed.effort)
    }


def _auto_profile(settings, task, candidates, history, project_policy):
    routes = builder_routes(settings) if settings.get("builder") else {}
    configured = {
        ModelPin(p.provider, p.model, p.effort): route
        for route in routes.values() if (p := builder_profile(route))
    }
    if candidates is None:
        candidates = {pin: route.get("priority", i) for i, (pin, route) in enumerate(configured.items())}
    if project_policy.get("require_registered_automatic_models") is True:
        candidates = _registered_candidates(candidates, configured)
    kind = _start_task_type(task, json.loads(task["policy_override_json"]))
    required = set(json.loads(task["required_capabilities_json"])) - LABELS.keys()
    bias = project_policy.get("routing_bias", {}).get(kind, {})
    ranked = []
    budget = max((route.get("budget", 0) for route in routes.values()), default=0)
    authorized = list(authorized_candidates(candidates, configured, required, budget))
    for candidate in authorized:
        if candidate.get("excluded"):
            continue
        pin = ModelPin(*(candidate[field] for field in ("provider", "model", "effort")))
        capabilities = candidate["capabilities"]
        fit, rate, preference, passed, total = rank(
            pin, kind, history, capabilities, bias.get(pin.model, 0)
        )
        ranked.append(((fit, rate, preference, -candidate["index"]), pin, passed, total))
    if not ranked:
        return None, None, []
    score, selected, passed, total = max(ranked, key=lambda option: option[0])
    history_text = f"本项目同类已通过 {passed}/{total} 次" if total else "本项目暂无同类结果"
    fit_text = "匹配该类型的模型偏好" if score[0] else "按可用候选排序"
    return asdict(selected), f"{LABELS[kind]}任务，{fit_text}，{history_text}。", authorized


def _start_task_type(task, policy):
    kind = task["task_type"]
    return kind if kind in LABELS else task_type(task, policy)


def _fresh_start(task, policy, *, replace_queued=False):
    start = policy.get("start_request") or {}
    return (
        task["state"] in (*TRIAGE, "Ready")
        and task["archetype"] is None
        and not policy.get("plan_digest")
        and not policy.get("deprecated_scope")
        and (start.get("status") != "queued" or replace_queued)
    )


def project_pickup_candidate(task, policy):
    return (
        not pickup_issue(policy)
        and task["state"] != "Inbox"
        and _fresh_start(task, policy)
        and not policy.get("workspace_run")
        and not policy.get("start_request")
        and not policy.get("automation_hold")
        and not policy.get("board_reopen_requires_start")
        and not policy.get("inbox", {}).get("tracking_only")
        and task["source_type"] != "graph_analysis"
        and policy.get("recovery_analysis") != recovery_analysis_id(task)
    )


def project_pickup_lag(project):
    try:
        return WorktreeManager(
            Path(project["repo_path"]), default_branch=project["default_branch"]
        ).default_branch_lag()
    except (ValueError, OSError, SubprocessError):
        return 0


def _start_selection(row, policy, agent, profile, runtime, project_policy, candidates, history):
    if agent == "local-checks":
        return None, None, [], LOCAL_RUNNER_RETIRED
    if issue := workspace_start_issue(runtime, policy):
        return None, None, [], issue
    # Missing or unusable command registration never selects an agent away.
    if agent != "auto":
        return profile, None, [], None
    if candidates is not None:
        if host_only_verification(row, policy, project_policy):
            return HOST_VERIFICATION_PROFILE, None, [], None
        if not candidates:
            return None, None, [], "T3 当前没有可用于自动启动的模型候选"
    selected, reason, authorized = _auto_profile(
        runtime, row, candidates, history, json.loads(project_policy)
    )
    required = set(json.loads(row["required_capabilities_json"])) - LABELS.keys()
    if (selected is None and candidates is None and not required
            and json.loads(project_policy).get("require_registered_automatic_models") is not True):
        selected = {"provider": "workspace", "model": "项目默认", "effort": ""}
    issue = "T3 当前没有符合本卡能力要求的模型候选" if not selected else None
    return selected, reason, authorized, issue


def project_pickup_request(db, row, policy, activation, runtime, project_policy, now):
    agent = activation["agent"]
    candidates = activation.get("candidates")
    if candidates is not None:
        candidates = _candidate_profiles(candidates)
    history = route_history(db, row["project_id"]) if agent == "auto" else None
    profile, reason, authorized, _ = _start_selection(
        row, policy, agent, activation["profile"], runtime, project_policy, candidates, history
    )
    if profile is None:
        return None
    return {
        "scope": "project", "key": activation["key"], "agent": agent, "profile": profile,
        "status": "queued", "authorized_at": _timestamp(now), "content": content_key(row),
        **({"selection_reason": reason} if reason else {}),
        **({"auto_candidates": authorized} if authorized else {}),
    }


def _pickup_dependencies(db, project_id):
    return db.execute(f"""
        SELECT d.task_id, d.blocker_task_id FROM task_dependencies d
        JOIN tasks t ON t.id=d.task_id
        WHERE t.project_id=? AND d.relation_type IN ({BLOCKING})
    """, (project_id,)).fetchall()


def _pickup_order(cards, dependencies):
    # Keep board priority among available steps, while putting every in-batch blocker first.
    by_id = {task_id: i for i, task_id in enumerate(cards)}
    graph = TopologicalSorter()
    for task_id in cards:
        graph.add(task_id)
    for task_id, blocker_id in dependencies:
        if task_id in by_id and blocker_id in by_id:
            graph.add(task_id, blocker_id)
    graph.prepare()
    ready = [by_id[task_id] for task_id in graph.get_ready()]
    heapify(ready)
    ordered = []
    while ready:
        task_id = cards[heappop(ready)]
        ordered.append(task_id)
        graph.done(task_id)
        for available in graph.get_ready():
            heappush(ready, by_id[available])
    return ordered


def preflight(views, slug, config_path):
    with views.ledger._write() as db:
        row = views._project_row(db, slug)
        backfill_pickup_lanes(db, row["id"])
        project = db.execute(
            "SELECT * FROM projects WHERE id=?", (row["id"],)
        ).fetchone()
        tasks = db.execute(
            """
            SELECT t.*
            FROM tasks t WHERE t.project_id=? AND t.state IN ('Inbox','Backlog','Todo','Ready','Blocked','WaitingHuman')
              AND json_extract(t.policy_override_json,'$.inbox.tracking_only') IS NOT 1
              AND t.source_type IS NOT 'graph_analysis'
            ORDER BY t.priority,t.rowid
        """,
            (project["id"],),
        ).fetchall()
        blockers = {task["id"]: prerequisite_issue(db, task["id"]) for task in tasks}
        dependencies = _pickup_dependencies(db, project["id"])
    runtime = config(config_path) if config_path.exists() else {}
    repo = Path(project["repo_path"])
    project_policy = project["policy_json"]
    project_settings = json.loads(project_policy)
    paused = bool(project["paused"] or project_settings.get("dispatch_paused"))
    baseline_lag = 0
    try:
        manager = WorktreeManager(
            repo, default_branch=project["default_branch"]
        )
        baseline = manager.verified_base()
        baseline_lag = manager.default_branch_lag()
    except (ValueError, OSError, SubprocessError):
        baseline = None
    baseline_issue = (
        f"集成分支 {project['integration_branch']} 落后于主分支 {project['default_branch']}（缺 {baseline_lag} 个提交），请先对齐基线后再启动"
        if baseline_lag > 0
        else None
    )
    cards = []
    pickup_cards, skipped_external = {}, []
    planning_pool_count = 0
    for task in tasks:
        policy = json.loads(task["policy_override_json"])
        mode = task["execution_mode"] or "implementation"
        lane_issue = pickup_issue(policy)
        gate_issue = lane_issue if policy["lane"] == "external_wait" else None
        dependency_issue = blockers[task["id"]]
        ref = {"task_key": public_key(task["id"]), "task_number": task["task_number"],
               "title": business_text(task["title"], "任务")}
        if policy["lane"] == "roadmap":
            planning_pool_count += 1
        if gate_issue:
            skipped_external.append({**ref, "state": task["state"], "issue": gate_issue})
        if task["state"] == "WaitingHuman":
            continue
        issue = workspace_start_issue(runtime, policy)
        # Verification configuration only produces a remark. It never keeps a card
        # out of the queue, so a missing command or check cannot stop execution.
        note = dispatch_note(task, policy, project_policy) or None
        if not issue and paused:
            issue = "项目调度已暂停"
        elif not issue and gate_issue:
            issue = gate_issue
        elif not issue and baseline_issue and mode == "implementation":
            issue = baseline_issue
        elif not issue and task["state"] == "Blocked":
            issue = (policy.get("workspace_run", {}).get("reason") or policy.get("execution_blocker")
                     or "上次执行已中断，可从任务卡重试")
        elif not issue and not baseline:
            issue = "项目集成基线不可用"
        if not issue:
            note = note or workspace_host_check_note(task, policy, project_settings) or None
            if mode == "import":
                try:
                    import_assertions(repo, policy.get("builder_sources", {}))
                except (ValueError, OSError, SubprocessError) as exc:
                    issue = str(exc)
        previous = policy.get("workspace_run") or {}
        if (not issue and not baseline_issue and not policy.get("automation_hold")
                and not legacy_projection_failure(previous)
                and not (not previous and policy.get("recovery_analysis")
                         and policy["recovery_analysis"] == recovery_analysis_id(task))
                and project_pickup_candidate(task, policy)):
            pickup_cards[task["id"]] = {**ref, "state": task["state"], "prerequisite_issue": dependency_issue}
        if dependency_issue and not issue:
            issue = dependency_issue
        cards.append(
            {
                **ref,
                "mode": mode,
                "registered_regression": False,
                "issue": issue,
                "note": note,
                "status": "waiting"
                if issue
                else "ready"
                if task["state"] == "Ready"
                else "prepare",
            }
        )
    return {
        "baseline": baseline,
        "baseline_behind_default": baseline_lag,
        "baseline_issue": baseline_issue,
        "verification_profile": project_verification(project["slug"], project["repo_path"]),
        "pause_mode": project_settings.get("pause_mode"),
        "cards": cards,
        "paused": paused,
        "pickup_preview": {
            "cards": [pickup_cards[task_id] for task_id in _pickup_order(list(pickup_cards), dependencies)],
            "skipped_external": skipped_external,
            "planning_pool_count": planning_pool_count,
        },
    }


def request_start(views, slug, payload, approver, config_path):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if not isinstance(payload, dict) or not {"agent", "key"} <= payload.keys() <= {
        "agent",
        "key",
        "task",
        "effort",
        "candidates",
    }:
        raise ValueError("expected agent, request key and optional task or routing options")
    agent, key, target = payload["agent"], payload["key"], payload.get("task")
    explicit_workspace = isinstance(agent, str) and agent.startswith("workspace:")
    effort = payload.get("effort", "")
    if "effort" in payload and (not explicit_workspace or not isinstance(effort, str)):
        raise ValueError("effort must be a string for an explicit workspace model")
    candidates = None
    if "candidates" in payload:
        if agent != "auto":
            raise ValueError("candidates are only supported for auto")
        candidates = _candidate_profiles(payload["candidates"])
    routing_key = None
    if effort or candidates is not None:
        routing = {"effort": effort, "candidates": [asdict(pin) for pin in candidates or ()]}
        routing_key = sha256(_json(routing).encode()).hexdigest()
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", key):
        raise ValueError("invalid start key")
    if target is not None and (
        not isinstance(target, str)
        or not re.fullmatch(r"[\w-]{1,128}", target, re.ASCII)
    ):
        raise ValueError("invalid task key")
    catalog = agents(config_path)
    profile = catalog.get(agent) if isinstance(agent, str) else None
    runtime = config(config_path) if config_path.exists() else {}
    settings = runtime if agent == "auto" else None
    session = agent == "workspace" or explicit_workspace
    if session:
        instance, _, model = agent.removeprefix("workspace:").partition("/")
        if agent != "workspace" and (not instance or not model or len(agent) > 300):
            raise ValueError("invalid workspace model")
        profile = {"provider": instance if agent != "workspace" else "workspace",
                   "model": model or "项目默认", "effort": effort}
    if profile is None and agent not in ("auto", "local-checks"):
        raise StartUnavailable("所选 Agent 未配置为 AutoLoop 执行器")
    scope = "task" if target else "project"
    ledger = views.ledger
    with ledger._write() as db:
        project = views._project_row(db, slug)
        project_meta = db.execute(
            "SELECT policy_json, repo_path, default_branch, integration_branch FROM projects WHERE id=?",
            (project["id"],),
        ).fetchone()
        project_policy = project_meta["policy_json"]
        project_settings = json.loads(project_policy)
        if target is None:
            if agent == "local-checks":
                raise StartUnavailable(LOCAL_RUNNER_RETIRED)
            if issue := workspace_start_issue(runtime, {}):
                raise StartUnavailable(issue)
            backfill_pickup_lanes(db, project["id"])
            current = project_settings.get("auto_pickup", {})
            if agent == "auto" and project_settings.get("require_registered_automatic_models") is True:
                routes = builder_routes(runtime) if runtime.get("builder") else {}
                configured = {
                    ModelPin(registered.provider, registered.model, registered.effort): index
                    for index, route in enumerate(routes.values())
                    if (registered := builder_profile(route))
                }
                candidates = _registered_candidates(candidates if candidates is not None else configured, configured)
                if not candidates:
                    raise StartUnavailable("项目没有符合本次授权的已登记模型")
            activation = {
                "enabled": True, "key": key, "agent": agent, "profile": profile, "routing": routing_key,
                **({"candidates": [asdict(pin) for pin in candidates]} if candidates is not None else {}),
            }
            if current.get("key") == key:
                if any(current[field] != activation[field] for field in ("agent", "routing")):
                    raise VersionConflict("start key used for a different request")
                return {"scope": scope, "agent": profile, "cards": [], "auto_pickup": current["enabled"]}
            if project["paused"] or project_settings.get("dispatch_paused"):
                raise StartUnavailable("项目调度已暂停，请先恢复调度")
            if lag := project_pickup_lag(project_meta):
                raise StartUnavailable(
                    f"集成分支 {project_meta['integration_branch']} 落后于主分支（缺 {lag} 个提交），请先对齐基线后再启动"
                )
            project_settings["auto_pickup"] = activation
            db.execute("UPDATE projects SET policy_json=? WHERE id=?", (_json(project_settings), project["id"]))
            skipped = []
            for row in db.execute("SELECT * FROM tasks WHERE project_id=? AND state<>'Cancelled'", (project["id"],)):
                policy = json.loads(row["policy_override_json"])
                if row["state"] == "Done" or policy.get("inbox", {}).get("tracking_only"):
                    continue
                issue = workspace_start_issue(runtime, policy)
                if not issue and policy["lane"] == "external_wait":
                    issue = pickup_issue(policy)
                if issue:
                    skipped.append({"task_key": public_key(row["id"]), "task_number": row["task_number"],
                                    "agent": None, "status": "unavailable", "issue": issue})
            return {"scope": scope, "agent": profile, "cards": skipped, "auto_pickup": True}
        db.create_function("web_public_key", 1, public_key, deterministic=True)
        rows = db.execute(
            """
            SELECT t.*
            FROM tasks t WHERE t.project_id=?
              AND json_extract(t.policy_override_json,'$.inbox.tracking_only') IS NOT 1
              AND t.source_type IS NOT 'graph_analysis'
              AND (? IS NULL OR web_public_key(t.id)=? OR t.task_number=?)
            ORDER BY t.priority,t.rowid
        """,
            (project["id"], target, target, target),
        ).fetchall()
        if target and len(rows) != 1:
            raise KeyError(target)
        historical = {event["task_id"] for event in db.execute("""
            SELECT e.task_id FROM activity_events e JOIN tasks t ON t.id=e.task_id
            WHERE t.project_id=? AND e.source='start' AND e.source_id=?
              AND e.kind IN ('queued','resumed')
        """, (project["id"], key))}
        history = route_history(db, project["id"]) if settings is not None else None
        replay, eligible, unavailable = [], [], []
        for row in rows:
            policy = json.loads(row["policy_override_json"])
            if row["state"] == "Cancelled":
                continue
            if row["source_type"] == "panel_intake" and policy.get("lane") in ("external_wait", "roadmap"):
                if target:
                    raise StartUnavailable(pickup_issue(policy))
                continue
            if agent == "local-checks" or policy.get("sandbox_level") == "L0":
                raise StartUnavailable(LOCAL_RUNNER_RETIRED)
            hold = policy.get("automation_hold")
            if hold and (not target or agent in ("auto", "local-checks") or hold["kind"] != "budget_exceeded"
                         or (policy.get("workspace_run") or {}).get("status") == "stopping"):
                if target:
                    raise StartUnavailable(hold["reason"])
                continue
            prior = policy.get("start_request") or {}
            ref = {"task_key": public_key(row["id"]), "task_number": row["task_number"]}
            if prior.get("key") == key:
                if prior["scope"] != scope or prior["agent"] != agent or prior.get("routing") != routing_key:
                    raise VersionConflict("start key used for a different request")
                replay.append(
                    {**ref, "status": prior["status"], "agent": prior["profile"],
                     **({"selection_reason": prior["selection_reason"]} if prior.get("selection_reason") else {})}
                )
                continue
            if row["id"] in historical:
                replay.append({**ref, "status": "previously_processed", "agent": None})
                continue
            if issue := workspace_start_issue(runtime, policy):
                raise StartUnavailable(issue)
            if row["state"] == "Inbox" and row["source_type"] == "platform_proposal":
                if target:
                    raise StartUnavailable("平台提案须由操作者先移出 Inbox")
                continue
            retry = ("Ready" if row["archetype"] else "Backlog") if hold else None
            previous = policy.get("workspace_run") or {}
            if legacy_projection_failure(previous):
                if target:
                    raise StartUnavailable("正在等待原工作台核对已绑定的会话或项目")
                continue
            if (not previous and policy.get("recovery_analysis")
                    and policy["recovery_analysis"] == recovery_analysis_id(row)):
                if target:
                    raise StartUnavailable(policy.get("execution_blocker") or "请查看原任务的恢复诊断")
                continue
            action = recovery_action(row, policy, previous)
            if target and action in ("plan", "report", "evidence", "repair"):
                raise StartUnavailable(previous.get("reason") or "请查看任务的交付与恢复记录")
            if target and action in ("environment", "integration") and previous.get("head"):
                raise StartUnavailable(previous["reason"] if previous.get("integration_conflict")
                                       else "已保留候选。环境恢复后可直接复验原交付物。")
            if target and previous.get("status") in ("failed", "stopped"):
                retry = "Backlog"
            if target and row["state"] == "Blocked" and row["archetype"] and prior:
                if blocked := prerequisite_issue(db, row["id"]):
                    raise StartUnavailable(blocked)
                latest = db.execute(
                    """
                    SELECT dispatch_state FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0
                    ORDER BY fencing_epoch DESC LIMIT 1
                """,
                    (row["id"], row["spec_version"]),
                ).fetchone()
                if latest and latest["dispatch_state"] == "failed":
                    retry = "Ready"
            replace_queued = bool(target and prior.get("scope") == "project" and (
                project_settings.get("dispatch_paused")
                or (row["state"] == "Backlog" and previous.get("status") in (None, "queued"))
            ))
            if retry or _fresh_start(row, policy, replace_queued=replace_queued):
                selected, selection_reason, auto_candidates, issue = _start_selection(
                    row, policy, agent, profile, runtime, project_policy, candidates, history
                )
                if issue:
                    unavailable.append({**ref, "agent": None, "status": "unavailable", "issue": issue})
                if selected:
                    if selection_reason:
                        ref["selection_reason"] = selection_reason
                    eligible.append((row, policy, {**ref, "agent": selected}, retry,
                                     auto_candidates))
        if replay:
            return {"scope": scope, "agent": profile, "cards": replay + unavailable}
        if project["paused"] or (not target and project_settings.get("dispatch_paused")):
            raise StartUnavailable("项目调度已暂停，请先恢复调度")
        if unavailable and not eligible:
            raise StartUnavailable(unavailable[0]["issue"])
        if target and not eligible:
            row = rows[0]
            prior_policy = json.loads(row["policy_override_json"])
            last = prior_policy.get("workspace_run") or prior_policy.get("start_request") or {}
            if last.get("reason") or prior_policy.get("execution_blocker"):
                raise StartUnavailable(last.get("reason") or prior_policy["execution_blocker"])
            if row["state"] == "Done":
                raise StartUnavailable("这张任务卡已完成")
            if last.get("status") == "queued":
                raise StartUnavailable("这张任务卡已在队列中")
            raise StartUnavailable("当前任务状态为 " + row["state"] + "，未创建新运行")
        stamp = _timestamp(ledger._clock())
        for row, policy, ref, retry, auto_candidates in eligible:
            policy.pop("board_reopen_requires_start", None)
            if hold := policy.pop("automation_hold", None):
                policy.setdefault("automation_hold_history", []).append(hold)
                policy.pop("execution_blocker", None)
                policy["automatic_budget_reset_at"] = _timestamp(ledger._clock())
            policy["start_request"] = {
                "key": key,
                "agent": agent,
                "scope": scope,
                "profile": ref["agent"],
                "status": "queued",
                "authorized_at": stamp,
                "content": content_key(row),
            }
            if routing_key is not None:
                policy["start_request"]["routing"] = routing_key
            if auto_candidates:
                policy["start_request"]["auto_candidates"] = auto_candidates
            if ref.get("selection_reason"):
                policy["start_request"]["selection_reason"] = ref["selection_reason"]
            if target and project_settings.get("dispatch_paused"):
                policy["start_request"]["pause_override"] = project_settings["dispatch_paused"]
            kind = _start_task_type(row, policy)
            policy["task_type"] = kind
            capabilities = set(json.loads(row["required_capabilities_json"])) - LABELS.keys()
            capabilities.add(kind)
            previous = policy.get("workspace_run") or {}
            if previous.get("thread"):
                policy.setdefault("execution_history", []).append({
                    k: previous[k] for k in ("thread", "run", "profile", "status", "reason", "head", "message", "outcome", "handoff", "projection_recovery", "task_type", "routing_receipt", "startup_quota_failures") if k in previous
                })
            if retry and not previous:
                prior_head = db.execute("""SELECT head_commit FROM runs WHERE task_id=? AND spec_version=?
                    AND head_commit IS NOT NULL AND role IN ('builder','fix') ORDER BY rowid DESC LIMIT 1""",
                    (row["id"], row["spec_version"])).fetchone()
                if prior_head:
                    policy["retry_candidate"] = prior_head[0]
            if retry and policy.get("execution_blocker"):
                policy["retry_context"] = policy["execution_blocker"]
            policy.pop("review_resume", None)
            if previous.get("message") or previous.get("head") and previous["head"] != previous.get("base"):
                policy["workspace_reworks"] = policy.get("workspace_reworks", 0) + 1
            if previous.get("planned") or (row["source_type"] == "panel_intake" and row["parent_task_id"]):
                retry = "Ready"
                policy.pop("workspace_run", None)
                policy["start_request"]["planned"] = True
                if ref["agent"]["provider"] == "workspace":
                    policy["start_request"]["fallback"] = catalog.get("default")
            else:
                policy["workspace_run"] = workspace_request(row, project["id"], key, ref["agent"])
                policy["workspace_run"]["task_type"] = kind
                if retry and policy.get("plan_digest"):
                    policy["workspace_run"]["planned"] = True
                if ref["agent"]["provider"] == "workspace":
                    policy["workspace_run"]["fallback"] = catalog.get("default")
            policy["start_request"]["status"] = "queued"
            if retry:
                policy.pop("execution_blocker", None)
            db.execute(
                """UPDATE tasks SET state=?, policy_override_json=?, required_capabilities_json=?, updated_at=?, version=version+1
                          WHERE id=?""",
                (retry or row["state"], _json(policy), _json(sorted(capabilities)), stamp, row["id"]),
            )
            db.execute(
                """INSERT INTO activity_events(task_id,spec_version,source,source_id,kind,occurred_at,priority)
                VALUES(?,?,'start',?,?,?,?)""",
                (
                    row["id"],
                    row["spec_version"],
                    key,
                    "resumed" if retry else "queued",
                    stamp,
                    row["priority"],
                ),
            )
        return {
            "scope": scope,
            "agent": profile,
            "cards": [{**ref, "status": "queued"} for _, _, ref, _, _ in eligible] + unavailable,
        }


def control_queue(views, slug, payload, approver, *, stop_native=None):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if (
        not isinstance(payload, dict)
        or set(payload) != {"action"}
        or payload["action"] not in ("pause", "resume", "stop")
    ):
        raise ValueError("invalid queue action")
    with views.ledger._write() as db:
        project = views._project_row(db, slug)
        policy = json.loads(
            db.execute(
                "SELECT policy_json FROM projects WHERE id=?", (project["id"],)
            ).fetchone()[0]
        )
        action = payload["action"]
        paused = action != "resume"
        if paused:
            if action == "stop" or not policy.get("dispatch_paused"):
                policy["dispatch_paused"] = uuid4().hex
            if action == "stop" or "pause_mode" not in policy:
                policy["pause_mode"] = "emergency" if action == "stop" else "soft"
            if action == "stop" and policy.get("auto_pickup"):
                policy["auto_pickup"]["enabled"] = False
        else:
            policy.pop("dispatch_paused", None)
            policy.pop("pause_mode", None)
        db.execute(
            "UPDATE projects SET policy_json=? WHERE id=?",
            (_json(policy), project["id"]),
        )
        native = []
        pending = []
        stopping = 0
        if action == "stop":
            for row in db.execute("SELECT * FROM tasks WHERE project_id=?", (project["id"],)):
                task_policy = json.loads(row["policy_override_json"])
                job = task_policy.get("workspace_run", {})
                start = task_policy.get("start_request") or {}
                # Older queued workspace requests stored a deterministic thread key
                # before any workspace session existed.
                queue_key = job.get("key") or start.get("key")
                provisional = queue_key and workspace_request(row, project["id"], queue_key, {})["thread"]
                if (
                    start.get("scope") == "project"
                    and (job.get("status") or start.get("status")) == "queued"
                    and not job.get("run")
                    and job.get("thread") in (None, provisional)
                    and not job.get("resume_worktree")
                    and not db.execute(
                        "SELECT 1 FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0",
                        (row["id"], row["spec_version"]),
                    ).fetchone()
                ):
                    task_policy.pop("workspace_run", None)
                    task_policy.pop("start_request", None)
                    task_policy.pop("workspace_release_drain", None)
                    db.execute(
                        "UPDATE tasks SET policy_override_json=?,updated_at=?,version=version+1 WHERE id=?",
                        (_json(task_policy), _timestamp(views.ledger._clock()), row["id"]),
                    )
                    continue
                if job.get("status") in (*ACTIVE, "checking"):
                    if row["state"] in ("Merging", "Done"):
                        pending.append(public_key(row["id"]))
                        continue
                    if job["status"] == "checking":
                        job["stop_host_check"] = True
                    job.update(status="stopping", emergency_stop=True)
                    _save(views.ledger, db, row, task_policy)
                    stopping += 1
            native = [public_key(row[0]) for row in db.execute(
                """SELECT DISTINCT t.id FROM tasks t JOIN runs r ON r.task_id=t.id
                   WHERE t.project_id=? AND r.spec_version=t.spec_version AND r.is_drill=0
                     AND r.dispatch_state IN ('intent_written','spawned','running')""", (project["id"],)
            )]
    result = {"paused": paused or bool(project["paused"])}
    if action == "stop":
        for key in native:
            try:
                if stop_native is None:
                    pending.append(key)
                else:
                    stop_native(views, slug, key, uuid4().hex)
                    stopping += 1
            except (OSError, ValueError):
                pending.append(key)
        result.update(pause_mode="emergency", stopping=stopping, stop_unconfirmed=pending)
    return result

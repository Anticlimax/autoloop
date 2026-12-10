"""Plan a panel request against a committed repository and install the approved batch."""

import json
import re
from dataclasses import replace
from graphlib import CycleError
from pathlib import PurePosixPath

from ..bots.context import role_template
from ..db.ledger import Ledger, _json, _task
from ..db.task_numbers import allocate_task_numbers
from ..human_brief import generate_brief
from ..models import ActionKind, GateType, TaskState, VerificationTier, WorkerRole
from .check_commands import resolve_check
from .delivery_contract import docs_only
from .recon import Recon
from .replan import _check_dependencies, _digest, _link, _row, install_plan
from .scope import check_plan_scope
from .task_lanes import apply_lane
from .validator import (
    Criterion,
    Mapping,
    Plan,
    Prerequisite,
    Step,
    _ancestors,
    _width,
    gate_actions,
    overlapping_paths,
    parallel_pairs,
    scopes_overlap,
    valid_path,
    validate_plan,
)

SOURCE = "panel_requirement"
TASK_SOURCE = "panel_intake"
TRACKING = {"inbox": {"tracking_only": True}}
PROTECTED = frozenset({"production-deploy", "external-send", "scheduler-switch"})

_FIELDS = {
    "操作入口": "entry",
    "代表输入": "example",
    "预期结果": "result",
    "保留行为": "preserve",
    "可接受差异": "tolerance",
}
_NEEDED = {
    "entry": "从哪里操作",
    "example": "用什么输入验收",
    "result": "应看到什么结果",
    "preserve": "哪些现有行为需要保留",
}
_PATH = re.compile(r"(?<![\w./-])(?:[\w.-]+/)+[\w.-]+", re.ASCII)


def _paths(text, recon):
    exact = tuple(
        dict.fromkeys(path for path in _PATH.findall(text) if valid_path(path, recon))
    )
    if exact:
        return exact
    by_name = {}
    for path in sorted(recon.files):
        by_name.setdefault(PurePosixPath(path).name, []).append(path)
    return tuple(
        name if name in paths else paths[0]
        for name, paths in by_name.items()
        if (name in paths or len(paths) == 1)
        and "." in name
        and re.search(r"(?<![\w./-])" + re.escape(name) + r"(?![\w./-])", text)
    )


def verified_write_scope(recon, paths):
    if not isinstance(paths, list) or len(paths) > 40 or any(
        not isinstance(path, str) or not path or len(path) > 512 for path in paths
    ):
        raise ValueError("invalid write scope")
    valid, rejected = [], []
    for path in dict.fromkeys(paths):
        exists = path in recon.files or path in recon.directories
        bucket = valid if exists and valid_path(path, recon) else rejected
        bucket.append(path)
    return valid, rejected


def command_policy_issues(plan):
    return [
        f"「{step.title}」的验收命令 argv 格式无效（{criterion.id}）"
        for step in (plan.parent, *plan.children)
        for criterion in step.acceptance
        if criterion.method == "command" and not resolve_check(criterion.argv)
    ]


def execution_preview(steps, deps, ancestors, recon, *, parallel, evaluated, shared_waits):
    scopes = {step["key"]: step["paths"] for step in steps}
    lanes = {step["key"]: step.get("lane", "run_queue") for step in steps}
    pairs = []
    for left, right in parallel_pairs(ancestors):
        if lanes[left] != "run_queue" or lanes[right] != "run_queue":
            continue
        paths = overlapping_paths(scopes[left], scopes[right])
        waits = [
            *(["write_scope"] if paths else []),
            *(["project_capacity"] if recon.max_concurrent < 2 else []),
            *(["serial_group"] if not parallel else []),
        ]
        pairs.append({"nodes": [left, right], "paths": paths, "waits": waits})
    ready = [key for key, before in deps.items() if not before]
    starts, queued, candidates = [], {}, []
    for key in ready:
        waits = list(dict.fromkeys([
            *([] if lanes[key] == "run_queue" else [lanes[key]]),
            *shared_waits,
            *(edge["decision"] for edge in evaluated.get(key, [])
              if edge["decision"] != "satisfied"),
        ]))
        if waits:
            queued[key] = {"waits": waits, "overlaps": []}
            continue
        candidates.append(key)
        reservations = [(active.task_id, active.write_scope) for active in recon.active]
        reservations.extend((other, scopes[other]) for other in starts)
        overlaps = [
            {"node": other, "paths": paths} for other, scope in reservations
            if (paths := overlapping_paths(scopes[key], scope))
        ]
        waits = [
            *(["write_scope"] if overlaps else []),
            *(["project_capacity"] if len(recon.active) + len(starts) >= recon.max_concurrent else []),
            *(["serial_group"] if starts and not parallel else []),
        ]
        if waits:
            queued[key] = {"waits": waits, "overlaps": overlaps}
        else:
            starts.append(key)
    return {
        "project_limit": recon.max_concurrent, "occupied": len(recon.active),
        "topological_ready": ready, "topological_pairs": pairs,
        "first_wave_candidates": candidates, "first_wave": starts, "queued": queued,
        "reserved": None,
        "predecessors": {key: sorted(before) for key, before in deps.items() if before},
    }


def draft_plan(
    recon: Recon, original: str, form: dict, context_paths=(), trusted_checks=(), *, project_policy=None, legacy=False
) -> dict:
    """Turn explicit usage and repository references into an editable plan.

    Where project context cannot ground a decision, record the clarification
    needed instead of guessing an input, business outcome, or write scope.
    """
    discussion = form.get("clarification", "")
    # Clarifications override earlier usage statements without overwriting them.
    usage = {}
    work = []
    required_edges = []
    products = []
    waits = []
    for line in (original + "\n" + discussion).splitlines():
        label, separator, value = line.strip().replace("：", ":", 1).partition(":")
        value = value.strip()
        if not separator or not value:
            continue
        if label in _FIELDS:
            usage[_FIELDS[label]] = value
        elif label == "工作项":
            work.append(value)
        elif label == "硬前置":
            required_edges.append(value)
        elif label == "前置文件":
            products.append(value)
        elif label == "等待任务":
            waits.append(value)
    usage.update({key: form[key] for key in _FIELDS.values() if form.get(key)})
    title = original.strip().splitlines()[0].strip()[:100]
    if "result" not in usage and "\n" not in form["acceptance"].strip():
        usage["result"] = form["acceptance"].strip()
    missing = [label for field, label in _NEEDED.items() if not usage.get(field)]
    products = list(dict.fromkeys(products))
    if any(not valid_path(path, recon) for path in products):
        missing.append("确认需要等待的项目文件")
    notes = usage.pop("tolerance", "")
    context = "\n".join(recon.context.values())
    # Project notes can map a business entry to its maintained files.
    matching = [
        line
        for line in context.splitlines()
        if len(usage.get("entry", "")) >= 3 and usage["entry"] in line
    ]
    all_paths = _paths(original + "\n" + discussion, recon)
    all_paths = tuple(path for path in all_paths if path not in products)
    if not all_paths:
        all_paths = _paths("\n".join(matching), recon) or tuple(context_paths)
    planned_steps = form.get("steps", [])
    if "write_scope" in form:
        candidates, rejected = verified_write_scope(recon, form["write_scope"])
        all_paths = tuple(candidates)
        needs_scope = not planned_steps or any(
            step.get("lane", "run_queue") == "run_queue" and step["intent"] == "change_behavior"
            for step in planned_steps
        )
        if rejected or (needs_scope and not candidates):
            missing.append("重新核对编译结果中已登记的写范围")
    specs = [
        (
            re.sub(r"\s*[（(]?\s*" + _PATH.pattern + r"\s*[）)]?", "", item).strip(),
            _paths(item, recon),
        )
        for item in work
    ]
    if planned_steps:
        specs = [(step["title"], tuple(step["paths"])) for step in planned_steps]
    if not specs or ("write_scope" in form and not planned_steps):
        specs = [(title, all_paths)]
    if "write_scope" in form and planned_steps and any(
        path not in all_paths for _, paths in specs for path in paths
    ):
        missing.append("工作项的写范围必须来自已核验的编译结果")
    if any(not name or len(paths) > 5 or (
        not paths and (not planned_steps or (
            planned_steps[index].get("lane", "run_queue") == "run_queue"
            and planned_steps[index]["intent"] == "change_behavior"
        ))
    ) for index, (name, paths) in enumerate(specs)):
        missing.append("指出要改哪部分，或补充项目中对应的入口")
    names = {name: index for index, (name, _) in enumerate(specs)}
    stable = any(
        {"id", "group", "lane"} & step.keys()
        or any("step_id" in edge for edge in step.get("after", []))
        for step in planned_steps
    )
    keys = [
        planned_steps[index].get("id") if stable else f"work-{index + 1}"
        for index in range(len(specs))
    ]
    for index, key in enumerate(keys):
        if key is None:
            missing.append(f"步骤「{specs[index][0]}」缺少稳定 id")
        elif keys.count(key) > 1 or key == "delivery":
            missing.append(f"步骤「{specs[index][0]}」使用重复或保留的 id：{key}")
    if len(specs) > 10:
        missing.append("每份计划最多十项")
    if not stable and len(names) != len(specs):
        duplicates = [name for name in names if sum(title == name for title, _ in specs) > 1]
        missing.append("旧版计划有重名步骤：" + "、".join(duplicates))
    ids = {key: index for index, key in enumerate(keys) if key is not None}
    dependencies = [set() for _ in specs]
    for edge in required_edges:
        before, arrow, after = edge.partition("→")
        if stable or not arrow or before.strip() not in names or after.strip() not in names:
            missing.append(f"写清硬前置边 {edge} 的两个节点，新步骤请使用 after.step_id")
        else:
            dependencies[names[after.strip()]].add(names[before.strip()])
    internal = {}
    external = {}
    for index, step in enumerate(planned_steps):
        node = keys[index] or step["title"]
        externals = {}
        for dependency in step.get("after", []):
            source = dependency.get("step_id", dependency.get("task"))
            consumes = dependency.get("consumes")
            if stable and not consumes:
                missing.append(f"{source} → {node} 缺少下游消费项 consumes")
            if "step_id" in dependency:
                before = ids.get(source)
                if before is None or keys.count(source) != 1:
                    missing.append(f"{source} → {node} 无法定位唯一的计划步骤")
                    continue
            else:
                before = names.get(source) if not stable else None
                if before is not None and sum(name == source for name, _ in specs) > 1:
                    missing.append(f"{source} → {node} 匹配多个同名步骤")
                    continue
            if before is not None:
                edge = (before, index)
                if edge in internal or before == index:
                    missing.append(f"{source} → {node} 重复引用或引用自身")
                    continue
                dependencies[index].add(before)
                internal[edge] = dependency
            else:
                if source in externals:
                    missing.append(f"{source} → {node} 重复引用项目任务")
                    continue
                externals[source] = dependency
        external[node] = externals
        if (step.get("lane", "run_queue") == "run_queue"
            and step["intent"] == "change_behavior" and docs_only(step["paths"])):
            missing.append("「" + step["title"] + "」要求改变业务行为，写入范围只有说明文档")
    payload = {
        "title": title,
        "usage": usage,
        "notes": notes,
        "issues": list(dict.fromkeys(missing)),
        "warnings": [],
        "products": products,
        "waits": list(dict.fromkeys(waits)),
        "required_edges": list(dict.fromkeys(required_edges)),
        "external": {},
        "group": form.get("group"),
        "stable_steps": stable,
        "architecture": form.get("architecture", ""),
        "parallel": form["parallel"],
        "steps": [],
        "plan": None,
    }
    if missing:
        return payload
    use_case = {
        **usage,
        "environment": form["environment"],
        "acceptance": form["acceptance"],
        "original_request": original,
        "clarification": discussion,
        "delivery_tier": form.get("delivery_tier", "fast_flow"),
    }

    expected_text = re.fullmatch(r"包含[：:]\s*(.+)", form["acceptance"].strip())

    def criteria(paths, goal, explicit=()):
        if explicit:
            return tuple(
                Criterion.model_validate_json(_json({**check, "use_case": {**use_case, "work_goal": goal}}))
                for check in explicit
            )
        explanation = {**use_case, "work_goal": goal}
        if expected_text and paths:
            return (Criterion(
                id="usage", method="inspect", target=paths[0], operator="contains",
                expected=expected_text[1].strip(), use_case=explanation,
            ),)
        checks = tuple(
            Criterion(
                id=f"usage-{index}", method="command", argv=argv, operator="exit_code",
                expected=0, use_case=explanation,
            )
            for index, (domains, argv) in enumerate(trusted_checks)
            if not domains or scopes_overlap(paths, domains)
        )
        if not checks and legacy and paths:
            return (Criterion(
                id="usage", method="inspect", target=paths[0], operator="exists",
                expected=True, use_case=explanation,
            ),)
        return checks

    steps = []
    guarded = replace(recon, human_gate_actions=recon.human_gate_actions | PROTECTED)
    lanes = {key: planned_steps[i].get("lane", "run_queue") if planned_steps else "run_queue"
             for i, key in enumerate(keys)}
    execution_keys = {key for key, lane in lanes.items() if lane == "run_queue"}
    mixed_scope = len(execution_keys) != len(keys)
    request_actions = tuple(text for text in (original, discussion, form["environment"], form["acceptance"])
                            if text.strip())
    parked_actions = set()
    for index, (name, paths) in enumerate(specs):
        key = keys[index]
        details = planned_steps[index] if planned_steps else {}
        executable = key in execution_keys
        single_execution = executable and len(execution_keys) == 1
        observations = list(details.get("observations", ()))
        checks = list(details.get("checks", ()))
        if single_execution:
            # With one runnable card the request-level checks belong to that same card.
            for check in form.get("checks", ()):
                if check not in checks:
                    checks.append(check)
            for observation in form.get("observations", ()):
                if observation not in observations:
                    observations.append(observation)
        actions = () if mixed_scope else request_actions
        if details.get("output"):
            actions += (details["output"],)
        step = Step(
            key=key,
            title=name,
            write_scope=paths,
            observations=tuple(observations),
            verification_profile=details.get("verification_profile"),
            acceptance=(
                criteria(paths, name, checks)
                if checks or (executable and not observations and not details.get("verification_profile"))
                else ()
            ),
            prerequisites=tuple(
                Prerequisite(task=keys[earlier])
                for earlier in sorted(dependencies[index])
            ),
            actions=actions,
        )
        gated = gate_actions(step, guarded.human_gate_actions)
        if not executable:
            parked_actions.update(gated)
            if any(not valid_path(path, recon) for path in paths):
                payload["issues"].append(f"「{name}」需要核对项目路径")
        elif gated:
            payload["issues"].append(
                f"「{name}」包含需要另行授权的操作，请先把它从本次可执行范围中拆出"
            )
        steps.append(step)
    request = Step(key="delivery", title=title, actions=request_actions, acceptance=())
    if set(gate_actions(request, guarded.human_gate_actions)) - parked_actions:
        payload["issues"].append("请将原需求中需要另行授权的操作明确划入等待或延期步骤")
    deps = {step.key: {d.task for d in step.prerequisites} for step in steps}
    try:
        ancestors = _ancestors(deps)
    except CycleError as exc:
        payload["issues"].append("前置顺序存在冲突 " + " → ".join(exc.args[1]))
        return payload
    for key in sorted(execution_keys):
        for source in sorted(ancestors[key]):
            if lanes[source] == "roadmap":
                payload["issues"].append(f"{source} → {key}：本期工作依赖延期项，请调整本期范围")
    runnable = tuple(step.model_copy(update={"prerequisites": tuple(
        dep for dep in step.prerequisites if dep.task in execution_keys
    )}) for step in steps if step.key in execution_keys)
    plan = None
    validation = None
    if runnable:
        children = runnable if len(runnable) > 1 else ()
        parent = runnable[0]
        if children:
            delivery_title = "、".join(step.title for step in children) if mixed_scope else title
            parent_observations = tuple(form.get("observations", ()))
            paths = tuple(dict.fromkeys(path for step in children for path in step.write_scope))
            parent = Step(
                key="delivery", title=delivery_title, observations=parent_observations,
                acceptance=criteria(paths, delivery_title, form.get("checks", ()))
                if form.get("checks") or not parent_observations else (),
            )
        plan = Plan(
            tier="L0" if not children else "L1" if len(children) <= 5 else "L2",
            module_count=len(runnable),
            parallelism=_width({key: ancestors[key] & execution_keys for key in execution_keys}),
            parent=parent,
            children=children,
            acceptance_mappings=tuple(
                Mapping.model_validate(item) for item in form["acceptance_mappings"]
            ) if "acceptance_mappings" in form else (
                *(Mapping(parent_criterion_id=check.id, layer="parent_integration") for check in parent.acceptance),
                *(Mapping(parent_criterion_id=check.id, layer="subtask", task=step.key)
                  for step in children for check in step.acceptance
                  if check.id in {criterion.id for criterion in parent.acceptance}),
            ),
        )
        payload["issues"].extend(command_policy_issues(plan))
        for item in (plan.parent, *plan.children):
            for check in item.acceptance:
                if not legacy and check.method == "inspect" and check.operator == "exists":
                    payload["issues"].append("「" + item.title + "」需要能验证交付结果的断言")
        validation = validate_plan(plan, guarded, scheduler_manages_conflicts=True)
    payload["warnings"] = [
        *(finding.detail for finding in (validation.warnings if validation else ())),
        *(f"{keys[before]} → {keys[after]} 未单独登记下游消费项，请核对所需产物或验证结果"
          for after, sources in enumerate(dependencies) for before in sorted(sources)
          if not internal.get((before, after), {}).get("consumes")),
        *(f"{source} → {node} 未单独登记下游消费项，请核对所需产物或验证结果"
          for node, edges in external.items() for source, edge in edges.items()
          if not edge.get("consumes")),
    ]
    business_issues = {
        "parallelism": "项目当前无法按该顺序安排，请调整范围或稍后重试",
        "dag": "前置顺序存在冲突，请调整后再提交",
        "assertion": "请补充明确的验收结果",
        "human_gate": "计划含需要单独授权的操作",
    }
    payload["issues"] = list(
        dict.fromkeys([*payload["issues"], *(
            finding.detail if finding.check == "acceptance_mappings" else
            business_issues.get(finding.check, "计划还需要补充工作范围或验收要求")
            for finding in (validation.findings if validation else ())
        )])
    )
    # Keep the installer fields for saved drafts and retain the structured edge separately.
    def legacy_reason(edge):
        reason, consumed = edge["reason"], edge.get("consumes")
        return f"{reason} · 下游使用：{consumed}" if not stable and consumed and consumed != reason else reason

    payload["external"] = {
        node: {source: legacy_reason(edge) for source, edge in edges.items()}
        for node, edges in external.items()
    }
    payload["steps"] = [
        {
            "key": step.key,
            "title": step.title,
            "after": [d.task for d in step.prerequisites],
            "reasons": {keys[before]: legacy_reason(edge) for (before, after), edge in internal.items()
                        if index == after},
            "paths": list(step.write_scope),
            "observations": list(step.observations),
            "checks": [criterion.model_dump(mode="json", exclude={"use_case"}) for criterion in step.acceptance],
            "inputs": {dep["task"]: dep["input"] for dep in planned_steps[index].get("after", [])
                       if "task" in dep and "input" in dep} if planned_steps else {},
            "group": planned_steps[index].get("group", form.get("group")) if planned_steps else form.get("group"),
            "lane": planned_steps[index].get("lane", "run_queue") if planned_steps else "run_queue",
            "prerequisites": [
                {"step_id": keys[source], "reason": edge.get("reason", ""),
                 "input": edge.get("input", "delivery"), "consumes": edge.get("consumes")}
                for source in sorted(dependencies[index])
                for edge in [internal.get((source, index), {})]
            ] + list(external.get(step.key, {}).values()),
            **({field: planned_steps[index][field] for field in ("focus", "output", "intent", "verification_profile", "business_choice")
                if field in planned_steps[index]}
               if planned_steps else {}),
        }
        for index, step in enumerate(steps)
    ]
    payload["parked_only"] = not runnable
    if plan and not payload["issues"]:
        payload["plan"] = plan.model_dump(mode="json")
    refresh_execution_preview(payload, recon)
    return payload


def refresh_execution_preview(proposal, recon, *, shared_waits=()):
    steps = proposal["steps"]
    if not steps:
        return
    deps = {step["key"]: set(step["after"]) for step in steps}
    evaluated = proposal.get("evaluated_prerequisites")
    if evaluated is None:
        evaluated = {
            step["key"]: [{"decision": "external_unresolved"} for edge in step["prerequisites"] if "task" in edge]
            for step in steps
        }
    proposal["execution_preview"] = execution_preview(
        steps, deps, _ancestors(deps), recon, parallel=proposal["parallel"],
        evaluated=evaluated, shared_waits=shared_waits,
    )
    proposal["execution_preview"]["conditional_on_external_inputs"] = bool(
        shared_waits or proposal["waits"] or proposal["products"]
        or any(edge["decision"] not in ("satisfied", "planned_upstream")
               for edges in evaluated.values() for edge in edges)
    )


def _grant_batch(db, root, revision, recon, approver, key, now, expires):
    version = revision["version"]
    gate_id = _digest("panel-plan", root["id"], version)
    scope = _json(
        {
            "plan": _digest(revision["proposal"], revision["baseline"]),
            "requirement": root["id"],
            "product_version": version,
        }
    )
    approval_key = _digest("panel-approval", root["id"], key)
    db.execute(
        """
        INSERT INTO decision_gates (
            id, task_id, spec_version, gate_type, action_headline, reason,
            resume_condition, target_resume_state, approver_id, action_kind,
            target_env, exact_commit_sha, scope_json, opened_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            gate_id,
            root["id"],
            version,
            GateType.PLAN,
            "确认需求计划",
            "确认后创建此版工作安排",
            "保存此版计划",
            TaskState.IN_PROGRESS,
            approver,
            ActionKind.APPROVE_PLAN,
            "local",
            recon.commit,
            scope,
            now,
        ),
    )
    gate = db.execute(
        "SELECT * FROM decision_gates WHERE id = ?", (gate_id,)
    ).fetchone()
    approval_id = Ledger._grant(
        db, gate, _task(db, root["id"]), approval_key, expires, now
    )
    db.execute("UPDATE approvals SET consumed_at = ? WHERE id = ?", (now, approval_id))
    db.execute(
        "UPDATE decision_gates SET status = 'resolved', resolved_approval_id = ? WHERE id = ?",
        (approval_id, gate_id),
    )
    return approval_id


def _park_step(db, root, version, now, task_id, step, number, description, approver):
    policy = {"task_number": number, "plan_step_key": step["key"]}
    state, archetype = apply_lane(policy, step["lane"])
    # Parked cards retain the requirement reference outside its delivery tree.
    db.execute(
        """
        INSERT INTO tasks (
            id, project_id, client_scope, seq_key, title, raw_request, description,
            source_type, source_ref, spec_version, updated_at, policy_override_json,
            state, archetype, write_scope_json, acceptance_criteria_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id, root["project_id"], root["client_scope"], step["key"], step["title"],
            root["raw_request"], description, TASK_SOURCE, root["id"], version, now,
            _json(policy), state, archetype, _json(step["paths"]), _json(step.get("checks", [])),
        ),
    )

    if question := step.get("business_choice"):
        from ..inbox.business import open_question

        open_question(db, _row(db, task_id), approver, question,
                      {"request": root["source_event_id"], "step": step["key"]})
        db.execute("UPDATE tasks SET state='WaitingHuman' WHERE id=?", (task_id,))


def _dependency_policy(db, member, step, proposal, ids):
    resolved = proposal.get("resolved_external", {}).get(step["key"], {})
    reasons = {ids[source]: reason for source, reason in step.get("reasons", {}).items()}
    inputs = dict(proposal.get("resolved_external_inputs", {}).get(step["key"], {}))
    consumes = dict(proposal.get("resolved_external_consumes", {}).get(step["key"], {}))
    for source in step.get("after", []):
        _link(db, member, ids[source])
    for target, reason in resolved.items():
        _link(db, member, target)
        reasons[target] = reason
    stable = proposal.get("stable_steps")
    for edge in step.get("prerequisites", []):
        if "step_id" not in edge:
            continue
        target = ids[edge["step_id"]]
        if stable:
            inputs[target] = edge["input"]
        if edge.get("consumes"):
            consumes[target] = edge["consumes"]
    if not stable:
        old_inputs = step.get("inputs", {})
        inputs.update({
            ids[item["key"]]: old_inputs[item["title"]]
            for item in proposal["steps"]
            if item["key"] in step.get("after", []) and item["title"] in old_inputs
        })
    return {
        key: data
        for key, data in (
            ("dependency_reasons", reasons),
            ("dependency_inputs", inputs),
            ("dependency_consumes", consumes),
        )
        if data
    }


def _install_step_contract(
    db, member, step, proposal, ids, number, environment, activation, now,
    wait_ids, serial_group, *, scoped_request=None,
):
    lane = step.get("lane", "run_queue")
    item = _row(db, member)
    policy = json.loads(item["policy_override_json"])
    policy.update(
        task_number=number,
        lane=lane,
        group=step.get("group", proposal.get("group")),
        target_environment=environment,
        plan_step={
            "title": step["title"],
            "output": step.get("output", ""),
            "intent": step.get("intent", "implementation"),
            "architecture": proposal.get("architecture", ""),
            "usage": proposal["usage"],
        },
    )
    for field in ("verification_profile", "observations", "focus"):
        if step.get(field):
            policy[field] = step[field]
    if step.get("observations") and not step["paths"] and not step.get("checks"):
        policy["deliverable"] = "readback"
    if scoped_request:
        policy["execution_request"] = scoped_request
    if lane == "run_queue":
        if activation.get("enabled"):
            policy["confirmed_execution"] = activation
        if proposal.get("parallel") is False:
            policy["serial_group"] = serial_group
        for dependency in wait_ids:
            _link(db, member, dependency)
    policy.update(_dependency_policy(db, member, step, proposal, ids))
    blockers = db.execute(
        "SELECT 1 FROM task_dependencies WHERE task_id = ? "
        "AND relation_type IN ('hard_blocks', 'contract_then_parallel')",
        (member,),
    ).fetchone()
    db.execute(
        """
        UPDATE tasks SET prerequisites_json = ?, updated_at = ?, source_type = ?,
            state = ?, policy_override_json = ?, human_brief_json = ?
        WHERE id = ?
        """,
        (
            _json(proposal["products"] if lane == "run_queue" else []),
            now, TASK_SOURCE, TaskState.TODO if lane == "run_queue" and blockers else item["state"],
            _json(policy), _json(generate_brief(step["title"], outcome=step.get("output", ""))),
            member,
        ),
    )
    return {"task_id": member, "task_number": number, "group": policy["group"], "lane": lane}


def install_batch(db, root, revision, recon, approver, key, now, expires, wait_ids):
    """Record the exact authorization and activate a complete version together."""
    proposal = revision["proposal"]
    version = revision["version"]
    steps = proposal["steps"]
    parked = [step for step in steps if step.get("lane", "run_queue") != "run_queue"]
    plan = Plan.model_validate_json(_json(proposal["plan"])) if proposal["plan"] else None
    if plan is None:
        if not proposal.get("parked_only") or not parked or len(parked) != len(steps):
            raise ValueError("the approved version has no installable plan")
    else:
        validation = validate_plan(
            plan, replace(recon, human_gate_actions=recon.human_gate_actions | PROTECTED),
            scheduler_manages_conflicts="external" in proposal,
        )
        validation.require_valid()
    approval_id = _grant_batch(db, root, revision, recon, approver, key, now, expires)
    task_id = _digest(TASK_SOURCE, root["id"], version) if plan else None
    numbers = iter(allocate_task_numbers(
        db, root["project_id"], len(steps) + int(bool(plan and plan.children)),
    ))
    task_number = next(numbers) if plan else None
    environment = revision["form"]["environment"]
    description = _json({
        "first_submitted_at": revision["first_submitted_at"],
        "target_environment": environment,
        "acceptance": proposal["usage"],
        "accepted_variations": proposal["notes"],
        "approval_id": approval_id,
        "planner_guidance": role_template(
            WorkerRole.PLANNER, VerificationTier.T1
        ).instructions,
    })
    project_policy = db.execute("SELECT policy_json FROM projects WHERE id=?", (root["project_id"],)).fetchone()
    activation = json.loads(project_policy["policy_json"]).get("auto_pickup", {})
    children = {}
    ids = {}
    scoped = {
        step["key"]: "\n".join(filter(None, (step["title"], step.get("output"))))
        for step in steps if parked
    }
    if plan:
        policy = {
            "task_number": task_number,
            "lane": "run_queue",
            "group": proposal.get("group"),
            "target_environment": environment,
        }
        if scoped:
            policy["execution_request"] = "\n".join(
                scoped[step["key"]] for step in steps if step.get("lane", "run_queue") == "run_queue"
            )
        if plan.children:
            if plan.parent.observations:
                policy.update(deliverable="readback", observations=list(plan.parent.observations))
            if activation.get("enabled"):
                policy["confirmed_execution"] = activation
        db.execute(
            """
            INSERT INTO tasks (
                id, parent_task_id, project_id, client_scope, title, raw_request, description,
                source_type, source_ref, spec_version, updated_at, prerequisites_json,
                human_brief_json, policy_override_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id, root["id"], root["project_id"], root["client_scope"], plan.parent.title,
                root["raw_request"], description, TASK_SOURCE, root["id"], version, now,
                _json(proposal["products"]),
                _json(generate_brief(plan.parent.title, outcome=proposal["usage"].get("result", ""))),
                _json(policy),
            ),
        )
        check_plan_scope(db, root["project_id"], task_id, plan)
        children = install_plan(
            db, _row(db, task_id), plan, validation, _digest(proposal["plan"]),
            raw_request=root["raw_request"], description=description, source_ref=root["id"],
        )
        ids.update(children or {plan.parent.key: task_id})
    ids.update({
        step["key"]: _digest(TASK_SOURCE, root["id"], version, step["key"]) for step in parked
    })
    step_numbers = {
        step["key"]: task_number if task_id and ids[step["key"]] == task_id else next(numbers)
        for step in steps
    }
    for step in parked:
        _park_step(db, root, version, now, ids[step["key"]], step, step_numbers[step["key"]], description, approver)
    members = {}
    for step in steps:
        step_key = step["key"]
        members[step_key] = _install_step_contract(
            db, ids[step_key], step, proposal, ids, step_numbers[step_key], environment,
            activation, now, wait_ids, task_id,
            scoped_request=scoped.get(step_key),
        )
    _check_dependencies(db, root["project_id"])
    return {
        "task_id": task_id,
        "task_number": task_number,
        "children": children,
        "steps": members,
        "approval_id": approval_id,
        "confirmed_at": now,
        "approver": approver,
        "key": key,
    }

"""Local console intake routes and business-facing plan projections."""

import json
import os
import re
from contextlib import closing
from datetime import timedelta
from pathlib import Path, PurePosixPath
from subprocess import SubprocessError

from ..inbox.business import validate_question
from ..daemon.api import scan_input
from ..db.ledger import ApprovalDenied, Ledger, VersionConflict, _json, _timestamp
from ..merge.worktree import WorktreeManager
from ..models import TaskState
from ..planner.delivery_contract import (
    INPUTS,
    PROFILE_NAME,
    dependency_decision_sql,
    verification_profile,
)
from ..planner.intake import (
    SOURCE,
    TRACKING,
    command_policy_issues,
    draft_plan,
    install_batch,
    refresh_execution_preview,
)
from ..planner.recon import git, inspect_repository
from ..planner.replan import _digest
from ..planner.spec_compiler import compile_spec
from ..planner.validator import (
    KEY_PATTERN,
    Criterion,
    Mapping,
    Plan,
    compare_criteria,
    scopes_overlap,
)
from .graph import (
    FOCUS,
    TASK_LANES,
    _group,
    edge_contract,
    project_tasks,
    resolve_task,
    save_board_proposal,
)
from .graph import snapshot as graph_snapshot
from .task_edits import schedule_human_briefs
from .viewmodels import ViewModels, business_text, public_key
from .workspace_evidence import validate_observations

_KEY_PATTERN = r"[0-9a-f]{32}"
_ROUTE = re.compile(rf"/api/intake/({_KEY_PATTERN})(?:/(revise|confirm))?\Z")
_FIELDS = {
    "environment": 300,
    "acceptance": 1800,
    "entry": 400,
    "example": 600,
    "result": 800,
    "preserve": 800,
    "tolerance": 500,
    "clarification": 2500,
    "delivery_tier": 30,
    "architecture": 1800,
    "group": 100,
}
_REQUIRED = {"environment", "acceptance", "parallel"}


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate intake field")
    return fields


def _text(value, maximum):
    if (
        not isinstance(value, str)
        or len(value) > maximum
        or not value.strip()
        or any(not char.isprintable() and char not in "\r\n\t" for char in value)
    ):
        raise ValueError("invalid intake text")
    return value


def _validate_checks(checks):
    if not isinstance(checks, list) or len(checks) > 10:
        raise ValueError("invalid acceptance checks")
    for check in checks:
        Criterion.model_validate_json(_json(check))


def _retain_retry_contract(original, revision):
    """A structural retry may merge runnable steps but must still deliver their checks."""
    def covers(before, after):
        return all(
            item in after.get(field, ()) for field in ("checks", "observations")
            for item in before.get(field, ())
        ) and (
            not before.get("verification_profile")
            or before["verification_profile"] == after.get("verification_profile")
        )

    if not covers(original, revision) or any(
        original.get(field) and original[field] not in revision.get(field, "")
        for field in ("acceptance", "result")
    ):
        raise IntakeRepreviewRequired("计划重试须保留原需求的业务结果和验收条件")
    runnable = [step for step in revision.get("steps", ()) if step.get("lane", "run_queue") == "run_queue"]
    for step in original.get("steps", ()):
        if step.get("lane", "run_queue") != "run_queue":
            continue
        if not any(step["output"] in target["output"] and covers(step, target) for target in runnable):
            ids = [item["id"] for item in step.get("checks", ())]
            raise IntakeRepreviewRequired(f"计划重试须在执行步骤保留原交付结果及验收条件：{step['title']} {', '.join(ids)}")


def _validate_steps(steps):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 10:
        raise ValueError("invalid plan steps")
    required = {"title", "focus", "paths", "output", "intent"}
    optional = {"checks", "after", "observations", "verification_profile", "id", "group", "lane", "business_choice"}
    for step in steps:
        if not isinstance(step, dict) or not required <= step.keys() <= required | optional:
            raise ValueError("invalid plan step")
        _text(step["title"], 150)
        _text(step["output"], 600)
        if "id" in step and not re.fullmatch(KEY_PATTERN, _text(step["id"], 64)):
            raise ValueError(f"invalid step id: {step['id']}")
        if "group" in step:
            _group(_text(step["group"], _FIELDS["group"]))
        if "lane" in step and (not isinstance(step["lane"], str) or step["lane"] not in TASK_LANES):
            raise ValueError(f"invalid lane for {step.get('id', step['title'])}")
        if "business_choice" in step:
            if step.get("lane") != "external_wait" or step["focus"] != "decision":
                raise ValueError("business choice requires a decision in external_wait")
            validate_question(step["business_choice"])
        if step["focus"] not in FOCUS or step["intent"] not in ("change_behavior", "verify", "artifact"):
            raise ValueError("invalid plan focus or intent")
        if "verification_profile" in step and not PROFILE_NAME.fullmatch(_text(step["verification_profile"], 64)):
            raise ValueError("invalid verification profile")
        if not isinstance(step["paths"], list) or len(step["paths"]) > 5:
            raise ValueError("invalid plan scope")
        for path in step["paths"]:
            _text(path, 300)
        if not isinstance(step.get("after", []), list) or len(step.get("after", [])) > 15:
            raise ValueError("invalid task prerequisites")
        for edge in step.get("after", []):
            node = step.get("id", step["title"])
            if not isinstance(edge, dict) or "reason" not in edge or (
                len(edge.keys() & {"task", "step_id"}) != 1
                or edge.keys() - {"task", "step_id", "reason", "input", "consumes"}
                or edge.get("input", "delivery") not in INPUTS
            ):
                raise ValueError(f"invalid prerequisite for {node}")
            if "step_id" in edge:
                source = _text(edge["step_id"], 64)
                if not re.fullmatch(KEY_PATTERN, source):
                    raise ValueError(f"invalid step reference {source} for {node}")
            else:
                _text(edge["task"], 150)
            _text(edge["reason"], 350)
            if "consumes" in edge:
                _text(edge["consumes"], 350)
        _validate_checks(step.get("checks", []))
        validate_observations(step.get("observations", []))


def _resolve_edge(db, task, edge, *, stable):
    default = "delivery"
    if not stable:
        policy = json.loads(task["policy_override_json"])
        workspace = policy.get("workspace_run") or {}
        if (workspace.get("outcome") or {}).get("status") is not None:
            default = "behavior"
    input_type = edge.get("input", default)
    decision = db.execute(
        f"SELECT {dependency_decision_sql(input_sql='?')} FROM tasks b WHERE b.id=?",
        (input_type, task["id"]),
    ).fetchone()[0]
    evidence = []
    if decision == "satisfied":
        evidence = [
            {"key": public_key(row["id"]), "kind": row["kind"], "commit": row["commit_sha"]}
            for row in db.execute(
                """SELECT id, kind, commit_sha FROM evidences
                   WHERE task_id=? AND spec_version=? AND passed=1
                     AND kind IN ('independent_review', 'refinery', 'target_availability')
                   ORDER BY rowid DESC LIMIT 6""",
                (task["id"], task["spec_version"]),
            )
        ]
    return {
        **edge, "from": public_key(task["id"]), "input": input_type,
        "consumes": edge.get("consumes"), "decision": decision,
        "task_number": task["task_number"], "spec_version": task["spec_version"],
        "evidence": evidence,
    }


def _resolved_edges(db, project, proposal, *, evaluate=False):
    tasks = project_tasks(db, project["id"])
    steps = {step["key"]: step for step in proposal["steps"]}
    resolved, evaluated, inputs, consumes = {}, {}, {}, {}
    for node, edges in proposal.get("external", {}).items():
        resolved[node] = {}
        inputs[node] = {}
        consumes[node] = {}
        step = steps.get(node, {})
        declared = {
            edge["task"]: edge for edge in step.get("prerequisites", []) if "task" in edge
        }
        evaluated[node] = [
            {**edge, "from": edge["step_id"], "decision": "planned_upstream"}
            for edge in step.get("prerequisites", []) if "step_id" in edge
        ]
        for source, reason in edges.items():
            edge = declared.get(source, {"task": source, "reason": reason})
            try:
                task = resolve_task(tasks, source)
                if proposal.get("stable_steps") and any(
                    row["task_number"] == source and row["id"] != task["id"] for row in tasks
                ):
                    raise ValueError("任务 key 和编号指向不同项目任务")
                if task["id"] in resolved[node]:
                    raise ValueError("重复引用同一项目任务")
            except ValueError as exc:
                if not evaluate:
                    raise
                proposal["issues"].append(f"{source} → {node}：{exc}")
                evaluated[node].append({**edge, "decision": "external_unresolved"})
                continue
            resolved[node][task["id"]] = reason
            if evaluate:
                result = _resolve_edge(db, task, edge, stable=proposal.get("stable_steps", False))
                evaluated[node].append(result)
                if result["consumes"]:
                    consumes[node][task["id"]] = result["consumes"]
                if proposal.get("stable_steps") or "input" in edge or source in step.get("inputs", {}):
                    inputs[node][task["id"]] = result["input"]
    if evaluate:
        proposal["evaluated_prerequisites"] = evaluated
        proposal["resolved_external_inputs"] = inputs
        proposal["resolved_external_consumes"] = consumes
    return resolved


def _existing_coverage(db, project, proposal, duplicates):
    if (not duplicates or not proposal["stable_steps"] or not proposal["plan"] or proposal["issues"]
        or proposal["execution_preview"]["conditional_on_external_inputs"]):
        return []
    plan = Plan.model_validate_json(_json(proposal["plan"]))
    steps = (plan.parent, *plan.children)
    if any(step.observations or step.verification_profile for step in steps):
        return []
    if any(step["lane"] != "run_queue" for step in proposal["steps"]):
        return []
    required = [criterion for step in steps for criterion in step.acceptance]
    results = []
    for task in project_tasks(db, project["id"]):
        if task["id"] not in duplicates or task["state"] != TaskState.DONE:
            continue
        try:
            checks = [Criterion.model_validate_json(_json(item))
                      for item in json.loads(task["acceptance_criteria_json"])]
        except (TypeError, ValueError):
            continue
        if not required or not all(
            any(compare_criteria(criterion, check) == "covers" for check in checks)
            for criterion in required
        ):
            continue
        result = _resolve_edge(db, task, {"input": "behavior"}, stable=True)
        if result["decision"] == "satisfied" and result["evidence"]:
            results.append({
                "task_key": result["from"], "task_number": result["task_number"],
                "spec_version": result["spec_version"], "evidence": result["evidence"],
            })
    return results


def _external_contracts(db, project, edges, graph):
    targets = {task for group in edges.values() for task in group}
    if not targets:
        return {}
    return {
        row["id"]: _digest(row["spec_version"], [
            edge_contract(edge) for edge in graph["links"] if edge["to"] == public_key(row["id"])
            and edge["kind"] in ("hard_blocks", "contract_then_parallel")
        ])
        for row in project_tasks(db, project["id"]) if row["id"] in targets
    }


def intake_payload(data: bytes, action: str) -> dict:
    body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    if not isinstance(body, dict):
        raise ValueError("invalid intake body")
    if action == "compile":
        if not {"project", "raw_request"} <= body.keys() <= {"project", "raw_request", "clarification"}:
            raise ValueError("invalid compile fields")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", _text(body["project"], 100)):
            raise ValueError("invalid project")
        _text(body["raw_request"], 10000)
        if body.get("clarification", "") != "":
            _text(body["clarification"], 2500)
        scan_input(body)
        return body
    required = {
        "submit": {"key", "project", "original_request", "form"},
        "revise": {"key", "version", "reason", "form"},
        "confirm": {"key", "version"},
    }[action]
    if action == "revise" and "execution_retry" in body:
        if type(body["execution_retry"]) is not bool:
            raise ValueError("invalid execution retry flag")
        required.add("execution_retry")
    if body.keys() != required:
        raise ValueError("invalid intake fields")
    if not re.fullmatch(_KEY_PATTERN, _text(body["key"], 32)):
        raise ValueError("invalid request identity")
    if "version" in body and (
        type(body["version"]) is not int or not 1 <= body["version"] <= 2**31
    ):
        raise ValueError("invalid intake version")
    if "project" in body and not re.fullmatch(
        r"[a-zA-Z0-9_-]{1,100}", _text(body["project"], 100)
    ):
        raise ValueError("invalid project")
    if "original_request" in body:
        _text(body["original_request"], 2500)
    if "reason" in body:
        _text(body["reason"], 400)
    if "form" in body:
        form = body["form"]
        if (
            not isinstance(form, dict)
            or not _REQUIRED <= form.keys() <= _FIELDS.keys() | {"parallel", "steps", "checks", "observations", "write_scope", "acceptance_mappings"}
            or type(form["parallel"]) is not bool
        ):
            raise ValueError("invalid intake form")
        for key, limit in _FIELDS.items():
            if key in form:
                _text(form[key], limit)
        if "group" in form:
            _group(form["group"])
        if form.get("delivery_tier", "fast_flow") not in {
            "fast_flow",
            "polished_benchmark",
        }:
            raise ValueError("invalid delivery tier")
        if "write_scope" in form:
            paths = form["write_scope"]
            if not isinstance(paths, list) or not 1 <= len(paths) <= 40:
                raise ValueError("invalid write scope")
            for path in paths:
                _text(path, 512)
        if "steps" in form:
            _validate_steps(form["steps"])
        validate_observations(form.get("observations", []))
        if "checks" in form:
            _validate_checks(form["checks"])
        if "acceptance_mappings" in form:
            mappings = form["acceptance_mappings"]
            if not isinstance(mappings, list) or len(mappings) > 110:
                raise ValueError("invalid acceptance mappings")
            for mapping in mappings:
                Mapping.model_validate(mapping)
    scan_input(body)
    return body


def _project(db, slug):
    for row in db.execute("SELECT * FROM projects"):
        if public_key(row["slug"]) == slug:
            return row
    raise KeyError(slug)


def _root(db, key):
    row = db.execute(
        "SELECT * FROM tasks WHERE source_type = ? AND source_event_id = ?",
        (SOURCE, key),
    ).fetchone()
    if row is None:
        raise KeyError(key)
    return row


def _versions(db, root):
    return [
        json.loads(row[0])
        for row in db.execute(
            "SELECT diff_json FROM task_revisions WHERE task_id = ? ORDER BY spec_version",
            (root["id"],),
        )
    ]


def _save_revision(db, root, snapshot, actor, now):
    db.execute(
        "INSERT INTO task_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            _digest(SOURCE, root["id"], snapshot["version"]),
            root["id"],
            snapshot["version"],
            actor,
            snapshot["reason"],
            _json(snapshot),
            now,
        ),
    )


class IntakeRepreviewRequired(ValueError):
    """A saved intake version must be refreshed before it can be confirmed."""


class IntakeReferenceChanged(VersionConflict):
    """A referenced card or input contract changed after preview."""


_REPREVIEW = "project baseline changed; re-preview before confirming"


def _project_contract(project, proposal, form):
    policy = json.loads(project["policy_json"])
    settings = {"humanGateActions": policy.get("humanGateActions")}
    if not proposal.get("parked_only"):
        settings.update({key: policy.get(key) for key in (
            "auto_pickup", "verification_environment", "workspace_release_target",
        )})
        plan = proposal.get("plan")
        if plan and any(check["method"] == "command" for step in (plan["parent"], *plan["children"])
                        for check in step["acceptance"]):
            settings.update({key: policy.get(key) for key in ("panel_checks", "panel_check_rules", "panel_check_runtimes")})
        if form.get("delivery_tier") == "polished_benchmark":
            settings["rendered_view_command"] = policy.get("rendered_view_command")
    profiles = {step["verification_profile"] for step in proposal["steps"]
                if step.get("lane", "run_queue") == "run_queue" and step.get("verification_profile")}
    return _digest(
        str(Path(project["repo_path"]).resolve()), project["client_scope"],
        project["default_branch"].removeprefix("refs/heads/"),
        project["integration_branch"].removeprefix("refs/heads/"), settings,
        {name: verification_profile(policy, name) for name in profiles},
    )


def _declared_paths(proposal, project):
    paths = set(proposal["products"])
    checks = []
    commands = []
    for step in proposal["steps"]:
        if step.get("lane", "run_queue") != "run_queue":
            continue
        paths.update(step["paths"])
        checks.extend(step.get("checks", ()))
        if name := step.get("verification_profile"):
            profile = verification_profile(project["policy_json"], name) or {}
            commands.extend(profile.get(kind, ()) for kind in ("command", "probe"))
    if plan := proposal.get("plan"):
        checks.extend(plan["parent"]["acceptance"])
    paths.update(check["target"] for check in checks if check.get("method") == "inspect")
    commands.extend(check["argv"] for check in checks if check.get("method") == "command")
    for argv in commands:
        # Registered commands may reference files outside the write scope.
        paths.update(arg.split("=", 1)[-1].split("::", 1)[0] for arg in argv)
    repo = PurePosixPath(Path(project["repo_path"]).resolve())
    relative = set()
    for value in paths:
        path = PurePosixPath(value)
        if path.is_relative_to(repo):
            path = path.relative_to(repo)
        if path.parts and not path.is_absolute() and ".." not in path.parts:
            relative.add(path)
    guidance = {PurePosixPath("AGENTS.md")}
    for path in relative:
        guidance.update(parent / "AGENTS.md" for parent in path.parents)
    return {path.as_posix() for path in relative | guidance}


def _require_current_plan(project, snapshot, original, repo, recon):
    proposal, form = snapshot["proposal"], snapshot["form"]
    contract = proposal.get("project_contract")
    if contract is not None and contract != _project_contract(project, proposal, form):
        raise IntakeRepreviewRequired(_REPREVIEW)
    preview = snapshot["baseline"]
    if preview == recon.commit:
        return
    if not preview or contract is None:
        raise IntakeRepreviewRequired(_REPREVIEW)
    try:
        git(repo, "merge-base", "--is-ancestor", preview, recon.commit)
        changed = git(repo, "diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none",
                      preview, recon.commit, "--")
    except SubprocessError:
        raise IntakeRepreviewRequired(_REPREVIEW) from None
    if scopes_overlap(filter(None, map(os.fsdecode, changed.split(b"\0"))), _declared_paths(proposal, project)):
        raise IntakeRepreviewRequired(_REPREVIEW)
    refreshed = draft_plan(recon, original, form, trusted_checks=_project_checks(project),
                           project_policy=json.loads(project["policy_json"]))
    fields = ("plan", "steps", "products", "waits", "required_edges")
    if refreshed["issues"] or any(refreshed[field] != proposal[field] for field in fields):
        raise IntakeRepreviewRequired(_REPREVIEW)


def _manager(project):
    return WorktreeManager(
        project["repo_path"], default_branch=project["default_branch"]
    )


def _wait_tasks(db, project, names):
    ids = {}
    for name in names:
        matches = db.execute(
            """
            SELECT id, title FROM tasks WHERE project_id = ? AND title = ?
                AND source_type IS NOT ? AND archetype IS NOT NULL
                AND json_extract(policy_override_json, '$.inbox.tracking_only') IS NOT 1
            """,
            (project["id"], name, SOURCE),
        ).fetchall()
        if len(matches) != 1:
            raise ValueError("waiting task does not identify one project task")
        ids[name] = matches[0]["id"]
    return ids


def _receipt(snapshot, request_key, request_href):
    receipt = snapshot.get("receipt")
    if not receipt:
        return None
    proposal = snapshot["proposal"]
    members = []
    for step in proposal["steps"]:
        stored = receipt.get("steps", {}).get(step["key"], {})
        task_id = stored.get("task_id") or receipt["children"].get(step["key"], receipt["task_id"])
        members.append({
            "step_id": step["key"], "title": business_text(step["title"], "开发任务"),
            "task_key": public_key(task_id), "task_number": stored.get("task_number"),
            "group": stored.get("group", step.get("group")), "lane": stored.get("lane", step.get("lane", "run_queue")),
        })
    execution_key = public_key(receipt["task_id"]) if receipt["task_id"] else None
    # A parked-only receipt still opens a real card in existing clients.
    primary = next((member for member in members if member["task_key"] == execution_key), None)
    if not execution_key:
        primary = members[0]
    return {
        "confirmed_at": receipt["confirmed_at"],
        "request_key": request_key, "request_href": request_href,
        "preview_baseline": snapshot.get("baseline"),
        "confirmed_baseline": receipt.get("confirmed_baseline", snapshot.get("baseline")),
        "execution_task_key": execution_key,
        "task_key": execution_key or primary["task_key"],
        "task_number": primary["task_number"] if primary else receipt.get("task_number"),
        "group": primary["group"] if primary else proposal.get("group"),
        "lane": primary["lane"] if primary else "run_queue",
        "members": members,
        "tasks": [{"title": member["title"], "task_key": member["task_key"]} for member in members],
    }


def _confirmation_blocker(proposal):
    if proposal.get("covered_by"):
        return "现有任务已有本次需求的验收证据"
    return None


def _view(root, project, versions, *, selected=None):
    snapshot = selected if selected is not None else versions[-1]
    proposal = snapshot["proposal"]
    valid = bool(proposal["plan"] or proposal.get("parked_only")) and not proposal["issues"]
    blocker = _confirmation_blocker(proposal)
    titles = {
        step["key"]: business_text(step["title"], "开发任务")
        for step in proposal["steps"]
    }
    # The submitted text and form are returned for editing. The plan itself uses
    # the same business-text policy as the project board.
    request_key = root["source_event_id"]
    request_href = "/autoloop#/projects/" + public_key(project["slug"]) + "/draft/" + request_key
    return {
        "request_key": root["source_event_id"],
        "preview_href": request_href,
        "project": {
            "slug": public_key(project["slug"]),
            "name": business_text(project["name"], "项目"),
        },
        "original_request": root["raw_request"],
        "first_submitted_at": snapshot["first_submitted_at"],
        "version": snapshot["version"],
        "current_version": versions[-1]["version"],
        "reason": business_text(snapshot["reason"], ""),
        "form": snapshot["form"],
        "plan": {
            "title": business_text(proposal["title"], "需求计划"),
            "usage": {
                key: business_text(value, "")
                for key, value in proposal["usage"].items()
            },
            "environment": business_text(snapshot["form"]["environment"], ""),
            "notes": business_text(proposal["notes"], ""),
            "architecture": business_text(proposal.get("architecture", ""), ""),
            "group": business_text(proposal.get("group"), "") or None,
            "graph_revision": proposal.get("graph_revision"),
            "issues": proposal["issues"],
            "warnings": proposal.get("warnings", []),
            "covered_by": proposal.get("covered_by", []),
            "execution_preview": proposal.get("execution_preview"),
            "valid": valid,
            "can_confirm": valid and not blocker,
            "confirmation_blocker": blocker,
            "steps": [
                {
                    "key": step["key"],
                    "title": titles[step["key"]],
                    **({"id": step["key"]} if proposal.get("stable_steps") else {}),
                    "group": business_text(step.get("group"), "") or None,
                    "lane": step.get("lane", "run_queue"),
                    "focus": step.get("focus", "implementation"),
                    "output": step.get("output", ""),
                    **({"intent": step["intent"]} if "intent" in step else {}),
                    "paths": step.get("paths", []),
                    "checks": step.get("checks", []) + step.get("observations", []),
                    "after": proposal["evaluated_prerequisites"].get(step["key"], []) if proposal.get("stable_steps") else [
                        {"from": before, "reason": step.get("reasons", {}).get(before, "")}
                        for before in step["after"]
                    ] + [
                        {"from": public_key(task_id), "reason": reason}
                        for task_id, reason in proposal.get("resolved_external", {}).get(step["key"], {}).items()
                    ],
                    "waits_for": [
                        *(titles[key] for key in step["after"]),
                        *(
                            name
                            for value in proposal["waits"]
                            if (name := business_text(value, ""))
                        ),
                    ],
                    "waits_for_delivery": bool(proposal["products"]),
                }
                for step in proposal["steps"]
            ],
        },
        "receipt": _receipt(snapshot, request_key, request_href),
        "previous_receipts": [
            {"version": saved["version"], **receipt}
            for saved in versions
            if saved["version"] != snapshot["version"] and (receipt := _receipt(saved, request_key, request_href))
        ],
    }


def _project_checks(project):
    policy = json.loads(project["policy_json"])
    by_argv = {}
    for check in policy.get("panel_checks", ()):
        paths, argv = check["paths"], check["argv"]
        if (
            not isinstance(paths, list)
            or not all(isinstance(path, str) and path and not Path(path).is_absolute()
                       and ".." not in Path(path).parts for path in paths)
            or not isinstance(argv, list) or not argv or not Path(argv[0]).is_absolute()
            or not all(isinstance(arg, str) and arg and "\0" not in arg for arg in argv)
        ):
            raise ValueError("invalid project verification configuration")
        command = tuple(argv)
        if not paths:
            by_argv[command] = []
        elif command not in by_argv or by_argv[command]:
            by_argv.setdefault(command, []).extend(paths)
    return tuple((tuple(dict.fromkeys(paths)), argv) for argv, paths in by_argv.items())


class PanelIntake:
    """Use with the console's existing loopback origin, JSON and size checks."""

    def __init__(self, ledger: Ledger, approver: str | None = None):
        self.ledger = ledger
        self.approver = approver

    @staticmethod
    def route(method: str, path: str) -> tuple[str, str | None] | None:
        if method == "POST" and path == "/api/intake/board-proposal":
            return "board-proposal", None
        if method == "POST" and path == "/api/intake/compile":
            return "compile", None
        if method == "POST" and path == "/api/intake":
            return "submit", None
        if match := _ROUTE.fullmatch(path):
            key, action = match.groups()
            if method in {"GET", "HEAD"} and action is None:
                return "read", key
            if method == "POST" and action is not None:
                return action, key
        return None

    def handle(self, route, data: bytes | None = None) -> dict:
        action, key = route
        if action == "read":
            return self.read(key)
        if data is None:
            raise ValueError("intake body required")
        if action == "board-proposal":
            body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
            return save_board_proposal(ViewModels(self.ledger), body, self.approver)
        body = intake_payload(data, action)
        if action == "compile":
            with closing(self.ledger._connect()) as db:
                project = _project(db, body["project"])
            return compile_spec(
                self.ledger, project, self.ledger.path.parent / "native-runner.json",
                body["raw_request"], body.get("clarification", ""),
                revision="refs/heads/" + project["integration_branch"], checks=_project_checks(project),
            )
        if action == "submit":
            return self.submit(body)
        if action == "revise":
            return self.revise(key, body)
        return self.confirm(key, body)

    def read(self, key):
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            root = _root(db, key)
            project = db.execute(
                "SELECT * FROM projects WHERE id = ?", (root["project_id"],)
            ).fetchone()
            return _view(root, project, _versions(db, root))

    def _proposal(self, project, original, form):
        try:
            manager = _manager(project)
            baseline = manager.verified_base()
            recon = inspect_repository(
                self.ledger, project["id"], manager.repo, request=original, revision=baseline
            )
            proposal = draft_plan(
                recon, original, form, trusted_checks=_project_checks(project),
                project_policy=json.loads(project["policy_json"]),
            )
            for step in form.get("steps", []):
                name = step.get("verification_profile")
                if step.get("lane", "run_queue") == "run_queue" and name and not verification_profile(project["policy_json"], name):
                    proposal["issues"].append(f"项目尚未登记可用的验收配置 {name}")
                    proposal["plan"] = None
            if not proposal.get("parked_only") and form.get("delivery_tier") == "polished_benchmark" and not json.loads(
                project["policy_json"]
            ).get("rendered_view_command"):
                proposal["issues"].append(
                    "先为项目配置实际页面验收入口，或选择快速交付。"
                )
                proposal["plan"] = None
        except (OSError, SubprocessError):
            return None, {
                "title": original.strip().splitlines()[0][:100],
                "usage": {},
                "notes": "",
                "plan": None,
                "steps": [],
                "products": [],
                "waits": [],
                "required_edges": [],
                "issues": ["暂时无法读取项目资料，请稍后重新预览"],
            }
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            try:
                wait_ids = _wait_tasks(db, project, proposal["waits"])
            except ValueError:
                wait_ids = {}
                proposal["issues"].append("请确认要等待的项目任务名称")
            proposal["resolved_external"] = _resolved_edges(db, project, proposal, evaluate=True)
            shared_waits = []
            if len(wait_ids) != len(proposal["waits"]):
                shared_waits.append("external_unresolved")
            for task_id in wait_ids.values():
                row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                decision = _resolve_edge(db, row, {}, stable=False)["decision"]
                if decision != "satisfied":
                    shared_waits.append(decision)
            if any(path not in recon.files for path in proposal["products"]):
                shared_waits.append("product_missing")
            refresh_execution_preview(proposal, recon, shared_waits=shared_waits)
            proposal["covered_by"] = _existing_coverage(db, project, proposal, recon.duplicates)
            if proposal["covered_by"]:
                preview = proposal["execution_preview"]
                preview["first_wave_candidates"] = []
                preview["first_wave"] = []
            graph = graph_snapshot(db, project["id"])
            proposal["graph_revision"] = graph["revision"]
            proposal["external_contracts"] = _external_contracts(db, project, proposal.get("resolved_external", {}), graph)
        proposal["wait_ids"] = wait_ids
        proposal["project_contract"] = _project_contract(project, proposal, form)
        return baseline, proposal

    def submit(self, body):
        first = _timestamp(self.ledger._clock())
        key = body["key"]
        original = body["original_request"]
        signature = _digest(body)
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            project = _project(db, body["project"])
            try:
                return self._submitted(db, key, project, signature)
            except KeyError:
                pass
        baseline, proposal = self._proposal(project, original, body["form"])
        snapshot = {
            "version": 1,
            "key": key,
            "signature": signature,
            "reason": "首次提交",
            "first_submitted_at": first,
            "form": body["form"],
            "baseline": baseline,
            "proposal": proposal,
        }
        with self.ledger._write() as db:
            try:
                return self._submitted(db, key, project, signature)
            except KeyError:
                pass
            project = _project(db, body["project"])
            root_id = _digest(SOURCE, key)
            db.execute(
                """
                INSERT INTO tasks (
                    id, project_id, title, raw_request, source_type, source_event_id,
                    client_scope, updated_at, policy_override_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    root_id,
                    project["id"],
                    proposal["title"],
                    original,
                    SOURCE,
                    key,
                    project["client_scope"],
                    first,
                    _json(TRACKING),
                ),
            )
            root = _root(db, key)
            _save_revision(db, root, snapshot, self.approver or "local-console", first)
            return _view(root, project, [snapshot])

    @staticmethod
    def _submitted(db, key, project, signature):
        root = _root(db, key)
        versions = _versions(db, root)
        if root["project_id"] != project["id"] or versions[0]["signature"] != signature:
            raise ValueError("request key already used for a different form")
        return _view(root, project, versions)

    @staticmethod
    def _revision_retry(root, project, versions, body):
        for version in versions:
            if version["key"] == body["key"]:
                if version["signature"] != _digest(body):
                    raise ValueError("revision key already used for another form")
                return _view(root, project, versions)
        if root["spec_version"] != body["version"]:
            raise ValueError("review the current plan before revising")
        return None

    def revise(self, key, body):
        now = _timestamp(self.ledger._clock())
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            root = _root(db, key)
            project = db.execute(
                "SELECT * FROM projects WHERE id = ?", (root["project_id"],)
            ).fetchone()
            versions = _versions(db, root)
            if prior := self._revision_retry(root, project, versions, body):
                return prior
        previous = versions[-1]
        form = body["form"]
        if body.get("execution_retry"):
            _retain_retry_contract(previous["form"], form)
        baseline, proposal = self._proposal(project, root["raw_request"], form)
        # An earlier correction remains part of the contract. A parallelism
        # change cannot silently drop a hard dependency from that correction.
        if (
            set(previous["proposal"]["products"]) - set(proposal["products"])
            or set(previous["proposal"]["waits"]) - set(proposal["waits"])
            or set(previous["proposal"]["required_edges"])
            - set(proposal["required_edges"])
        ):
            raise ValueError("existing project prerequisites must be retained")
        snapshot = {
            "version": body["version"] + 1,
            "key": body["key"],
            "signature": _digest(body),
            "reason": body["reason"],
            "first_submitted_at": versions[0]["first_submitted_at"],
            "form": form,
            "baseline": baseline,
            "proposal": proposal,
        }
        with self.ledger._write() as db:
            root = _root(db, key)
            versions = _versions(db, root)
            if prior := self._revision_retry(root, project, versions, body):
                return prior
            db.execute(
                "UPDATE tasks SET spec_version = ?, version = version + 1 WHERE id = ?",
                (snapshot["version"], root["id"]),
            )
            _save_revision(db, root, snapshot, self.approver or "local-console", now)
            return _view(root, project, [*versions, snapshot])

    def _confirmation(self, db, key, body):
        root = _root(db, key)
        project = db.execute(
            "SELECT * FROM projects WHERE id = ?", (root["project_id"],)
        ).fetchone()
        versions = _versions(db, root)
        latest = versions[-1]
        for snapshot in versions:
            receipt = snapshot.get("receipt")
            if not receipt:
                continue
            if receipt["key"] == body["key"] and snapshot["version"] != body["version"]:
                raise ValueError("confirmation key already belongs to another version")
            if (
                snapshot["version"] == body["version"]
                and receipt["approver"] == self.approver
                and (receipt["key"] == body["key"] or snapshot is latest)
            ):
                return (
                    root,
                    project,
                    versions,
                    _view(root, project, versions, selected=snapshot),
                )
        if latest["version"] != body["version"] or latest.get("receipt"):
            raise ValueError("review the current plan before confirming")
        if not (latest["proposal"]["plan"] or latest["proposal"].get("parked_only")) or latest["proposal"]["issues"]:
            raise ValueError("complete the plan before confirming")
        if blocker := _confirmation_blocker(latest["proposal"]):
            raise ValueError(blocker)
        # A new revision can be prepared immediately. Its work cannot overlap
        # the previous approved version, including tasks already in flight.
        previous = [
            snapshot["receipt"]["task_id"]
            for snapshot in versions
            if snapshot.get("receipt") and snapshot["receipt"]["task_id"]
        ]
        if any(
            db.execute("SELECT state FROM tasks WHERE id = ?", (task,)).fetchone()[0]
            != TaskState.DONE
            for task in previous
        ):
            raise ValueError("earlier approved work is still unfinished")
        return root, project, versions, None

    def confirm(self, key, body):
        if not self.approver:
            raise ApprovalDenied("a host-bound approver is required")
        scan_input(self.approver)
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            _, project, _, retry = self._confirmation(db, key, body)
            if retry:
                return retry
        manager = _manager(project)
        with manager.lock(), manager._hold_verified_base() as baseline:
            with self.ledger._write() as db:
                root, project, versions, retry = self._confirmation(db, key, body)
                if retry:
                    return retry
                snapshot = versions[-1]
                proposal = snapshot["proposal"]
                if Path(project["repo_path"]).resolve() != manager.repo:
                    raise IntakeRepreviewRequired(_REPREVIEW)
                recon = inspect_repository(self.ledger, project["id"], manager.repo, revision=baseline)
                _require_current_plan(project, snapshot, root["raw_request"], manager.repo, recon)
                wait_ids = _wait_tasks(db, project, proposal["waits"])
                if wait_ids != proposal["wait_ids"]:
                    raise IntakeRepreviewRequired(
                        "waiting tasks changed; re-preview before confirming"
                    )
                if _resolved_edges(db, project, proposal) != proposal.get("resolved_external", {}):
                    raise IntakeReferenceChanged("referenced task changed; re-preview before confirming")
                if proposal.get("external_contracts") and _external_contracts(
                    db, project, proposal["resolved_external"], graph_snapshot(db, project["id"])
                ) != proposal["external_contracts"]:
                    raise IntakeReferenceChanged("artifact dependencies changed; re-preview before confirming")
                # Before lane-aware confirmation the saved validator plan included
                # parked nodes as executable children. Rebuild only its execution projection.
                if "parked_only" not in proposal and any(
                    step.get("lane", "run_queue") != "run_queue" for step in proposal["steps"]
                ):
                    projection = draft_plan(
                        recon, root["raw_request"], snapshot["form"], trusted_checks=_project_checks(project),
                        project_policy=json.loads(project["policy_json"]),
                    )
                    if projection["issues"] or [step["key"] for step in projection["steps"]] != [
                        step["key"] for step in proposal["steps"]
                    ]:
                        raise ValueError("请重新预览等待与延期步骤：" + "；".join(projection["issues"]))
                    proposal["plan"] = projection["plan"]
                    proposal["parked_only"] = projection["parked_only"]
                if "resolved_external_consumes" not in proposal:
                    # Earlier drafts already recorded evaluated public keys. Retain their
                    # original input semantics while binding the consumption text to IDs.
                    proposal["resolved_external_consumes"] = {}
                    for node, upstream in proposal.get("resolved_external", {}).items():
                        by_key = {public_key(task_id): task_id for task_id in upstream}
                        proposal["resolved_external_consumes"][node] = {
                            by_key[edge["from"]]: edge["consumes"]
                            for edge in proposal.get("evaluated_prerequisites", {}).get(node, ())
                            if "task" in edge and edge.get("from") in by_key and edge.get("consumes")
                        }
                if proposal["plan"]:
                    issues = command_policy_issues(Plan.model_validate_json(_json(proposal["plan"])))
                    if issues:
                        raise ValueError("；".join(issues))
                stamp = self.ledger._clock()
                snapshot["receipt"] = install_batch(
                    db,
                    root,
                    snapshot,
                    recon,
                    self.approver,
                    body["key"],
                    _timestamp(stamp),
                    _timestamp(stamp + timedelta(minutes=5)),
                    wait_ids.values(),
                )
                snapshot["receipt"]["confirmed_baseline"] = baseline
                db.execute(
                    "UPDATE task_revisions SET diff_json = ? WHERE task_id = ? AND spec_version = ?",
                    (_json(snapshot), root["id"], snapshot["version"]),
                )
                receipt = snapshot["receipt"]
                task_ids = (receipt["task_id"], *receipt["children"].values())
                briefs = db.execute(
                    "SELECT id, version FROM tasks WHERE id IN (SELECT value FROM json_each(?))",
                    (_json(task_ids),),
                ).fetchall()
                result = _view(root, project, versions)
        schedule_human_briefs(self.ledger, [tuple(task) for task in briefs])
        return result

"""Compare an approved intake graph with runs bound to that graph version."""

import json
from datetime import datetime
from itertools import combinations, product

from ..planner.validator import BLOCKING, Plan, _ancestors, overlapping_paths


def _interval(start, end):
    if not start or not end:
        return None
    try:
        start, end = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except (TypeError, ValueError):
        return None
    return (
        (start, end)
        if start.utcoffset() is not None
        and end.utcoffset() is not None
        and start <= end
        else None
    )


def _windows(row, summary):
    reserved = _interval(row["started_at"], row["ended_at"])
    if row["runner_type"] != "workspace":
        return reserved, reserved
    observed = summary.get("execution_interval", {})
    actual = _interval(observed.get("started_at"), observed.get("ended_at"))
    if not row["host_handle"] or summary.get("workspace_status") not in (
        "done",
        "review",
        "failed",
        "stopped",
    ):
        reserved = None
    return actual, actual or reserved


def _overlap(left, right):
    if not left or not right:
        return None
    known_disjoint = True
    for (actual_a, bound_a), (actual_b, bound_b) in product(left, right):
        if (
            actual_a
            and actual_b
            and max(actual_a[0], actual_b[0]) < min(actual_a[1], actual_b[1])
        ):
            return True
        if (
            not bound_a
            or not bound_b
            or max(bound_a[0], bound_b[0]) < min(bound_a[1], bound_b[1])
        ):
            known_disjoint = False
    return False if known_disjoint else None


def approved_plan_execution(db, task, public_key, business_text):
    if task["source_type"] != "panel_intake":
        return None
    approved = db.execute(
        """
        SELECT r.diff_json
        FROM tasks member
        JOIN task_revisions r ON r.task_id=member.source_ref
        WHERE member.id=? AND (
            json_extract(r.diff_json,'$.receipt.task_id')=member.id
            OR json_extract(r.diff_json,'$.receipt.task_id')=member.parent_task_id
        )
          AND json_type(r.diff_json,'$.version')='integer'
          AND json_type(r.diff_json,'$.receipt.children')='object'
          AND json_type(r.diff_json,'$.proposal.plan')='object'
        ORDER BY r.spec_version DESC LIMIT 1
    """,
        (task["id"],),
    ).fetchone()
    if not approved:
        return None
    snapshot = json.loads(approved[0])
    version, receipt, proposal = (
        snapshot["version"],
        snapshot["receipt"],
        snapshot["proposal"],
    )
    try:
        plan = Plan.model_validate_json(json.dumps(proposal["plan"]))
    except ValueError:
        return None
    steps = plan.children or (plan.parent,)
    ids = {
        step.key: receipt["children"].get(step.key, receipt["task_id"])
        for step in steps
    }
    if plan.children:
        ids[plan.parent.key] = receipt["task_id"]
    placeholders = ",".join("?" for _ in ids)
    params = (version, *ids.values())
    runs = {task_id: [] for task_id in ids.values()}
    windows = {task_id: [] for task_id in ids.values()}
    for run in db.execute(
        f"""
        SELECT id,task_id,started_at,ended_at,host_handle,runner_type,role,dispatch_state,summary_json
        FROM runs WHERE spec_version=? AND task_id IN ({placeholders}) AND is_drill=0
          AND role IN ('builder','fix') AND started_at IS NOT NULL ORDER BY started_at,id
    """,
        params,
    ):
        actual, bound = _windows(run, json.loads(run["summary_json"]))
        windows[run["task_id"]].append((actual, bound))
        runs[run["task_id"]].append(
            {
                "run": run["id"],
                "state": run["dispatch_state"],
                "role": run["role"],
                "actual_interval": [stamp.isoformat() for stamp in actual]
                if actual
                else None,
                "reservation_interval": [stamp.isoformat() for stamp in bound]
                if bound and not actual
                else None,
            }
        )

    waits = {task_id: [] for task_id in ids.values()}
    for wait in db.execute(
        f"""
        SELECT public_id,task_id,kind,occurred_at FROM activity_events
        WHERE spec_version=? AND task_id IN ({placeholders}) AND source='dispatch_wait'
        ORDER BY occurred_at,sequence
    """,
        params,
    ):
        waits[wait["task_id"]].append(
            {
                "receipt": wait["public_id"],
                "reason": wait["kind"],
                "at": wait["occurred_at"],
            }
        )

    checks = {task_id: [] for task_id in ids.values()}
    for check in db.execute(
        f"""
        SELECT id,task_id,candidate,outcome,occurred_at FROM workspace_check_events
        WHERE spec_version=? AND task_id IN ({placeholders})
          AND outcome IN ('check_failed','passed') AND candidate IS NOT NULL
        ORDER BY occurred_at,id
    """,
        params,
    ):
        checks[check["task_id"]].append(check)

    versions = {
        row["id"]: row
        for row in db.execute(
            f"""
        SELECT id,spec_version,policy_override_json FROM tasks WHERE id IN ({placeholders})
    """,
            tuple(ids.values()),
        )
    }
    nodes = {}
    for step in (*steps, *((plan.parent,) if plan.children else ())):
        task_id = ids[step.key]
        same_spec = task_id in versions and versions[task_id]["spec_version"] == version
        policy = (
            json.loads(versions[task_id]["policy_override_json"]) if same_spec else {}
        )
        recorded_reworks = policy.get("workspace_reworks")
        fixed_runs = sum(run["role"] == "fix" for run in runs[task_id])
        replacements = {}
        pending_failures = {}
        for check in checks[task_id]:
            candidate = check["candidate"]
            if check["outcome"] == "check_failed":
                pending_failures.setdefault(candidate, check["id"])
            else:
                pending_failures.pop(candidate, None)
                for rejected, check_id in pending_failures.items():
                    replacements.setdefault(
                        rejected,
                        {"failed_check": check_id, "passing_check": check["id"]},
                    )
                pending_failures.clear()
        nodes[step.key] = {
            "task_key": public_key(task_id),
            "title": business_text(step.title, "开发任务"),
            "runs": runs[task_id],
            "waits": waits[task_id] or None,
            "reworks": max(fixed_runs, recorded_reworks or 0)
            if fixed_runs or recorded_reworks is not None
            else None,
            "candidate_replacements": list(replacements.values()),
        }

    deps = {
        step.key: {d.task for d in step.prerequisites if d.relation in BLOCKING}
        for step in steps
    }
    # Waiting for a decision can order two executable cards indirectly.
    # Use the approved graph for reachability while reporting only execution nodes.
    if any(step.get("lane") == "external_wait" for step in proposal.get("steps", ())):
        deps = {step["key"]: set(step["after"]) for step in proposal["steps"]}
    ancestors = _ancestors(deps)
    capacity = proposal.get("execution_preview", {}).get("project_limit")
    pairs = []
    for left, right in combinations(steps, 2):
        ordered = left.key in ancestors[right.key] or right.key in ancestors[left.key]
        paths = (
            overlapping_paths(left.write_scope, right.write_scope)
            if not ordered
            else []
        )
        reasons = [
            *(["dependency"] if ordered else []),
            *(["write_scope"] if paths else []),
            *(
                ["serial_group"]
                if not ordered and proposal.get("parallel") is False
                else []
            ),
            *(["project_capacity"] if not ordered and capacity == 1 else []),
        ]
        pairs.append(
            {
                "nodes": [left.key, right.key],
                "planned_parallel": False if reasons else True if capacity else None,
                "plan_reasons": reasons,
                "paths": paths,
                "actual_overlap": _overlap(
                    windows[ids[left.key]], windows[ids[right.key]]
                ),
            }
        )
    return {
        "version": version,
        "plan_task_key": public_key(receipt["task_id"]),
        "selected": next(key for key, task_id in ids.items() if task_id == task["id"]),
        "nodes": nodes,
        "pairs": pairs,
    }

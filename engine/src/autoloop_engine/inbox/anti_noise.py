"""Admission and visibility rules for human decisions."""

import json
from enum import StrEnum

from ..models import GateType
from ..sandbox.scanner import SecretScanner

HUMAN_DECISIONS = (GateType.ACCEPTANCE, GateType.DECISION)
METADATA = "inbox"
GATE_METADATA = "_autoloop_inbox_decision"


class WaitingState(StrEnum):
    HUMAN = "waiting_human_action"
    UPSTREAM = "waiting_upstream"
    EXECUTION = "approved_awaiting_execution"


class HumanGateRejected(ValueError):
    """A request cannot enter the human decision queue."""


class UpstreamPending(HumanGateRejected):
    """A proposed version must stay quiet until its upstream work and version advance."""


def blockers(db, task_id, project_id):
    return db.execute(
        """
        SELECT upstream.id, upstream.version,
               upstream.state = 'Done' AND upstream.project_id = ? AS done
        FROM task_dependencies dep JOIN tasks upstream ON upstream.id = dep.blocker_task_id
        WHERE dep.task_id = ?
          AND dep.relation_type IN ('hard_blocks', 'contract_then_parallel', 'parent_rollup')
        """,
        (project_id, task_id),
    ).fetchall()


def dependency_versions(rows):
    if any(not row["done"] for row in rows):
        return None
    return {row["id"]: row["version"] for row in rows}


def waiting_state(status, upstream, reviewed_dependencies):
    if upstream is None or upstream != (reviewed_dependencies or {}):
        return WaitingState.UPSTREAM
    if status in ("approved", "awaiting_execution"):
        return WaitingState.EXECUTION
    return WaitingState.HUMAN


def gate_waiting_state(db, gate, project_id, metadata):
    upstream = (
        dependency_versions(blockers(db, gate["task_id"], project_id))
        if gate["gate_type"] in HUMAN_DECISIONS
        else {}
    )
    return waiting_state(gate["status"], upstream, metadata.get("dependency_versions"))


def text(value):
    return isinstance(value, str) and bool(value.strip())


def decision_fields(business_context, why_you_now, options_and_default):
    if (
        not text(business_context)
        or "\n" in business_context
        or "\r" in business_context
    ):
        raise HumanGateRejected("business_context requires one plain-language line")
    if not text(why_you_now):
        raise HumanGateRejected("why_you_now is required")
    if (
        not isinstance(options_and_default, dict)
        or set(options_and_default) != {"A", "B", "default"}
        or not all(text(options_and_default[key]) for key in ("A", "B"))
        or options_and_default["default"] not in ("A", "B")
    ):
        raise HumanGateRejected(
            "options_and_default requires A, B and a default of A or B"
        )
    return {
        "business_context": business_context.strip(),
        "why_you_now": why_you_now.strip(),
        "options_and_default": options_and_default,
    }


def newer_version(commit, scope, previous_commit, previous_scope):
    artifact = scope.get("artifact_version")
    return (commit is not None and commit != previous_commit) or (
        text(artifact) and artifact != previous_scope.get("artifact_version")
    )


def task_metadata(db, task_id, project_id):
    row = db.execute(
        "SELECT policy_override_json FROM tasks WHERE id = ? AND project_id = ?",
        (task_id, project_id),
    ).fetchone()
    policy = json.loads(row[0])
    return inbox_metadata(policy)


def inbox_metadata(policy):
    metadata = policy.get(METADATA, {}) if isinstance(policy, dict) else {}
    return metadata if isinstance(metadata, dict) else {}


def remember_upstream_wait(db, task, commit, scope):
    metadata = task_metadata(db, task.id, task.project_id)
    versions = metadata.setdefault("upstream_wait", [])
    proposed = {"commit": commit, "artifact_version": scope.get("artifact_version")}
    if proposed not in versions:
        versions.append(proposed)
        db.execute(
            "UPDATE tasks SET policy_override_json = json_set(policy_override_json, '$.inbox', json(?)) "
            "WHERE id = ? AND project_id = ?",
            (json.dumps(metadata), task.id, task.project_id),
        )


def clear_upstream_wait(db, task_id):
    db.execute(
        "UPDATE tasks SET policy_override_json = json_remove(policy_override_json, '$.inbox.upstream_wait') "
        "WHERE id = ? AND json_type(policy_override_json, '$.inbox.upstream_wait') IS NOT NULL",
        (task_id,),
    )


def remove_metadata(options):
    public = []
    metadata = {}
    for option in options:
        if isinstance(option, dict) and isinstance(option.get(GATE_METADATA), dict):
            metadata = option[GATE_METADATA]
        else:
            public.append(option)
    return public, metadata


def gate_options(
    db,
    task,
    gate_type,
    commit,
    scope,
    options,
    *,
    business_context=None,
    why_you_now=None,
    options_and_default=None,
    why_not_automated=None,
):
    if gate_type not in HUMAN_DECISIONS:
        return options or []
    public, _ = remove_metadata(options or [])
    task_inbox = task_metadata(db, task.id, task.project_id)
    if task_inbox.get("tracking_only") is True:
        raise HumanGateRejected("tracking-only task does not require a human decision")
    if "artifact_version" in scope:
        artifact = scope["artifact_version"]
        if (
            not text(artifact)
            or artifact != artifact.strip()
            or not artifact.isprintable()
        ):
            raise HumanGateRejected(
                "artifact_version requires a nonempty exact identifier"
            )
        SecretScanner().json_bytes(artifact)
    upstream = dependency_versions(blockers(db, task.id, task.project_id))
    if upstream is None:
        raise UpstreamPending("waiting_upstream: dependencies must be Done")
    if any(
        not newer_version(commit, scope, deferred["commit"], deferred)
        for deferred in task_inbox.get("upstream_wait", [])
    ):
        raise HumanGateRejected(
            "waiting_upstream: a new exact commit or artifact version is required"
        )
    prior_gates = db.execute(
        """
        SELECT g.gate_type, g.exact_commit_sha, g.scope_json, g.options_json,
               EXISTS (SELECT 1 FROM approvals a WHERE a.gate_id = g.id) AS human_review
        FROM decision_gates g
        WHERE g.task_id = ? AND g.gate_type IN ('decision', 'acceptance')
        ORDER BY g.rowid DESC
        """,
        (task.id,),
    )
    for prior in prior_gates:
        _, metadata = remove_metadata(json.loads(prior["options_json"]))
        previous_upstream = metadata.get("dependency_versions", {})
        needs_fresh_version = (
            prior["gate_type"] == GateType.ACCEPTANCE and prior["human_review"]
        ) or previous_upstream != upstream
        if needs_fresh_version and not newer_version(
            commit, scope, prior["exact_commit_sha"], json.loads(prior["scope_json"])
        ):
            raise HumanGateRejected(
                "a new exact commit or artifact version is required"
            )

    if gate_type == GateType.ACCEPTANCE and not text(why_not_automated):
        raise HumanGateRejected("why_not_automated is required for human acceptance")
    metadata = decision_fields(business_context, why_you_now, options_and_default)
    metadata["dependency_versions"] = upstream
    if text(why_not_automated):
        metadata["why_not_automated"] = why_not_automated.strip()
    return [*public, {GATE_METADATA: metadata}]

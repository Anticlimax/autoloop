"""Read and replay a project's latest recovery or evolution evidence."""

import json
from contextlib import closing
from datetime import datetime

from ..db.automatic_budget import budget_reason
from ..dispatch.dispatcher import Dispatcher, HostState, Observation
from ..dispatch.recovery import reconcile_run
from ..memory.service import MemoryService
from ..memory.signals import FrictionKind, harness_failure
from ..models import DispatchState
from ..planner.replan import derivation_limit
from ..web_api.recovery import recovery_action

_NO_SAMPLE = {
    "recovery": "no_replayable_recovery_receipt",
    "evolution_replay": "no_friction_or_proposal",
}


def no_sample_details(report):
    reason = _NO_SAMPLE.get(report["kind"])
    checks = report.get("checks", [])
    if reason and len(checks) == 1 and checks[0].get("reason") == reason:
        return {"status": "no_sample", "reason": reason}
    return {}


def _check(action, passed, **evidence):
    return {"action": action, "status": "passed" if passed else "failed", **evidence}


class _UnknownHost:
    """The isolated snapshot has no access to any live runner."""

    def observe(self, launch):
        return Observation(HostState.UNKNOWN)

    def start(self, launch):
        raise AssertionError("a recovery drill cannot start a live run")


def recovery(ledger, bot):
    project = bot.project
    with closing(ledger._connect()) as db:
        workspace = db.execute(
            """SELECT *, updated_at AS incident_at FROM tasks
               WHERE project_id=? AND client_scope=? AND source_type IS NOT 'memory_review'
                 AND state NOT IN ('Done','Cancelled')
                 AND (state='Blocked' OR json_extract(policy_override_json,
                       '$.workspace_run.status') IN ('failed','stopped'))
               ORDER BY updated_at DESC, rowid DESC LIMIT 1""",
            (project.id, project.client_scope),
        ).fetchone()
        native = db.execute(
            """SELECT r.*, coalesce(r.ended_at,r.heartbeat_at,r.started_at,t.updated_at) AS incident_at
               FROM runs r JOIN tasks t ON t.id=r.task_id
               WHERE t.project_id=? AND t.client_scope=? AND r.is_drill=0
                 AND t.state NOT IN ('Done','Cancelled') AND r.spec_version=t.spec_version
                 AND (r.dispatch_state IN ('failed','frozen_unreconciled','superseded') OR t.state='Blocked')
               ORDER BY incident_at DESC, r.rowid DESC LIMIT 1""",
            (project.id, project.client_scope),
        ).fetchone()
        if workspace is not None:
            policy = json.loads(workspace["policy_override_json"])
            job = policy.get("workspace_run") or {}
            if job.get("status") in ("failed", "stopped", "review") and (
                native is None or (workspace["incident_at"] or "") >= (native["incident_at"] or "")
            ):
                return _workspace_recovery(workspace, policy, job)
        if native is None:
            return [{"action": "recovery_source", "status": "no_sample", "reason": _NO_SAMPLE["recovery"]}]

    receipt = json.loads(native["summary_json"])
    readable = isinstance(receipt, dict) and bool(receipt)
    actual = reconcile_run(Dispatcher(ledger, _UnknownHost()), native["id"])
    original = DispatchState(native["dispatch_state"])
    expected = DispatchState.FROZEN_UNRECONCILED if original in {
        DispatchState.INTENT_WRITTEN, DispatchState.SPAWNED, DispatchState.RUNNING,
    } else original
    return [
        _check("native_receipt", readable, run_id=native["id"], task_id=native["task_id"],
               spec_version=native["spec_version"]),
        _check("native_reconciliation", actual == expected, state=actual),
    ]


def _workspace_recovery(task, policy, job):
    outcome = job.get("outcome")
    readable = bool(job.get("run") or job.get("key") or job.get("thread")) and bool(
        job.get("reason") or (isinstance(outcome, dict) and outcome.get("status"))
    )
    next_action = recovery_action(task, policy, job)
    if policy.get("automation_hold"):
        valid = task["state"] == "WaitingHuman"
        next_action = "human_confirmation"
    else:
        expected = job.get("next_action")
        valid = next_action is not None and (
            expected is None or expected == next_action
            or (expected == "plan" and next_action == "repair")
        )
    return [
        _check("workspace_receipt", readable, task_id=task["id"], spec_version=task["spec_version"],
               run_id=job.get("run"), status_at_interruption=job["status"]),
        _check("workspace_recovery_path", valid, next_action=next_action),
    ]


def evolution_replay(ledger, bot, store):
    project = bot.project
    service = MemoryService(ledger, store, project.slug, client_scope=project.client_scope)
    with closing(ledger._connect()) as db:
        service._check_project(db, bot)
        proposal = db.execute(
            """SELECT id, created_at FROM evolution_proposals WHERE project_id=?
               ORDER BY created_at DESC, rowid DESC LIMIT 1""",
            (project.id,),
        ).fetchone()
        signal = db.execute(
            """SELECT f.* FROM friction_signals f LEFT JOIN tasks t ON t.id=f.task_id
               WHERE f.project_id=? AND (f.task_id IS NULL OR t.client_scope=?)
               ORDER BY f.created_at DESC, f.rowid DESC LIMIT 1""",
            (project.id, project.client_scope),
        ).fetchone()
        if proposal and (not signal or proposal["created_at"] >= signal["created_at"]):
            recorded, _, _ = service._read(db, bot, proposal["id"])
            try:
                slot = service._verify_patch(db, bot, recorded)
                service._check_scope(db, bot, slot.path, recorded.patch["after"])
            except (ValueError, PermissionError):
                return [_check("proposal_constraints", False, proposal_id=recorded.id)]
            return [_check("proposal_constraints", True, proposal_id=recorded.id,
                           signal_ids=[source["id"] for source in recorded.patch["sources"]])]
        if signal is None:
            return [{"action": "replay_source", "status": "no_sample", "reason": _NO_SAMPLE["evolution_replay"]}]
        return [_check("friction_constraints", _replay_signal(db, signal), signal_id=signal["id"],
                       kind=signal["kind"])]


def _replay_signal(db, signal):
    kind = FrictionKind(signal["kind"])
    details = json.loads(signal["details_json"])
    if not isinstance(details, dict) or not details:
        return False
    task = db.execute("SELECT * FROM tasks WHERE id=? AND project_id=?",
                      (signal["task_id"], signal["project_id"])).fetchone()
    if kind == FrictionKind.HARNESS_FAILURE:
        code = details.get("fingerprint")
        return code is not None and harness_failure({"harness_code": code, "failure_kind": code}) == code
    if kind == FrictionKind.SLOW_TEST:
        seconds = details.get("elapsed_seconds")
        return ((type(seconds) in (int, float) and seconds > 30)
                or bool(details.get("slow_cases"))
                or details.get("new_test_seconds", 0) > details.get("new_test_budget", 30))
    if task is None or task["spec_version"] != signal["spec_version"]:
        return False
    policy = json.loads(task["policy_override_json"])
    if kind == FrictionKind.RECURSION_CAPPED:
        return derivation_limit(db, task) is not None or (
            policy.get("automation_hold", {}).get("kind") == kind and task["state"] == "WaitingHuman"
        )
    if kind == FrictionKind.BUDGET_EXCEEDED:
        stamp = datetime.fromisoformat(signal["created_at"])
        return budget_reason(db, task, policy, stamp, new_attempt=True) is not None
    if kind == FrictionKind.TASK_BLOCKED:
        return task["state"] == details.get("state") == "Blocked"
    if kind == FrictionKind.TASK_CLOSEOUT:
        job = policy.get("workspace_run") or {}
        return (task["state"] == details.get("state") == "Done"
                or job.get("status") == details.get("status") in ("failed", "stopped"))
    if kind == FrictionKind.INDEPENDENT_REVIEW_REJECTION:
        return db.execute(
            """SELECT 1 FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0
               AND role='verifier' AND json_extract(summary_json,'$.review_rejection')=?
               UNION ALL
               SELECT 1 FROM json_each(?) WHERE json_extract(value,'$.outcome.status')='failed'
                  OR json_extract(value,'$.failure_kind')='business' LIMIT 1""",
            (task["id"], signal["spec_version"], details.get("reason"),
             json.dumps([policy.get("workspace_run") or {}, *policy.get("execution_history", [])])),
        ).fetchone() is not None
    return False

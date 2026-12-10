"""Apply an approved project directive to the ledger and publish its memory."""

import json
from contextlib import closing
from uuid import uuid4

from ..bots.storage import BotStore
from ..db.ledger import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    _check_version,
    _json,
    _matching_gate,
    _set_state,
    _stored_scope,
    _task,
    _timestamp,
)
from ..memory.scope_assets import asset_head, prepare_assets, publish_assets
from ..models import ActionKind, ApprovalScope, DispatchState, TaskState
from .rules import (
    AUTHORITY_SOURCE,
    REPORT_KIND,
    ScopeDirective,
    acceptance_text,
    digest,
    effective,
    matches_step,
    records,
)

TARGET = "local-project-scope"
CLEANUP = "scope_cleanup"
_ACTIVE = ("intent_written", "spawned", "running", "frozen_unreconciled")


def scope_grant(rule: ScopeDirective, task, base: str) -> ApprovalScope:
    return ApprovalScope(
        rule.approver_id,
        rule.project_id,
        task.id,
        task.spec_version,
        ActionKind.APPROVE_DECISION,
        TARGET,
        base,
        {"directive_id": rule.directive_id},
    )


def authority_id(project_id: str) -> str:
    return "scope-authority-" + digest(project_id)


def _draft_matches(rule, draft: str | None) -> bool:
    from ..planner.validator import Plan

    if draft is None:
        return False
    return any(
        matches_step(rule, step)
        for option in json.loads(draft)
        if isinstance(option, dict) and "plan_draft" in option
        for plan in (Plan.model_validate_json(_json(option["plan_draft"]["plan"])),)
        for step in (plan.parent, *plan.children)
    )


def _matches(rule, task, policy) -> bool:
    acceptance = acceptance_text(json.loads(task["acceptance_criteria_json"]))
    step_keys = tuple(
        key for key in (task["seq_key"], policy.get("plan_step_key")) if key
    )
    return rule.matches(
        (task["title"], task["raw_request"], task["description"], *acceptance),
        (*policy.get("scope_tags", ()), *step_keys),
        write_scope=json.loads(task["write_scope_json"]),
    )


def _resume_state(task, policy, draft):
    state = task["state"]
    if draft:
        return TaskState.IN_PROGRESS
    if state in (TaskState.IN_PROGRESS, TaskState.IN_REVIEW, TaskState.MERGING):
        return TaskState.IN_PROGRESS if policy.get("plan_children") else TaskState.READY
    return state


def _revise(db, task, directive, approval_id, now, state, policy, *, checkpoint=None):
    old, new = task["spec_version"], task["spec_version"] + 1
    criteria = json.loads(task["acceptance_criteria_json"])
    if checkpoint and checkpoint not in criteria:
        criteria.append(checkpoint)
    diff = {
        "project_id": directive.project_id,
        "directive_id": directive.directive_id,
        "approval_id": approval_id,
        "operation": directive.kind,
        "before_state": task["state"],
        "after_state": state,
        "checkpoint": checkpoint,
    }
    db.execute(
        "INSERT INTO task_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            uuid4().hex,
            task["id"],
            new,
            directive.approver_id,
            directive.effective_reason,
            _json(diff),
            now,
        ),
    )
    db.execute(
        "UPDATE decision_gates SET status = 'expired' WHERE task_id = ? "
        "AND spec_version = ? AND status IN ('open', 'approved', 'awaiting_execution')",
        (task["id"], old),
    )
    runs = db.execute(
        "UPDATE runs SET dispatch_state = ? "
        "WHERE task_id = ? AND spec_version = ? AND dispatch_state IN (?, ?, ?, ?) "
        "RETURNING id, coalesce(head_commit, base_commit, '') AS commit_sha",
        (DispatchState.SUPERSEDED, task["id"], old, *_ACTIVE),
    ).fetchall()
    if directive.kind == "deprecate":
        for run in runs:
            db.execute(
                """
                INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary)
                VALUES (?, ?, ?, ?, 'spec_drift', ?, 0, ?)
                """,
                (
                    uuid4().hex,
                    task["id"],
                    run["id"],
                    old,
                    run["commit_sha"],
                    _json(
                        {
                            "project_id": directive.project_id,
                            "directive_id": directive.directive_id,
                            "approver_id": directive.approver_id,
                            "approval_id": approval_id,
                        }
                    ),
                ),
            )
    db.execute(
        "UPDATE tasks SET state = ?, spec_version = ?, version = version + 1, "
        "acceptance_criteria_json = ?, policy_override_json = ? WHERE id = ?",
        (state, new, _json(criteria), _json(policy), task["id"]),
    )
    if checkpoint or state != TaskState.BLOCKED:
        db.execute(
            """
            INSERT INTO acceptance_mappings
                (id, parent_task_id, parent_criterion_id, spec_version,
                 covered_by_task_id, verification_layer, status)
            SELECT lower(hex(randomblob(16))), parent_task_id, parent_criterion_id, ?,
                   covered_by_task_id, verification_layer, 'pending'
            FROM acceptance_mappings WHERE parent_task_id = ? AND spec_version = ?
            """,
            (new, task["id"], old),
        )
        if checkpoint and policy.get("plan_children"):
            db.execute(
                "INSERT OR IGNORE INTO acceptance_mappings VALUES "
                "(?, ?, ?, ?, ?, 'parent_integration', 'pending')",
                (uuid4().hex, task["id"], checkpoint["id"], new, task["id"]),
            )
    return {
        "task_id": task["id"],
        "prior_spec_version": old,
        "spec_version": new,
        "state": state,
        "fenced_run_ids": sorted(run["id"] for run in runs),
    }


def _defer(db, task):
    if task["archetype"] != "human" or not task["parent_task_id"]:
        raise InvalidTransition(
            "only explicit nonblocking human details may be deferred"
        )
    if db.execute(
        """
        SELECT 1 FROM acceptance_mappings m
        JOIN tasks t ON t.id = m.parent_task_id AND t.spec_version = m.spec_version
        WHERE m.covered_by_task_id = ? AND t.project_id = ?
        """,
        (task["id"], task["project_id"]),
    ).fetchone():
        raise InvalidTransition(
            "a detail with a current acceptance mapping is required"
        )
    # The approved detail ID authorizes detaching its parent rollup. A sibling
    # hard_blocks edge can be a planner prerequisite with the same human blocker.
    released = [
        {
            "task_id": row["task_id"],
            "detail_task_id": row["blocker_task_id"],
            "relation_type": row["relation_type"],
        }
        for row in db.execute(
            """
            DELETE FROM task_dependencies WHERE blocker_task_id = ?
              AND relation_type = 'parent_rollup' AND task_id = ? AND task_id IN (
                SELECT id FROM tasks WHERE project_id = ? AND state <> 'Done'
              )
            RETURNING task_id, blocker_task_id, relation_type
            """,
            (
                task["id"],
                task["parent_task_id"],
                task["project_id"],
            ),
        )
    ]
    parent_id = task["parent_task_id"]
    parent = db.execute(
        "SELECT policy_override_json FROM tasks WHERE id = ?", (parent_id,)
    ).fetchone()
    if (
        json.loads(parent["policy_override_json"]).get("plan_children")
        and not db.execute(
            "SELECT 1 FROM task_dependencies WHERE task_id = ? AND relation_type = 'parent_rollup'",
            (parent_id,),
        ).fetchone()
    ):
        raise InvalidTransition(
            "deferral would leave the main plan without any executable children"
        )
    return released


def _cleanup(db, rule):
    if not rule.cleanup_title:
        return None, False
    cleanup_id = "scope-cleanup-" + rule.selector_id
    created = db.execute(
        """
        INSERT INTO tasks (id, project_id, title, source_type, source_ref, client_scope)
        SELECT ?, id, ?, ?, ?, client_scope FROM projects WHERE id = ?
        ON CONFLICT(id) DO NOTHING
        """,
        (cleanup_id, rule.cleanup_title, CLEANUP, rule.directive_id, rule.project_id),
    ).rowcount
    if not created:
        prior = db.execute(
            "SELECT project_id, source_type FROM tasks WHERE id = ?", (cleanup_id,)
        ).fetchone()
        if tuple(prior) != (rule.project_id, CLEANUP):
            raise InvalidTransition("cleanup task identity collision")
    return cleanup_id, bool(created)


def apply_tasks(db, rule, approval_id, now):
    tasks = db.execute(
        """
        SELECT t.*, g.options_json AS draft FROM tasks t
        LEFT JOIN decision_gates g ON g.task_id = t.id AND g.spec_version = t.spec_version
          AND g.gate_type = 'plan' AND g.status IN ('open', 'approved', 'awaiting_execution')
        WHERE t.project_id = ? AND t.state <> 'Done'
          AND coalesce(t.source_type, '') NOT IN (?, ?)
        ORDER BY t.id
        """,
        (rule.project_id, AUTHORITY_SOURCE, CLEANUP),
    ).fetchall()
    updated, released, invalidated, braked = [], [], [], []
    deferred = set()
    for task in tasks:
        policy = json.loads(task["policy_override_json"])
        match = _matches(rule, task, policy)
        draft_match = _draft_matches(rule, task["draft"])
        if not (match or draft_match) or (
            rule.kind == "defer"
            and (not match or task["id"] not in rule.nonblocking_task_ids)
        ):
            continue
        state = _resume_state(task, policy, task["draft"])
        checkpoint = None
        if rule.kind == "deprecate" and match:
            state = TaskState.BLOCKED
            # The scheduler treats a truthy task spec_drift as permission to run again.
            policy.pop("spec_drift", None)
            policy["deprecated_scope"] = rule.directive_id
        elif rule.kind == "defer":
            released.extend(_defer(db, task))
            deferred.add(task["id"])
            state = TaskState.BACKLOG
            policy.pop("spec_drift", None)
            policy["deferred_scope"] = rule.directive_id
        elif rule.kind == "invariant":
            checkpoint = rule.criterion()
            # An invariant may strengthen a parked task without un-parking it.
        detail = _revise(
            db, task, rule, approval_id, now, state, policy, checkpoint=checkpoint
        )
        updated.append(detail)
        if task["draft"]:
            invalidated.append(task["id"])
        if rule.kind == "deprecate":
            braked.extend(
                {"run_id": run_id, "task_id": task["id"], "reason": "spec_drift"}
                for run_id in detail["fenced_run_ids"]
            )
    if rule.kind == "defer" and deferred != set(rule.nonblocking_task_ids):
        raise InvalidTransition(
            "explicit details must be matching, unfinished tasks of this project"
        )
    cleanup_id, created = _cleanup(db, rule)
    return {
        "updated_tasks": updated,
        "invalidated_drafts": invalidated,
        "braked_runs": braked,
        "released_human_dependencies": released,
        "cleanup_task_id": cleanup_id,
        "cleanup_task_created": created,
    }


class ScopeBroadcast:
    def __init__(self, ledger: Ledger, store: BotStore, project: dict):
        self.ledger = ledger
        self.store = store
        self.project = project

    def _lock(self):
        return self.store.locked(
            self.project["slug"], client_scope=self.project["client_scope"]
        )

    def _check_bot(self, bot):
        if any(
            getattr(bot.project, name) != self.project[name]
            for name in ("id", "slug", "client_scope", "repo_path")
        ):
            raise PermissionError("Project Bot is outside this ledger project")

    def _read(self, db, directive_id):
        row = db.execute(
            "SELECT report_json FROM audit_reports WHERE id = ? AND project_id = ? "
            "AND json_extract(report_json, '$.kind') = ?",
            (directive_id, self.project["id"], REPORT_KIND),
        ).fetchone()
        return json.loads(row["report_json"]) if row else None

    def _save(self, db, record, *, now=None):
        self.store.scanner.json_bytes(record)
        report = record["report"]
        if now is not None:
            db.execute(
                "INSERT INTO audit_reports (id, project_id, report_date, report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    report["directive_id"],
                    report["project_id"],
                    now[:10],
                    _json(record),
                    now,
                ),
            )
        else:
            db.execute(
                "UPDATE audit_reports SET report_json = ? WHERE id = ? AND project_id = ?",
                (_json(record), report["directive_id"], report["project_id"]),
            )

    def report(self, directive_id):
        with closing(self.ledger._connect()) as db:
            record = self._read(db, directive_id)
        if record is None:
            raise KeyError("no scope broadcast for this project")
        return record["report"]

    def _publish(self, bot, record):
        report = record["report"]
        intent = record.get("assets")
        if intent is None:
            return report
        commit = publish_assets(
            bot,
            self.store.scanner,
            report["prior_memory_commit"],
            report["directive_id"],
            intent,
        )
        with self.ledger._write() as db:
            report["memory_commit"] = commit
            report["status"] = "published"
            del record["assets"]
            self._save(db, record)
        return report

    def recover(self):
        with self._lock() as bot:
            self._check_bot(bot)
            with closing(self.ledger._connect()) as db:
                pending = [r for r in records(db, self.project["id"]) if "assets" in r]
            return [self._publish(bot, record) for record in pending]

    def apply(
        self,
        rule: ScopeDirective,
        gate_id: str,
        approval_id: str,
        base: str,
        *,
        expected_version: int,
    ):
        if rule.project_id != self.project["id"]:
            raise ApprovalDenied("directive belongs to another project")
        with self._lock() as bot:
            self._check_bot(bot)
            with self.ledger._write() as db:
                prior = self._read(db, rule.directive_id)
                if prior is not None:
                    if prior["report"]["approval_id"] != approval_id:
                        raise ApprovalDenied(
                            "scope retry requires its original approval"
                        )
                    if prior["report"]["prior_memory_commit"] != base:
                        raise ApprovalDenied(
                            "scope retry requires its original memory base"
                        )
                else:
                    prior = self._apply(
                        db, bot, rule, gate_id, approval_id, base, expected_version
                    )
            return self._publish(bot, prior)

    def _apply(self, db, bot, rule, gate_id, approval_id, base, expected_version):
        task = _task(db, authority_id(rule.project_id))
        _check_version(task, expected_version)
        grant = scope_grant(rule, task, base)
        gate = _matching_gate(db, gate_id, task, grant)
        if gate["gate_type"] != "decision":
            raise ApprovalDenied("scope approval requires a decision gate")
        approval = db.execute(
            """
            SELECT * FROM approvals WHERE id = ? AND gate_id = ? AND project_id = ?
              AND task_id = ? AND spec_version = ? AND action_kind = ?
            """,
            (
                approval_id,
                gate["id"],
                rule.project_id,
                task.id,
                task.spec_version,
                grant.action_kind,
            ),
        ).fetchone()
        if approval is None or _stored_scope(approval) != _stored_scope(gate):
            raise ApprovalDenied("approval does not authorize this directive")
        now = _timestamp(self.ledger._clock())
        if (
            approval["consumed_at"]
            or not approval["created_at"] <= now < approval["expires_at"]
        ):
            raise ApprovalDenied("scope approval is expired or already used")
        prior = records(db, rule.project_id)
        if any("assets" in record for record in prior):
            raise InvalidTransition("publish the existing scope write intent first")
        if db.execute(
            "SELECT 1 FROM evolution_proposals WHERE project_id = ? "
            "AND status IN ('applying', 'reverting')",
            (rule.project_id,),
        ).fetchone():
            raise InvalidTransition(
                "recover the project's existing memory evolution first"
            )
        if asset_head(bot) != base:
            raise ApprovalDenied("Project Bot memory moved since scope approval")
        edits, archives = prepare_assets(
            bot, self.store.scanner, base, (*effective(prior), rule)
        )
        changes = apply_tasks(db, rule, approval_id, now)
        db.execute(
            "UPDATE approvals SET consumed_at = ? WHERE id = ?", (now, approval_id)
        )
        _set_state(db, task, TaskState(gate["target_resume_state"]))
        db.execute(
            "UPDATE decision_gates SET status = 'resolved', resolved_approval_id = ? WHERE id = ?",
            (approval_id, gate["id"]),
        )
        report = {
            **changes,
            "project_id": rule.project_id,
            "directive_id": rule.directive_id,
            "directive_kind": rule.kind,
            "keywords": list(rule.keywords),
            "scope_tags": list(rule.scope_tags),
            "effective_reason": rule.effective_reason,
            "approval_id": approval_id,
            "gate_id": gate_id,
            "approver_id": approval["approver_id"],
            "prior_memory_commit": base,
            "memory_commit": None,
            "status": "pending_memory_publication",
            "updated_memory_count": len(edits),
            "archived_memory_count": archives,
            "updated_memory_paths": sorted(edits),
        }
        record = {
            "kind": REPORT_KIND,
            "directive": rule.model_dump(mode="json"),
            "report": report,
            "assets": edits,
        }
        self._save(db, record, now=now)
        return record

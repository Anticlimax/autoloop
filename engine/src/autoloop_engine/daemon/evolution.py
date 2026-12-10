"""Record project friction and settle explicitly reviewed asset changes."""

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from ..bots.storage import BotStore
from ..db.ledger import _set_state, _task, _timestamp
from ..memory import FrictionKind, MemoryService
from ..memory.decision import rule_decision, rule_source_tasks
from ..memory.policy import Layer, ProtectedPolicyError
from ..memory.reflection import (
    REFLECTION_VERSION,
    CrossTaskBatch,
    batches,
    change_for,
    cross_task_already_recorded,
    reflection_sources_available,
)
from ..memory.reflection_model import (
    ReflectionDraft,
    draft_reflection,
    record_reflection_outcome,
    reflection_error,
)
from ..memory.signals import record_friction
from ..models import GateType, TaskState
from .inbox import DecisionInbox

_REFLECTION_WORKERS = 2
_REFLECTION_POOL = ThreadPoolExecutor(max_workers=_REFLECTION_WORKERS)
_REFLECTIONS = {}
_LOG = logging.getLogger(__name__)


def memory_service(ledger, state, project):
    return MemoryService(
        ledger,
        BotStore(state / "bots"),
        project["slug"],
        client_scope=project["client_scope"],
    )


def _finish_reflection(ledger, project, service, batch, draft):
    cross_task = isinstance(batch, CrossTaskBatch)
    signal_ids = batch.signal_ids if cross_task else batch
    review = draft.review or {}
    should_propose = review.get("should_propose", False)
    if not review:
        decision = "error"
    elif draft.reason:
        decision = "fallback"
    else:
        decision = "proposed" if should_propose else "skipped"
    reason = "。".join(filter(None, (draft.reason, review.get("root_cause"))))
    outcome = {
        "decision": decision,
        "kind": review.get("kind", "memory") if review else None,
        "title": review.get("skill_title") or review.get("title"),
        "reason": reason,
        "model": draft.model,
        "elapsed_ms": draft.elapsed_ms,
        "recorded_at": _timestamp(ledger._clock()),
    }
    if draft.error:
        outcome["error"] = draft.error
    if cross_task:
        outcome.update(batch_mode="cross_task", batch_fingerprint=batch.fingerprint, task_count=batch.task_count)

    proposal = None
    if should_propose:
        try:
            proposal = service.propose_reflection(signal_ids, change_for(signal_ids), review, outcome=outcome)
        except ProtectedPolicyError as exc:
            if review.get("kind") == "guidance":
                outcome.update(decision="skipped", reason="项目规则保护阻止生成复盘提案。")
            else:
                outcome.update(decision="error", reason="保存复盘提案失败。", error=reflection_error(exc))
        except Exception as exc:
            outcome.update(decision="error", reason="保存复盘提案失败。", error=reflection_error(exc))
        else:
            if proposal is None or proposal.layer != Layer.PROJECT_MEMORY:
                return
            try:
                service.write_reflection(proposal.id)
            except Exception as exc:
                outcome.update(
                    decision="error", kind="memory", title=proposal.patch["reflection"]["title"],
                    reason="提案已保存，写入项目记忆失败，等待重试。",
                    error=reflection_error(exc),
                )
            else:
                return

    with ledger._write() as db:
        if cross_task and proposal is None and (
            not reflection_sources_available(db, signal_ids, cross_task=True)
            or cross_task_already_recorded(db, project["id"], service.client_scope, batch.fingerprint, ledger._clock())
        ):
            return
        record_reflection_outcome(
            db, project["id"], signal_ids, outcome, service.store.scanner, replace=proposal is not None,
        )
    if outcome["decision"] == "error":
        _LOG.warning("项目 %s 自动复盘：%s (%s)", project["slug"], outcome["reason"], outcome.get("error"))


def reflect(ledger, state, project):
    """Publish finished reflections and schedule at most one model call per project."""
    project_key = (ledger.path, project["id"])
    service = memory_service(ledger, state, project)
    inflight = _REFLECTIONS.get(project_key)
    if inflight:
        batch, future = inflight
        if not future.done():
            return False
        try:
            draft = future.result()
        except Exception as exc:
            draft = ReflectionDraft(None, None, 0, "读取后台复盘结果失败。", reflection_error(exc))
        _finish_reflection(ledger, project, service, batch, draft)
        del _REFLECTIONS[project_key]
        return True

    with closing(ledger._connect()) as db:
        pending = [row[0] for row in db.execute(
            """SELECT p.id FROM evolution_proposals p WHERE p.project_id=? AND p.status!='dismissed' AND EXISTS (
                   SELECT 1 FROM reflection_sources r JOIN friction_signals f ON f.id=r.signal_id
                   WHERE r.proposal_id=p.id AND r.memory_written=0 AND (
                       f.kind!='task_closeout' OR json_extract(p.diff_json, '$.change.version')=?
                   )
               ) ORDER BY p.created_at, p.rowid LIMIT 4""",
            (project["id"], REFLECTION_VERSION),
        )]
        ready = next(batches(db, project["id"], project["client_scope"], now=ledger._clock()), None) if (
            len(_REFLECTIONS) < _REFLECTION_WORKERS and not pending
        ) else None
    for proposal_id in pending:
        service.write_reflection(proposal_id)
    if ready is not None:
        _REFLECTIONS[project_key] = (ready, _REFLECTION_POOL.submit(
            draft_reflection, service, state, project, ready,
        ))
    return bool(pending or ready)


def record_nightly_friction(ledger, project, since):
    """Record slow checks for diagnosis without asking the owner to change policy."""
    with ledger._write() as db:
        # Preserve the existing slow-test signal and use a deterministic source for retries.
        rows = db.execute(
            """SELECT t.id, t.spec_version, max(json_extract(r.summary_json,
                       '$.verification.elapsed_seconds')) AS seconds
               FROM tasks t JOIN runs r ON r.task_id = t.id AND r.spec_version = t.spec_version
               WHERE t.project_id = ? AND t.client_scope = ? AND t.state = 'Done' AND r.role = 'verifier'
                 AND r.is_drill = 0 AND r.ended_at >= ?
                 AND json_extract(r.summary_json, '$.verification.elapsed_seconds') > 30
               GROUP BY t.id, t.spec_version ORDER BY seconds DESC LIMIT 3""",
            (project["id"], project["client_scope"], _timestamp(since)),
        ).fetchall()
        for row in rows if len(rows) >= 2 else ():
            record_friction(
                db,
                task_id=row["id"],
                spec_version=row["spec_version"],
                kind=FrictionKind.SLOW_TEST,
                source="slow-verification",
                details={"elapsed_seconds": row["seconds"]},
                created_at=_timestamp(ledger._clock()),
            )


def open_review(ledger, service, project, proposal_id, owner, operation="adopt"):
    label = "忘却" if operation == "rollback" else "采纳"
    task_id = gate_id = f"memory-{proposal_id}" + (
        "-rollback" if operation == "rollback" else ""
    )
    proposal, _ = service.get(proposal_id)
    headline = f"是否{label}项目记忆改动"
    reason = "根据项目记录生成了可复核的改动。"
    fields = {
        "business_context": "这项决定会改变项目之后的任务上下文。",
        "why_you_now": "由你确认项目资产改动。",
        "options_and_default": {"A": label, "B": "跳过", "default": "B"},
    }
    if proposal.layer == Layer.PROJECT_GUIDANCE:
        with closing(ledger._connect()) as db:
            sources = rule_source_tasks(db, project["id"], project["client_scope"], proposal.patch)
        fields = rule_decision(proposal.patch, sources, operation)
        headline = fields.pop("title")
        reason = fields["why_you_now"]
    with ledger._write() as db:
        db.execute(
            """INSERT INTO tasks (id, project_id, client_scope, title, state, source_type)
               VALUES (?, ?, ?, ?, 'InProgress', 'memory_review')
               ON CONFLICT(id) DO NOTHING""",
            (task_id, project["id"], project["client_scope"], headline),
        )
    task = ledger.get_task(task_id)
    for previous, next_state in (
        (TaskState.INBOX, TaskState.READY),
        (TaskState.READY, TaskState.IN_PROGRESS),
    ):
        if task.state == previous:
            task = ledger.transition_task(
                task.id, next_state, expected_version=task.version
            )
    if task.state == TaskState.IN_PROGRESS:
        with closing(ledger._connect()) as db:
            existing = db.execute(
                "SELECT 1 FROM decision_gates WHERE id = ?", (gate_id,)
            ).fetchone()
        if not existing:
            scope = service.approval_scope(proposal_id, task, owner, operation)
            DecisionInbox(ledger).open(
                gate_id,
                GateType.DECISION,
                scope,
                expected_version=task.version,
                headline=headline,
                reason="恢复到本条改动采纳前的项目资产。"
                if operation == "rollback"
                else reason,
                resume=f"按确认的 Diff {label}这条项目规则或记忆。",
                **fields,
            )
    return task_id, gate_id


def settle(ledger, service, proposal_id, gate_id):
    with closing(ledger._connect()) as db:
        gate = db.execute(
            "SELECT * FROM decision_gates WHERE id = ?", (gate_id,)
        ).fetchone()
    if gate is None or gate["status"] not in {"approved", "resolved"}:
        return None
    task = ledger.get_task(gate["task_id"])
    operation = json.loads(gate["scope_json"])["operation"]
    approval_id = gate["resolved_approval_id"]
    if gate["status"] == "approved":
        scope = service.approval_scope(
            proposal_id, task, gate["approver_id"], operation
        )
        with closing(ledger._connect()) as db:
            approval_id = db.execute(
                "SELECT id FROM approvals WHERE gate_id = ? AND idempotency_key = ?",
                (gate_id, gate["decision_key"]),
            ).fetchone()[0]
        ledger.consume_approval(
            gate_id,
            scope,
            idempotency_key=gate["decision_key"],
            expected_version=task.version,
        )
    apply = service.rollback if operation == "rollback" else service.adopt
    commit = apply(proposal_id, approval_id=approval_id)
    task = ledger.get_task(task.id)
    for previous, next_state in (
        (TaskState.IN_PROGRESS, TaskState.IN_REVIEW),
        (TaskState.IN_REVIEW, TaskState.MERGING),
        (TaskState.MERGING, TaskState.DONE),
    ):
        if task.state == previous:
            task = ledger.transition_task(
                task.id, next_state, expected_version=task.version
            )
    return commit


def settle_approved(ledger, state, project):
    with ledger._write() as db:
        declined = db.execute(
            """SELECT p.id, g.task_id FROM evolution_proposals p
               JOIN decision_gates g ON g.id = 'memory-' || p.id
               WHERE p.project_id = ? AND p.status = 'pending' AND g.status = 'rejected'""",
            (project["id"],),
        ).fetchall()
        for row in declined:
            db.execute(
                "UPDATE evolution_proposals SET status = 'dismissed' WHERE id = ?",
                (row["id"],),
            )
            _set_state(db, _task(db, row["task_id"]), TaskState.BLOCKED)
        rows = db.execute(
            """SELECT p.id, g.id AS gate FROM evolution_proposals p
               JOIN decision_gates g ON g.id IN ('memory-' || p.id, 'memory-' || p.id || '-rollback')
               JOIN tasks t ON t.id = g.task_id
               WHERE p.project_id = ? AND p.status != 'dismissed'
                 AND g.status IN ('approved','resolved') AND t.state != 'Done'""",
            (project["id"],),
        ).fetchall()
    if rows:
        service = memory_service(ledger, state, project)
        for row in rows:
            settle(ledger, service, row["id"], row["gate"])

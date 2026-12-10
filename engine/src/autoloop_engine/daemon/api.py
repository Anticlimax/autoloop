"""Project-bound command service shared by the local CLI and MCP."""

import json
import re
from contextlib import closing
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from ..bots.storage import BotStore
from ..db.ledger import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    _check_version,
    _json,
    _set_state,
    _stored_scope,
    _task,
    _timestamp,
)
from ..governance.broadcast import (
    TARGET,
    ScopeBroadcast,
    authority_id,
    scope_grant,
)
from ..governance.rules import AUTHORITY_SOURCE, ScopeDirective
from ..inbox.anti_noise import remove_metadata
from ..memory.scope_assets import asset_head
from ..merge.worktree import WorktreeManager
from ..models import ActionKind, ApprovalScope, GateType, TaskState
from ..planner.recon import inspect_repository
from ..planner.replan import Planner, _digest
from ..planner.scope import check_plan_scope
from ..planner.validator import Plan, validate_plan
from ..sandbox.scanner import PlaintextSecretError, SecretScanner
from .inbox import DecisionInbox, exact_version

_SECRET_FIELD = re.compile(
    r"password|passphrase|secret|credential|api.?key|token|private.?key|authorization",
    re.IGNORECASE,
)

_SECRET_ASSIGNMENT = re.compile(
    r"(?:password|passphrase|api[_ -]?key|access[_ -]?token|client[_ -]?secret|密码|口令|令牌)"
    r"\s*(?:=|[:：]|是)\s*\S",
    re.IGNORECASE,
)


def scan_input(value: object) -> None:
    SecretScanner().json_bytes(value)
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            if any(_SECRET_FIELD.search(key) for key in item):
                raise PlaintextSecretError(
                    "credential fields require local secure input"
                )
            pending.extend(item.values())
        elif isinstance(item, (tuple, list)):
            pending.extend(item)
        elif isinstance(item, str) and _SECRET_ASSIGNMENT.search(item):
            raise PlaintextSecretError(
                "credential disclosures require local secure input"
            )


class Commands:
    def __init__(self, ledger: Ledger, project_id: str, *, approver: str | None = None):
        self.ledger = ledger
        self.project_id = project_id
        self.approver = approver
        self.inbox = DecisionInbox(ledger)

    def add(self, title: str) -> dict:
        scan_input(title)
        title = title.strip()
        if not title:
            raise ValueError("a title is required")
        task = self.ledger.create_task(uuid4().hex, self.project_id, title)
        return {**asdict(task), "title": title}

    def _project(self) -> dict:
        with closing(self.ledger._connect()) as db:
            row = db.execute(
                "SELECT * FROM projects WHERE id = ?", (self.project_id,)
            ).fetchone()
        if row is None:
            raise KeyError("project is not registered")
        return dict(row)

    def _task(self, task_id: str):
        task = self.ledger.get_task(task_id)
        if task.project_id != self.project_id:
            raise KeyError("task does not belong to this project")
        return task

    def tasks(self, task_id: str | None = None) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT id, title, project_id, state, priority, spec_version, version,
                       parent_task_id, acceptance_criteria_json, write_scope_json
                FROM tasks WHERE project_id = ?
                  AND (id = ? OR (? IS NULL AND source_type IS NOT ?))
                ORDER BY priority, rowid
            """,
                    (self.project_id, task_id, task_id, AUTHORITY_SOURCE),
                )
            ]

    def runs(self, task_id: str | None = None) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            return [
                dict(row)
                for row in db.execute(
                    """
                SELECT r.id, r.task_id, r.role, r.spec_version, r.fencing_epoch,
                       r.dispatch_state, r.observation_status, r.base_commit, r.head_commit,
                       r.requested_provider, r.requested_model, r.requested_effort,
                       r.observed_provider, r.observed_model, r.observed_effort, r.ended_at
                FROM runs r JOIN tasks t ON t.id = r.task_id
                WHERE t.project_id = ? AND (? IS NULL OR t.id = ?) ORDER BY r.rowid
            """,
                    (self.project_id, task_id, task_id),
                )
            ]

    def gate(self, gate_id: str) -> dict:
        with closing(self.ledger._connect()) as db:
            row = db.execute(
                """
                SELECT g.*, t.project_id, t.spec_version AS current_spec
                FROM decision_gates g JOIN tasks t ON t.id = g.task_id
                WHERE g.id = ? AND t.project_id = ?
            """,
                (gate_id, self.project_id),
            ).fetchone()
        if row is None or row["current_spec"] != row["spec_version"]:
            raise ApprovalDenied("current gate not found in this project")
        return dict(row)

    def approve(
        self,
        gate_id: str,
        *,
        action_kind: str,
        target_env: str,
        exact_version_id: str,
        idempotency_key: str,
    ) -> dict:
        scan_input(
            [gate_id, action_kind, target_env, exact_version_id, idempotency_key]
        )
        if not self.approver:
            raise ApprovalDenied("the local host has not bound an approver")
        gate = self.gate(gate_id)
        if (
            self.approver != gate["approver_id"]
            or exact_version_id != exact_version(gate)
            or action_kind != gate["action_kind"]
            or target_env != gate["target_env"]
        ):
            raise ApprovalDenied(
                "approval does not match gate identity, action or exact version"
            )
        action = ActionKind(action_kind)
        if action == ActionKind.PROVIDE_CREDENTIAL:
            raise ApprovalDenied("use the independent secure credential entry")
        scope = ApprovalScope(
            self.approver,
            self.project_id,
            gate["task_id"],
            gate["spec_version"],
            action,
            target_env,
            gate["exact_commit_sha"],
            json.loads(gate["scope_json"]),
        )
        try:
            approval = self.ledger.record_approval(
                gate_id,
                scope,
                idempotency_key=idempotency_key,
                expires_at=self.ledger._clock() + timedelta(minutes=15),
            )
        except ApprovalDenied:
            with closing(self.ledger._connect()) as db:
                prior = db.execute(
                    "SELECT * FROM approvals WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
            if (
                prior is None
                or prior["gate_id"] != gate_id
                or prior["action_kind"] != action
                or _stored_scope(prior) != _stored_scope(gate)
            ):
                raise
            return {"approval_id": prior["id"], "replayed": True}
        return {"approval_id": approval, "replayed": False}

    def _scope_service(self) -> ScopeBroadcast:
        return ScopeBroadcast(
            self.ledger, BotStore(self.ledger.path.parent / "bots"), self._project()
        )

    def scope_prepare(self, payload: dict) -> dict:
        scan_input(payload)
        rule = ScopeDirective.model_validate_json(_json(payload))
        if rule.project_id != self.project_id or rule.approver_id != self.approver:
            raise ApprovalDenied(
                "directive differs from the local project or bound approver"
            )
        service = self._scope_service()
        with service._lock() as bot:
            service._check_bot(bot)
            base = asset_head(bot)
            task_id = authority_id(self.project_id)
            with self.ledger._write() as db:
                prior = service._read(db, rule.directive_id)
                if prior is not None:
                    return prior["report"]
                db.execute(
                    """
                    INSERT INTO tasks (id, project_id, client_scope, title, source_type, state)
                    SELECT ?, id, client_scope, 'Project scope approvals', ?, 'InProgress'
                    FROM projects WHERE id = ? ON CONFLICT(id) DO NOTHING
                    """,
                    (task_id, AUTHORITY_SOURCE, self.project_id),
                )
                task = _task(db, task_id)
                anchor = db.execute(
                    "SELECT source_type FROM tasks WHERE id = ?", (task_id,)
                ).fetchone()
                if (
                    task.project_id != self.project_id
                    or anchor["source_type"] != AUTHORITY_SOURCE
                ):
                    raise ApprovalDenied("scope approval task identity collision")
                scope = scope_grant(rule, task, base)
                gate = db.execute(
                    "SELECT * FROM decision_gates WHERE task_id = ? "
                    "AND status IN ('open', 'approved', 'awaiting_execution')",
                    (task.id,),
                ).fetchone()
                if gate is not None:
                    if (
                        gate["target_env"] != TARGET
                        or json.loads(gate["scope_json"]) != scope.scope_json
                        or gate["approver_id"] != self.approver
                        or gate["spec_version"] != task.spec_version
                    ):
                        raise ApprovalDenied(
                            "another scope directive already awaits approval"
                        )
                    now = _timestamp(self.ledger._clock())
                    current = db.execute(
                        "SELECT 1 FROM approvals WHERE gate_id = ? AND consumed_at IS NULL "
                        "AND created_at <= ? AND expires_at > ?",
                        (gate["id"], now, now),
                    ).fetchone()
                    if gate["exact_commit_sha"] == base and (
                        gate["status"] == "open" or current
                    ):
                        return self._scope_card(gate, rule, task.version)
                    db.execute(
                        "UPDATE decision_gates SET status = 'expired' WHERE id = ?",
                        (gate["id"],),
                    )
                    _set_state(db, task, TaskState.IN_PROGRESS)
                    task = _task(db, task_id)
            gate_id = f"{rule.directive_id}-{uuid4().hex}"
            change = {
                "deprecate": "废弃命中的项目路线并停止其在途执行",
                "defer": "延后指定的非阻塞细则并解除其对主干的汇总阻塞",
                "invariant": "将新的业务前提加入命中任务的验收检查",
            }[rule.kind]
            selectors = "、".join((*rule.keywords, *rule.scope_tags))
            waiting = self.inbox.open(
                gate_id,
                GateType.DECISION,
                scope,
                expected_version=task.version,
                headline="确认是否发布本项目的口径变更",
                reason=rule.effective_reason,
                resume="批准后，按当前项目的记忆版本应用这条指令。",
                options=[rule.model_dump(mode="json")],
                business_context=f"本次拟{change}（匹配范围：{selectors}）。",
                why_you_now=(
                    f"{rule.effective_reason} 本次决定会影响当前符合条件的任务和后续规划，"
                    "发布前需要确认该变更。"
                ),
                options_and_default={
                    "A": f"批准本次指令，{change}。",
                    "B": "暂缓批准，当前项目口径继续生效。",
                    "default": "B",
                },
            )
            return self._scope_card(self.gate(gate_id), rule, waiting.version)

    @staticmethod
    def _scope_card(gate, rule, task_version):
        _, decision = remove_metadata(json.loads(gate["options_json"]))
        return {
            "gate_id": gate["id"],
            "directive_id": rule.directive_id,
            "directive": rule.model_dump(mode="json"),
            "status": gate["status"],
            "action_kind": gate["action_kind"],
            "target_env": gate["target_env"],
            "exact_version": exact_version(gate),
            "expected_version": task_version,
            **{
                field: decision[field]
                for field in ("business_context", "why_you_now", "options_and_default")
                if field in decision
            },
        }

    def scope_apply(
        self, gate_id: str, approval_id: str, *, expected_version: int
    ) -> dict:
        scan_input([gate_id, approval_id])
        gate = self.gate(gate_id)
        if (
            gate["target_env"] != TARGET
            or gate["action_kind"] != ActionKind.APPROVE_DECISION
        ):
            raise ApprovalDenied("a project scope decision is required")
        options, _ = remove_metadata(json.loads(gate["options_json"]))
        if len(options) != 1:
            raise ApprovalDenied("a single project scope directive is required")
        (payload,) = options
        scan_input(payload)
        rule = ScopeDirective.model_validate_json(_json(payload))
        if (
            rule.approver_id != self.approver
            or rule.approver_id != gate["approver_id"]
            or json.loads(gate["scope_json"]) != {"directive_id": rule.directive_id}
        ):
            raise ApprovalDenied("scope approval differs from the authorized directive")
        return self._scope_service().apply(
            rule,
            gate_id,
            approval_id,
            gate["exact_commit_sha"],
            expected_version=expected_version,
        )

    def scope_report(self, directive_id: str) -> dict:
        scan_input(directive_id)
        return self._scope_service().report(directive_id)

    def scope_recover(self) -> list[dict]:
        return self._scope_service().recover()

    def plan(
        self,
        task_id: str,
        payload: dict,
        *,
        expected_version: int,
        approval_key: str | None = None,
    ) -> dict:
        scan_input([payload, approval_key])
        task = self._task(task_id)
        plan = Plan.model_validate_json(json.dumps(payload))
        project = self._project()
        with closing(self.ledger._connect()) as db:
            check_plan_scope(db, self.project_id, task_id, plan)
        manager = WorktreeManager(
            project["repo_path"], default_branch=project["default_branch"]
        )
        worktrees = self.ledger.path.parent / "planning"
        worktrees.mkdir(mode=0o700, exist_ok=True)
        tree = worktrees / uuid4().hex
        try:
            with manager.lock(), manager._hold_verified_base() as base:
                manager._add_detached(tree, base)
                return self._plan(task, plan, tree, expected_version, approval_key)
        finally:
            if tree.exists():
                manager.cleanup(tree, is_active=lambda _: False)

    def _plan(
        self,
        task,
        plan: Plan,
        repo: Path,
        expected_version: int,
        approval_key: str | None,
    ) -> dict:
        task_id = task.id
        planner = Planner(self.ledger, repo)
        if plan.tier == "L2":
            gate_id = f"plan-{task_id}-{task.spec_version}"
            recon = inspect_repository(
                self.ledger, self.project_id, repo, exclude_task_id=task_id
            )
            validate_plan(plan, recon).require_valid()
            payload = plan.model_dump(mode="json")
            digest = _digest(payload, recon.commit)
            options = [
                {"plan_draft": {"baseline_commit": recon.commit, "plan": payload}}
            ]
            try:
                gate = self.gate(gate_id)
            except ApprovalDenied:
                if not self.approver:
                    raise ApprovalDenied(
                        "L2 planning requires a host-bound approver"
                    ) from None
                if task.state in (TaskState.INBOX, TaskState.TODO, TaskState.READY):
                    with self.ledger._write() as db:
                        current = _task(db, task_id)
                        _check_version(current, expected_version)
                        has_plan = db.execute(
                            "SELECT json_extract(policy_override_json, '$.plan_digest') FROM tasks WHERE id = ?",
                            (task_id,),
                        ).fetchone()[0]
                        if has_plan is not None:
                            raise InvalidTransition(
                                "use a revision to change an installed plan"
                            )
                        _set_state(db, current, TaskState.IN_PROGRESS)
                        expected_version = _task(db, task_id).version
                self.inbox.open(
                    gate_id,
                    GateType.PLAN,
                    ApprovalScope(
                        self.approver,
                        self.project_id,
                        task_id,
                        task.spec_version,
                        ActionKind.APPROVE_PLAN,
                        "local",
                        None,
                        {"plan": digest},
                    ),
                    expected_version=expected_version,
                    headline="Approve the L2 decomposition",
                    reason="Architecture or task count requires review",
                    resume="Approve this exact plan and repository baseline",
                    options=options,
                )
                return {"gate_id": gate_id, "state": "WaitingHuman"}
            if json.loads(gate["scope_json"]) != {"plan": digest}:
                raise ApprovalDenied(
                    "plan or repository baseline differs from the exact gate"
                )
            # A gate opened before draft read-back can only be restored by
            # resubmitting the plan that matches its existing exact scope.
            if gate["options_json"] == "[]" and gate["status"] in ("open", "approved"):
                with self.ledger._write() as db:
                    db.execute(
                        """
                        UPDATE decision_gates SET options_json = ?
                        WHERE id = ? AND scope_json = ? AND options_json = '[]'
                          AND status IN ('open', 'approved')
                          AND EXISTS (SELECT 1 FROM tasks t WHERE t.id = task_id
                                      AND t.spec_version = decision_gates.spec_version)
                        """,
                        (_json(options), gate_id, gate["scope_json"]),
                    )
            if gate["status"] == "approved" and approval_key:
                scope = ApprovalScope(
                    gate["approver_id"],
                    self.project_id,
                    task_id,
                    task.spec_version,
                    ActionKind.APPROVE_PLAN,
                    "local",
                    None,
                    {"plan": digest},
                )
                resumed = self.ledger.consume_approval(
                    gate_id,
                    scope,
                    idempotency_key=approval_key,
                    expected_version=expected_version,
                )
                expected_version = resumed.version
            elif gate["status"] != "resolved":
                return {"gate_id": gate_id, "state": "WaitingHuman"}
        return {
            "children": planner.apply_plan(
                task_id, plan, expected_version=expected_version
            )
        }

    def audit(self) -> dict:
        runs = self.runs()
        findings = [
            {
                "run_id": row["id"],
                "task_id": row["task_id"],
                "severity": "P1",
                "reason": "dispatch recovery or startup evidence needs attention",
            }
            for row in runs
            if row["dispatch_state"] == "frozen_unreconciled"
            or row["observation_status"] == "mismatch"
        ]
        return {
            "project_id": self.project_id,
            "findings": findings,
            "run_count": len(runs),
        }

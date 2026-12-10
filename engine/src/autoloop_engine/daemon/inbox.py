"""Decision cards and durable, channel-specific delivery receipts."""

import hashlib
import json
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from ..db.ledger import ApprovalDenied, Ledger, VersionConflict, _timestamp
from ..inbox.anti_noise import (
    HUMAN_DECISIONS,
    WaitingState,
    blockers,
    dependency_versions,
    gate_waiting_state,
    inbox_metadata,
    remove_metadata,
)
from ..inbox.bundler import card_for, groups
from ..inbox.business import close_external_wait
from ..memory.decision import project_rule_proposal, rule_decision, rule_source_tasks
from ..models import ActionKind, ApprovalScope, GateType
from ..planner.replan import _digest
from ..sandbox.scanner import PlaintextSecretError, SecretScanner

SHANGHAI = ZoneInfo("Asia/Shanghai")
COOLDOWN = timedelta(minutes=120)


def _artifact_version(gate) -> str | None:
    if gate["gate_type"] in HUMAN_DECISIONS:
        version = json.loads(gate["scope_json"]).get("artifact_version")
        if isinstance(version, str) and version:
            return version
    return None


def exact_version(gate) -> str:
    revision = f"spec:{gate['spec_version']}"
    sha = gate["exact_commit_sha"]
    digest = (
        json.loads(gate["scope_json"]).get("plan")
        if gate["gate_type"] == GateType.PLAN
        else None
    )
    if digest:
        revision += f"#{digest}"
    if sha:
        revision += f"@{sha}"
    artifact = _artifact_version(gate)
    return f"{revision}#artifact={artifact}" if artifact else revision


class DecisionInbox:
    def __init__(self, ledger: Ledger):
        self.ledger = ledger
        self.scanner = SecretScanner()

    def decide(
        self,
        gate_id: str,
        *,
        host_approver: str | None,
        approver_id: str,
        option: str,
        note: str,
        device: str,
        key: str,
    ) -> tuple[str, bool]:
        if not host_approver or host_approver != approver_id:
            raise ApprovalDenied("the local host has not bound this approver")
        with closing(self.ledger._connect()) as db:
            gate = db.execute(
                """
                SELECT g.*, t.project_id FROM decision_gates g
                JOIN tasks t ON t.id = g.task_id WHERE g.id = ?
                """,
                (gate_id,),
            ).fetchone()
        if gate is None:
            raise KeyError(gate_id)
        if gate["approver_id"] != host_approver:
            raise ApprovalDenied("the gate belongs to a different approver")
        scope = ApprovalScope(
            host_approver,
            gate["project_id"],
            gate["task_id"],
            gate["spec_version"],
            ActionKind(gate["action_kind"]),
            gate["target_env"],
            gate["exact_commit_sha"],
            json.loads(gate["scope_json"]),
        )
        if "business_choice" in scope.scope_json:
            return self._answer_business(gate_id, host_approver, option, note, device, key)
        return self.ledger.record_decision(
            gate_id,
            scope,
            option=option,
            note=note,
            device=device,
            key=key,
            expires_at=self.ledger._clock() + timedelta(minutes=15),
        )

    def _answer_business(self, gate_id, approver, value, note, device, key):
        self.scanner.json_bytes([value, note, device, key])
        with self.ledger._write() as db:
            gate = db.execute("SELECT * FROM decision_gates WHERE id=?", (gate_id,)).fetchone()
            row = db.execute("SELECT * FROM tasks WHERE id=?", (gate["task_id"],)).fetchone()
            if gate["spec_version"] != row["spec_version"] or row["state"] == "Cancelled":
                raise VersionConflict(row["id"])
            source = json.loads(gate["scope_json"])["business_choice"]
            policy = json.loads(row["policy_override_json"])
            reply = next((option for option in json.loads(gate["options_json"])
                          if option["value"] == value), None)
            if reply is None or not device or not key:
                raise ApprovalDenied("invalid business choice")
            if gate["status"] == "resolved" and json.loads(gate["decision_note"])["value"] == value:
                return "resolved", True
            if gate["status"] != "open" or row["state"] != "WaitingHuman":
                raise ApprovalDenied("this business question is no longer open")
            self.ledger._check_reply_key(db, key)
            now = _timestamp(self.ledger._clock())
            answer = {**reply, "source": source, "gate": gate_id,
                      "note": note, "operator": approver, "recorded_at": now}
            if "step" in source:
                if (policy.get("lane") != "external_wait" or policy.get("automation_hold")
                        or dependency_versions(blockers(db, row["id"], row["project_id"])) is None):
                    raise ApprovalDenied("this business question is no longer waiting")
                close_external_wait(db, row, policy, approver, reply["label"], now, business_choice=answer)
            else:
                job = policy.get("workspace_run", {})
                if (job.get("business_gate") != gate_id or job.get("status") != "waiting"
                        or policy.get("automation_hold")):
                    raise ApprovalDenied("this run is no longer waiting for the choice")
                job["business_answer"] = answer
                db.execute("UPDATE tasks SET policy_override_json=?, updated_at=? WHERE id=?",
                           (json.dumps(policy), now, row["id"]))
            db.execute("""UPDATE decision_gates SET status='resolved', decision_key=?, decision_note=?,
                          decision_device=?, decided_at=? WHERE id=?""",
                       (key, json.dumps(answer, ensure_ascii=False), device, now, gate_id))
            return "resolved", False

    def open(
        self,
        gate_id: str,
        gate_type: GateType,
        scope: ApprovalScope,
        *,
        expected_version: int,
        headline: str,
        reason: str,
        resume: str,
        options: list | None = None,
        business_context: str | None = None,
        why_you_now: str | None = None,
        options_and_default: dict[str, str] | None = None,
        why_not_automated: str | None = None,
    ):
        if (
            not 1 <= len(headline) <= 60
            or headline.strip() != headline
            or any(not char.isprintable() for char in headline)
        ):
            raise ValueError("请用一行 1–60 字写清本人要做什么")
        self.scanner.json_bytes([headline, reason, resume, options, scope.scope_json])
        return self.ledger.open_gate(
            gate_id,
            gate_type,
            scope,
            expected_version=expected_version,
            action_headline=headline,
            reason=reason,
            resume_condition=resume,
            options=options,
            business_context=business_context,
            why_you_now=why_you_now,
            options_and_default=options_and_default,
            why_not_automated=why_not_automated,
        )

    def cards(self, project_id: str, *, approver: str | None = None) -> list[dict]:
        with closing(self.ledger._connect()) as db:
            db.execute("BEGIN")
            entries = self._entries(db, project_id, approver=approver)
            deferred = db.execute(
                """
                SELECT id AS task_id, project_id, title, priority, state AS status
                FROM tasks
                WHERE project_id = ? AND state <> 'Done'
                  AND json_type(policy_override_json, '$.inbox.upstream_wait') = 'array'
                  AND json_extract(policy_override_json, '$.inbox.tracking_only') IS NOT 1
                ORDER BY priority, rowid
                """,
                (project_id,),
            ).fetchall()
        entries.sort(
            key=lambda entry: entry["card"]["waiting_state"] != WaitingState.HUMAN
        )
        current = {entry["card"]["task_id"] for entry in entries}
        return [card_for(members) for members in groups(entries)] + [
            {**dict(row), "waiting_state": WaitingState.UPSTREAM}
            for row in deferred
            if row["task_id"] not in current
        ]

    def _entries(self, db, project_id, *, approver=None, show_expired=False):
        rows = db.execute(
            """
            SELECT g.*, t.project_id, t.client_scope, t.title, t.priority, t.parent_task_id,
                   t.policy_override_json
            FROM decision_gates g JOIN tasks t ON t.id = g.task_id
            WHERE t.project_id = ? AND t.state = 'WaitingHuman'
              AND g.spec_version = t.spec_version
              AND g.status IN ('open', 'approved', 'awaiting_execution')
            ORDER BY t.priority, g.rowid
            """,
            (project_id,),
        ).fetchall()
        entries = []
        now = _timestamp(self.ledger._clock()) if show_expired else None
        for row in rows:
            task_metadata = inbox_metadata(json.loads(row["policy_override_json"]))
            if task_metadata.get("tracking_only") is True:
                continue
            human_decision = row["gate_type"] in HUMAN_DECISIONS
            options = json.loads(row["options_json"])
            options, metadata = (
                remove_metadata(options) if human_decision else (options, {})
            )
            scope = json.loads(row["scope_json"])
            business = scope.get("business_choice")
            if business:
                if json.loads(row["policy_override_json"]).get("automation_hold"):
                    continue
                upstream = dependency_versions(blockers(db, row["task_id"], project_id)) if "step" in business else {}
                state = WaitingState.UPSTREAM if upstream is None else WaitingState.HUMAN
            else:
                state = gate_waiting_state(db, row, project_id, metadata)
            if (
                now is not None
                and state == WaitingState.EXECUTION
                and row["status"] == "approved"
                and self.ledger._can_confirm(db, row, now)
            ):
                state = WaitingState.HUMAN
            artifact = _artifact_version(row)
            if artifact is not None:
                try:
                    self.scanner.json_bytes(artifact)
                except PlaintextSecretError:
                    # Older ledger entries may have been stored without scanning it.
                    continue
            draft = None
            if row["gate_type"] == GateType.PLAN:
                private = [
                    value["plan_draft"]
                    for value in options
                    if isinstance(value, dict) and "plan_draft" in value
                ]
                options = [
                    value
                    for value in options
                    if not isinstance(value, dict) or "plan_draft" not in value
                ]
                if approver and approver == row["approver_id"] and len(private) == 1:
                    candidate = private[0]
                    if (
                        isinstance(candidate, dict)
                        and set(candidate) == {"plan", "baseline_commit"}
                        and json.loads(row["scope_json"])
                        == {
                            "plan": _digest(
                                candidate["plan"], candidate["baseline_commit"]
                            )
                        }
                    ):
                        draft = candidate
            card = {
                "gate_id": row["id"],
                "task_id": row["task_id"],
                "title": row["title"],
                "project_id": row["project_id"],
                "status": row["status"],
                "waiting_state": state,
                "gate_type": row["gate_type"],
                "action": row["action_headline"],
                "reason": row["reason"],
                "resume_condition": row["resume_condition"],
                "options": options,
                "priority": row["priority"],
                "action_kind": row["action_kind"],
                "target_env": row["target_env"],
                "exact_version": exact_version(row),
            }
            if business:
                card.update(business_choice=True, business_context=row["resume_condition"],
                            why_you_now=row["reason"], recommended=scope["recommended"])
            if draft is not None:
                card["plan_draft"] = draft
            if artifact is not None:
                card["artifact_version"] = artifact
            if human_decision and not business:
                card.update(
                    business_context=metadata.get("business_context") or row["title"],
                    why_you_now=metadata.get("why_you_now") or row["reason"],
                    options_and_default=metadata.get("options_and_default")
                    or {
                        "A": row["action_headline"],
                        "B": "暂缓并核对当前交接。",
                        "default": "B",
                    },
                )
                if "why_not_automated" in metadata:
                    card["why_not_automated"] = metadata["why_not_automated"]
                if row["action_kind"] == ActionKind.APPROVE_EVOLUTION_PATCH:
                    scope = json.loads(row["scope_json"])
                    patch = project_rule_proposal(
                        db, project_id, row["client_scope"], scope.get("proposal_id")
                    )
                    if patch:
                        sources = rule_source_tasks(db, project_id, row["client_scope"], patch)
                        card.update(rule_decision(patch, sources, scope.get("operation")))
                        card["project_rule_review"] = True
            topics = task_metadata.get("business_topics", [])
            entries.append(
                {
                    "card": card,
                    "parent": row["parent_task_id"],
                    "topics": {topic for topic in topics if isinstance(topic, str)}
                    if isinstance(topics, list)
                    else set(),
                    "approver": row["approver_id"],
                }
            )
        return entries

    @staticmethod
    def _prefix(card: dict) -> str:
        version = card["exact_version"]
        if "artifact_version" in card:
            # The immutable gate ID already identifies this receipt's artifact.
            # Preserve receipt and confirmation keys issued before it was displayed.
            version = version.removesuffix(f"#artifact={card['artifact_version']}")
        target = [
            card["project_id"],
            card["task_id"],
            card.get("gate_id"),
            version,
            card.get("completion_id"),
        ]
        return hashlib.sha256(json.dumps(target).encode()).hexdigest() + ":"

    def deliver(
        self,
        project_id: str,
        channel: str,
        send: Callable[[tuple[dict, ...]], dict[str, str]],
        *,
        half_hour_batches: bool = False,
    ) -> list[str]:
        """Submit one batch. An unknown receipt fences retries until read-back."""
        now = self.ledger._clock()
        quiet = now.astimezone(SHANGHAI).hour in (23, *range(9))
        with self.ledger._write() as db:
            if half_hour_batches:
                window = now.replace(
                    minute=now.minute // 30 * 30, second=0, microsecond=0
                )
                if db.execute(
                    """
                    SELECT 1 FROM delivery_receipts WHERE project_id = ? AND channel = ?
                    AND created_at >= ? LIMIT 1
                """,
                    (project_id, channel, _timestamp(window)),
                ).fetchone():
                    return []
            entries = [
                entry
                for entry in self._entries(db, project_id)
                if entry["card"]["waiting_state"] == WaitingState.HUMAN
            ]
            entries.extend(
                {
                    "card": {
                        "project_id": project_id,
                        "task_id": row["task_id"],
                        "exact_version": f"spec:{row['spec_version']}",
                        "completion_id": row["id"],
                        "action": "查看本地交付结果",
                        "title": row["title"],
                        "priority": row["priority"],
                    },
                }
                for row in db.execute(
                    """
                    SELECT e.id, e.task_id, e.spec_version, t.title, t.priority
                    FROM evidences e JOIN tasks t ON t.id = e.task_id
                    WHERE t.project_id = ? AND t.state = 'Done' AND e.passed = 1
                      AND e.kind IN ('refinery', 'parent_verification', 'registered_validation') AND e.spec_version = t.spec_version
                      AND json_extract(t.policy_override_json, '$.inbox.tracking_only') IS NOT 1
                    ORDER BY e.rowid
                """,
                    (project_id,),
                )
            )
            eligible = []
            for entry in entries:
                card = entry["card"]
                prefix = self._prefix(card)
                prior = db.execute(
                    """
                    SELECT * FROM delivery_receipts
                    WHERE channel = ? AND idempotency_key LIKE ?
                    ORDER BY rowid DESC LIMIT 1
                """,
                    (channel, prefix + "%"),
                ).fetchone()
                if prior and (
                    prior["status"] != "delivered"
                    or "completion_id" in card
                    or quiet
                    or now - datetime.fromisoformat(prior["created_at"]) < COOLDOWN
                ):
                    continue
                if quiet and prior is None and card["priority"] != 1:
                    continue
                eligible.append(entry)
            batch = []
            for members in groups(eligible):
                # Every member retains its own cooldown and unknown-receipt fence.
                # One send attempt shares a token so the anchor's read-back confirms all.
                token = uuid4().hex
                card = {
                    **card_for(members),
                    "delivery_id": self._prefix(members[0]) + token,
                }
                payload = self.scanner.json_bytes(card).decode("utf-8")
                db.executemany(
                    """
                    INSERT INTO delivery_receipts
                    (id, project_id, task_id, channel, idempotency_key, status, created_at,
                     pending_local_json)
                    VALUES (?, ?, ?, ?, ?, 'unknown', ?, ?)
                    """,
                    [
                        (
                            uuid4().hex,
                            project_id,
                            member["task_id"],
                            channel,
                            self._prefix(member) + token,
                            _timestamp(now),
                            payload if channel == "local" and index == 0 else None,
                        )
                        for index, member in enumerate(members)
                    ],
                )
                batch.append(card)
        if not batch:
            return []
        confirmed = send(tuple(batch))
        return [
            item["delivery_id"]
            for item in batch
            if item["delivery_id"] in confirmed
            and self.confirm(
                channel, item["delivery_id"], confirmed[item["delivery_id"]]
            )
        ]

    def reconcile_local(
        self, project_id: str, recover: Callable[[str, str | None], str | None]
    ) -> None:
        with closing(self.ledger._connect()) as db:
            pending = db.execute(
                """
                SELECT idempotency_key, pending_local_json FROM delivery_receipts
                WHERE project_id = ? AND channel = 'local' AND status = 'unknown'
                ORDER BY rowid
                """,
                (project_id,),
            ).fetchall()
        anchored = {key[65:] for key, payload in pending if payload is not None}
        for key, payload in pending:
            # New groups have one authorized file, keyed by the anchor receipt.
            if payload is None and key[65:] in anchored:
                continue
            if ref := recover(key, payload):
                self.confirm("local", key, ref)

    def confirm(self, channel: str, key: str, external_ref: str) -> bool:
        if not external_ref.strip():
            raise ValueError("delivery confirmation needs a receipt")
        self.scanner.json_bytes(external_ref)
        with self.ledger._write() as db:
            receipt = db.execute(
                """
                SELECT project_id FROM delivery_receipts
                WHERE channel = ? AND idempotency_key = ? AND status = 'unknown'
                """,
                (channel, key),
            ).fetchone()
            if receipt is None:
                return False
            db.execute(
                """
                UPDATE delivery_receipts SET status = 'delivered', external_ref = ?, created_at = ?,
                    pending_local_json = NULL
                WHERE project_id = ? AND channel = ? AND status = 'unknown'
                  AND (idempotency_key = ? OR substr(idempotency_key, 66) = ?)
                """,
                (
                    external_ref,
                    _timestamp(self.ledger._clock()),
                    receipt["project_id"],
                    channel,
                    key,
                    key[65:] if len(key) == 97 and key[64] == ":" else None,
                ),
            )
            return True

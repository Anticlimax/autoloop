"""Collect friction and adopt Git-versioned evolution patches with ledger grants."""

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Literal
from uuid import uuid4
from xml.etree import ElementTree

from ..bots.context import folded, indexed_asset, parse_index, paths, unique_fields
from ..bots.storage import (
    INDEX,
    BotStore,
    ProjectDirectory,
    local_git,
    read_asset,
    replace_asset,
)
from ..db.ledger import ApprovalDenied, Ledger, _json, _task, _timestamp
from ..governance.rules import effective, records
from ..models import ActionKind, ApprovalScope, JSONObject, TaskSnapshot
from .policy import (
    MANAGED_GUIDANCE_VERSION,
    SOUL_BLOCK_END,
    SOUL_BLOCK_START,
    Layer,
    ProtectedPolicyError,
    Slot,
    asset_digest,
    guidance_key,
    patch_diff,
    select_change,
)
from .reflection import (
    LEGACY_REFLECTION_VERSION,
    REFLECTION_VERSION,
    append_entry,
    card_ref,
    cross_task_already_recorded,
    legacy_lesson,
    proposal_slot,
    reflection_sources_available,
)
from .reflection_model import record_reflection_outcome, validate_review
from .scope_assets import GUIDANCE, guarded_text, split_scope
from .signals import FrictionKind as FrictionKind

Operation = Literal["adopt", "rollback"]

_BROWSER_TOOL_WAITS = (
    "product_assertion | TimeoutError | page.waitForURL:",
    "product_assertion | TimeoutError | locator.waitFor:",
)


def _confirmed_review_tool_failure(source, details, task_spec, policy):
    """Match a host rejection to a browser check corrected on the same candidate."""
    if (source["kind"] != FrictionKind.INDEPENDENT_REVIEW_REJECTION
            or not isinstance(details, dict)
            or details.get("reason") != "host_assertion_failed"
            or details.get("failed_checks") != 0
            or source["spec_version"] != task_spec):
        return False
    current = policy.get("workspace_run") or {}
    passed = current.get("outcome") or {}
    if (current.get("candidate_spec_version") != task_spec or not current.get("head")
            or passed.get("status") != "passed" or not passed.get("profile")
            or not passed.get("revision")):
        return False
    passed_ids = {case["id"] for case in passed.get("scenarios", []) if case["status"] == "passed"}

    for attempt in (*policy.get("execution_history", ()), *current.get("rechecks", ())):
        failed = attempt.get("outcome") or {}
        # Host friction uses [run, candidate, baseline]; browser business rejections
        # recorded without an integration conflict have no baseline component.
        run = attempt.get("run")
        if attempt.get("spec_version") == task_spec and attempt.get("verification_revision"):
            run = current.get("run")
        if not run or attempt.get("head") != current["head"]:
            continue
        key = [source["task_id"], source["spec_version"], source["kind"], [run, attempt["head"], None]]
        signal_id = hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()[:32]
        if (source["id"] != signal_id or failed.get("status") != "failed"
                or failed.get("profile") != passed.get("profile")
                or not failed.get("revision") or failed["revision"] == passed["revision"]):
            continue
        cases = failed.get("scenarios", [])
        failures = [case for case in cases if case["status"] == "failed"]
        if (failures and {case["id"] for case in cases} == passed_ids
                and all((case.get("actual") or "").startswith(_BROWSER_TOOL_WAITS) for case in failures)):
            return True
    return False


@dataclass(frozen=True, slots=True)
class Proposal:
    id: str
    layer: Layer
    status: str
    patch: JSONObject


class MemoryService:
    """Bind all entry points to one Project Bot and its ledger client scope."""

    def __init__(
        self, ledger: Ledger, store: BotStore, slug: str, *, client_scope: str
    ):
        self.ledger = ledger
        self.store = store
        self.slug = slug
        self.client_scope = client_scope

    def _check_project(self, db: sqlite3.Connection, bot: ProjectDirectory) -> None:
        row = db.execute(
            "SELECT * FROM projects WHERE id = ?", (bot.project.id,)
        ).fetchone()
        if row is None or any(
            row[field] != getattr(bot.project, field)
            for field in ("slug", "client_scope", "repo_path")
        ):
            raise PermissionError("Project Bot does not match the ledger scope")

    @staticmethod
    def _check_scope(db, bot, path: str, content: str | None) -> None:
        history = records(db, bot.project.id)
        if any("assets" in record for record in history):
            raise ProtectedPolicyError("publish the pending project scope intent first")
        if content is not None:
            original = split_scope(content)[0] if path in GUIDANCE else content
            if guarded_text(original or "", effective(history))[1]:
                raise ProtectedPolicyError(
                    "memory patch restores deprecated project scope"
                )

    def record_signal(
        self,
        kind: FrictionKind,
        details: JSONObject,
        *,
        task_id: str | None = None,
        spec_version: int | None = None,
    ) -> str:
        kind = FrictionKind(kind)
        if not isinstance(details, dict):
            raise ValueError("expected structured friction details")
        self.store.scanner.json_bytes(details)
        bot = self.store.load(self.slug, client_scope=self.client_scope)
        signal_id = uuid4().hex
        with self.ledger._write() as db:
            self._check_project(db, bot)
            if task_id is not None:
                task = db.execute(
                    "SELECT spec_version FROM tasks WHERE id = ? AND project_id = ? AND client_scope = ?",
                    (task_id, bot.project.id, self.client_scope),
                ).fetchone()
                if task is None:
                    raise PermissionError(
                        "friction source belongs to a different scope"
                    )
                if spec_version is None:
                    spec_version = task["spec_version"]
                if (
                    type(spec_version) is not int
                    or not 0 < spec_version <= task["spec_version"]
                ):
                    raise ValueError("invalid friction source spec version")
            elif spec_version is not None:
                raise ValueError("a spec version requires a source task")
            db.execute(
                """
                INSERT INTO friction_signals
                    (id, project_id, task_id, spec_version, kind, details_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal_id,
                    bot.project.id,
                    task_id,
                    spec_version,
                    kind,
                    _json(details),
                    _timestamp(self.ledger._clock()),
                ),
            )
        return signal_id

    def check_pytest_junit(
        self,
        path: Path,
        *,
        task_id: str,
        new_tests: frozenset[tuple[str, str]],
        spec_version: int | None = None,
        case_limit: float = 10,
        new_test_budget: float = 30,
    ) -> str | None:
        """Record one signal for a pytest report. New cases use (classname, name)."""
        if not (0 < case_limit < math.inf and 0 < new_test_budget < math.inf):
            raise ValueError("test timing limits must be positive and finite")
        document = ElementTree.parse(path)
        if document.getroot().tag not in ("testsuite", "testsuites"):
            raise ValueError("expected a pytest JUnit report")
        slow = []
        new_seconds = 0.0
        for case in document.iter("testcase"):
            classname, name = case.attrib["classname"], case.attrib["name"]
            seconds = float(case.attrib["time"])
            if not 0 <= seconds < math.inf:
                raise ValueError("invalid JUnit test duration")
            if seconds > case_limit:
                slow.append({"classname": classname, "name": name, "seconds": seconds})
            if (classname, name) in new_tests:
                new_seconds += seconds
        if not slow and new_seconds <= new_test_budget:
            return None
        return self.record_signal(
            FrictionKind.SLOW_TEST,
            {
                "slow_cases": slow,
                "case_limit": case_limit,
                "new_test_seconds": new_seconds,
                "new_test_budget": new_test_budget,
            },
            task_id=task_id,
            spec_version=spec_version,
        )

    def propose(
        self,
        signal_ids: tuple[str, ...],
        path: str,
        content: str | None,
        *,
        write_scope: tuple[str, ...] = (),
    ) -> Proposal:
        """Reject the retired free-text interface before writing any records."""
        self.store.scanner.json_bytes([path, content, write_scope])
        raise ProtectedPolicyError(
            "free-text proposals are retired; select a registered card"
        )

    def propose_change(self, signal_ids: tuple[str, ...], change: object) -> Proposal:
        """Generate a scoped patch from ledger evidence and a registered card operation."""
        return self._propose_change(signal_ids, change, None)

    def propose_reflection(self, signal_ids, change, review, *, outcome=None):
        review = validate_review(review)
        if not review["should_propose"]:
            raise ProtectedPolicyError("reflection has no proposed change")
        return self._propose_change(signal_ids, change, review, outcome)

    def _propose_change(self, signal_ids, change, review, outcome=None):
        reflection = review is not None
        if not reflection:
            slot, operation, card_id = select_change(change)
        with self.store.locked(self.slug, client_scope=self.client_scope) as bot:
            with self.ledger._write() as db:
                self._check_project(db, bot)
                skill_base = None
                if reflection:
                    sources = self._sources(db, bot, signal_ids, Layer.PROJECT_MEMORY)
                    if review.get("kind") == "skill":
                        try:
                            slot = proposal_slot(change, sources, review)
                            before, index = self._proposal_base(bot, slot.path)
                            if before is not None:
                                raise ProtectedPolicyError("reflection skill already exists")
                            skill_base = before, index
                        except ValueError:
                            # Preserve the lesson when the generated name targets an existing asset.
                            review = {
                                key: review[key]
                                for key in ("title", "root_cause", "actionable_rule", "should_propose")
                            }
                    slot = proposal_slot(change, sources, review)
                    operation, card_id = change["op"], change["card_id"]
                    if db.execute("SELECT 1 FROM evolution_proposals WHERE id=? AND project_id=?",
                                  (card_id, bot.project.id)).fetchone():
                        return self._read(db, bot, card_id)[0]
                    cross_task = (outcome or {}).get("batch_mode") == "cross_task"
                    if not reflection_sources_available(db, signal_ids, cross_task=cross_task):
                        return None
                    if cross_task and cross_task_already_recorded(
                        db, bot.project.id, self.client_scope, outcome["batch_fingerprint"], self.ledger._clock(),
                    ):
                        return None
                else:
                    sources = self._sources(db, bot, signal_ids, slot.layer,
                                            for_new_rule=slot.layer == Layer.PROJECT_GUIDANCE)
                before, index = skill_base or self._proposal_base(bot, slot.path)
                now = _timestamp(self.ledger._clock())
                patch = self._build_patch(
                    slot,
                    operation,
                    card_id,
                    before,
                    index.get(slot.path, ()),
                    sources,
                    now,
                    change_version=change["version"],
                )
                if reflection:
                    if slot.layer == Layer.PROJECT_GUIDANCE:
                        self._check_pending_guidance(db, bot.project.id, patch, review["actionable_rule"])
                    patch["reflection"] = review
                self._check_scope(db, bot, slot.path, patch["after"])
                layer = slot.layer
                self.store.scanner.json_bytes(patch)
                proposal = Proposal(card_id if reflection else uuid4().hex, layer, "pending", patch)
                db.execute(
                    """
                    INSERT INTO evolution_proposals
                        (id, project_id, friction_signal_id, kind, diff_json, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        proposal.id,
                        bot.project.id,
                        sources[0]["id"],
                        layer,
                        _json(patch),
                        proposal.status,
                        now,
                    ),
                )
                if reflection:
                    db.executemany(
                        "INSERT INTO reflection_sources(signal_id, proposal_id, memory_written) VALUES (?, ?, ?)",
                        ((source["id"], proposal.id, layer != Layer.PROJECT_MEMORY) for source in sources),
                    )
                    if outcome is not None:
                        record_reflection_outcome(db, bot.project.id, signal_ids, {
                            **outcome,
                            "kind": review.get("kind", "memory"),
                            "title": review.get("skill_title") or review["title"],
                        }, self.store.scanner)
                return proposal

    @staticmethod
    def _is_reflection(change):
        return type(change) is dict and change.get("version") in (
            LEGACY_REFLECTION_VERSION, REFLECTION_VERSION,
        )

    @staticmethod
    def _check_pending_guidance(db, project_id, patch, rule):
        key = guidance_key(rule)
        pending = db.execute(
            """SELECT json_extract(diff_json, '$.reflection.actionable_rule')
               FROM evolution_proposals WHERE project_id=? AND kind='project_guidance'
                 AND status IN ('pending','applying')
                 AND json_extract(diff_json, '$.before_sha256')=?""",
            (project_id, patch["before_sha256"]),
        )
        if any(isinstance(text, str) and guidance_key(text) == key for (text,) in pending):
            raise ProtectedPolicyError("a matching reflection guidance proposal already exists")

    def write_reflection(self, proposal_id: str) -> None:
        """Commit the managed entry once, including after an interrupted ledger update."""
        path = "MEMORY.md"
        with self.store.locked(self.slug, client_scope=self.client_scope) as bot:
            with self.ledger._write() as db:
                proposal, _, _ = self._read(db, bot, proposal_id)
                if proposal.status == "dismissed" or proposal.layer != Layer.PROJECT_MEMORY:
                    return
                pending = db.execute("SELECT 1 FROM reflection_sources WHERE proposal_id=? AND memory_written=0",
                                     (proposal_id,)).fetchone()
                if not pending:
                    return
                if db.execute("SELECT 1 FROM evolution_proposals WHERE project_id=? "
                              "AND status IN ('applying','reverting')", (bot.project.id,)).fetchone():
                    raise ProtectedPolicyError("finish the in-flight evolution operation first")
                self._verify_patch(db, bot, proposal)
                head = self._asset_head(bot)
                before = self._git_asset(bot, head, path)
                if before is None:
                    raise ProtectedPolicyError("reflection requires a committed MEMORY.md")
                current = read_asset(bot.root, path, self.store.scanner)
                sources = proposal.patch["sources"]
                labels = []
                for source in sources:
                    task_id = source["task_id"]
                    row = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task_id,)).fetchone()
                    labels.append(card_ref(task_id, json.loads(row[0]) if row else {}))
                after = append_entry(before, proposal_id, sources, labels, proposal.patch.get("reflection"))
                self._check_scope(db, bot, path, after)
                if after != before:
                    if current not in (before, after) or local_git(
                        bot.root, "diff", "--cached", "--name-only", head, "--", path
                    ):
                        raise ProtectedPolicyError("commit local MEMORY.md edits before automated reflection")
                    self.store.scanner.check(after.encode())
                    if current != after:
                        replace_asset(bot.root, path, after)
                    local_git(bot.root, "commit", "--quiet", "--no-gpg-sign", "--only",
                              "-m", f"Record project reflection {proposal_id}", "--", path)
                db.execute("UPDATE reflection_sources SET memory_written=1 WHERE proposal_id=?", (proposal_id,))

    def _sources(
        self,
        db: sqlite3.Connection,
        bot: ProjectDirectory,
        signal_ids: tuple[str, ...],
        layer: Layer,
        *,
        for_new_rule: bool = False,
        legacy_reflection: bool = False,
    ) -> list[dict]:
        if (
            type(signal_ids) is not tuple
            or not signal_ids
            or any(
                type(key) is not str or not re.fullmatch(r"[0-9a-f]{32}", key)
                for key in signal_ids
            )
            or len(set(signal_ids)) != len(signal_ids)
        ):
            raise ValueError("expected distinct friction signal IDs")
        sources = []
        for signal_id in signal_ids:
            row = db.execute(
                """
                SELECT f.id, f.task_id, f.spec_version, f.kind, f.created_at,
                       f.details_json, t.spec_version AS task_spec, t.policy_override_json
                FROM friction_signals f LEFT JOIN tasks t
                    ON t.id = f.task_id AND t.project_id = f.project_id
                WHERE f.id = ? AND f.project_id = ?
                  AND (f.task_id IS NULL OR t.client_scope = ?)
                """,
                (signal_id, bot.project.id, self.client_scope),
            ).fetchone()
            if row is None:
                raise PermissionError("friction source is outside the project scope")
            source = dict(row)
            details = source.pop("details_json")
            task_spec = source.pop("task_spec")
            policy = source.pop("policy_override_json")
            if for_new_rule and policy and _confirmed_review_tool_failure(
                source, json.loads(details), task_spec, json.loads(policy)
            ):
                continue
            if legacy_reflection:
                source["diagnosis"], source["advice"] = legacy_lesson(source["kind"], json.loads(details))
            sources.append(source)
        if not sources:
            raise ProtectedPolicyError("验收工具误报已保留为诊断记录，无需生成项目规则提案")
        if (
            layer == Layer.SKILL
            and len(
                {
                    source["task_id"]
                    for source in sources
                    if source["task_id"] is not None
                    and source["kind"] == FrictionKind.REPEATED_SCRIPT
                }
            )
            < 2
        ):
            raise ValueError(
                "a skill patch requires repeated scripts from two distinct tasks"
            )
        return sources

    def _proposal_base(
        self, bot: ProjectDirectory, path: str
    ) -> tuple[str | None, dict[str, tuple[str, ...]]]:
        self._check_skill_alias(bot, path)
        head = self._asset_head(bot)
        raw_index = read_asset(bot.root, INDEX, self.store.scanner)
        index = parse_index(raw_index)
        self._check_alias(index, path)
        before = read_asset(bot.root, path, self.store.scanner)
        if (
            raw_index != self._git_asset(bot, head, INDEX)
            or before != self._git_asset(bot, head, path)
            or local_git(
                bot.root,
                "diff",
                "--cached",
                "--name-only",
                "-z",
                head,
                "--",
                path,
                INDEX,
            )
        ):
            raise ProtectedPolicyError(
                "asset base and index must match committed bytes"
            )
        return before, index

    def _build_patch(
        self,
        slot: Slot,
        operation: str,
        card_id: str,
        before: str | None,
        prior: tuple[str, ...],
        sources: list[dict],
        recorded_at: str,
        *,
        change_version: int,
    ) -> JSONObject:
        original, suffix = (
            split_scope(before) if slot.path in GUIDANCE else (before, "")
        )
        if slot.layer == Layer.PROJECT_GUIDANCE and change_version in (
            MANAGED_GUIDANCE_VERSION, REFLECTION_VERSION,
        ):
            after = slot.edit_managed(operation, card_id, original, scope_suffix=suffix)
            template_version = MANAGED_GUIDANCE_VERSION
        else:
            after = slot.edit(operation, card_id, original)
            template_version = slot.template_version
            if after is not None:
                after += suffix
        if prior != (() if original == slot.empty else slot.scope):
            raise ProtectedPolicyError("asset scope differs from the trusted template")
        return {
            "change": {"version": change_version, "op": operation, "card_id": card_id},
            "template_version": template_version,
            "client_scope": self.client_scope,
            "path": slot.path,
            "before": before,
            "after": after,
            "before_sha256": asset_digest(before),
            "after_sha256": asset_digest(after),
            "write_scope": list(slot.scope),
            "previous_scope": list(prior),
            "diff": patch_diff(slot.path, before, after),
            "sources": sources,
            "recorded_at": recorded_at,
        }

    def _verify_patch(
        self, db: sqlite3.Connection, bot: ProjectDirectory, proposal: Proposal
    ) -> Slot:
        patch = proposal.patch
        change = patch.get("change")
        reflection = self._is_reflection(change)
        review = None
        if not reflection:
            slot, operation, card_id = select_change(change)
        elif change["version"] == REFLECTION_VERSION:
            review = validate_review(patch.get("reflection"))
            if not review["should_propose"]:
                raise ProtectedPolicyError("reflection has no proposed change")
        before, recorded_at = patch.get("before"), patch.get("recorded_at")
        prior, sources = patch.get("previous_scope"), patch.get("sources")
        if (
            (before is not None and type(before) is not str)
            or type(recorded_at) is not str
            or type(prior) is not list
            or type(sources) is not list
            or any(type(source) is not dict for source in sources)
        ):
            raise ProtectedPolicyError("invalid evolution patch shape")
        sources = self._sources(db, bot, tuple(source.get("id") for source in sources),
                                Layer.PROJECT_MEMORY if reflection else proposal.layer,
                                legacy_reflection=reflection and review is None)
        if reflection:
            slot = proposal_slot(change, sources, review)
            operation, card_id = change["op"], change["card_id"]
        if proposal.layer != slot.layer:
            raise ProtectedPolicyError("invalid evolution patch layer")
        expected = self._build_patch(
            slot,
            operation,
            card_id,
            before,
            tuple(prior),
            sources,
            recorded_at,
            change_version=change["version"],
        )
        if review is not None:
            expected["reflection"] = review
        if _json(patch) != _json(expected):
            raise ProtectedPolicyError(
                "evolution patch differs from the trusted rendering"
            )
        return slot

    def _read(
        self, db: sqlite3.Connection, bot: ProjectDirectory, proposal_id: str
    ) -> tuple[Proposal, list[dict], dict | None]:
        self._check_project(db, bot)
        row = db.execute(
            "SELECT * FROM evolution_proposals WHERE id = ? AND project_id = ?",
            (proposal_id, bot.project.id),
        ).fetchone()
        if row is None:
            raise PermissionError("evolution proposal is outside the project scope")
        document = json.loads(row["diff_json"], object_pairs_hook=unique_fields)
        if document["client_scope"] != self.client_scope:
            raise PermissionError("evolution proposal client scope has changed")
        self.store.scanner.json_bytes(document)
        audit = document.pop("audit", [])
        intent = document.pop("intent", None)
        return (
            Proposal(row["id"], Layer(row["kind"]), row["status"], document),
            audit,
            intent,
        )

    def get(self, proposal_id: str) -> tuple[Proposal, tuple[dict, ...]]:
        bot = self.store.load(self.slug, client_scope=self.client_scope)
        with closing(self.ledger._connect()) as db:
            proposal, audit, _ = self._read(db, bot, proposal_id)
        return proposal, tuple(audit)

    def approval_scope(
        self,
        proposal_id: str,
        task: TaskSnapshot,
        approver_id: str,
        operation: Operation,
    ) -> ApprovalScope:
        bot = self.store.load(self.slug, client_scope=self.client_scope)
        with closing(self.ledger._connect()) as db:
            proposal, _, _ = self._read(db, bot, proposal_id)
            if task.project_id != bot.project.id:
                raise PermissionError("approval task is outside the project scope")
            self._verify_patch(db, bot, proposal)
        return self._scope(proposal, task, approver_id, operation)

    @staticmethod
    def _scope(
        proposal: Proposal, task: TaskSnapshot, approver_id: str, operation: Operation
    ) -> ApprovalScope:
        if operation not in {"adopt", "rollback"}:
            raise ValueError("invalid evolution operation")
        return ApprovalScope(
            approver_id,
            task.project_id,
            task.id,
            task.spec_version,
            ActionKind.APPROVE_EVOLUTION_PATCH,
            "local-project-assets",
            None,
            {
                "proposal_id": proposal.id,
                "operation": operation,
                "patch_sha256": hashlib.sha256(
                    _json(proposal.patch).encode()
                ).hexdigest(),
                "client_scope": proposal.patch["client_scope"],
            },
        )

    def _check_grant(
        self,
        db: sqlite3.Connection,
        bot: ProjectDirectory,
        proposal: Proposal,
        operation: Operation,
        approval_id: str,
        *,
        started_at: str | None = None,
    ) -> str:
        row = db.execute(
            """
            SELECT a.*, g.status AS gate_status, t.client_scope, t.spec_version AS current_spec
            FROM approvals a
            JOIN decision_gates g ON g.id = a.gate_id AND g.resolved_approval_id = a.id
            JOIN tasks t ON t.id = a.task_id AND t.project_id = a.project_id
            WHERE a.id = ? AND a.project_id = ? AND t.client_scope = ?
            """,
            (approval_id, bot.project.id, self.client_scope),
        ).fetchone()
        if row is None:
            raise ApprovalDenied("a consumed project evolution grant is required")
        task = _task(db, row["task_id"])
        if started_at is not None:
            task = replace(task, spec_version=row["spec_version"])
        expected = self._scope(proposal, task, row["approver_id"], operation)
        now = started_at if started_at is not None else _timestamp(self.ledger._clock())
        if (
            (started_at is None and row["current_spec"] != row["spec_version"])
            or row["consumed_at"] is None
            or row["gate_status"] != "resolved"
            or not row["consumed_at"] <= now < row["expires_at"]
            or row["target_env"] != expected.target_env
            or row["exact_commit_sha"] is not None
            or row["action_kind"] != expected.action_kind
            or json.loads(row["scope_json"]) != expected.scope_json
        ):
            raise ApprovalDenied(
                "a current grant for this exact evolution patch is required"
            )
        return row["approver_id"]

    def adopt(self, proposal_id: str, *, approval_id: str) -> str:
        return self._apply(proposal_id, approval_id, "adopt")

    def rollback(self, proposal_id: str, *, approval_id: str) -> str:
        return self._apply(proposal_id, approval_id, "rollback")

    def _apply(self, proposal_id: str, approval_id: str, operation: Operation) -> str:
        source, intermediate, target = (
            ("pending", "applying", "adopted")
            if operation == "adopt"
            else ("adopted", "reverting", "rolled_back")
        )
        with self.store.locked(self.slug, client_scope=self.client_scope) as bot:
            with self.ledger._write() as db:
                proposal, audit, intent = self._read(db, bot, proposal_id)
                patch = proposal.patch
                if "change" not in patch:
                    return self._settle_legacy(
                        db, bot, proposal, audit, intent, operation, approval_id
                    )
                for event in audit:
                    if (
                        event["operation"] == operation
                        and event["approval_id"] == approval_id
                    ):
                        return event["commit"]
                slot = self._verify_patch(db, bot, proposal)
                path, before, after = slot.path, patch["before"], patch["after"]
                prior, scope = tuple(patch["previous_scope"]), slot.scope
                if after is None:
                    scope = ()
                if operation == "rollback":
                    before, after, prior, scope = after, before, scope, prior
                    change = patch["change"]
                    if patch["template_version"] == MANAGED_GUIDANCE_VERSION and change["op"] == "add":
                        base = intent["base"] if intent is not None else self._head(bot)
                        before, after = self._managed_forget(bot, slot, change["card_id"], base, before, after)
                self._check_scope(db, bot, path, after)
                if after is None:
                    scope = ()
                if proposal.status == source:
                    busy = db.execute(
                        "SELECT 1 FROM evolution_proposals WHERE project_id = ? "
                        "AND status IN ('applying', 'reverting') "
                        "AND json_type(diff_json, '$.change') IS NOT NULL",
                        (bot.project.id,),
                    ).fetchone()
                    if busy is not None:
                        raise ValueError(
                            "resume the pending Project Bot evolution operation first"
                        )
                    approver = self._check_grant(
                        db, bot, proposal, operation, approval_id
                    )
                    intent = self._begin(
                        bot,
                        path,
                        before,
                        prior,
                        operation,
                        approval_id,
                        approver,
                    )
                    self._save(db, proposal, intermediate, audit, intent)
                elif (
                    proposal.status != intermediate
                    or intent is None
                    or intent["operation"] != operation
                ):
                    raise ValueError(
                        "evolution proposal is not eligible for this operation"
                    )
                elif intent["approval_id"] != approval_id:
                    if self._head(bot) != intent["base"]:
                        raise ValueError("Git recovery requires the original grant")
                    try:
                        self._check_grant(
                            db, bot, proposal, operation, intent["approval_id"]
                        )
                    except ApprovalDenied:
                        approver = self._check_grant(
                            db, bot, proposal, operation, approval_id
                        )
                        intent = {
                            **intent,
                            "approval_id": approval_id,
                            "approver_id": approver,
                            "started_at": _timestamp(self.ledger._clock()),
                        }
                        self._save(db, proposal, intermediate, audit, intent)
                    else:
                        raise ApprovalDenied(
                            "evolution recovery requires the active grant"
                        )
            # The intent survives interruption. Hold the SQLite writer lock
            # from grant revalidation through Git to serialize task revisions.
            with self.ledger._write() as db:
                proposal, audit, stored_intent = self._read(db, bot, proposal_id)
                if (
                    proposal.status != intermediate
                    or stored_intent != intent
                    or proposal.patch != patch
                ):
                    raise RuntimeError(
                        "evolution intent changed during the Git operation"
                    )
                if self._head(bot) == intent["base"]:
                    self._check_grant(db, bot, proposal, operation, approval_id)
                commit = self._commit(
                    bot, proposal.id, path, before, after, prior, scope, intent
                )
                self._finish(db, proposal, target, audit, intent, commit)
                self._invalidate_pending(db, bot.project.id, path, asset_digest(after))
            return commit

    @staticmethod
    def _invalidate_pending(db, project_id, path, current_digest):
        stale = db.execute(
            """UPDATE evolution_proposals SET status = 'stale'
               WHERE project_id = ? AND status = 'pending'
                 AND (json_extract(diff_json, '$.change.version') = ?
                      OR (kind IN ('skill', 'project_guidance')
                          AND json_extract(diff_json, '$.change.version') = ?))
                 AND json_extract(diff_json, '$.path') = ?
                 AND json_extract(diff_json, '$.before_sha256') IS NOT ?
               RETURNING id""",
            (project_id, MANAGED_GUIDANCE_VERSION, REFLECTION_VERSION, path, current_digest),
        ).fetchall()
        for row in stale:
            task = "memory-" + row["id"]
            db.execute(
                "UPDATE decision_gates SET status = 'expired' WHERE id = ? AND status IN ('open','approved')",
                (task,),
            )
            db.execute(
                """UPDATE tasks SET state = 'Blocked', version = version + 1
                   WHERE id = ? AND state IN ('InProgress','WaitingHuman')""",
                (task,),
            )

    def _managed_forget(self, bot, slot, card_id, base, adopted, original):
        current = self._git_asset(bot, base, slot.path)
        if current == adopted:
            return adopted, original
        if current is None:
            raise ValueError("Project Bot asset changed after adoption")
        old_prefix, _, old_section = adopted.partition(SOUL_BLOCK_START)
        prefix, _, section = current.partition(SOUL_BLOCK_START)
        if (prefix != old_prefix or SOUL_BLOCK_END not in section
                or section.partition(SOUL_BLOCK_END)[2] != old_section.partition(SOUL_BLOCK_END)[2]):
            raise ValueError("Project Bot asset changed outside managed guidance after adoption")
        body, suffix = split_scope(current)
        return current, slot.edit_managed("remove", card_id, body, scope_suffix=suffix)

    def _begin(
        self,
        bot: ProjectDirectory,
        path: str,
        before: str | None,
        prior: tuple[str, ...],
        operation: Operation,
        approval_id: str,
        approver_id: str,
    ) -> dict:
        if local_git(bot.root, "status", "--porcelain", "-z", "--untracked-files=all"):
            raise ValueError("Project Bot assets must be clean before applying a patch")
        self._check_skill_alias(bot, path)
        index = parse_index(read_asset(bot.root, INDEX, self.store.scanner))
        self._check_alias(index, path)
        if (
            read_asset(bot.root, path, self.store.scanner) != before
            or index.get(path, ()) != prior
        ):
            raise ValueError("Project Bot asset changed after proposal or adoption")
        return {
            "operation": operation,
            "approval_id": approval_id,
            "approver_id": approver_id,
            "base": self._head(bot),
            "started_at": _timestamp(self.ledger._clock()),
        }

    @staticmethod
    def _head(bot: ProjectDirectory) -> str:
        return local_git(bot.root, "rev-parse", "--verify", "HEAD").decode().strip()

    @staticmethod
    def _check_alias(index: dict[str, tuple[str, ...]], path: str) -> None:
        if any(name != path and folded(name) == folded(path) for name in index):
            raise ValueError("evolution target aliases an indexed Project Bot asset")

    @staticmethod
    def _check_skill_alias(bot: ProjectDirectory, path: str) -> None:
        if not path.startswith("skills/"):
            return
        parts = PurePosixPath(path).parts
        parent = bot.root / parts[0]
        for component in parts[1:]:
            if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
                raise ProtectedPolicyError("invalid Project Bot skill directory")
            if not parent.is_dir():
                return
            if any(entry.name != component and folded(entry.name) == folded(component)
                   for entry in parent.iterdir()):
                raise ProtectedPolicyError("reflection skill aliases a Project Bot asset")
            parent /= component

    def _asset_head(self, bot: ProjectDirectory) -> str:
        if local_git(bot.root, "symbolic-ref", "HEAD") != b"refs/heads/assets\n":
            raise ValueError("evolution patches require the private assets branch")
        return self._head(bot)

    def _git_asset(self, bot: ProjectDirectory, revision: str, path: str) -> str | None:
        _, content = self._git_blob(bot, revision, path)
        return content

    def _git_blob(
        self, bot: ProjectDirectory, revision: str, path: str, *, allow_executable: bool = False
    ) -> tuple[bytes | None, str | None]:
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision):
            raise ValueError("invalid Git asset revision")
        entry = local_git(bot.root, "ls-tree", "-z", revision, "--", path)
        if not entry:
            return None, None
        metadata, name = entry.removesuffix(b"\0").split(b"\t", 1)
        mode, kind, blob = metadata.split()
        modes = (b"100644", b"100755") if allow_executable else (b"100644",)
        if kind != b"blob" or mode not in modes or name != path.encode():
            raise ValueError("expected an ordinary committed asset file")
        data = local_git(bot.root, "cat-file", "blob", blob.decode())
        return mode, self.store.scanner.check(data).decode()

    def _index_change(
        self,
        bot: ProjectDirectory,
        base: str,
        path: str,
        before: str | None,
        prior: tuple[str, ...],
        scope: tuple[str, ...],
    ) -> tuple[str, str]:
        raw = self._git_asset(bot, base, INDEX)
        if raw is None:
            raise ValueError("Git base has no Project Bot context index")
        if self._git_asset(bot, base, path) != before:
            raise ValueError("evolution intent asset differs from its Git base")
        return raw, self._revised_index(raw, path, prior, scope)

    def _revised_index(
        self, raw: str, path: str, prior: tuple[str, ...], scope: tuple[str, ...]
    ) -> str:
        original = parse_index(raw)
        self._check_alias(original, path)
        if original.get(path, ()) != prior:
            raise ValueError("evolution intent scope differs from its Git base")
        revised = original.copy()
        if scope:
            revised[path] = scope
        else:
            revised.pop(path, None)
        return raw if revised == original else json.dumps(
            revised, sort_keys=True, indent=2
        ) + "\n"

    def _verify_commit(
        self,
        bot: ProjectDirectory,
        commit: str,
        proposal_id: str,
        intent: dict,
        path: str,
        after: str | None,
        original_index: str,
        revised_index: str,
    ) -> None:
        base = intent["base"]
        trace = (
            local_git(bot.root, "show", "-s", "--format=%P%n%s", commit)
            .decode()
            .splitlines()
        )
        if trace != [base, f"Evolution {intent['operation']} {proposal_id}"]:
            raise ValueError("Git commit does not match the exact evolution intent")
        self._verify_tree(bot, base, commit, path, after, original_index, revised_index)

    def _verify_tree(
        self,
        bot: ProjectDirectory,
        base: str,
        revision: str,
        path: str,
        after: str | None,
        original_index: str,
        revised_index: str,
    ) -> None:
        expected = {path, INDEX} if revised_index != original_index else {path}
        if (
            self._changed_paths(bot, base, revision) != expected
            or self._git_asset(bot, revision, path) != after
            or self._git_asset(bot, revision, INDEX) != revised_index
        ):
            raise ValueError("Git tree does not match the exact evolution intent")

    @staticmethod
    def _changed_paths(bot: ProjectDirectory, base: str, revision: str) -> set[str]:
        return set(local_git(
            bot.root, "diff-tree", "-r", "--no-renames", "--name-only", "-z", base, revision
        ).decode().split("\0")[:-1])

    def _settle_legacy(
        self,
        db: sqlite3.Connection,
        bot: ProjectDirectory,
        proposal: Proposal,
        audit: list[dict],
        intent: dict | None,
        operation: Operation,
        approval_id: str,
    ) -> str:
        history = {
            "applying": (),
            "adopted": ("adopt",),
            "reverting": ("adopt",),
            "rolled_back": ("adopt", "rollback"),
        }.get(proposal.status)
        if history is None:
            raise ProtectedPolicyError("legacy proposal is read-only")
        if (
            type(audit) is not list
            or any(type(event) is not dict for event in audit)
            or tuple(event.get("operation") for event in audit) != history
            or (intent is not None) != (proposal.status in {"applying", "reverting"})
            or (intent is not None and type(intent) is not dict)
        ):
            raise ProtectedPolicyError("invalid legacy audit state")
        head = self._asset_head(bot)
        adopted = None
        replay = None
        for event in audit:
            event_operation = event["operation"]
            commit = self._legacy_commit(
                db, bot, proposal, event, event_operation, head, adopted, audited=True
            )
            if event_operation == "adopt":
                adopted = commit
            if event_operation == operation and event["approval_id"] == approval_id:
                replay = commit
        if replay is not None:
            return replay
        if intent is None or intent.get("operation") != operation:
            raise ProtectedPolicyError("legacy proposal is read-only")
        if intent.get("approval_id") != approval_id:
            raise ApprovalDenied("legacy Git recovery requires the original grant")
        commit = self._legacy_commit(db, bot, proposal, intent, operation, head, adopted)
        target = "adopted" if operation == "adopt" else "rolled_back"
        self._finish(db, proposal, target, audit, intent, commit)
        return commit

    def _legacy_commit(
        self,
        db: sqlite3.Connection,
        bot: ProjectDirectory,
        proposal: Proposal,
        receipt: dict,
        operation: Operation,
        head: str,
        adopted: str | None,
        *,
        audited: bool = False,
    ) -> str:
        # Match the old writer's committed transition without entering its write path.
        intent_fields = {"operation", "approval_id", "approver_id", "base", "started_at"}
        completed_fields = intent_fields | {"commit", "completed_at"}
        if (
            receipt.keys() != (completed_fields if audited else intent_fields)
            or any(type(value) is not str for value in receipt.values())
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", receipt["base"])
            or (audited and receipt["completed_at"] < receipt["started_at"])
        ):
            raise ProtectedPolicyError("invalid legacy intent or audit receipt")
        patch = proposal.patch
        path, before, after = patch["path"], patch["before"], patch["after"]
        prior, scope = tuple(patch["previous_scope"]), tuple(patch["write_scope"])
        if (
            (path != "SOUL.md" and not indexed_asset(path))
            or (path == "SOUL.md" and (prior or scope))
            or prior != paths(prior)
            or scope != paths(scope)
            or before == after
            or patch["diff"] != patch_diff(path, before, after)
        ):
            raise ProtectedPolicyError("invalid legacy patch receipt")
        base = receipt["base"]
        if head == base:
            raise ProtectedPolicyError("legacy intent is frozen before Git commit")
        approver = self._check_grant(
            db, bot, proposal, operation, receipt["approval_id"],
            started_at=receipt["started_at"],
        )
        if approver != receipt["approver_id"]:
            raise ApprovalDenied(
                "legacy intent approver does not match the original grant"
            )
        if after is None:
            scope = ()
        if operation == "rollback":
            ancestry = local_git(bot.root, "rev-list", "--first-parent", base)
            if adopted is None or adopted.encode() not in ancestry.splitlines():
                raise ValueError("legacy rollback base does not follow the adoption")
            before, after, prior, scope = after, before, scope, prior
        if after is None:
            scope = ()
        commits = local_git(
            bot.root, "rev-list", "--first-parent", "--reverse", f"{base}..{head}"
        )
        if not commits:
            raise ValueError("no Git commit found for legacy evolution recovery")
        commit = commits.decode().splitlines()[0]
        trace = local_git(bot.root, "show", "-s", "--format=format:%P%x00%B", commit)
        if (
            trace != f"{base}\0Evolution {operation} {proposal.id}\n".encode()
            or (audited and receipt["commit"] != commit)
        ):
            raise ValueError("Git commit does not match the exact legacy receipt")
        _, original = self._git_blob(bot, base, path, allow_executable=True)
        if original is None:
            for parent in PurePosixPath(path).parents:
                if parent == PurePosixPath("."):
                    break
                entry = local_git(bot.root, "ls-tree", "-z", base, "--", str(parent))
                if entry and not entry.startswith(b"040000 tree "):
                    raise ValueError("invalid legacy Git asset parent")
        index_mode, raw = self._git_blob(bot, base, INDEX, allow_executable=True)
        if raw is None or original != before:
            raise ValueError("legacy intent differs from its Git base")
        revised = self._revised_index(raw, path, prior, scope)
        expected_paths = {path, INDEX} if revised != raw else {path}
        # A replaced file starts non-executable. An untouched index keeps its mode.
        result_asset = (b"100644" if after is not None else None, after)
        result_index_mode = b"100644" if revised != raw else index_mode
        if (
            self._changed_paths(bot, base, commit) != expected_paths
            or self._git_blob(bot, commit, path) != result_asset
            or self._git_blob(bot, commit, INDEX, allow_executable=revised == raw)
            != (result_index_mode, revised)
        ):
            raise ValueError("Git tree does not match the exact legacy receipt")
        return commit

    def _finish(
        self,
        db: sqlite3.Connection,
        proposal: Proposal,
        target: str,
        audit: list[dict],
        intent: dict,
        commit: str,
    ) -> None:
        audit.append(
            {
                **intent,
                "commit": commit,
                "completed_at": _timestamp(self.ledger._clock()),
            }
        )
        self._save(db, proposal, target, audit, None)

    def _commit(
        self,
        bot: ProjectDirectory,
        proposal_id: str,
        path: str,
        before: str | None,
        after: str | None,
        prior: tuple[str, ...],
        scope: tuple[str, ...],
        intent: dict,
    ) -> str:
        root = bot.root
        head = self._asset_head(bot)
        if not proposal_id.isalnum():
            raise ValueError("invalid evolution proposal ID")
        original_index, revised = self._index_change(
            bot,
            intent["base"],
            path,
            before,
            prior,
            scope,
        )
        content = read_asset(root, path, self.store.scanner)
        index = read_asset(root, INDEX, self.store.scanner)
        if head != intent["base"]:
            if content != after or index != revised:
                raise ValueError("unrelated asset changes prevent evolution recovery")
            self._verify_commit(
                bot, head, proposal_id, intent, path, after, original_index, revised
            )
            return head
        if content not in (before, after) or index not in (original_index, revised):
            raise ValueError("unrelated asset changes prevent evolution recovery")
        allowed = {path, INDEX}
        for args in (
            ("diff", "--cached", "--name-only", "--no-renames", "-z"),
            ("diff", "--name-only", "--no-renames", "-z"),
            ("ls-files", "--others", "--exclude-standard", "-z"),
        ):
            changed = set(local_git(root, *args).decode().split("\0")) - {""}
            if changed - allowed:
                raise ValueError("unrelated asset changes prevent evolution recovery")
        if content != after:
            replace_asset(root, path, after)
        if index != revised:
            replace_asset(root, INDEX, revised)
        staged_paths = [INDEX]
        if after is not None or local_git(root, "ls-files", "-z", "--", path):
            staged_paths.append(path)
        local_git(root, "add", "--all", "--", *staged_paths)
        tree = local_git(root, "write-tree").decode().strip()
        self._verify_tree(bot, head, tree, path, after, original_index, revised)
        local_git(
            root,
            "commit",
            "--quiet",
            "--no-gpg-sign",
            "-m",
            f"Evolution {intent['operation']} {proposal_id}",
        )
        commit = self._head(bot)
        if local_git(root, "rev-parse", f"{commit}^{{tree}}").decode().strip() != tree:
            raise ValueError(
                "committed Git tree differs from the checked evolution tree"
            )
        return commit

    def _save(
        self,
        db: sqlite3.Connection,
        proposal: Proposal,
        status: str,
        audit: list[dict],
        intent: dict | None,
    ) -> None:
        document = {**proposal.patch, "audit": audit}
        if intent is not None:
            document["intent"] = intent
        self.store.scanner.json_bytes(document)
        db.execute(
            "UPDATE evolution_proposals SET status = ?, diff_json = ? WHERE id = ?",
            (status, _json(document), proposal.id),
        )

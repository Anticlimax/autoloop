"""Transactional plan persistence, contract revisions, and version-fenced execution.

Planner-aware callers use the claim, receipt and merge methods below at the
corresponding execution boundaries. Git integration itself belongs to the
merge coordinator. Plan input never executes subprocess commands.
"""

import json
import re
import sqlite3
import subprocess
from collections.abc import Callable
from contextlib import ExitStack, closing
from graphlib import CycleError
from hashlib import sha256
from pathlib import Path

from ..db.ledger import (
    InvalidTransition,
    Ledger,
    VersionConflict,
    _check_version,
    _json,
    _set_state,
    _task,
    _timestamp,
)
from ..human_brief import generate_brief
from ..models import (
    ActionKind,
    ApprovalScope,
    DispatchState,
    GateType,
    TaskState,
    WorkerRole,
)
from .recon import git, hold_ref, inspect_repository
from .scope import check_plan_scope, check_scope_step, project_scope
from .validator import (
    BLOCKING,
    Criterion,
    InvalidPlan,
    Mapping,
    Plan,
    Step,
    _ancestors,
    criterion_executable,
    gate_actions,
    mapping_errors,
    scopes_overlap,
    validate_plan,
)

_RUNNING = (DispatchState.INTENT_WRITTEN, DispatchState.SPAWNED, DispatchState.RUNNING)
_IN_FLIGHT = {TaskState.IN_PROGRESS, TaskState.IN_REVIEW, TaskState.MERGING}
_ACTIVE_GATE = "('open', 'approved', 'awaiting_execution')"


def _digest(*fields) -> str:
    return sha256(_json(list(fields)).encode()).hexdigest()


def _mapping_rows(db, parent, spec_version, mappings, children) -> None:
    for mapping in mappings:
        task_id = (
            parent if mapping.layer == "parent_integration" else children[mapping.task]
        )
        identity = (
            parent,
            mapping.parent_criterion_id,
            spec_version,
            task_id,
            mapping.layer,
        )
        db.execute(
            "INSERT OR IGNORE INTO acceptance_mappings VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (_digest(*identity), *identity),
        )


def _criteria(criteria: tuple[Criterion, ...]) -> list[dict]:
    return [criterion.model_dump(mode="json") for criterion in criteria]


def _row(db, task_id: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        raise KeyError(task_id)
    return row


def _task_policy(task: sqlite3.Row) -> dict:
    return json.loads(task["policy_override_json"])


def _link(db, task_id, blocker, relation="hard_blocks") -> None:
    db.execute(
        "INSERT OR IGNORE INTO task_dependencies VALUES (?, ?, ?)",
        (task_id, blocker, relation),
    )


def _check_dependencies(db, project_id: str) -> None:
    tasks = {
        row[0]: set()
        for row in db.execute(
            "SELECT id FROM tasks WHERE project_id = ?", (project_id,)
        )
    }
    for row in db.execute(
        "SELECT task_id, blocker_task_id, relation_type FROM task_dependencies "
        "JOIN tasks ON id = task_id WHERE project_id = ?",
        (project_id,),
    ):
        if row["relation_type"] in (*BLOCKING, "parent_rollup"):
            if row["blocker_task_id"] not in tasks:
                raise InvalidPlan("blocking relationships must stay inside the project")
            tasks[row["task_id"]].add(row["blocker_task_id"])
    try:
        _ancestors(tasks)
    except CycleError as error:
        raise InvalidPlan("change creates a blocking dependency cycle") from error


def _child(
    db,
    parent,
    step,
    task_id,
    gates=(),
    *,
    spec_version=1,
    priority=3,
    description="",
    policy=None,
    raw_request="",
    source_ref=None,
):
    use_case = next((criterion.use_case for criterion in step.acceptance if criterion.use_case), {})
    db.execute(
        """
        INSERT INTO tasks (
            id, project_id, parent_task_id, seq_key, title, archetype, state,
            spec_version, client_scope, priority, description, write_scope_json,
            acceptance_criteria_json, policy_override_json, raw_request, source_ref, human_brief_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            task_id,
            parent["project_id"],
            parent["id"],
            step.key,
            step.title,
            step.role,
            TaskState.BLOCKED if step.role == "human" else TaskState.READY,
            spec_version,
            parent["client_scope"],
            priority,
            description,
            _json(list(step.write_scope)),
            _json(_criteria(step.acceptance)),
            _json({**(policy or {}), "humanGateActions": list(gates)}),
            raw_request,
            source_ref,
            _json(generate_brief(step.title, outcome=use_case.get("result", ""))),
        ),
    )


def install_plan(
    db,
    parent,
    plan,
    validation,
    digest,
    *,
    raw_request="",
    description="",
    source_ref=None,
):
    """Install an already validated and authorized plan in the caller transaction."""
    parent_id = parent["id"]
    policy = _task_policy(parent)
    ids = {step.key: _digest("child", parent_id, step.key) for step in plan.children}
    for step in plan.children:
        _child(
            db,
            parent,
            step,
            ids[step.key],
            validation.human_gates.get(step.key, ()),
            spec_version=parent["spec_version"],
            raw_request=raw_request,
            description=description,
            source_ref=source_ref,
        )
        _link(db, parent_id, ids[step.key], "parent_rollup")
    for step in plan.children:
        for dependency in step.prerequisites:
            _link(db, ids[step.key], ids[dependency.task], dependency.relation)
    _mapping_rows(db, parent_id, parent["spec_version"], plan.acceptance_mappings, ids)
    state = TaskState.IN_PROGRESS if ids else TaskState.READY
    if plan.parent.role == "human" and not ids:
        state = TaskState.BLOCKED
    db.execute(
        "UPDATE tasks SET state = ?, version = version + 1, complexity_tier = ?, archetype = ?, "
        "write_scope_json = ?, acceptance_criteria_json = ?, policy_override_json = ? WHERE id = ?",
        (
            state,
            plan.tier,
            plan.parent.role,
            _json(list(plan.parent.write_scope)),
            _json(_criteria(plan.parent.acceptance)),
            _json(
                {
                    **policy,
                    "plan_digest": digest,
                    "plan_step_key": plan.parent.key,
                    "plan_children": ids,
                    "humanGateActions": list(
                        validation.human_gates.get(plan.parent.key, ())
                    ),
                }
            ),
            parent_id,
        ),
    )
    return ids


def _revision(
    db, task, revision_id, now, actor, reason, diff, *, state, criteria, policy,
    snapshot=None,
):
    before = _snapshot(task) if snapshot is None else snapshot
    existing = db.execute(
        "SELECT 1 FROM task_revisions WHERE task_id = ? AND spec_version = ?",
        (task["id"], task["spec_version"]),
    ).fetchone()
    if existing is None:
        db.execute(
            "INSERT INTO task_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                _digest("before", task["id"], task["spec_version"]),
                task["id"],
                task["spec_version"],
                actor,
                "Snapshot before planner revision",
                _json({"snapshot": before}),
                now,
            ),
        )
    db.execute(
        "INSERT INTO task_revisions VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            revision_id,
            task["id"],
            task["spec_version"] + 1,
            actor,
            reason,
            _json({**diff, "before": before, "acceptance": criteria}),
            now,
        ),
    )
    db.execute(
        f"UPDATE decision_gates SET status = 'expired' WHERE task_id = ? AND status IN {_ACTIVE_GATE}",
        (task["id"],),
    )
    db.execute(
        "UPDATE runs SET dispatch_state = ? WHERE task_id = ? AND spec_version = ? "
        "AND dispatch_state IN (?, ?, ?)",
        (DispatchState.SUPERSEDED, task["id"], task["spec_version"], *_RUNNING),
    )
    db.execute(
        "UPDATE tasks SET state = ?, spec_version = spec_version + 1, version = version + 1, "
        "acceptance_criteria_json = ?, policy_override_json = ? WHERE id = ?",
        (state, _json(criteria), _json(policy), task["id"]),
    )


def _snapshot(task: sqlite3.Row) -> dict:
    return {
        "state": task["state"],
        "title": task["title"],
        "description": task["description"],
        "acceptance": json.loads(task["acceptance_criteria_json"]),
        "write_scope": json.loads(task["write_scope_json"]),
        "policy": _task_policy(task),
    }


def _retry(db, operation, task_id, key, payload) -> tuple[str, dict | None]:
    if not isinstance(key, str) or not key.strip():
        raise ValueError("idempotency key is required")
    revision_id = _digest(operation, task_id, key)
    row = db.execute(
        "SELECT diff_json FROM task_revisions WHERE id = ?", (revision_id,)
    ).fetchone()
    if row is None:
        return revision_id, None
    diff = json.loads(row["diff_json"])
    if diff["request_digest"] != _digest(payload):
        raise VersionConflict("idempotency key already belongs to a different revision")
    return revision_id, diff


def _unblocked(db, task_id: str) -> None:
    from .delivery_contract import outstanding
    blockers = db.execute(
        f"SELECT id FROM ({outstanding(alias=None)}) ORDER BY id", (task_id,)
    ).fetchall()
    if blockers:
        raise InvalidTransition(
            f"{task_id} has unfinished dependencies: "
            + ", ".join(r[0] for r in blockers)
        )


def _integration_ref(db, task, worktree: Path) -> str:
    project = db.execute(
        "SELECT repo_path, integration_branch FROM projects WHERE id = ?",
        (task["project_id"],),
    ).fetchone()
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git(worktree, *common) != git(Path(project["repo_path"]), *common):
        raise InvalidTransition("integration ref belongs to another project")
    branch = project["integration_branch"]
    return branch if branch.startswith("refs/heads/") else "refs/heads/" + branch


def _integration_tip(worktree: Path, ref: str) -> str:
    return (
        git(worktree, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        .decode()
        .strip()
    )


def _integration(db, task, worktree: Path) -> str:
    return _integration_tip(worktree, _integration_ref(db, task, worktree))


def _ancestor(worktree: Path, ancestor: str, head: str) -> bool:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", ancestor):
        return False
    try:
        git(worktree, "merge-base", "--is-ancestor", ancestor, head)
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return False
        raise
    return True


def _run(db, task, run_id, epoch):
    run = db.execute(
        "SELECT * FROM runs WHERE id = ? AND task_id = ?", (run_id, task["id"])
    ).fetchone()
    if run is None:
        raise KeyError(run_id)
    newest = db.execute(
        "SELECT MAX(fencing_epoch) FROM runs WHERE task_id = ? AND spec_version = ?",
        (task["id"], task["spec_version"]),
    ).fetchone()[0]
    if (
        run["spec_version"] != task["spec_version"]
        or epoch != run["fencing_epoch"]
        or epoch != newest
    ):
        raise VersionConflict(
            "receipt belongs to a stale spec version or fencing epoch"
        )
    peers = db.execute(
        "SELECT COUNT(*) FROM runs WHERE task_id = ? AND spec_version = ? AND fencing_epoch = ?",
        (task["id"], task["spec_version"], epoch),
    ).fetchone()[0]
    if peers != 1:
        raise VersionConflict("fencing epoch identifies multiple runs")
    if run["is_drill"] or run["observation_status"] != "verified":
        raise InvalidTransition("execution requires a verified non-drill run")
    return run


class Planner:
    def __init__(self, ledger: Ledger, worktree: Path) -> None:
        self.ledger = ledger
        self.worktree = worktree.resolve(strict=True)

    def open_plan_gate(
        self, parent_id, plan: Plan, *, gate_id, approver_id, expected_version
    ):
        parent = self.ledger.get_task(parent_id)
        with closing(self.ledger._connect()) as db:
            check_plan_scope(db, parent.project_id, parent_id, plan)
        recon = inspect_repository(
            self.ledger, parent.project_id, self.worktree, exclude_task_id=parent_id
        )
        validate_plan(plan, recon).require_valid()
        if plan.tier != "L2":
            raise InvalidPlan("only L2 opens a plan gate")
        scope = ApprovalScope(
            approver_id,
            parent.project_id,
            parent_id,
            parent.spec_version,
            ActionKind.APPROVE_PLAN,
            "local",
            None,
            {"plan": _digest(plan.model_dump(mode="json"), recon.commit)},
        )
        return self.ledger.open_gate(
            gate_id,
            GateType.PLAN,
            scope,
            expected_version=expected_version,
            action_headline="Approve the L2 decomposition",
            reason="Architecture or task count requires review",
            resume_condition="Approve this exact plan and repository baseline",
        )

    def apply_plan(
        self, parent_id, plan: Plan, *, expected_version: int
    ) -> dict[str, str]:
        """Persist current plan, children, dependencies and mappings together."""
        digest = _digest(plan.model_dump(mode="json"))
        with self.ledger._write() as db:
            parent = _row(db, parent_id)
            check_plan_scope(db, parent["project_id"], parent_id, plan)
            policy = _task_policy(parent)
            if policy.get("plan_digest") == digest:
                return policy["plan_children"]
            _check_version(_task(db, parent_id), expected_version)
            if policy.get("plan_digest"):
                raise InvalidTransition("use a revision to change an installed plan")
            if db.execute(
                "SELECT 1 FROM runs WHERE task_id = ? AND spec_version = ? "
                "AND role IN ('builder', 'fix') AND dispatch_state IN (?, ?, ?)",
                (parent_id, parent["spec_version"], *_RUNNING),
            ).fetchone():
                raise InvalidTransition(
                    "executing work requires a split or contract revision"
                )
            if parent["state"] not in {
                TaskState.INBOX,
                TaskState.TODO,
                TaskState.READY,
                TaskState.IN_PROGRESS,
            }:
                raise InvalidTransition("task state does not permit plan installation")
            recon = inspect_repository(
                self.ledger,
                parent["project_id"],
                self.worktree,
                request=parent["raw_request"] or parent["title"],
                exclude_task_id=parent_id,
            )
            validation = validate_plan(plan, recon)
            validation.require_valid()
            existing = json.loads(parent["acceptance_criteria_json"])
            if existing and existing != _criteria(plan.parent.acceptance):
                raise InvalidPlan(
                    "plan must preserve the parent assertions recorded in the ledger"
                )
            if recon.duplicates:
                raise InvalidPlan("request duplicates " + ", ".join(recon.duplicates))
            if plan.tier == "L2":
                approved = db.execute(
                    """
                    SELECT 1 FROM decision_gates g JOIN approvals a ON a.id = g.resolved_approval_id
                    WHERE g.task_id = ? AND g.spec_version = ?
                    AND g.gate_type = 'plan' AND g.status = 'resolved' AND g.scope_json = ?
                    AND a.consumed_at IS NOT NULL
                    """,
                    (
                        parent_id,
                        parent["spec_version"],
                        _json(
                            {
                                "plan": _digest(
                                    plan.model_dump(mode="json"), recon.commit
                                )
                            }
                        ),
                    ),
                ).fetchone()
                if approved is None:
                    raise InvalidTransition(
                        "L2 needs approval for this exact plan and repository baseline"
                    )
            return install_plan(db, parent, plan, validation, digest)

    def propose_split(
        self, task_id: str, plan: Plan, *, expected_version: int, key: str, actor: str
    ) -> dict[str, str]:
        """Shrink an executing task and persist the continuation as dependent tasks.

        The retained step must keep all of its original assertions. New work
        can add assertions and mappings through the supplied continuation plan.
        """
        payload = plan.model_dump(mode="json")
        with self.ledger._write() as db:
            task = _row(db, task_id)
            check_plan_scope(db, task["project_id"], task_id, plan)
            revision_id, retry = _retry(db, "split", task_id, key, payload)
            if retry is not None:
                return retry["children"]
            _check_version(_task(db, task_id), expected_version)
            policy = _task_policy(task)
            if (
                task["state"] != TaskState.IN_PROGRESS
                or plan.tier != "L1"
                or policy.get("plan_children")
            ):
                raise InvalidTransition(
                    "incremental splitting requires an executing task and L1 plan"
                )
            recon = inspect_repository(
                self.ledger, task["project_id"], self.worktree, exclude_task_id=task_id
            )
            validation = validate_plan(plan, recon)
            validation.require_valid()
            if plan.parent.role == "human":
                raise InvalidPlan(
                    "the retained executing step cannot become a human action"
                )
            old_scope = set(json.loads(task["write_scope_json"]))
            keep = set(plan.parent.write_scope)
            if (
                not keep
                or not all(
                    any(path == old or path.startswith(old + "/") for old in old_scope)
                    for path in keep
                )
                or all(
                    any(old == path or old.startswith(path + "/") for path in keep)
                    for old in old_scope
                )
            ):
                raise InvalidPlan("retained step must narrow the original write scope")
            for step in plan.children:
                if scopes_overlap(step.write_scope, keep) or any(
                    not any(
                        path == old or path.startswith(old + "/") for old in old_scope
                    )
                    for path in step.write_scope
                ):
                    raise InvalidPlan(
                        "continuation write paths must stay inside the removed scope"
                    )
            old_criteria = json.loads(task["acceptance_criteria_json"])
            if any(
                criterion not in _criteria(plan.parent.acceptance)
                for criterion in old_criteria
            ):
                raise InvalidPlan("split must preserve existing task assertions")
            parent = (
                _row(db, task["parent_task_id"]) if task["parent_task_id"] else task
            )
            ids = {step.key: _digest(revision_id, step.key) for step in plan.children}
            version = task["spec_version"] + 1
            downstream = db.execute(
                "SELECT d.task_id, t.state, t.project_id FROM task_dependencies d "
                "JOIN tasks t ON t.id = d.task_id WHERE d.blocker_task_id = ? "
                "AND d.relation_type IN (?, ?)",
                (task_id, *BLOCKING),
            ).fetchall()
            for row in downstream:
                if row["project_id"] != task["project_id"]:
                    raise InvalidPlan("split affects tasks outside the project")
                if row["state"] not in {
                    TaskState.READY,
                    TaskState.TODO,
                    TaskState.BACKLOG,
                    TaskState.INBOX,
                }:
                    raise InvalidTransition(
                        "split would change dependencies of already started work"
                    )
            retained = task_id
            if parent["id"] == task_id:
                retained = _digest(revision_id, plan.parent.key)
                ids[plan.parent.key] = retained
                _child(db, task, plan.parent, retained, spec_version=version)
                _link(db, task_id, retained, "parent_rollup")
                policy["plan_children"] = ids
            for step in plan.children:
                if db.execute(
                    "SELECT 1 FROM tasks WHERE parent_task_id = ? AND seq_key = ?",
                    (task_id, step.key),
                ).fetchone():
                    raise InvalidPlan("continuation key already exists")
                _child(
                    db,
                    task,
                    step,
                    ids[step.key],
                    validation.human_gates.get(step.key, ()),
                    spec_version=version,
                )
                _link(db, ids[step.key], retained)
                _link(db, parent["id"], ids[step.key], "parent_rollup")
            for step in plan.children:
                for dependency in step.prerequisites:
                    _link(db, ids[step.key], ids[dependency.task], dependency.relation)
                for row in downstream:
                    if step.role != "human" and retained == task_id:
                        _link(db, row[0], ids[step.key])
            _check_dependencies(db, task["project_id"])
            _revision(
                db,
                task,
                revision_id,
                _timestamp(self.ledger._clock()),
                actor,
                "propose_split",
                {
                    "request_digest": _digest(payload),
                    "children": ids,
                    "write_scope": sorted(keep),
                },
                state=TaskState.READY if retained == task_id else TaskState.IN_PROGRESS,
                criteria=_criteria(plan.parent.acceptance),
                policy=policy,
            )
            db.execute(
                "UPDATE tasks SET write_scope_json = ? WHERE id = ?",
                (_json(sorted(keep)), task_id),
            )
            _mapping_rows(
                db, task_id, task["spec_version"] + 1, plan.acceptance_mappings, ids
            )
            return ids

    def revise_contract(
        self,
        parent_id: str,
        *,
        expected_version: int,
        key: str,
        actor: str,
        reason: str,
        contracts: dict[str, str],
        acceptance: tuple[Criterion, ...],
        mappings: tuple[Mapping, ...],
        child_acceptance: dict[str, tuple[Criterion, ...]],
    ) -> dict[str, str]:
        """Apply a trusted contract decision. Contract and child keys are ledger task IDs.

        Require updated assertions for every affected implementation, including
        already integrated work. Callers can explicitly retain still-valid criteria.
        """
        payload = {
            "contracts": contracts,
            "acceptance": _criteria(acceptance),
            "mappings": [mapping.model_dump(mode="json") for mapping in mappings],
            "child_acceptance": {
                task: _criteria(criteria) for task, criteria in child_acceptance.items()
            },
            "reason": reason,
        }
        with self.ledger._write() as db:
            parent = _row(db, parent_id)
            revision_id, retry = _retry(db, "contract", parent_id, key, payload)
            if retry is not None:
                return retry["amendments"]
            _check_version(_task(db, parent_id), expected_version)
            if parent["state"] not in _IN_FLIGHT | {TaskState.WAITING_HUMAN}:
                raise InvalidTransition(
                    "contract revision requires an executing parent"
                )
            if (
                not actor.strip()
                or not reason.strip()
                or not contracts
                or any(not text.strip() for text in contracts.values())
            ):
                raise InvalidPlan(
                    "revision requires a contract change, actor and reason"
                )
            policy = _task_policy(parent)
            old_contracts = policy.get("contracts", {})
            if any(
                text.strip() == old_contracts.get(task, "").strip()
                for task, text in contracts.items()
            ):
                raise InvalidPlan(
                    "each changed contract must differ from its previous version"
                )
            direct = db.execute(
                "SELECT t.* FROM tasks t JOIN task_dependencies d ON t.id = d.blocker_task_id "
                "WHERE d.task_id = ? AND d.relation_type = 'parent_rollup' ORDER BY t.id",
                (parent_id,),
            ).fetchall()
            children = {child["id"]: child for child in direct}
            upstream = {}
            for original in contracts:
                if (
                    original not in children
                    or children[original]["archetype"] != "contract"
                ):
                    raise InvalidPlan("changed contract must belong to the parent plan")
                upstream[original] = policy.get("active_contracts", {}).get(
                    original, original
                )
            dependencies = db.execute(
                "SELECT d.task_id, d.blocker_task_id FROM task_dependencies d "
                "JOIN tasks t ON t.id = d.blocker_task_id WHERE t.project_id = ? "
                "AND d.relation_type IN (?, ?)",
                (parent["project_id"], *BLOCKING),
            ).fetchall()
            affected = set(upstream.values())
            while True:
                updated = affected | {
                    edge["task_id"]
                    for edge in dependencies
                    if edge["blocker_task_id"] in affected
                }
                if updated == affected:
                    break
                affected = updated
            if not affected <= children.keys():
                raise InvalidPlan(
                    "contract change affects tasks outside the parent plan"
                )
            if set(child_acceptance) != affected:
                raise InvalidPlan(
                    "revision requires explicit acceptance for all affected tasks"
                )
            for criteria in (acceptance, *child_acceptance.values()):
                if (
                    not criteria
                    or len({a.id for a in criteria}) != len(criteria)
                    or not all(criterion_executable(a) for a in criteria)
                ):
                    raise InvalidPlan("revision needs distinct, executable assertions")
            version = parent["spec_version"] + 1
            integration = _integration(db, parent, self.worktree)
            project_policy = db.execute(
                "SELECT policy_json FROM projects WHERE id = ?", (parent["project_id"],)
            ).fetchone()[0]
            policy_actions = frozenset(
                json.loads(project_policy).get("humanGateActions", [])
            )
            revision_checks = [(parent, acceptance)] + [
                (children[task_id], child_acceptance[task_id])
                for task_id in sorted(affected)
            ]
            scope = project_scope(db, parent["project_id"])
            checkpoints = [
                rule.criterion() for rule in scope if rule.kind == "invariant"
            ]
            for task, criteria in revision_checks:
                task_policy = _task_policy(task)
                if task_policy.get("deprecated_scope") or task_policy.get(
                    "deferred_scope"
                ):
                    raise InvalidPlan(
                        "contract revision includes a task parked by project scope"
                    )
                check = Step(
                    key="revision",
                    title=task["title"],
                    acceptance=criteria,
                    write_scope=tuple(json.loads(task["write_scope_json"])),
                )
                prior_checks = json.loads(task["acceptance_criteria_json"])
                if any(
                    item in prior_checks and item not in _criteria(criteria)
                    for item in checkpoints
                ):
                    raise InvalidPlan(
                        "contract revision must preserve project invariant checkpoints"
                    )
                check_scope_step(
                    scope,
                    check,
                    text=(
                        task["raw_request"],
                        task["description"],
                        *contracts.values(),
                    ),
                    tags=task_policy.get("scope_tags", ()),
                )
                if task["archetype"] != "human" and (
                    gate_actions(check, policy_actions)
                    or any(a.method == "manual" for a in criteria)
                ):
                    raise InvalidPlan(
                        "revised automated assertions cannot introduce a human action"
                    )
            amendments = {}
            targets = {child["seq_key"]: child["id"] for child in direct}
            prior_contracts = {
                active: original for original, active in upstream.items()
            }
            for task_id in sorted(affected):
                child = children[task_id]
                original = prior_contracts.get(task_id, task_id)
                contract = contracts.get(original)
                if child["state"] == TaskState.DONE:
                    self._check_merge_evidence(db, child, integration)
                    seq_key = child["seq_key"] + "-amend"
                    if original != task_id or seq_key in targets:
                        seq_key = children[original]["seq_key"] + f"-amend-v{version}"
                    if len(seq_key) > 64:
                        raise InvalidPlan(
                            "amendment key exceeds the plan key length limit"
                        )
                    step = Step(
                        key=seq_key,
                        title=f"{child['title']} ({seq_key})",
                        role=child["archetype"] or "implementation",
                        write_scope=tuple(json.loads(child["write_scope_json"])),
                        acceptance=child_acceptance[task_id],
                    )
                    amended_id = _digest(revision_id, task_id)
                    _child(
                        db,
                        parent,
                        step,
                        amended_id,
                        _task_policy(child).get("humanGateActions", ()),
                        spec_version=version,
                        priority=2,
                        description=contract if contract is not None else reason,
                        policy={"amends": task_id, "parent_spec_version": version},
                    )
                    _link(db, parent_id, amended_id, "parent_rollup")
                    amendments[task_id] = amended_id
                    targets[seq_key] = amended_id
                else:
                    state = child["state"]
                    drift = state in _IN_FLIGHT or _task_policy(child).get(
                        "spec_drift", False
                    )
                    if drift and state != TaskState.WAITING_HUMAN:
                        state = TaskState.BLOCKED
                    _revision(
                        db,
                        child,
                        _digest(revision_id, task_id),
                        _timestamp(self.ledger._clock()),
                        actor,
                        reason,
                        {"contract": contract},
                        state=state,
                        criteria=_criteria(child_acceptance[task_id]),
                        policy={
                            **_task_policy(child),
                            "spec_drift": drift,
                            "parent_spec_version": version,
                        },
                    )
                    if contract is not None:
                        db.execute(
                            "UPDATE tasks SET description = ? WHERE id = ?",
                            (contract, task_id),
                        )
            for edge in dependencies:
                dependent, blocker = edge
                if dependent in affected:
                    revised = amendments.get(dependent, dependent)
                    if revised != dependent or blocker in amendments:
                        _link(db, revised, amendments.get(blocker, blocker))
            _check_dependencies(db, parent["project_id"])
            errors = mapping_errors(acceptance, mappings, set(targets))
            if errors:
                raise InvalidPlan("; ".join(errors))
            superseded = set(amendments) | {
                _task_policy(child).get("amends") for child in children.values()
            }
            if any(
                mapping.layer == "subtask" and targets[mapping.task] in superseded
                for mapping in mappings
            ):
                raise InvalidPlan(
                    "new mappings must reference the amendment of a superseded task"
                )
            _mapping_rows(db, parent_id, version, mappings, targets)
            _revision(
                db,
                parent,
                revision_id,
                _timestamp(self.ledger._clock()),
                actor,
                reason,
                {
                    "request_digest": _digest(payload),
                    "amendments": amendments,
                    "contracts": contracts,
                },
                state=TaskState.WAITING_HUMAN
                if parent["state"] == TaskState.WAITING_HUMAN
                else TaskState.IN_PROGRESS,
                criteria=_criteria(acceptance),
                policy={
                    **policy,
                    "contracts": {**old_contracts, **contracts},
                    "active_contracts": {
                        **policy.get("active_contracts", {}),
                        **{
                            original: amendments.get(active, active)
                            for original, active in upstream.items()
                        },
                    },
                },
            )
            return amendments

    def claim_task(self, task_id: str, *, expected_version: int):
        # Exit the SQLite transaction before releasing a prepared Git ref lock.
        with ExitStack() as ref_guard, self.ledger._write() as db:
            task = _row(db, task_id)
            snapshot = _task(db, task_id)
            _check_version(snapshot, expected_version)
            policy = _task_policy(task)
            if (
                task["archetype"] == "human"
                or policy.get("humanGateActions")
                or (
                    task["state"] != TaskState.READY
                    and not (
                        task["state"] == TaskState.BLOCKED and policy.get("spec_drift")
                    )
                )
            ):
                raise InvalidTransition("task is not eligible for an execution claim")
            _unblocked(db, task_id)
            integration = self._check_amendment_dependencies(db, task, policy)
            if policy.get("spec_drift"):
                del policy["spec_drift"]
                db.execute(
                    "UPDATE tasks SET policy_override_json = ? WHERE id = ?",
                    (_json(policy), task_id),
                )
            _set_state(db, snapshot, TaskState.IN_PROGRESS)
            if integration is not None:
                ref, tip = integration
                try:
                    ref_guard.enter_context(hold_ref(self.worktree, ref, tip))
                except (OSError, subprocess.SubprocessError, ValueError) as error:
                    raise VersionConflict(
                        "integration changed or could not be locked during the execution claim"
                    ) from error
            return _task(db, task_id)

    def _check_amendment_dependencies(self, db, task, policy) -> tuple[str, str] | None:
        # Dispatcher reservation and planner claims share this entry.
        project_scope(db, task["project_id"])
        if policy.get("deprecated_scope") or policy.get("deferred_scope"):
            raise InvalidPlan("project scope parked this task")
        # Ordinary blockers keep their state-only rule. An amendment must also
        # be integrated, even when reached through a completed intermediary.
        amendments = db.execute(
            """
            WITH RECURSIVE blockers(id) AS (
                SELECT blocker_task_id FROM task_dependencies
                WHERE task_id = ? AND relation_type IN (?, ?)
                UNION
                SELECT d.blocker_task_id FROM task_dependencies d
                JOIN blockers b ON b.id = d.task_id WHERE d.relation_type IN (?, ?)
            )
            SELECT t.* FROM tasks t JOIN blockers b ON b.id = t.id
            WHERE json_type(t.policy_override_json, '$.amends') IS NOT NULL
            ORDER BY t.id
            """,
            (task["id"], *BLOCKING, *BLOCKING),
        ).fetchall()
        if not amendments:
            return None

        try:
            ref = _integration_ref(db, task, self.worktree)
            integration = _integration_tip(self.worktree, ref)
        except (OSError, subprocess.SubprocessError) as error:
            raise InvalidTransition(
                "cannot read integration for execution claim"
            ) from error
        parent_version = policy.get("parent_spec_version")
        for amendment in amendments:
            amendment_version = _task_policy(amendment).get("parent_spec_version")
            if (
                amendment["project_id"] != task["project_id"]
                or type(amendment_version) is not int
                or not 1 <= amendment_version <= amendment["spec_version"]
                or (
                    amendment["parent_task_id"] == task["parent_task_id"]
                    and parent_version is not None
                    and (
                        type(parent_version) is not int
                        or amendment_version > parent_version
                    )
                )
            ):
                raise InvalidTransition(
                    "dependency amendment belongs to an incompatible version"
                )
            if amendment["state"] != TaskState.DONE:
                raise InvalidTransition(
                    f"{amendment['id']} is an unfinished dependency amendment"
                )
            try:
                self._check_merge_evidence(db, amendment, integration)
            except (OSError, subprocess.SubprocessError) as error:
                raise InvalidTransition(
                    "cannot verify amendment on current integration"
                ) from error
        return ref, integration

    def receive_result(
        self, task_id: str, run_id: str, epoch: int, head_sha: str
    ) -> bool:
        """Accept a current builder receipt, or archive a stale receipt without progression."""
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head_sha):
            raise ValueError("receipt requires an exact commit SHA")
        with self.ledger._write() as db:
            task = _row(db, task_id)
            try:
                run = _run(db, task, run_id, epoch)
            except VersionConflict:
                run = db.execute(
                    "SELECT spec_version FROM runs WHERE id = ? AND task_id = ? "
                    "AND fencing_epoch = ?",
                    (run_id, task_id, epoch),
                ).fetchone()
                if run is None:
                    raise
                db.execute(
                    "INSERT OR IGNORE INTO evidences (id, task_id, run_id, spec_version, kind, "
                    "commit_sha, passed, summary) VALUES (?, ?, ?, ?, 'stale_receipt', ?, 0, ?)",
                    (
                        _digest("stale_receipt", task_id, run_id, epoch, head_sha),
                        task_id,
                        run_id,
                        run["spec_version"],
                        head_sha,
                        "Archived stale planner receipt",
                    ),
                )
                return False
            if run["role"] not in {WorkerRole.BUILDER, WorkerRole.FIX}:
                raise InvalidTransition("result requires a builder or fix run")
            if (
                run["dispatch_state"] == DispatchState.COMPLETED
                and run["head_commit"] == head_sha
            ):
                return True
            if (
                run["dispatch_state"] != DispatchState.RUNNING
                or task["state"] != TaskState.IN_PROGRESS
            ):
                raise InvalidTransition("receipt is not from a running task")
            if _task_policy(task).get("plan_children"):
                raise InvalidTransition(
                    "aggregate parent requires independent integration verification"
                )
            _unblocked(db, task_id)
            db.execute(
                "UPDATE runs SET dispatch_state = ?, head_commit = ? WHERE id = ?",
                (DispatchState.COMPLETED, head_sha, run_id),
            )
            _set_state(db, _task(db, task_id), TaskState.IN_REVIEW)
            return True

    def authorize_merge(
        self, task_id: str, run_id: str, epoch: int, *, expected_version: int
    ):
        """Fence the candidate before a merge coordinator puts it on the merge queue."""
        with self.ledger._write() as db:
            task = _row(db, task_id)
            run = _run(db, task, run_id, epoch)
            snapshot = _task(db, task_id)
            _check_version(snapshot, expected_version)
            self._require_candidate(db, task, run)
            if task["state"] != TaskState.IN_REVIEW:
                raise InvalidTransition("candidate is not in review")
            _set_state(db, snapshot, TaskState.MERGING)
            return _task(db, task_id)

    def record_merge(
        self,
        task_id: str,
        run_id: str,
        epoch: int,
        merge_sha: str,
        *,
        expected_version: int,
        advance_ref: Callable[[str, str], None] | None = None,
    ):
        """Record an integrated candidate, optionally running the coordinator's CAS.

        The coordinator supplies the verified candidate and the compare-and-swap
        operation. Execute its ref advance while the ledger write lock guards the
        current spec and epoch. A retry can reconcile a ref that already advanced.
        """
        with self.ledger._write() as db:
            task = _row(db, task_id)
            run = _run(db, task, run_id, epoch)
            identity = _digest("planner_merge", task_id, run_id, merge_sha)
            if db.execute(
                "SELECT 1 FROM evidences WHERE id = ?", (identity,)
            ).fetchone():
                return _task(db, task_id)
            snapshot = _task(db, task_id)
            _check_version(snapshot, expected_version)
            self._require_candidate(db, task, run)
            if task["state"] != TaskState.MERGING:
                raise InvalidTransition("candidate is not authorized for merge")
            current = _integration(db, task, self.worktree)
            if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", merge_sha):
                raise ValueError("merge requires an exact commit SHA")
            if not _ancestor(self.worktree, run["head_commit"], merge_sha):
                raise InvalidTransition(
                    "candidate was not included in the given integration commit"
                )
            if not _ancestor(self.worktree, merge_sha, current):
                if advance_ref is None or not _ancestor(
                    self.worktree, current, merge_sha
                ):
                    raise InvalidTransition("candidate is absent from integration")
                advance_ref(current, merge_sha)
                current = _integration(db, task, self.worktree)
                if current != merge_sha:
                    raise VersionConflict(
                        "integration CAS did not produce the candidate commit"
                    )
            db.execute(
                "INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary) "
                "VALUES (?, ?, ?, ?, 'planner_merge', ?, 1, 'Integrated candidate')",
                (identity, task_id, run_id, task["spec_version"], merge_sha),
            )
            _set_state(db, snapshot, TaskState.DONE)
            return _task(db, task_id)

    @staticmethod
    def _require_candidate(db, task, run):
        if (
            run["role"] not in {WorkerRole.BUILDER, WorkerRole.FIX}
            or run["dispatch_state"] != DispatchState.COMPLETED
            or not run["head_commit"]
            or _task_policy(task).get("plan_children")
        ):
            raise InvalidTransition("task has no eligible merge candidate")
        _unblocked(db, task["id"])

    def _check_merge_evidence(self, db, task, integration):
        workspace = _task_policy(task).get("workspace_run", {})
        if workspace.get("status") == "done" and workspace.get("run") and workspace.get("head"):
            promotion = db.execute("""
                SELECT e.commit_sha FROM evidences e
                JOIN evidences v ON v.id = json_extract(CASE WHEN json_valid(e.summary) THEN e.summary END,
                                                         '$.review_evidence_id')
                  AND v.task_id = e.task_id AND v.spec_version = e.spec_version
                WHERE e.task_id=? AND e.spec_version=? AND e.kind='refinery' AND e.passed=1
                  AND e.commit_sha=? AND json_extract(e.summary,'$.status')='promoted'
                  AND v.kind='independent_review' AND v.passed=1
                  AND json_extract(CASE WHEN json_valid(v.summary) THEN v.summary END,'$.source')='workspace_host'
                  AND json_extract(v.summary,'$.thread')=? AND json_extract(v.summary,'$.run')=?
                  AND json_extract(v.summary,'$.builder_head')=?
            """, (task["id"], task["spec_version"], workspace.get("integration"),
                  workspace["thread"], workspace["run"], workspace["head"])).fetchone()
            if (promotion and _ancestor(self.worktree, workspace["head"], promotion[0])
                    and _ancestor(self.worktree, promotion[0], integration)):
                return
        merges = db.execute(
            """
            SELECT e.commit_sha, r.head_commit FROM evidences e JOIN runs r ON r.id = e.run_id
            WHERE e.task_id = ? AND e.spec_version = ? AND e.kind = 'planner_merge'
            AND e.passed = 1 AND r.dispatch_state = 'completed' AND r.is_drill = 0
            AND r.observation_status = 'verified' AND r.role IN ('builder', 'fix')
            AND r.head_commit IS NOT NULL
            """,
            (task["id"], task["spec_version"]),
        ).fetchall()
        if not any(
            _ancestor(self.worktree, merge, integration)
            and _ancestor(self.worktree, head, merge)
            for merge, head in merges
        ):
            raise InvalidTransition(
                f"{task['id']} has no merge evidence on current integration"
            )

    def verify_parent(
        self,
        parent_id: str,
        run_id: str,
        epoch: int,
        commit_sha: str,
        *,
        expected_version: int,
        results: dict[str, bool],
    ) -> bool:
        """Record full independent verification of the exact current integration commit."""
        with self.ledger._write() as db:
            parent = _row(db, parent_id)
            snapshot = _task(db, parent_id)
            run = _run(db, parent, run_id, epoch)
            if run["role"] != WorkerRole.VERIFIER or run["head_commit"] != commit_sha:
                raise InvalidTransition(
                    "parent requires a verifier on the exact integration commit"
                )
            integration = _integration(db, parent, self.worktree)
            if integration != commit_sha:
                raise VersionConflict("integration advanced before final verification")
            identity = _digest("parent_verification", parent_id, run_id, commit_sha)
            prior = db.execute(
                "SELECT summary, passed FROM evidences WHERE id = ?", (identity,)
            ).fetchone()
            if prior is not None:
                if prior["summary"] != _json(results):
                    raise VersionConflict(
                        "verifier already returned a different result"
                    )
                return bool(prior["passed"])
            _check_version(snapshot, expected_version)
            if (
                parent["state"] != TaskState.IN_PROGRESS
                or run["dispatch_state"] != DispatchState.RUNNING
            ):
                raise InvalidTransition("parent and verifier must both be executing")
            children = db.execute(
                "SELECT t.* FROM tasks t JOIN task_dependencies d ON t.id = d.blocker_task_id "
                "WHERE d.task_id = ? AND d.relation_type = 'parent_rollup'",
                (parent_id,),
            ).fetchall()
            if not children or any(
                child["state"] != TaskState.DONE for child in children
            ):
                raise InvalidTransition("parent still has unfinished children")
            for child in children:
                if child["archetype"] != "human":
                    self._check_merge_evidence(db, child, integration)
            criteria = {
                item["id"] for item in json.loads(parent["acceptance_criteria_json"])
            }
            mappings = db.execute(
                "SELECT parent_criterion_id, covered_by_task_id, verification_layer "
                "FROM acceptance_mappings WHERE parent_task_id = ? AND spec_version = ?",
                (parent_id, parent["spec_version"]),
            ).fetchall()
            valid_children = {child["id"] for child in children}
            if (
                not criteria
                or criteria != results.keys()
                or {row[0] for row in mappings} != criteria
                or any(type(passed) is not bool for passed in results.values())
                or any(
                    row[1] not in valid_children
                    if row[2] == "subtask"
                    else row[1] != parent_id
                    for row in mappings
                )
            ):
                raise InvalidPlan("verifier must report every mapped current assertion")
            for criterion, passed in results.items():
                db.execute(
                    "UPDATE acceptance_mappings SET status = ? WHERE parent_task_id = ? "
                    "AND spec_version = ? AND parent_criterion_id = ?",
                    (
                        "passed" if passed else "failed",
                        parent_id,
                        parent["spec_version"],
                        criterion,
                    ),
                )
            passed = all(results.values())
            db.execute(
                "INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary) "
                "VALUES (?, ?, ?, ?, 'parent_verification', ?, ?, ?)",
                (
                    identity,
                    parent_id,
                    run_id,
                    parent["spec_version"],
                    commit_sha,
                    passed,
                    _json(results),
                ),
            )
            db.execute(
                "UPDATE runs SET dispatch_state = ? WHERE id = ?",
                (DispatchState.COMPLETED, run_id),
            )
            if passed:
                _set_state(db, snapshot, TaskState.IN_REVIEW)
            return passed


def derivation_limit(db, task):
    if task["state"] == TaskState.CANCELLED:
        return "原任务已归档。"
    if task["recursion_depth"]:
        return "派生卡已处于深度 1，后续处置需要人工确认。"
    count = db.execute("SELECT count(*) FROM tasks WHERE origin_task_id=?", (task["id"],)).fetchone()[0]
    if count >= 2:
        return "原任务已有 2 张派生卡，后续处置需要人工确认。"
    return None


def hold_automation(db, task, policy, *, kind, reason, now, source=None):
    from ..memory.signals import record_friction

    details = {"kind": kind, "reason": reason}
    if kind == "budget_exceeded":
        details["options"] = ["换模型重试", "人工带证收口", "暂缓"]
    record_friction(db, task_id=task["id"], spec_version=task["spec_version"],
                    kind=kind, source=source or kind, details=details, created_at=now)
    policy["automation_hold"] = details
    policy["execution_blocker"] = reason
    if job := policy.get("workspace_run"):
        if job["status"] not in ("starting", "running", "waiting", "stopping"):
            job.update(status="failed", failure_kind=kind, reason=reason, next_action=None)
    db.execute("UPDATE tasks SET state='WaitingHuman',policy_override_json=?,version=version+1 "
               "WHERE id=? AND state!='Cancelled' AND (state!='WaitingHuman' OR policy_override_json!=?)",
               (_json(policy), task["id"], _json(policy)))


def allow_derivation(db, task, *, now, policy=None, reason=None):
    reason = reason or derivation_limit(db, task)
    if not reason:
        return True
    if task["state"] != TaskState.CANCELLED:
        root = _row(db, task["origin_task_id"]) if task["origin_task_id"] else task
        if root["state"] != TaskState.CANCELLED:
            hold_automation(db, root, policy if policy is not None and root["id"] == task["id"]
                            else _task_policy(root), kind="recursion_capped", reason=reason, now=now)
    return False


def observe_harness_failure(db, task, code, *, source, now, policy=None):
    from ..memory.signals import _PLATFORM_CAPABILITIES, FrictionKind, record_friction

    signal = record_friction(
        db, task_id=task["id"], spec_version=task["spec_version"], kind=FrictionKind.HARNESS_FAILURE,
        source=source, details={"fingerprint": code}, created_at=now,
    )
    title = _PLATFORM_CAPABILITIES.get(code)
    if not title or task["recursion_depth"] or task["state"] == TaskState.CANCELLED:
        return
    project = db.execute("SELECT id FROM projects WHERE slug='autoloop-engine' AND client_scope=?",
                         (task["client_scope"],)).fetchone()
    if not project or project["id"] == task["project_id"]:
        return
    occurrences = db.execute("""
        SELECT count(DISTINCT f.task_id) FROM friction_signals f
        JOIN tasks t ON t.id=f.task_id
        WHERE t.client_scope=? AND t.project_id!=? AND t.recursion_depth=0
          AND f.kind='harness_failure' AND json_extract(f.details_json, '$.fingerprint')=?
    """, (task["client_scope"], project["id"], code)).fetchone()[0]
    if code == "dependency_service_unavailable" and occurrences < 2:
        return
    existing = db.execute("""
        SELECT id,policy_override_json FROM tasks
        WHERE project_id=? AND source_type='platform_proposal' AND state NOT IN ('Done','Cancelled')
          AND json_extract(policy_override_json,'$.platform_fingerprint')=?
    """, (project["id"], code)).fetchone()
    if existing:
        policy = _task_policy(existing)
        if signal not in policy["platform_signals"]:
            policy["platform_signals"].append(signal)
            policy["platform_occurrences"] += 1
            db.execute("UPDATE tasks SET policy_override_json=?,version=version+1 WHERE id=?",
                       (_json(policy), existing["id"]))
        return
    if not allow_derivation(db, task, now=now, policy=policy):
        return
    db.execute("""
        INSERT INTO tasks(id,project_id,client_scope,title,description,state,source_type,
                          origin_task_id,recursion_depth,policy_override_json)
        VALUES(?,?,?,?,?,'Inbox','platform_proposal',?,1,?)
    """, (_digest("platform-proposal", project["id"], code, signal, now), project["id"], task["client_scope"],
          title, "请确认平台能力缺口及验收条件，再安排执行。", task["id"],
          _json({"platform_fingerprint": code, "platform_occurrences": 1, "platform_signals": [signal]})))

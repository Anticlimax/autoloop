"""Transactional task transitions and single-use approvals.

The execution caller supplies the intended scope and verified human identity.
Call consume_approval at the execution boundary, before performing the action.
"""

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ..inbox.anti_noise import (
    HUMAN_DECISIONS,
    METADATA,
    HumanGateRejected,
    UpstreamPending,
    WaitingState,
    clear_upstream_wait,
    gate_options,
    gate_waiting_state,
    remember_upstream_wait,
    remove_metadata,
)
from ..models import (
    ActionKind,
    ApprovalScope,
    GateType,
    JSONObject,
    JSONValue,
    ProjectBot,
    TaskSnapshot,
    TaskState,
    VerificationReceipt,
    VerificationTier,
)
from ..sandbox.scanner import SecretScanner
from .activity import ACTIVITY_SQL
from .schema import (
    BACKFILL_TASK_COLUMNS_SQL,
    BACKFILL_WEB_APPROVALS_SQL,
    BOARD_PROPOSALS_SQL,
    GRAPH_EDITS_SQL,
    HUMAN_BRIEF_COLUMN,
    LOCAL_DELIVERY_COLUMN,
    PROJECT_MEMORY_INDEXES,
    REFLECTION_SQL,
    SCHEMA_SQL,
    SCHEMA_VERSION,
    TASK_COLUMN_DEFINITIONS,
    TASK_COLUMN_TRIGGERS,
    TASK_COLUMNS,
    TASK_LINEAGE_SQL,
    TASK_NOTES_SQL,
    VERIFICATION_RECEIPTS_SQL,
    VERIFICATION_TIER_COLUMN,
    WEB_APPROVAL_COLUMNS,
    WEB_DECISION_COLUMNS,
    WEB_DECISION_SQL,
)


class VersionConflict(RuntimeError):
    """The task changed after the caller read it."""


class InvalidTransition(ValueError):
    """The requested task state change is unavailable."""


class ApprovalDenied(ValueError):
    """The exact requested action lacks an eligible approval."""


_TRANSITIONS = {
    TaskState.INBOX: {TaskState.BACKLOG, TaskState.TODO, TaskState.READY},
    TaskState.BACKLOG: {TaskState.TODO},
    TaskState.TODO: {TaskState.READY},
    TaskState.READY: {TaskState.IN_PROGRESS},
    TaskState.IN_PROGRESS: {TaskState.IN_REVIEW, TaskState.BLOCKED},
    TaskState.IN_REVIEW: {TaskState.IN_PROGRESS, TaskState.MERGING},
    TaskState.MERGING: {TaskState.DONE, TaskState.IN_PROGRESS},
}
_GATE_ORIGIN = {
    GateType.PLAN: TaskState.IN_PROGRESS,
    GateType.DECISION: TaskState.IN_PROGRESS,
    GateType.CREDENTIAL: TaskState.IN_PROGRESS,
    GateType.ACCEPTANCE: TaskState.IN_REVIEW,
    GateType.RELEASE: TaskState.IN_REVIEW,
    GateType.PREVIEW: TaskState.IN_REVIEW,
}
_GATE_ACTIONS = {
    GateType.PLAN: {ActionKind.APPROVE_PLAN},
    GateType.DECISION: {
        ActionKind.APPROVE_DECISION,
        ActionKind.APPROVE_MODEL_ESCALATION,
        ActionKind.APPROVE_EVOLUTION_PATCH,
    },
    GateType.CREDENTIAL: {ActionKind.PROVIDE_CREDENTIAL},
    GateType.ACCEPTANCE: {ActionKind.APPROVE_ACCEPTANCE_CLOSE},
    GateType.RELEASE: {ActionKind.APPROVE_TARGET_RELEASE},
    GateType.PREVIEW: {ActionKind.APPROVE_PREVIEW},
}
_COMMIT_ACTIONS = {
    ActionKind.APPROVE_PREVIEW,
    ActionKind.APPROVE_TARGET_RELEASE,
    ActionKind.APPROVE_ACCEPTANCE_CLOSE,
}


def _json(value: JSONValue) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("ledger timestamps must have a time zone")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _scope_values(scope: ApprovalScope) -> tuple[str, str, str | None, str]:
    if type(scope.spec_version) is not int or scope.spec_version < 1:
        raise ApprovalDenied("approval requires a positive integer spec version")
    if scope.exact_commit_sha is None and scope.action_kind in _COMMIT_ACTIONS:
        raise ApprovalDenied("this action requires an exact commit")
    if scope.exact_commit_sha is not None and not re.fullmatch(
        r"(?:[0-9a-f]{40}|[0-9a-f]{64})", scope.exact_commit_sha
    ):
        raise ApprovalDenied("expected a full Git commit SHA")
    if not scope.approver_id.strip() or not scope.target_env.strip():
        raise ApprovalDenied("approval requires an approver and target environment")
    if not isinstance(scope.scope_json, dict):
        raise ApprovalDenied("approval scope must be a JSON object")
    if scope.action_kind == ActionKind.PROVIDE_CREDENTIAL:
        step = scope.scope_json.get("step_id")
        if not isinstance(step, str) or not step.strip():
            raise ApprovalDenied("credential approval requires a step_id")
    try:
        encoded = _json(scope.scope_json)
        decoded = json.loads(encoded)
    except (TypeError, ValueError) as error:
        raise ApprovalDenied("approval scope must contain JSON values") from error
    if decoded != scope.scope_json:
        raise ApprovalDenied("approval scope must contain JSON values")
    return (
        scope.approver_id,
        scope.target_env,
        scope.exact_commit_sha,
        encoded,
    )


def _stored_scope(row: sqlite3.Row) -> tuple[str, str, str | None, str]:
    return (
        row["approver_id"],
        row["target_env"],
        row["exact_commit_sha"],
        row["scope_json"],
    )


def _add_missing_columns(
    db: sqlite3.Connection, table: str, definitions: tuple[str, ...]
) -> None:
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
    for definition in definitions:
        if definition.split()[0].strip('"') not in columns:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def _needs_task_columns(db: sqlite3.Connection) -> bool:
    columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
    triggers = {
        row["name"]
        for row in db.execute("SELECT name FROM sqlite_schema WHERE tbl_name = 'tasks' AND type = 'trigger'")
    }
    return not (columns.issuperset(TASK_COLUMNS) and triggers.issuperset(TASK_COLUMN_TRIGGERS))


def _backup_before_task_columns(path: Path) -> None:
    # The caller holds the write lock. A separate reader captures the last
    # committed state, including any WAL pages, without touching the migration.
    backup = path.with_name(f"{path.name}.before-task-columns-{uuid4().hex}.sqlite3")
    with TemporaryDirectory(prefix=".task-columns-", dir=path.parent) as directory:
        staged = Path(directory) / backup.name
        staged.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(staged)) as snapshot:
                source.backup(snapshot)
                if snapshot.execute("PRAGMA quick_check").fetchone() != ("ok",):
                    raise RuntimeError("task column migration backup failed integrity check")
        staged.replace(backup)


def _migrate_task_lineage(db, *, existing):
    if existing:
        # SQLite cannot alter a CHECK constraint. Preserve the actual table
        # definition and every attached index and trigger across the rebuild.
        ddl = db.execute("SELECT sql FROM sqlite_schema WHERE name='tasks'").fetchone()[0]
        if "'Cancelled'" not in ddl:
            objects = db.execute(
                "SELECT sql FROM sqlite_schema WHERE tbl_name='tasks' AND type IN ('index','trigger') "
                "AND sql IS NOT NULL"
            ).fetchall()
            db.execute(ddl.replace("CREATE TABLE tasks", "CREATE TABLE tasks_v9", 1)
                       .replace("'Done'))", "'Done', 'Cancelled'))", 1))
            db.execute("INSERT INTO tasks_v9 SELECT * FROM tasks")
            db.execute("DROP TABLE tasks")
            db.execute("ALTER TABLE tasks_v9 RENAME TO tasks")
            for (statement,) in objects:
                db.execute(statement)
    _add_missing_columns(db, "tasks", (
        "origin_task_id TEXT REFERENCES tasks(id)",
        "recursion_depth INTEGER NOT NULL DEFAULT 0 CHECK (recursion_depth IN (0, 1))",
    ))
    # Keep lineage on the already deployed recovery and correction sources.
    # Historical children remain visible even if their root already exceeds the new limit.
    parents = dict(db.execute("""
        SELECT child.id, origin.id FROM tasks child JOIN tasks origin ON origin.id=CASE
            WHEN child.source_type IN ('graph_analysis','verification_defect') THEN child.source_ref
            ELSE json_extract(child.policy_override_json,'$.correction_of') END
        WHERE child.project_id=origin.project_id AND child.client_scope=origin.client_scope
    """))
    for child, root in parents.items():
        visited = {child}
        while root in parents and root not in visited:
            visited.add(root)
            root = parents[root]
        if root not in visited:
            db.execute("UPDATE tasks SET origin_task_id=?, recursion_depth=1 WHERE id=?", (root, child))
    for statement in TASK_LINEAGE_SQL:
        db.execute(statement)


def _task(db: sqlite3.Connection, task_id: str) -> TaskSnapshot:
    row = db.execute(
        "SELECT id, project_id, state, spec_version, version, verification_tier, origin_task_id, recursion_depth "
        "FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        raise KeyError(task_id)
    return TaskSnapshot(
        row["id"],
        row["project_id"],
        TaskState(row["state"]),
        row["spec_version"],
        row["version"],
        VerificationTier(row["verification_tier"]),
        row["origin_task_id"],
        row["recursion_depth"],
    )


def _check_version(task: TaskSnapshot, expected_version: int) -> None:
    if task.version != expected_version:
        raise VersionConflict(
            f"{task.id}: expected version {expected_version}, found {task.version}"
        )


def _set_state(db: sqlite3.Connection, task: TaskSnapshot, target: TaskState) -> None:
    updated = db.execute(
        "UPDATE tasks SET state = ?, version = version + 1 WHERE id = ? AND version = ?",
        (target, task.id, task.version),
    )
    if updated.rowcount != 1:
        raise VersionConflict(task.id)


def _matching_gate(
    db: sqlite3.Connection, gate_id: str, task: TaskSnapshot, scope: ApprovalScope
) -> sqlite3.Row:
    if task.project_id != scope.project_id or task.spec_version != scope.spec_version:
        raise ApprovalDenied(
            "approval project or spec version does not match the current task"
        )
    gate = db.execute(
        """
        SELECT * FROM decision_gates
        WHERE id = ? AND task_id = ? AND spec_version = ? AND status IN ('open', 'approved')
        """,
        (gate_id, task.id, task.spec_version),
    ).fetchone()
    if task.state != TaskState.WAITING_HUMAN or gate is None:
        raise ApprovalDenied("task does not have the requested active gate")
    if "business_choice" in json.loads(gate["scope_json"]):
        raise ApprovalDenied("business options cannot grant an approval")
    if gate["action_kind"] != scope.action_kind or _stored_scope(gate) != _scope_values(
        scope
    ):
        raise ApprovalDenied("requested action differs from the gate scope")
    if gate["gate_type"] in HUMAN_DECISIONS:
        _, metadata = remove_metadata(json.loads(gate["options_json"]))
        state = gate_waiting_state(db, gate, task.project_id, metadata)
        if state == WaitingState.UPSTREAM:
            # A state conflict must also block retries of previously recorded replies.
            raise InvalidTransition(
                "waiting_upstream: a new gate requires Done dependencies and a fresh version"
            )
    return gate


class Ledger:
    """File-backed SQLite ledger. Each operation owns its SQLite connection."""

    def __init__(
        self, path: str | Path, *, clock: Callable[[], datetime] | None = None, migrate: bool = True
    ):
        self.path = Path(path).resolve()
        self._clock = clock if clock is not None else lambda: datetime.now(UTC)
        if not migrate:
            if not self.path.is_file():
                raise ValueError("expected an existing ledger")
            return
        with closing(self._connect()) as db:
            mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise RuntimeError(f"SQLite WAL mode unavailable: {mode}")
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("PRAGMA legacy_alter_table = ON")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= SCHEMA_VERSION:
                raise RuntimeError(f"unsupported ledger schema version: {version}")
            # This migration adds only columns and triggers. Detect it by schema
            # shape so v9 Engine releases can still use the ledger on rollback.
            migrate_task_columns = _needs_task_columns(db)
            if version and migrate_task_columns:
                _backup_before_task_columns(self.path)
            if version == 0:
                db.executescript(SCHEMA_SQL)
            elif version == 1:
                db.execute(f"ALTER TABLE tasks ADD COLUMN {VERIFICATION_TIER_COLUMN}")
                db.execute(VERIFICATION_RECEIPTS_SQL)
            if version < 3:
                for table, definitions in WEB_DECISION_COLUMNS.items():
                    _add_missing_columns(db, table, definitions)
                for statement in WEB_DECISION_SQL:
                    db.execute(statement)
            if version < 4:
                _add_missing_columns(db, "approvals", WEB_APPROVAL_COLUMNS)
                db.execute(BACKFILL_WEB_APPROVALS_SQL)
            if version < 5:
                for statement in ACTIVITY_SQL:
                    db.execute(statement)
            if version < 6:
                db.execute(GRAPH_EDITS_SQL)
            if version < 7:
                _add_missing_columns(db, "tasks", (HUMAN_BRIEF_COLUMN,))
            if version < 8:
                for statement in TASK_NOTES_SQL:
                    db.execute(statement)
            if version < 9:
                _migrate_task_lineage(db, existing=version != 0)
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("task migration would leave inconsistent foreign keys")
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            if migrate_task_columns:
                _add_missing_columns(db, "tasks", TASK_COLUMN_DEFINITIONS)
                db.execute(BACKFILL_TASK_COLUMNS_SQL)
                for statement in TASK_COLUMN_TRIGGERS.values():
                    db.execute(statement)
            # Additive tables and event capture also work with the previous Engine.
            for statement in REFLECTION_SQL:
                db.execute(statement)
            db.execute(BOARD_PROPOSALS_SQL)
            # The additive local payload column stays compatible with v6 rollback.
            _add_missing_columns(db, "delivery_receipts", (LOCAL_DELIVERY_COLUMN,))
            for statement in PROJECT_MEMORY_INDEXES:
                db.execute(statement)
            db.execute("COMMIT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, autocommit=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA synchronous = FULL")
        return db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with closing(self._connect()) as db:
            # Closing the connection rolls back any unfinished transaction.
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")

    def create_project(
        self, project: ProjectBot, *, policy: JSONObject | None = None
    ) -> None:
        with self._write() as db:
            db.execute(
                """
                INSERT INTO projects (
                    id, slug, name, client_scope, repo_path, default_branch, integration_branch,
                    max_concurrent, paused, policy_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project.id,
                    project.slug,
                    project.name,
                    project.client_scope,
                    project.repo_path,
                    project.default_branch,
                    project.integration_branch,
                    project.max_concurrent,
                    project.paused,
                    _json(policy or {}),
                ),
            )

    def create_task(
        self,
        task_id: str,
        project_id: str,
        title: str,
        *,
        verification_tier: VerificationTier = VerificationTier.T1,
        business_topics: tuple[str, ...] = (),
        tracking_only: bool = False,
    ) -> TaskSnapshot:
        if type(tracking_only) is not bool:
            raise ValueError("tracking_only must be a boolean")
        if not isinstance(business_topics, (tuple, list)) or any(
            not isinstance(topic, str) or not topic.strip() for topic in business_topics
        ):
            raise ValueError("business topics must be nonempty labels")
        policy = {}
        if business_topics or tracking_only:
            policy[METADATA] = {
                "business_topics": sorted({topic.strip() for topic in business_topics}),
                "tracking_only": tracking_only,
            }
            SecretScanner().json_bytes(policy)
        with self._write() as db:
            inserted = db.execute(
                """
                INSERT INTO tasks (
                    id, project_id, title, client_scope, verification_tier, policy_override_json
                )
                SELECT ?, id, ?, client_scope, ?, ? FROM projects WHERE id = ?
                """,
                (
                    task_id,
                    title,
                    VerificationTier(verification_tier),
                    _json(policy),
                    project_id,
                ),
            )
            if inserted.rowcount != 1:
                raise KeyError(project_id)
            return _task(db, task_id)

    def get_task(self, task_id: str) -> TaskSnapshot:
        with closing(self._connect()) as db:
            return _task(db, task_id)

    def set_verification_tier(
        self, task_id: str, tier: VerificationTier, *, expected_version: int
    ) -> TaskSnapshot:
        with self._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            if task.state not in (
                TaskState.INBOX,
                TaskState.BACKLOG,
                TaskState.TODO,
                TaskState.READY,
            ):
                raise InvalidTransition(
                    "assign verification tier before execution starts"
                )
            db.execute(
                "UPDATE tasks SET verification_tier = ?, version = version + 1 WHERE id = ?",
                (VerificationTier(tier), task_id),
            )
            return _task(db, task_id)

    def verification_receipt(
        self, git_tree_sha: str, env_fingerprint: str, suite_name: str
    ) -> VerificationReceipt | None:
        with closing(self._connect()) as db:
            return self._verification_receipt(
                db, git_tree_sha, env_fingerprint, suite_name
            )

    @staticmethod
    def _verification_receipt(db, git_tree_sha, env_fingerprint, suite_name):
        row = db.execute(
            "SELECT * FROM verification_receipts "
            "WHERE git_tree_sha = ? AND env_fingerprint = ? AND suite_name = ?",
            (git_tree_sha, env_fingerprint, suite_name),
        ).fetchone()
        return VerificationReceipt(**dict(row)) if row is not None else None

    def record_verification_pass(
        self,
        git_tree_sha: str,
        env_fingerprint: str,
        suite_name: str,
        elapsed_seconds: float,
        *,
        evidence_path: str | None = None,
        refresh_evidence: bool = False,
    ) -> VerificationReceipt:
        """Store a successful suite result from a trusted execution caller."""
        if (
            not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", git_tree_sha)
            or not env_fingerprint.strip()
            or not suite_name.strip()
            or not 0 <= elapsed_seconds < float("inf")
        ):
            raise ValueError(
                "expected an exact tree, environment, suite and elapsed time"
            )
        key = (git_tree_sha, env_fingerprint, suite_name)
        with self._write() as db:
            db.execute(
                """
                INSERT INTO verification_receipts
                    (id, git_tree_sha, env_fingerprint, suite_name, elapsed_seconds, evidence_path)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (git_tree_sha, env_fingerprint, suite_name) DO NOTHING
                """,
                (uuid4().hex, *key, elapsed_seconds, evidence_path),
            )
            if refresh_evidence:
                db.execute("""UPDATE verification_receipts SET evidence_path=?, elapsed_seconds=?
                    WHERE git_tree_sha=? AND env_fingerprint=? AND suite_name=?""",
                    (evidence_path, elapsed_seconds, *key))
            return self._verification_receipt(db, *key)

    def transition_task(
        self, task_id: str, target: TaskState, *, expected_version: int
    ) -> TaskSnapshot:
        """Apply an ordinary state edge. Human gates and spec revisions have dedicated APIs."""
        with self._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            if target not in _TRANSITIONS.get(task.state, ()):
                raise InvalidTransition(f"{task.state} -> {target}")
            _set_state(db, task, target)
            return _task(db, task_id)

    def open_gate(
        self,
        gate_id: str,
        gate_type: GateType,
        scope: ApprovalScope,
        *,
        expected_version: int,
        action_headline: str,
        reason: str,
        resume_condition: str,
        options: list[JSONValue] | None = None,
        business_context: str | None = None,
        why_you_now: str | None = None,
        options_and_default: dict[str, str] | None = None,
        why_not_automated: str | None = None,
    ) -> TaskSnapshot:
        """Record trusted expected scope and enter WaitingHuman in one transaction."""
        scope_values = _scope_values(scope)
        if scope.action_kind not in _GATE_ACTIONS[gate_type]:
            raise ApprovalDenied("action is not allowed for this gate type")
        target = (
            TaskState.DONE
            if gate_type == GateType.ACCEPTANCE
            else TaskState.IN_PROGRESS
        )
        deferred = None
        with self._write() as db:
            task = _task(db, scope.task_id)
            _check_version(task, expected_version)
            if (
                task.project_id != scope.project_id
                or task.spec_version != scope.spec_version
            ):
                raise ApprovalDenied(
                    "gate project or spec version does not match the current task"
                )
            if task.state == TaskState.WAITING_HUMAN:
                # A spec revision invalidates the prior gate. Only a replacement
                # of the same type can restore the human checkpoint.
                prior = db.execute(
                    """
                    SELECT gate_type FROM decision_gates
                    WHERE task_id = ? AND spec_version < ?
                    ORDER BY spec_version DESC, rowid DESC LIMIT 1
                    """,
                    (task.id, task.spec_version),
                ).fetchone()
                active = db.execute(
                    "SELECT 1 FROM decision_gates WHERE task_id = ? AND spec_version = ?",
                    (task.id, task.spec_version),
                ).fetchone()
                if (
                    prior is None
                    or prior["gate_type"] != gate_type
                    or active is not None
                ):
                    raise InvalidTransition("waiting task requires its existing gate")
            elif task.state != _GATE_ORIGIN[gate_type]:
                raise InvalidTransition(
                    f"{gate_type} gate cannot be opened from {task.state}"
                )
            try:
                recorded_options = gate_options(
                    db,
                    task,
                    gate_type,
                    scope.exact_commit_sha,
                    scope.scope_json,
                    options,
                    business_context=business_context,
                    why_you_now=why_you_now,
                    options_and_default=options_and_default,
                    why_not_automated=why_not_automated,
                )
            except UpstreamPending as error:
                remember_upstream_wait(
                    db, task, scope.exact_commit_sha, scope.scope_json
                )
                deferred = error
            except HumanGateRejected as error:
                raise ApprovalDenied(str(error)) from error
            else:
                SecretScanner().json_bytes(recorded_options)
                db.execute(
                    """
                INSERT INTO decision_gates (
                    id, task_id, spec_version, gate_type, action_headline, reason, options_json,
                    resume_condition, target_resume_state, action_kind,
                    approver_id, target_env, exact_commit_sha, scope_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        gate_id,
                        task.id,
                        task.spec_version,
                        gate_type,
                        action_headline,
                        reason,
                        _json(recorded_options),
                        resume_condition,
                        target,
                        scope.action_kind,
                        *scope_values,
                    ),
                )
                if gate_type in HUMAN_DECISIONS:
                    clear_upstream_wait(db, task.id)
                _set_state(db, task, TaskState.WAITING_HUMAN)
                return _task(db, task.id)
        raise ApprovalDenied(str(deferred)) from deferred

    def record_approval(
        self,
        gate_id: str,
        scope: ApprovalScope,
        *,
        idempotency_key: str,
        expires_at: datetime,
    ) -> str:
        """Record an authenticated reply whose identity and scope match the gate."""
        if not idempotency_key.strip():
            raise ApprovalDenied("approval requires a reply idempotency key")
        expires = _timestamp(expires_at)
        with self._write() as db:
            now = _timestamp(self._clock())
            task = _task(db, scope.task_id)
            gate = _matching_gate(db, gate_id, task, scope)
            self._check_reply_key(db, idempotency_key)
            return self._grant(db, gate, task, idempotency_key, expires, now)

    @staticmethod
    def _check_reply_key(db, key: str) -> None:
        if db.execute(
            """
            SELECT 1 FROM approvals WHERE idempotency_key = ?
            UNION ALL SELECT 1 FROM decision_gates WHERE decision_key = ?
            """,
            (key, key),
        ).fetchone():
            raise ApprovalDenied("duplicate approval reply")

    @staticmethod
    def _can_confirm(db, gate, now: str) -> bool:
        if gate["status"] not in ("open", "approved"):
            return False
        approvals = db.execute(
            "SELECT * FROM approvals WHERE gate_id = ?", (gate["id"],)
        ).fetchall()
        if not approvals:
            return gate["status"] == "open"
        return not any(
            approval["consumed_at"] is not None
            or approval["expires_at"] > now
            or approval["action_kind"] != gate["action_kind"]
            or _stored_scope(approval) != _stored_scope(gate)
            for approval in approvals
        )

    @staticmethod
    def _grant(db, gate, task, key: str, expires: str, now: str) -> str:
        if expires <= now:
            raise ApprovalDenied("approval already expired")
        if not Ledger._can_confirm(db, gate, now):
            raise ApprovalDenied("gate already has an approval or its scope changed")
        approval_id = uuid4().hex
        db.execute(
            """
            INSERT INTO approvals (
                id, gate_id, project_id, task_id, spec_version, action_kind,
                approver_id, target_env, exact_commit_sha, scope_json,
                idempotency_key, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                approval_id,
                gate["id"],
                task.project_id,
                task.id,
                task.spec_version,
                gate["action_kind"],
                *_stored_scope(gate),
                key,
                expires,
                now,
            ),
        )
        db.execute(
            "UPDATE decision_gates SET status = 'approved' WHERE id = ?", (gate["id"],)
        )
        db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task.id))
        return approval_id

    def record_decision(
        self,
        gate_id: str,
        scope: ApprovalScope,
        *,
        option: str,
        note: str,
        device: str,
        key: str,
        expires_at: datetime,
    ) -> tuple[str, bool]:
        """Record the host-authorized reply and its grant, if any, together."""
        if (
            option not in ("A", "B")
            or not device.strip()
            or not key.strip()
            or scope.action_kind == ActionKind.PROVIDE_CREDENTIAL
        ):
            raise ApprovalDenied("invalid decision reply")
        SecretScanner().json_bytes([option, note, device, key])
        with self._write() as db:
            task = _task(db, scope.task_id)
            prior = db.execute(
                """
                WITH receipt AS (
                    SELECT gate_id, 'A' AS option, decision_note, decision_device
                    FROM approvals WHERE idempotency_key = ? AND decision_device IS NOT NULL
                    UNION ALL
                    SELECT id, 'B', decision_note, decision_device
                    FROM decision_gates WHERE decision_key = ? AND decision_option = 'B'
                )
                SELECT g.*, r.option AS reply_option, r.decision_note AS reply_note,
                       r.decision_device AS reply_device
                FROM receipt r JOIN decision_gates g ON g.id = r.gate_id
                """,
                (key, key),
            ).fetchone()
            if prior is not None:
                if (
                    prior["id"] != gate_id
                    or prior["task_id"] != scope.task_id
                    or task.project_id != scope.project_id
                    or prior["spec_version"] != scope.spec_version
                    or prior["action_kind"] != scope.action_kind
                    or _stored_scope(prior) != _scope_values(scope)
                    or (
                        prior["reply_option"],
                        prior["reply_note"],
                        prior["reply_device"],
                    )
                    != (option, note, device)
                ):
                    raise ApprovalDenied(
                        "decision reply conflicts with the recorded receipt"
                    )
                return prior["status"], True
            self._check_reply_key(db, key)
            gate = _matching_gate(db, gate_id, task, scope)
            now = _timestamp(self._clock())
            if option == "A":
                approval_id = self._grant(
                    db, gate, task, key, _timestamp(expires_at), now
                )
                db.execute(
                    "UPDATE approvals SET decision_note = ?, decision_device = ? WHERE id = ?",
                    (note, device, approval_id),
                )
                status = "approved"
            else:
                if not self._can_confirm(db, gate, now):
                    raise ApprovalDenied(
                        "gate already has an approval or its scope changed"
                    )
                status = "rejected"
                db.execute(
                    "UPDATE tasks SET updated_at = ? WHERE id = ?", (now, task.id)
                )
                if gate["gate_type"] == GateType.ACCEPTANCE:
                    from ..memory.signals import FrictionKind, record_friction

                    record_friction(
                        db, task_id=task.id, spec_version=task.spec_version,
                        kind=FrictionKind.INDEPENDENT_REVIEW_REJECTION, source=gate_id,
                        details={"reason": "human_acceptance_rejected"}, created_at=now,
                    )
            db.execute(
                """
                UPDATE decision_gates
                SET status = ?, decision_key = ?, decision_option = ?, decision_note = ?,
                    decision_device = ?, decided_at = ?
                WHERE id = ?
                """,
                (status, key, option, note, device, now, gate_id),
            )
            return status, False

    def consume_approval(
        self,
        gate_id: str,
        scope: ApprovalScope,
        *,
        idempotency_key: str,
        expected_version: int,
    ) -> TaskSnapshot:
        """Claim one grant for the intended action and atomically advance its waiting task."""
        with self._write() as db:
            task = _task(db, scope.task_id)
            _check_version(task, expected_version)
            gate = _matching_gate(db, gate_id, task, scope)
            if json.loads(gate["scope_json"]).get("workspace_manual_acceptance"):
                raise ApprovalDenied("workspace acceptance must continue through host verification")
            approval = db.execute(
                """
                SELECT * FROM approvals
                WHERE gate_id = ? AND project_id = ? AND task_id = ? AND spec_version = ?
                  AND action_kind = ? AND idempotency_key = ?
                """,
                (
                    gate_id,
                    task.project_id,
                    task.id,
                    task.spec_version,
                    scope.action_kind,
                    idempotency_key,
                ),
            ).fetchone()
            if approval is None or _stored_scope(approval) != _stored_scope(gate):
                raise ApprovalDenied("no approval matches the intended action")
            now = _timestamp(self._clock())
            consumed = db.execute(
                """
                UPDATE approvals AS grant SET consumed_at = ?
                WHERE id = ? AND consumed_at IS NULL AND created_at <= ? AND expires_at > ?
                  AND NOT EXISTS (
                      SELECT 1 FROM approvals AS newer
                      WHERE newer.gate_id = grant.gate_id AND newer.created_at > grant.created_at
                  )
                """,
                (now, approval["id"], now, now),
            )
            if consumed.rowcount != 1:
                raise ApprovalDenied(
                    "approval is expired, not yet valid, or already consumed"
                )
            target = TaskState(gate["target_resume_state"])
            if target == TaskState.DONE and (
                gate["gate_type"] != GateType.ACCEPTANCE
                or scope.action_kind != ActionKind.APPROVE_ACCEPTANCE_CLOSE
            ):
                raise ApprovalDenied(
                    "closing a waiting task requires an acceptance approval"
                )
            _set_state(db, task, target)
            db.execute(
                """
                UPDATE decision_gates SET status = 'resolved', resolved_approval_id = ? WHERE id = ?
                """,
                (approval["id"], gate_id),
            )
            return _task(db, task.id)

    def revise_task(
        self,
        task_id: str,
        *,
        expected_version: int,
        changed_by: str,
        change_reason: str,
        diff: JSONObject,
        acceptance_criteria: list[JSONValue] | None = None,
    ) -> TaskSnapshot:
        """Advance the spec version and invalidate its active approval checkpoint."""
        with self._write() as db:
            task = _task(db, task_id)
            _check_version(task, expected_version)
            if task.state == TaskState.CANCELLED:
                raise InvalidTransition("archived task is terminal")
            target = task.state
            if task.state == TaskState.DONE:
                existing = db.execute(
                    "SELECT acceptance_criteria_json FROM tasks WHERE id = ?",
                    (task_id,),
                ).fetchone()[0]
                old_criteria = {_json(criterion) for criterion in json.loads(existing)}
                if not acceptance_criteria or not any(
                    _json(criterion) not in old_criteria
                    for criterion in acceptance_criteria
                ):
                    raise InvalidTransition(
                        "reopening requires a new regression criterion"
                    )
                target = TaskState.READY
            elif task.state in {TaskState.IN_REVIEW, TaskState.MERGING}:
                target = TaskState.IN_PROGRESS
            revision_id = uuid4().hex
            revised_at = _timestamp(self._clock())
            db.execute(
                """
                INSERT INTO task_revisions (
                    id, task_id, spec_version, changed_by, change_reason, diff_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    revision_id,
                    task_id,
                    task.spec_version + 1,
                    changed_by,
                    change_reason,
                    _json(diff),
                    revised_at,
                ),
            )
            db.execute(
                """
                UPDATE decision_gates SET status = 'expired'
                WHERE task_id = ? AND status IN ('open', 'approved', 'awaiting_execution')
                """,
                (task_id,),
            )
            criteria = (
                None if acceptance_criteria is None else _json(acceptance_criteria)
            )
            updated = db.execute(
                """
                UPDATE tasks SET state = ?, spec_version = spec_version + 1, version = version + 1,
                    acceptance_criteria_json = COALESCE(?, acceptance_criteria_json)
                WHERE id = ? AND version = ?
                """,
                (target, criteria, task_id, task.version),
            )
            if updated.rowcount != 1:
                raise VersionConflict(task_id)
            if task.state == TaskState.DONE:
                from ..memory.signals import FrictionKind, record_friction

                record_friction(
                    db, task_id=task.id, spec_version=task.spec_version + 1,
                    kind=FrictionKind.DONE_REOPENED, source=revision_id,
                    details={"previous_spec": task.spec_version}, created_at=revised_at,
                )
                db.execute(
                    """
                    INSERT INTO activity_events (
                        task_id, spec_version, source, source_id, kind, occurred_at, priority
                    )
                    SELECT id, spec_version, 'revision', ?, 'delivery_reopened', ?, priority
                    FROM tasks WHERE id = ?
                    """,
                    (revision_id, revised_at, task_id),
                )
            return _task(db, task_id)

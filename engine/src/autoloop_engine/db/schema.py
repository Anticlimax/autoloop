"""Initial SQLite schema for the V0 ledger."""

from enum import StrEnum

from ..models import (
    ActionKind,
    DependencyType,
    DispatchState,
    GateType,
    ObservationStatus,
    TaskState,
    VerificationTier,
    WorkerRole,
)

SCHEMA_VERSION = 9

TASK_COLUMNS = (
    "task_number",
    "group",
    "archive",
    "availability_target",
    "delivery_batch",
    "execution_mode",
    "task_type",
)
TASK_COLUMN_DEFINITIONS = tuple(f'"{column}" TEXT' for column in TASK_COLUMNS)


def task_column_values(policy: str) -> dict[str, str]:
    """Project the policy into nullable columns, storing objects as JSON text."""
    values = {column: f"json_extract({policy}, '$.{column}')" for column in TASK_COLUMNS}
    values["task_number"] = (
        f"coalesce({values['task_number']}, json_extract({policy}, '$.linear_migration.task_number'))"
    )
    return {column: f"CAST({value} AS TEXT)" for column, value in values.items()}


def _sync_task_columns(policy: str, row_filter: str = "1") -> str:
    values = task_column_values(policy)
    assignments = ", ".join(f'"{column}" = {value}' for column, value in values.items())
    mismatches = " OR ".join(f'"{column}" IS NOT {value}' for column, value in values.items())
    return f"UPDATE tasks SET {assignments} WHERE {row_filter} AND ({mismatches})"


BACKFILL_TASK_COLUMNS_SQL = _sync_task_columns("policy_override_json")
# Several entry points write policy JSON directly. Keep their column updates in the
# same transaction, including JSON patches and policy replacement or deletion.
TASK_COLUMN_TRIGGERS = {
    name: f"""CREATE TRIGGER IF NOT EXISTS {name} AFTER {event} ON tasks BEGIN
        {_sync_task_columns('NEW.policy_override_json', 'id = NEW.id')};
    END"""
    for name, event in (
        ("task_columns_insert", "INSERT"),
        ("task_columns_update", "UPDATE OF policy_override_json"),
    )
}

WORKSPACE_RUN_AUDIT_SQL = (
    """CREATE TABLE IF NOT EXISTS workspace_check_capture (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1), started_at TEXT NOT NULL
    ) STRICT""",
    """INSERT OR IGNORE INTO workspace_check_capture VALUES (1, strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
    """CREATE TABLE IF NOT EXISTS workspace_check_events (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        spec_version INTEGER NOT NULL,
        thread TEXT NOT NULL,
        run TEXT NOT NULL,
        check_id TEXT,
        candidate TEXT,
        outcome TEXT NOT NULL CHECK (outcome IN ('engine_refused','waiting_environment','check_failed','passed')),
        reason TEXT,
        occurred_at TEXT NOT NULL,
        evidence TEXT
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS workspace_checks_by_task ON workspace_check_events(task_id,occurred_at)",
    """CREATE TABLE IF NOT EXISTS workspace_run_rejections (
        id INTEGER PRIMARY KEY,
        task_id TEXT REFERENCES tasks(id),
        operation TEXT NOT NULL CHECK (operation IN ('handoff', 'report')),
        thread TEXT NOT NULL,
        run TEXT,
        attempt TEXT,
        received_epoch INTEGER,
        expected_epoch INTEGER,
        reason TEXT NOT NULL,
        rejected_at TEXT NOT NULL
    ) STRICT""",
    """CREATE INDEX IF NOT EXISTS workspace_runs_by_thread
       ON runs(json_extract(allowed_policy_json, '$.thread'), host_handle)
       WHERE runner_type = 'workspace'""",
    """CREATE TRIGGER IF NOT EXISTS workspace_run_replaced
       AFTER UPDATE OF policy_override_json, state ON tasks
       WHEN json_extract(OLD.policy_override_json, '$.workspace_run.fencing_epoch') IS NOT NULL
        AND (NEW.state = 'Cancelled'
          OR json_extract(NEW.policy_override_json, '$.workspace_run.key')
             IS NOT json_extract(OLD.policy_override_json, '$.workspace_run.key')
          OR json_extract(NEW.policy_override_json, '$.workspace_run.fencing_epoch')
             IS NOT json_extract(OLD.policy_override_json, '$.workspace_run.fencing_epoch'))
       BEGIN
           UPDATE runs SET dispatch_state = 'superseded', ended_at = NEW.updated_at
           WHERE task_id = OLD.id AND runner_type = 'workspace' AND ended_at IS NULL
             AND fencing_epoch = json_extract(OLD.policy_override_json, '$.workspace_run.fencing_epoch');
       END""",
)

# The ledger applies these additive statements on every schema initialization.
REFLECTION_SQL = (*WORKSPACE_RUN_AUDIT_SQL,
    """CREATE TABLE IF NOT EXISTS drill_reports (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
        summary_json TEXT NOT NULL CHECK (json_valid(summary_json)),
        created_at TEXT NOT NULL
    ) STRICT""",
    """CREATE INDEX IF NOT EXISTS drill_reports_recent
       ON drill_reports(project_id, created_at DESC, id DESC)""",
    """CREATE TABLE IF NOT EXISTS reflection_sources (
        signal_id TEXT PRIMARY KEY REFERENCES friction_signals(id),
        proposal_id TEXT NOT NULL REFERENCES evolution_proposals(id),
        memory_written INTEGER NOT NULL DEFAULT 0 CHECK (memory_written IN (0, 1))
    ) STRICT""",
    """CREATE INDEX IF NOT EXISTS reflection_sources_pending
       ON reflection_sources(proposal_id) WHERE memory_written = 0""",
    # Workspace jobs and native runs can both write tasks, including via direct SQL.
    # Refresh the existing trigger so new events retain their reason across retries.
    "DROP TRIGGER IF EXISTS task_reflection_event",
    """CREATE TRIGGER IF NOT EXISTS task_reflection_event
       AFTER UPDATE OF state, policy_override_json ON tasks
       WHEN NEW.source_type IS NOT 'memory_review' AND (
           (NEW.state IN ('Blocked', 'Done') AND NEW.state IS NOT OLD.state) OR
           (json_extract(NEW.policy_override_json, '$.workspace_run.status') IN ('failed', 'stopped')
            AND (json_extract(NEW.policy_override_json, '$.workspace_run.status') IS NOT
                 json_extract(OLD.policy_override_json, '$.workspace_run.status')
                 OR json_extract(NEW.policy_override_json, '$.workspace_run.key') IS NOT
                    json_extract(OLD.policy_override_json, '$.workspace_run.key')))
       ) BEGIN
           INSERT INTO friction_signals
               (id, project_id, task_id, spec_version, kind, details_json, created_at)
           VALUES (lower(hex(randomblob(16))), NEW.project_id, NEW.id, NEW.spec_version,
               CASE WHEN NEW.state = 'Blocked' THEN 'task_blocked' ELSE 'task_closeout' END,
               json_object('state', NEW.state, 'status', json_extract(NEW.policy_override_json,
                   '$.workspace_run.status'), 'failure_kind', coalesce(json_extract(
                   NEW.policy_override_json, '$.workspace_run.failure_kind'), json_extract(
                   NEW.policy_override_json, '$.failure_kind')), 'reason', coalesce(json_extract(
                   NEW.policy_override_json, '$.workspace_run.reason'), json_extract(
                   NEW.policy_override_json, '$.execution_blocker'))),
               strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'));
       END""",
)

HUMAN_BRIEF_COLUMN = "human_brief_json TEXT CHECK (json_valid(human_brief_json))"

TASK_NOTES_SQL = (
    """
    CREATE TABLE IF NOT EXISTS task_notes (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
        author_type TEXT NOT NULL CHECK (author_type IN ('human', 'ai')),
        kind TEXT NOT NULL CHECK (kind IN ('note', 'question', 'answer', 'proposal')),
        content TEXT NOT NULL,
        proposed_patch_json TEXT CHECK (json_valid(proposed_patch_json)),
        patch_status TEXT CHECK (patch_status IN ('pending', 'applied')),
        pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1)),
        model_used TEXT,
        created_at TEXT NOT NULL,
        CHECK ((kind = 'proposal') = (proposed_patch_json IS NOT NULL)),
        CHECK ((kind = 'proposal') = (patch_status IS NOT NULL)),
        CHECK (pinned = 0 OR kind IN ('note', 'answer'))
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS task_notes_by_task ON task_notes(task_id, pinned)",
)

PROJECT_MEMORY_INDEXES = (
    """CREATE INDEX IF NOT EXISTS friction_by_project_date
       ON friction_signals(project_id, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS evolution_by_project_status
       ON evolution_proposals(project_id, status, created_at DESC)""",
    """CREATE INDEX IF NOT EXISTS project_memory_repairs
       ON tasks(project_id, client_scope, completed_at DESC, id)
       WHERE source_type='verification_defect' AND state='Done'""",
    """CREATE INDEX IF NOT EXISTS project_memory_integrations
       ON evidences(task_id, spec_version, commit_sha)
       WHERE kind='refinery' AND passed=1""",
)
LOCAL_DELIVERY_COLUMN = "pending_local_json TEXT CHECK (json_valid(pending_local_json))"
GRAPH_EDITS_SQL = """
    CREATE TABLE IF NOT EXISTS project_graph_edits (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        signature TEXT NOT NULL,
        actor TEXT NOT NULL,
        created_at TEXT NOT NULL,
        changes TEXT NOT NULL CHECK(json_valid(changes)),
        PRIMARY KEY(project_id,key)
    ) STRICT
"""

BOARD_PROPOSALS_SQL = """
    CREATE TABLE IF NOT EXISTS board_proposals (
        project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        key TEXT NOT NULL,
        signature TEXT NOT NULL,
        revision TEXT NOT NULL,
        report TEXT NOT NULL,
        actions TEXT NOT NULL CHECK(json_valid(actions)),
        PRIMARY KEY(project_id,key)
    ) STRICT
"""

WEB_APPROVAL_COLUMNS = (
    "decision_note TEXT",
    "decision_device TEXT",
)

BACKFILL_WEB_APPROVALS_SQL = """
    UPDATE approvals AS a
    SET (decision_note, decision_device) = (
        SELECT g.decision_note, g.decision_device FROM decision_gates g
        WHERE g.id = a.gate_id AND g.decision_key = a.idempotency_key
    )
    WHERE EXISTS (
        SELECT 1 FROM decision_gates g
        WHERE g.id = a.gate_id AND g.decision_key = a.idempotency_key
          AND g.decision_option = 'A'
    )
"""

WEB_DECISION_COLUMNS = {
    "tasks": (
        "updated_at TEXT",
        "completed_at TEXT",
    ),
    "decision_gates": (
        "opened_at TEXT",
        "decision_key TEXT",
        "decision_option TEXT CHECK (decision_option IN ('A', 'B'))",
        "decision_note TEXT",
        "decision_device TEXT",
        "decided_at TEXT",
    ),
}

# Capture the actual write time, including transitions made directly by the engine.
# The migration leaves existing records without timestamps.
_EVENT_TIME = "strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now')"
WEB_DECISION_SQL = (
    """
    CREATE UNIQUE INDEX IF NOT EXISTS decision_reply_key ON decision_gates(decision_key)
    WHERE decision_key IS NOT NULL
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS task_created_time AFTER INSERT ON tasks
    WHEN NEW.updated_at IS NULL
    BEGIN
        UPDATE tasks SET updated_at = {_EVENT_TIME} WHERE id = NEW.id;
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS task_changed_time AFTER UPDATE OF state, version ON tasks
    WHEN NEW.state <> OLD.state OR NEW.version <> OLD.version
    BEGIN
        UPDATE tasks SET updated_at = {_EVENT_TIME},
            completed_at = CASE
                WHEN NEW.state <> 'Done' THEN NULL
                WHEN OLD.state <> 'Done' THEN {_EVENT_TIME}
                ELSE OLD.completed_at
            END
        WHERE id = NEW.id;
    END
    """,
    f"""
    CREATE TRIGGER IF NOT EXISTS gate_opened_time AFTER INSERT ON decision_gates
    WHEN NEW.opened_at IS NULL
    BEGIN
        UPDATE decision_gates SET opened_at = {_EVENT_TIME} WHERE id = NEW.id;
    END
    """,
)


def _values(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


VERIFICATION_TIER_COLUMN = (
    "verification_tier TEXT NOT NULL DEFAULT 'T1' "
    f"CHECK (verification_tier IN ({_values(VerificationTier)}))"
)

VERIFICATION_RECEIPTS_SQL = """
CREATE TABLE verification_receipts (
    id TEXT PRIMARY KEY,
    git_tree_sha TEXT NOT NULL,
    env_fingerprint TEXT NOT NULL,
    suite_name TEXT NOT NULL,
    elapsed_seconds REAL NOT NULL CHECK (elapsed_seconds >= 0),
    evidence_path TEXT,
    UNIQUE (git_tree_sha, env_fingerprint, suite_name)
) STRICT
"""

SCHEMA_SQL = f"""
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    client_scope TEXT NOT NULL,
    repo_path TEXT NOT NULL,
    default_branch TEXT NOT NULL,
    integration_branch TEXT NOT NULL,
    max_concurrent INTEGER NOT NULL CHECK (max_concurrent > 0),
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    policy_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(policy_json))
) STRICT;

CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    parent_task_id TEXT,
    seq_key TEXT,
    archetype TEXT,
    title TEXT NOT NULL,
    raw_request TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 3 CHECK (priority BETWEEN 1 AND 4),
    due_at TEXT,
    state TEXT NOT NULL DEFAULT 'Inbox' CHECK (state IN ({_values(TaskState)})),
    spec_version INTEGER NOT NULL DEFAULT 1 CHECK (spec_version > 0),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version > 0),
    source_type TEXT,
    source_event_id TEXT UNIQUE,
    source_ref TEXT,
    client_scope TEXT NOT NULL,
    write_scope_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(write_scope_json)),
    prerequisites_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(prerequisites_json)),
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(acceptance_criteria_json)),
    required_capabilities_json TEXT NOT NULL DEFAULT '[]'
        CHECK (json_valid(required_capabilities_json)),
    complexity_tier TEXT,
    {VERIFICATION_TIER_COLUMN},
    {HUMAN_BRIEF_COLUMN},
    policy_override_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(policy_override_json)),
    external_source TEXT,
    external_id TEXT,
    external_url TEXT,
    UNIQUE (project_id, id),
    FOREIGN KEY (project_id, parent_task_id) REFERENCES tasks(project_id, id),
    CHECK (parent_task_id IS NULL OR parent_task_id <> id)
) STRICT;

CREATE TABLE task_revisions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    changed_by TEXT NOT NULL,
    change_reason TEXT NOT NULL,
    diff_json TEXT NOT NULL CHECK (json_valid(diff_json)),
    created_at TEXT NOT NULL,
    UNIQUE (task_id, spec_version)
) STRICT;

CREATE TABLE task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    blocker_task_id TEXT NOT NULL REFERENCES tasks(id),
    relation_type TEXT NOT NULL CHECK (relation_type IN ({_values(DependencyType)})),
    PRIMARY KEY (task_id, blocker_task_id, relation_type),
    CHECK (task_id <> blocker_task_id)
) STRICT;

CREATE TABLE acceptance_mappings (
    id TEXT PRIMARY KEY,
    parent_task_id TEXT NOT NULL REFERENCES tasks(id),
    parent_criterion_id TEXT NOT NULL,
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    covered_by_task_id TEXT NOT NULL REFERENCES tasks(id),
    verification_layer TEXT NOT NULL CHECK (
        verification_layer IN ('subtask', 'parent_integration')
    ),
    status TEXT NOT NULL,
    UNIQUE (parent_task_id, parent_criterion_id, spec_version,
            covered_by_task_id, verification_layer)
) STRICT;

CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    fencing_epoch INTEGER NOT NULL CHECK (fencing_epoch >= 0),
    is_drill INTEGER NOT NULL DEFAULT 0 CHECK (is_drill IN (0, 1)),
    role TEXT NOT NULL CHECK (role IN ({_values(WorkerRole)})),
    runner_type TEXT NOT NULL,
    dispatch_state TEXT NOT NULL DEFAULT 'intent_written'
        CHECK (dispatch_state IN ({_values(DispatchState)})),
    host_handle TEXT,
    pid INTEGER,
    worktree_path TEXT,
    base_commit TEXT,
    head_commit TEXT,
    allowed_policy_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(allowed_policy_json)),
    requested_provider TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    requested_effort TEXT NOT NULL,
    observed_provider TEXT,
    observed_model TEXT,
    observed_effort TEXT,
    observation_status TEXT NOT NULL DEFAULT 'unobservable'
        CHECK (observation_status IN ({_values(ObservationStatus)})),
    started_at TEXT,
    heartbeat_at TEXT,
    ended_at TEXT,
    log_path TEXT,
    summary_json TEXT NOT NULL DEFAULT '{{}}' CHECK (json_valid(summary_json)),
    UNIQUE (task_id, spec_version, id)
) STRICT;

CREATE TABLE decision_gates (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    gate_type TEXT NOT NULL CHECK (gate_type IN ({_values(GateType)})),
    action_headline TEXT NOT NULL CHECK (length(action_headline) BETWEEN 1 AND 60),
    reason TEXT NOT NULL,
    options_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(options_json)),
    resume_condition TEXT NOT NULL,
    target_resume_state TEXT NOT NULL CHECK (target_resume_state IN ('InProgress', 'Done')),
    approver_id TEXT NOT NULL,
    action_kind TEXT NOT NULL CHECK (action_kind IN ({_values(ActionKind)})),
    target_env TEXT NOT NULL,
    exact_commit_sha TEXT,
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json) AND json_type(scope_json) = 'object'),
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'approved', 'rejected', 'awaiting_execution', 'resolved',
                          'expired')),
    resolved_approval_id TEXT,
    UNIQUE (task_id, spec_version, id),
    FOREIGN KEY (id, resolved_approval_id) REFERENCES approvals(gate_id, id)
) STRICT;

CREATE UNIQUE INDEX one_active_gate_per_task ON decision_gates(task_id)
    WHERE status IN ('open', 'approved', 'awaiting_execution');

CREATE TABLE approvals (
    id TEXT PRIMARY KEY,
    gate_id TEXT NOT NULL,
    approver_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    action_kind TEXT NOT NULL CHECK (action_kind IN ({_values(ActionKind)})),
    target_env TEXT NOT NULL,
    exact_commit_sha TEXT,
    scope_json TEXT NOT NULL CHECK (json_valid(scope_json) AND json_type(scope_json) = 'object'),
    idempotency_key TEXT NOT NULL UNIQUE CHECK (length(idempotency_key) > 0),
    expires_at TEXT NOT NULL CHECK (expires_at > created_at),
    consumed_at TEXT CHECK (consumed_at >= created_at AND consumed_at < expires_at),
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id),
    FOREIGN KEY (task_id, spec_version, gate_id) REFERENCES decision_gates(task_id, spec_version, id),
    UNIQUE (gate_id, id)
) STRICT;

CREATE TABLE evidences (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    run_id TEXT,
    spec_version INTEGER NOT NULL CHECK (spec_version > 0),
    kind TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    artifact_path TEXT,
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    summary TEXT NOT NULL,
    FOREIGN KEY (task_id, spec_version, run_id) REFERENCES runs(task_id, spec_version, id)
) STRICT;

{VERIFICATION_RECEIPTS_SQL};

CREATE TABLE secret_refs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    run_id TEXT NOT NULL REFERENCES runs(id),
    scope_env_key TEXT NOT NULL,
    storage_handle TEXT NOT NULL,
    ttl_expires_at TEXT NOT NULL,
    destroyed_at TEXT
) STRICT;

CREATE INDEX secret_refs_by_run ON secret_refs(run_id);

-- Run ownership comes from its task. Guard edits on all three tables, including
-- inserts that replace an existing run or task while preserving its ID.
CREATE TRIGGER secret_refs_project_insert AFTER INSERT ON secret_refs
WHEN NOT EXISTS (
    SELECT 1 FROM runs JOIN tasks ON tasks.id = runs.task_id
    WHERE runs.id = NEW.run_id AND tasks.project_id = NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TRIGGER secret_refs_project_update AFTER UPDATE OF project_id, run_id ON secret_refs
WHEN NOT EXISTS (
    SELECT 1 FROM runs JOIN tasks ON tasks.id = runs.task_id
    WHERE runs.id = NEW.run_id AND tasks.project_id = NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TRIGGER runs_secret_refs_project_insert AFTER INSERT ON runs
WHEN EXISTS (
    SELECT 1 FROM secret_refs JOIN tasks ON tasks.id = NEW.task_id
    WHERE secret_refs.run_id = NEW.id AND secret_refs.project_id <> tasks.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TRIGGER runs_secret_refs_project_update AFTER UPDATE OF id, task_id ON runs
WHEN EXISTS (
    SELECT 1 FROM secret_refs JOIN tasks ON tasks.id = NEW.task_id
    WHERE secret_refs.run_id = NEW.id AND secret_refs.project_id <> tasks.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TRIGGER tasks_secret_refs_project_insert AFTER INSERT ON tasks
WHEN EXISTS (
    SELECT 1 FROM runs JOIN secret_refs ON secret_refs.run_id = runs.id
    WHERE runs.task_id = NEW.id AND secret_refs.project_id <> NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TRIGGER tasks_secret_refs_project_update AFTER UPDATE OF id, project_id ON tasks
WHEN EXISTS (
    SELECT 1 FROM runs JOIN secret_refs ON secret_refs.run_id = runs.id
    WHERE runs.task_id = NEW.id AND secret_refs.project_id <> NEW.project_id
)
BEGIN
    SELECT RAISE(ABORT, 'secret reference project must match run project');
END;

CREATE TABLE friction_signals (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT,
    spec_version INTEGER CHECK (spec_version > 0),
    kind TEXT NOT NULL,
    details_json TEXT NOT NULL CHECK (json_valid(details_json)),
    created_at TEXT NOT NULL,
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id)
) STRICT;

CREATE TABLE evolution_proposals (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    friction_signal_id TEXT REFERENCES friction_signals(id),
    kind TEXT NOT NULL,
    diff_json TEXT NOT NULL CHECK (json_valid(diff_json)),
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
) STRICT;

CREATE TABLE delivery_receipts (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id),
    task_id TEXT,
    channel TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    external_ref TEXT,
    created_at TEXT NOT NULL,
    {LOCAL_DELIVERY_COLUMN},
    FOREIGN KEY (project_id, task_id) REFERENCES tasks(project_id, id)
) STRICT;

CREATE TABLE audit_reports (
    id TEXT PRIMARY KEY,
    project_id TEXT REFERENCES projects(id),
    report_date TEXT NOT NULL,
    report_json TEXT NOT NULL CHECK (json_valid(report_json)),
    created_at TEXT NOT NULL
) STRICT;
"""


TASK_LINEAGE_SQL = (
    """CREATE TABLE IF NOT EXISTS workspace_automatic_attempts (
        task_id TEXT NOT NULL REFERENCES tasks(id),
        attempt_key TEXT NOT NULL,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        PRIMARY KEY (task_id, attempt_key)
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS tasks_by_origin ON tasks(origin_task_id) WHERE origin_task_id IS NOT NULL",
    """CREATE UNIQUE INDEX IF NOT EXISTS open_platform_proposal
       ON tasks(json_extract(policy_override_json, '$.platform_fingerprint'))
       WHERE source_type = 'platform_proposal' AND state NOT IN ('Done', 'Cancelled')""",
    """CREATE TRIGGER IF NOT EXISTS task_lineage_insert BEFORE INSERT ON tasks BEGIN
        SELECT CASE WHEN NEW.recursion_depth != (NEW.origin_task_id IS NOT NULL)
            OR (NEW.origin_task_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM tasks origin WHERE origin.id = NEW.origin_task_id
                AND origin.recursion_depth = 0 AND origin.state != 'Cancelled'
                AND origin.client_scope = NEW.client_scope
                AND (origin.project_id = NEW.project_id OR (
                    NEW.source_type = 'platform_proposal' AND NEW.state = 'Inbox'
                    AND (SELECT slug FROM projects WHERE id = NEW.project_id) = 'autoloop-engine'
                ))
            )) THEN RAISE(ABORT, 'invalid automatic task lineage') END;
        SELECT CASE WHEN (SELECT count(*) FROM tasks WHERE origin_task_id = NEW.origin_task_id) >= 2
            THEN RAISE(ABORT, 'automatic task fanout capped') END;
    END""",
    """CREATE TRIGGER IF NOT EXISTS task_lineage_immutable BEFORE UPDATE OF origin_task_id, recursion_depth
       ON tasks WHEN NEW.origin_task_id IS NOT OLD.origin_task_id OR NEW.recursion_depth != OLD.recursion_depth
       BEGIN SELECT RAISE(ABORT, 'task lineage is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS cancelled_task_terminal BEFORE UPDATE OF state ON tasks
       WHEN OLD.state = 'Cancelled' AND NEW.state != OLD.state
       BEGIN SELECT RAISE(ABORT, 'archived task is terminal'); END""",
)

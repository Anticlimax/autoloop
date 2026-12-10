import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from threading import Barrier

import pytest

from autoloop_engine.db import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    VersionConflict,
)
from autoloop_engine.models import (
    ActionKind,
    ApprovalScope,
    GateType,
    ProjectBot,
    TaskState,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
EXPIRY = NOW + timedelta(minutes=5)
SHA = "a" * 40
PROJECT = ProjectBot(
    "project", "sample", "Sample", "sandbox", "/sample", "main", "integration"
)
SCOPE = ApprovalScope(
    "owner",
    PROJECT.id,
    "task",
    1,
    ActionKind.APPROVE_PREVIEW,
    "preview",
    SHA,
    {"steps": ["smoke", "readback"], "artifact": {"path": "sample"}},
)


@pytest.fixture
def ledger(tmp_path):
    store = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: NOW)
    store.create_project(PROJECT)
    task = store.create_task(SCOPE.task_id, PROJECT.id, "Synthetic task")
    for target in (TaskState.READY, TaskState.IN_PROGRESS):
        task = store.transition_task(task.id, target, expected_version=task.version)
    return store


def open_gate(ledger, scope=SCOPE, gate_type=GateType.PREVIEW, gate_id="gate"):
    task = ledger.get_task(scope.task_id)
    if task.state == TaskState.IN_PROGRESS and gate_type in {
        GateType.PREVIEW,
        GateType.RELEASE,
        GateType.ACCEPTANCE,
    }:
        task = ledger.transition_task(
            task.id, TaskState.IN_REVIEW, expected_version=task.version
        )
    return ledger.open_gate(
        gate_id,
        gate_type,
        scope,
        expected_version=task.version,
        action_headline="Run approval check",
        reason="Synthetic gate",
        resume_condition="Exact approval",
        **(
            {
                "business_context": "Verify the synthetic subscription change.",
                "why_you_now": "Only the owner can confirm the result.",
                "options_and_default": {"A": "Accept", "B": "Request changes", "default": "B"},
                "why_not_automated": "Local checks cannot confirm the owner's business decision.",
            }
            if gate_type == GateType.ACCEPTANCE
            else {}
        ),
    )


def approve(ledger, scope=SCOPE, *, gate_id="gate", key="reply", expires_at=EXPIRY):
    return ledger.record_approval(
        gate_id, scope, idempotency_key=key, expires_at=expires_at
    )


def consume(ledger, scope=SCOPE, *, gate_id="gate", key="reply", version=None):
    if version is None:
        version = ledger.get_task(scope.task_id).version
    return ledger.consume_approval(
        gate_id, scope, idempotency_key=key, expected_version=version
    )


def read(ledger, sql, parameters=()):
    with closing(sqlite3.connect(ledger.path)) as db:
        return db.execute(sql, parameters).fetchall()


def approvals(ledger):
    return read(ledger, "SELECT id, consumed_at FROM approvals ORDER BY id")


def test_schema_is_persistent_wal_and_has_all_tables(ledger):
    tables = {
        row[0]
        for row in read(
            ledger,
            "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*'",
        )
    }
    assert tables == {
        "projects",
        "tasks",
        "task_revisions",
        "task_dependencies",
        "acceptance_mappings",
        "runs",
        "decision_gates",
        "approvals",
        "evidences",
        "verification_receipts",
        "secret_refs",
        "friction_signals",
        "evolution_proposals",
        "delivery_receipts",
        "audit_reports",
        "activity_events",
        "activity_stream",
    }
    assert read(ledger, "PRAGMA journal_mode") == [("wal",)]
    assert read(ledger, "PRAGMA foreign_key_check") == []
    assert Ledger(ledger.path).get_task("task") == ledger.get_task("task")
    assert {row[1] for row in read(ledger, "PRAGMA table_info(secret_refs)")} == {
        "id",
        "project_id",
        "run_id",
        "scope_env_key",
        "storage_handle",
        "ttl_expires_at",
        "destroyed_at",
    }


@pytest.fixture
def ledger_with_secret_reference(ledger):
    ledger.create_project(replace(PROJECT, id="other-project", slug="other"))
    ledger.create_task("same-project-task", PROJECT.id, "Same project task")
    ledger.create_task("other-task", "other-project", "Other project task")
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            db.executemany(
                """
                INSERT INTO runs (
                    id, task_id, spec_version, fencing_epoch, role, runner_type,
                    requested_provider, requested_model, requested_effort
                ) VALUES (?, ?, 1, 0, 'builder', 'test', 'test', 'test', 'test')
                """,
                [("run", SCOPE.task_id), ("other-run", "other-task")],
            )
            db.execute(
                """
                INSERT INTO secret_refs (
                    id, project_id, run_id, scope_env_key, storage_handle, ttl_expires_at
                ) VALUES ('ref', ?, 'run', 'TEST_KEY', 'synthetic-handle', ?)
                """,
                (PROJECT.id, EXPIRY.isoformat()),
            )
        yield db


def test_secret_reference_accepts_matching_project_and_run(
    ledger_with_secret_reference,
):
    db = ledger_with_secret_reference
    with db:
        db.execute("UPDATE runs SET task_id = 'same-project-task' WHERE id = 'run'")
        db.execute(
            "UPDATE secret_refs SET project_id = ?, run_id = ? WHERE id = 'ref'",
            ("other-project", "other-run"),
        )
        db.execute(
            "UPDATE secret_refs SET destroyed_at = ? WHERE id = 'ref'",
            (NOW.isoformat(),),
        )
    assert db.execute(
        "SELECT project_id, run_id, destroyed_at FROM secret_refs"
    ).fetchall() == [("other-project", "other-run", NOW.isoformat())]


@pytest.mark.parametrize(
    "statement",
    [
        """
        INSERT INTO secret_refs (id, project_id, run_id, scope_env_key, storage_handle, ttl_expires_at)
        SELECT 'another-ref', 'other-project', run_id, scope_env_key, storage_handle, ttl_expires_at
        FROM secret_refs WHERE id = 'ref'
        """,
        "UPDATE secret_refs SET project_id = 'other-project' WHERE id = 'ref'",
        "UPDATE secret_refs SET run_id = 'other-run' WHERE id = 'ref'",
        "UPDATE runs SET task_id = 'other-task' WHERE id = 'run'",
        "UPDATE tasks SET project_id = 'other-project' WHERE id = 'task'",
        """
        INSERT OR REPLACE INTO runs (
            id, task_id, spec_version, fencing_epoch, role, runner_type,
            requested_provider, requested_model, requested_effort
        ) SELECT 'run', task_id, spec_version, fencing_epoch, role, runner_type,
                 requested_provider, requested_model, requested_effort
          FROM runs WHERE id = 'other-run'
        """,
        """
        INSERT OR REPLACE INTO tasks (id, project_id, title, client_scope)
        SELECT 'task', project_id, title, client_scope FROM tasks WHERE id = 'other-task'
        """,
    ],
    ids=[
        "insert-reference",
        "change-reference-project",
        "change-reference-run",
        "change-run-task",
        "change-task-project",
        "replace-run",
        "replace-task",
    ],
)
def test_secret_reference_rejects_project_mismatch(
    ledger_with_secret_reference, statement
):
    db = ledger_with_secret_reference
    with db:
        with pytest.raises(
            sqlite3.IntegrityError, match="secret reference project must match"
        ):
            db.execute(statement)
    assert db.execute(
        """
        SELECT secret_refs.project_id, tasks.project_id FROM secret_refs
        JOIN runs ON runs.id = secret_refs.run_id
        JOIN tasks ON tasks.id = runs.task_id
        """
    ).fetchall() == [(PROJECT.id, PROJECT.id)]
    assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_preview_allows_only_its_exact_action_and_cannot_close_task(ledger):
    waiting = open_gate(ledger)
    with pytest.raises(InvalidTransition):
        ledger.transition_task("task", TaskState.DONE, expected_version=waiting.version)
    with pytest.raises(InvalidTransition):
        ledger.transition_task(
            "task", TaskState.IN_PROGRESS, expected_version=waiting.version
        )
    with pytest.raises(ApprovalDenied):
        consume(ledger)
    approval_id = approve(ledger)
    for forbidden in (
        ActionKind.APPROVE_TARGET_RELEASE,
        ActionKind.APPROVE_ACCEPTANCE_CLOSE,
    ):
        with pytest.raises(ApprovalDenied):
            consume(ledger, replace(SCOPE, action_kind=forbidden))
    assert ledger.get_task("task") == waiting
    assert approvals(ledger) == [(approval_id, None)]
    reordered = replace(
        SCOPE,
        scope_json={"artifact": {"path": "sample"}, "steps": ["smoke", "readback"]},
    )
    resumed = consume(ledger, reordered)
    assert resumed.state == TaskState.IN_PROGRESS
    assert resumed.version == waiting.version + 1
    assert approvals(ledger) == [(approval_id, NOW.isoformat(timespec="microseconds"))]
    assert read(ledger, "SELECT status, resolved_approval_id FROM decision_gates") == [
        ("resolved", approval_id)
    ]
    with pytest.raises(ApprovalDenied):
        consume(ledger)


@pytest.mark.parametrize(
    "changes",
    [
        {"approver_id": "someone-else"},
        {"project_id": "other-project"},
        {"task_id": "other-task"},
        {"spec_version": 2},
        {"spec_version": True},
        {"target_env": "staging"},
        {"exact_commit_sha": "b" * 40},
        {"exact_commit_sha": None},
        {"exact_commit_sha": "aaaaaaa"},
        {"scope_json": {"steps": ["smoke"]}},
        {
            "scope_json": {
                "steps": ["readback", "smoke"],
                "artifact": {"path": "sample"},
            }
        },
        {"scope_json": {**SCOPE.scope_json, "extra": True}},
        {"scope_json": {**SCOPE.scope_json, 1: "invalid JSON key"}},
    ],
    ids=[
        "approver",
        "project",
        "task",
        "spec",
        "non-integer-spec",
        "environment",
        "commit",
        "missing-commit",
        "short-commit",
        "scope-subset",
        "scope-list-order",
        "scope-superset",
        "non-json-scope",
    ],
)
def test_every_scope_dimension_must_match_at_record_and_use(ledger, changes):
    ledger.create_project(replace(PROJECT, id="other-project", slug="other"))
    ledger.create_task("other-task", PROJECT.id, "Other task")
    waiting = open_gate(ledger)
    different = replace(SCOPE, **changes)
    with pytest.raises(ApprovalDenied):
        approve(ledger, different)
    approval_id = approve(ledger)
    with pytest.raises(ApprovalDenied):
        consume(ledger, different)
    assert ledger.get_task("task") == waiting
    assert approvals(ledger) == [(approval_id, None)]


def test_release_approval_does_not_satisfy_acceptance(ledger):
    release = replace(
        SCOPE, action_kind=ActionKind.APPROVE_TARGET_RELEASE, target_env="test"
    )
    waiting = open_gate(ledger, release, GateType.RELEASE)
    with pytest.raises(ApprovalDenied):
        approve(
            ledger, replace(release, action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE)
        )
    approve(ledger, release)
    with pytest.raises(InvalidTransition):
        ledger.transition_task("task", TaskState.DONE, expected_version=waiting.version)
    with pytest.raises(ApprovalDenied):
        consume(
            ledger, replace(release, action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE)
        )
    assert consume(ledger, release).state == TaskState.IN_PROGRESS


def test_acceptance_closes_only_after_matching_approval(ledger):
    acceptance = replace(SCOPE, action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE)
    waiting = open_gate(ledger, acceptance, GateType.ACCEPTANCE)
    approve(ledger, acceptance)
    with pytest.raises(ApprovalDenied):
        consume(ledger, acceptance, gate_id="other-gate")
    with pytest.raises(ApprovalDenied):
        consume(ledger, acceptance, key="other-reply")
    closed = consume(ledger, acceptance)
    assert closed.state == TaskState.DONE
    assert closed.version == waiting.version + 1
    with pytest.raises(InvalidTransition):
        ledger.transition_task("task", TaskState.READY, expected_version=closed.version)
    with pytest.raises(InvalidTransition, match="regression criterion"):
        ledger.revise_task(
            "task",
            expected_version=closed.version,
            changed_by="owner",
            change_reason="reopen",
            diff={},
        )
    reopened = ledger.revise_task(
        "task",
        expected_version=closed.version,
        changed_by="owner",
        change_reason="reopen",
        diff={"change": "add regression criterion"},
        acceptance_criteria=["synthetic assertion"],
    )
    assert reopened.state == TaskState.READY
    assert reopened.version == closed.version + 1
    assert reopened.spec_version == closed.spec_version + 1
    assert read(ledger, "SELECT spec_version FROM task_revisions") == [
        (reopened.spec_version,)
    ]
    assert read(ledger, "SELECT acceptance_criteria_json FROM tasks") == [
        ('["synthetic assertion"]',)
    ]


def test_credential_resume_is_bound_to_a_single_step(ledger):
    credential = replace(
        SCOPE,
        action_kind=ActionKind.PROVIDE_CREDENTIAL,
        exact_commit_sha=None,
        scope_json={"step_id": "readback", "run_id": "synthetic-run"},
    )
    with pytest.raises(ApprovalDenied, match="step_id"):
        open_gate(ledger, replace(credential, scope_json={}), GateType.CREDENTIAL)
    waiting = open_gate(ledger, credential, GateType.CREDENTIAL)
    approval_id = approve(ledger, credential)
    for wrong in (
        replace(credential, scope_json={**credential.scope_json, "step_id": "write"}),
        replace(
            credential, scope_json={**credential.scope_json, "run_id": "other-run"}
        ),
        replace(
            credential,
            action_kind=ActionKind.APPROVE_TARGET_RELEASE,
            exact_commit_sha=SHA,
        ),
        replace(
            credential,
            action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE,
            exact_commit_sha=SHA,
        ),
    ):
        with pytest.raises(ApprovalDenied):
            consume(ledger, wrong)
    assert ledger.get_task("task") == waiting
    assert approvals(ledger) == [(approval_id, None)]
    assert consume(ledger, credential).state == TaskState.IN_PROGRESS


def test_gate_type_and_origin_enforce_allowed_actions(ledger):
    with pytest.raises(ApprovalDenied):
        open_gate(ledger, SCOPE, GateType.CREDENTIAL)
    with pytest.raises(InvalidTransition):
        ledger.open_gate(
            "gate",
            GateType.PREVIEW,
            SCOPE,
            expected_version=ledger.get_task("task").version,
            action_headline="Preview",
            reason="Synthetic",
            resume_condition="Exact approval",
        )


def test_normal_review_path_requires_the_merging_state(ledger):
    task = ledger.get_task("task")
    review = ledger.transition_task(
        "task", TaskState.IN_REVIEW, expected_version=task.version
    )
    with pytest.raises(InvalidTransition):
        ledger.transition_task("task", TaskState.DONE, expected_version=review.version)
    merging = ledger.transition_task(
        "task", TaskState.MERGING, expected_version=review.version
    )
    closed = ledger.transition_task(
        "task", TaskState.DONE, expected_version=merging.version
    )
    assert closed.state == TaskState.DONE
    assert closed.version == review.version + 2


def test_duplicate_reply_is_rejected_even_at_another_gate(ledger):
    open_gate(ledger)
    approve(ledger)
    with pytest.raises(ApprovalDenied, match="duplicate"):
        approve(ledger)
    consume(ledger)
    open_gate(ledger, gate_id="another-gate")
    with pytest.raises(ApprovalDenied, match="duplicate"):
        approve(ledger, gate_id="another-gate")
    with pytest.raises(ApprovalDenied):
        consume(ledger, gate_id="another-gate")
    assert len(approvals(ledger)) == 1


def test_consumed_approval_has_no_authority_even_if_gate_is_still_approved(ledger):
    waiting = open_gate(ledger)
    approval_id = approve(ledger)
    with closing(sqlite3.connect(ledger.path, autocommit=True)) as db:
        db.execute(
            "UPDATE approvals SET consumed_at = created_at WHERE id = ?", (approval_id,)
        )
    with pytest.raises(ApprovalDenied, match="already consumed"):
        consume(ledger)
    assert ledger.get_task("task") == waiting


def test_expiry_is_checked_at_record_and_again_at_consumption(ledger):
    waiting = open_gate(ledger)
    with pytest.raises(ApprovalDenied, match="expired"):
        approve(ledger, expires_at=NOW)
    approval_id = approve(
        ledger, expires_at=EXPIRY.astimezone(timezone(timedelta(hours=8)))
    )
    later = Ledger(ledger.path, clock=lambda: EXPIRY)
    with pytest.raises(ApprovalDenied, match="expired"):
        consume(later)
    assert later.get_task("task") == waiting
    assert approvals(later) == [(approval_id, None)]
    approve(later, key="fresh-reply", expires_at=EXPIRY + timedelta(minutes=5))
    assert consume(later, key="fresh-reply").state == TaskState.IN_PROGRESS


def test_spec_revision_invalidates_outstanding_approval_and_requires_new_gate(ledger):
    waiting = open_gate(ledger)
    old_id = approve(ledger)
    revised = ledger.revise_task(
        "task",
        expected_version=waiting.version,
        changed_by="owner",
        change_reason="new contract",
        diff={"change": "new target"},
    )
    assert revised.state == TaskState.WAITING_HUMAN
    assert revised.spec_version == 2
    assert revised.version == waiting.version + 1
    assert read(ledger, "SELECT status FROM decision_gates") == [("expired",)]
    with pytest.raises(ApprovalDenied, match="spec version"):
        consume(ledger)
    with pytest.raises(ApprovalDenied, match="spec version"):
        approve(ledger, key="late-reply")
    latest_scope = replace(SCOPE, spec_version=2)
    with pytest.raises(InvalidTransition):
        open_gate(
            ledger,
            replace(latest_scope, action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE),
            GateType.ACCEPTANCE,
            gate_id="wrong-gate",
        )
    open_gate(ledger, latest_scope, gate_id="new-gate")
    with pytest.raises(ApprovalDenied):
        consume(ledger, latest_scope, gate_id="new-gate")
    with pytest.raises(ApprovalDenied, match="duplicate"):
        approve(ledger, latest_scope, gate_id="new-gate")
    approve(ledger, latest_scope, gate_id="new-gate", key="new-reply")
    assert (
        consume(ledger, latest_scope, gate_id="new-gate", key="new-reply").spec_version
        == 2
    )
    assert (old_id, None) in approvals(ledger)


def test_optimistic_conflict_leaves_task_unchanged(ledger):
    original = ledger.get_task("task")
    other = Ledger(ledger.path)
    current = other.transition_task(
        "task", TaskState.IN_REVIEW, expected_version=original.version
    )
    with pytest.raises(VersionConflict):
        ledger.transition_task(
            "task", TaskState.IN_PROGRESS, expected_version=original.version
        )
    with pytest.raises(VersionConflict):
        ledger.revise_task(
            "task",
            expected_version=original.version,
            changed_by="owner",
            change_reason="stale",
            diff={},
        )
    assert ledger.get_task("task") == current
    assert read(ledger, "SELECT * FROM task_revisions") == []


def test_two_consumers_cannot_both_use_one_reply(ledger):
    waiting = open_gate(ledger)
    approve(ledger)
    start = Barrier(2, timeout=5)

    def attempt():
        start.wait()
        try:
            return consume(ledger, version=waiting.version).state
        except VersionConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert results.count(TaskState.IN_PROGRESS) == 1
    assert results.count(None) == 1
    assert ledger.get_task("task").version == waiting.version + 1


def test_approval_consumption_rolls_back_if_state_write_fails(ledger):
    waiting = open_gate(ledger)
    approval_id = approve(ledger)
    with closing(sqlite3.connect(ledger.path)) as db:
        db.executescript("""
            CREATE TRIGGER simulated_failure BEFORE UPDATE ON tasks
            BEGIN SELECT RAISE(ABORT, 'simulated state write failure'); END;
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated state write failure"):
        consume(ledger)
    assert ledger.get_task("task") == waiting
    assert approvals(ledger) == [(approval_id, None)]
    assert read(ledger, "SELECT status, resolved_approval_id FROM decision_gates") == [
        ("approved", None)
    ]

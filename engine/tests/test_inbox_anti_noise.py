import json
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from test_daemon_mcp import CLI, PROJECT, cli
from test_daemon_mcp import isolated as isolated

from autoloop_engine.daemon.inbox import DecisionInbox
from autoloop_engine.db.ledger import ApprovalDenied, InvalidTransition, Ledger
from autoloop_engine.dispatch.dispatcher import Dispatcher
from autoloop_engine.inbox.anti_noise import (
    HumanGateRejected,
    WaitingState,
    decision_fields,
    dependency_versions,
    newer_version,
    waiting_state,
)
from autoloop_engine.models import (
    ActionKind,
    ApprovalScope,
    GateType,
    ProjectBot,
    TaskState,
)

NOW = datetime(2026, 12, 4, 3, tzinfo=UTC)
FIRST = "a" * 40
SECOND = "b" * 40
DETAILS = {
    "business_context": "确认会员订阅的结算结果。",
    "why_you_now": "业务负责人需要确认结算金额。",
    "options_and_default": {"A": "确认结算", "B": "延后并复核", "default": "B"},
}


@pytest.mark.parametrize(
    ("status", "upstream", "opened_with", "expected"),
    [
        ("open", (), {}, WaitingState.HUMAN),
        ("approved", (), {}, WaitingState.EXECUTION),
        ("awaiting_execution", (), {}, WaitingState.EXECUTION),
        (
            "open",
            ({"id": "repair", "version": 3, "done": False},),
            {},
            WaitingState.UPSTREAM,
        ),
        (
            "open",
            ({"id": "repair", "version": 4, "done": True},),
            {"repair": 3},
            WaitingState.UPSTREAM,
        ),
        (
            "open",
            ({"id": "repair", "version": 4, "done": True},),
            {"repair": 4},
            WaitingState.HUMAN,
        ),
    ],
)
def test_waiting_rule(status, upstream, opened_with, expected):
    assert waiting_state(status, dependency_versions(upstream), opened_with) == expected


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("business_context", " "),
        ("business_context", "背景\n另一行"),
        ("why_you_now", ""),
        ("options_and_default", {"A": "同意", "default": "A"}),
        ("options_and_default", {"A": "同意", "B": "暂停", "default": "C"}),
    ],
)
def test_malformed_decision(field, value):
    with pytest.raises(HumanGateRejected, match=field):
        decision_fields(**{**DETAILS, field: value})


def test_versions_are_exact():
    old = {"artifact_version": "snapshot-6"}
    assert not newer_version(FIRST, old, FIRST, old)
    assert not newer_version(None, {}, FIRST, old)
    assert newer_version(SECOND, {}, FIRST, old)
    assert newer_version(FIRST, {"artifact_version": "snapshot-7"}, FIRST, old)


def project(ledger, name="p"):
    ledger.create_project(
        ProjectBot(name, name, name, name, "/fixture", "main", "integration"),
        policy={"verification_approver_id": "owner"},
    )


def start(ledger, name, *, project_id="p", review=False, **kwargs):
    task = ledger.create_task(name, project_id, f"会员结算 {name}", **kwargs)
    targets = [TaskState.READY, TaskState.IN_PROGRESS]
    if review:
        targets.append(TaskState.IN_REVIEW)
    for target in targets:
        task = ledger.transition_task(task.id, target, expected_version=task.version)
    return task


def scope(task, commit=FIRST, *, acceptance=False, artifact=None, approver="owner"):
    action = (
        ActionKind.APPROVE_ACCEPTANCE_CLOSE
        if acceptance
        else ActionKind.APPROVE_DECISION
    )
    return ApprovalScope(
        approver,
        task.project_id,
        task.id,
        task.spec_version,
        action,
        "local",
        commit,
        {} if artifact is None else {"artifact_version": artifact},
    )


def open_gate(
    inbox,
    task,
    *,
    commit=FIRST,
    acceptance=False,
    gate=None,
    artifact=None,
    approver="owner",
    **overrides,
):
    return inbox.open(
        gate or f"gate-{task.id}",
        GateType.ACCEPTANCE if acceptance else GateType.DECISION,
        scope(task, commit, acceptance=acceptance, artifact=artifact, approver=approver),
        expected_version=task.version,
        headline="确认会员结算",
        reason="需要业务负责人确认",
        resume="记录结算决定",
        **{**DETAILS, **overrides},
    )


def records(ledger, sql, params=()):
    with closing(ledger._connect()) as db:
        return [tuple(row) for row in db.execute(sql, params)]


def approve_card(state, card, key, *, version=None):
    return subprocess.run(
        [
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--approver",
            "local-fixture",
            "--json",
            "task",
            "approve",
            card["gate_id"],
            "--action-kind",
            card["action_kind"],
            "--target-env",
            card["target_env"],
            "--exact-version",
            card["exact_version"] if version is None else version,
            "--idempotency-key",
            key,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )


def finish(ledger, task):
    for target in (TaskState.IN_REVIEW, TaskState.MERGING, TaskState.DONE):
        task = ledger.transition_task(task.id, target, expected_version=task.version)
    return task


@pytest.mark.slow
def test_reopened_upstream_fences_new_replayed_and_existing_approvals(isolated):
    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    inbox = DecisionInbox(ledger)
    upstream = finish(ledger, start(ledger, "repair", project_id=PROJECT))
    task = start(ledger, "acceptance", project_id=PROJECT, review=True)
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
            (task.id, upstream.id),
        )
    why = "需要业务负责人确认结算约定。"
    fields = dict(acceptance=True, approver="local-fixture", why_not_automated=why)
    waiting = open_gate(inbox, task, **fields)
    [card] = cli(state, "status")["decisions"]
    assert card["waiting_state"] == WaitingState.HUMAN
    result = approve_card(state, card, "before-reopen")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["replayed"] is False
    result = approve_card(state, card, "before-reopen")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["replayed"] is True

    reopened = ledger.revise_task(
        upstream.id,
        expected_version=upstream.version,
        changed_by="local-fixture",
        change_reason="修复上游复核发现的问题",
        diff={"change": "add upstream regression"},
        acceptance_criteria=[{"id": "regression"}],
    )
    assert reopened.state == TaskState.READY
    old_scope = scope(task, acceptance=True, approver="local-fixture")
    for phase in ("reopened", "completed"):
        [status] = cli(state, "status")["decisions"]
        assert status["waiting_state"] == WaitingState.UPSTREAM
        for key in ("new-after-reopen", "before-reopen"):
            assert approve_card(state, card, key).returncode == 1
        with pytest.raises(InvalidTransition, match="waiting_upstream"):
            ledger.consume_approval(
                card["gate_id"],
                old_scope,
                idempotency_key="before-reopen",
                expected_version=waiting.version,
            )
        assert ledger.get_task(task.id) == waiting
        assert records(
            ledger, "SELECT idempotency_key, consumed_at FROM approvals"
        ) == [("before-reopen", None)]
        if phase == "reopened":
            upstream = ledger.transition_task(
                reopened.id, TaskState.IN_PROGRESS, expected_version=reopened.version
            )
            upstream = finish(ledger, upstream)
            assert upstream.state == TaskState.DONE

    revised = ledger.revise_task(
        task.id,
        expected_version=waiting.version,
        changed_by="local-fixture",
        change_reason="重新核验修复后的结算",
        diff={"change": "review current repair"},
    )
    with pytest.raises(ApprovalDenied, match="new exact commit"):
        open_gate(inbox, revised, gate="replacement", **fields)
    current = open_gate(inbox, revised, commit=SECOND, gate="replacement", **fields)
    [replacement] = cli(state, "status")["decisions"]
    assert replacement["waiting_state"] == WaitingState.HUMAN
    assert replacement["exact_version"] == f"spec:2@{SECOND}"
    result = approve_card(state, replacement, "fresh-approval")
    assert result.returncode == 0, result.stderr
    resumed = ledger.consume_approval(
        replacement["gate_id"],
        scope(revised, SECOND, acceptance=True, approver="local-fixture"),
        idempotency_key="fresh-approval",
        expected_version=current.version,
    )
    assert resumed.state == TaskState.DONE


@pytest.mark.slow
def test_artifact_card_binds_exact_version_and_keeps_existing_receipt(isolated):
    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: NOW)
    inbox = DecisionInbox(ledger)
    upstream = start(ledger, "artifact-repair", project_id=PROJECT)
    task = start(ledger, "artifact-check", project_id=PROJECT)
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
            (task.id, upstream.id),
        )
    fields = dict(commit=None, approver="local-fixture")
    with pytest.raises(ApprovalDenied, match="dependencies must be Done"):
        open_gate(inbox, task, artifact="settlement-report-v1", **fields)
    finish(ledger, upstream)
    with pytest.raises(ApprovalDenied, match="new exact commit or artifact"):
        open_gate(inbox, task, artifact="settlement-report-v1", **fields)
    open_gate(inbox, task, artifact="settlement-report-v2", **fields)
    [card] = cli(state, "status")["decisions"]
    assert card["waiting_state"] == WaitingState.HUMAN
    assert card["artifact_version"] == "settlement-report-v2"
    assert card["exact_version"] == "spec:1#artifact=settlement-report-v2"

    # A receipt written with the earlier spec-only version must still fence delivery.
    legacy_prefix = inbox._prefix({**card, "exact_version": "spec:1"})
    with ledger._write() as db:
        db.execute(
            """
            INSERT INTO delivery_receipts
                (id, project_id, task_id, channel, idempotency_key, status, created_at)
            VALUES ('previous', ?, ?, 'local', ?, 'unknown', ?)
            """,
            (PROJECT, task.id, legacy_prefix + "previous-delivery", NOW.isoformat()),
        )
    assert (
        inbox.deliver(
            PROJECT,
            "local",
            lambda _: pytest.fail("the prior receipt already fenced this gate"),
        )
        == []
    )

    for stale_version in ("spec:1", "spec:1#artifact=settlement-report-v1"):
        assert (
            approve_card(
                state, card, "wrong-artifact", version=stale_version
            ).returncode
            == 1
        )
    result = approve_card(state, card, "current-artifact")
    assert result.returncode == 0, result.stderr
    assert records(ledger, "SELECT idempotency_key, scope_json FROM approvals") == [
        ("current-artifact", '{"artifact_version":"settlement-report-v2"}')
    ]


@pytest.mark.slow
def test_project_inbox_groups_and_tracks_delivery_by_member(tmp_path):
    now = NOW
    ledger = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: now)
    inbox = DecisionInbox(ledger)
    project(ledger)
    project(ledger, "other")
    parent = start(ledger, "parent")
    upstream = start(ledger, "signature")
    topic = ("subscription",)
    first = start(ledger, "first", business_topics=topic)
    second = start(ledger, "second", business_topics=topic)
    third = start(ledger, "third")
    tracking = start(ledger, "p1", tracking_only=True)
    foreign = start(ledger, "foreign", project_id="other", business_topics=topic)
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
            (first.id, upstream.id),
        )
        db.execute(
            "UPDATE tasks SET parent_task_id = ? WHERE id IN (?, ?)",
            (parent.id, second.id, third.id),
        )
    with pytest.raises(ApprovalDenied, match="waiting_upstream"):
        open_gate(inbox, first)
    with pytest.raises(ApprovalDenied, match="tracking-only"):
        open_gate(inbox, tracking)
    assert [(card["task_id"], card["waiting_state"]) for card in inbox.cards("p")] == [
        (first.id, WaitingState.UPSTREAM)
    ]
    assert not records(ledger, "SELECT id FROM decision_gates")
    inbox.deliver(
        "p", "local", lambda _: pytest.fail("upstream and tracking must stay quiet")
    )
    for target in (TaskState.IN_REVIEW, TaskState.MERGING, TaskState.DONE):
        upstream = ledger.transition_task(
            upstream.id, target, expected_version=upstream.version
        )
    with pytest.raises(ApprovalDenied, match="new exact commit"):
        open_gate(inbox, first)
    assert inbox.cards("p")[0]["waiting_state"] == WaitingState.UPSTREAM
    with pytest.raises(ApprovalDenied, match="business_context"):
        open_gate(inbox, first, commit=SECOND, business_context="")
    open_gate(inbox, first, commit=SECOND)
    open_gate(inbox, second)
    open_gate(inbox, third)
    open_gate(inbox, foreign)
    [bundle] = inbox.cards("p")
    assert [member["gate_id"] for member in bundle["members"]] == [
        "gate-first",
        "gate-second",
        "gate-third",
    ]
    assert all(bundle[field] for field in DETAILS)
    assert all(
        member["business_context"] == DETAILS["business_context"]
        for member in bundle["members"]
    )
    assert [card["task_id"] for card in inbox.cards("other")] == ["foreign"]
    sent = []
    assert inbox.deliver("p", "local", lambda cards: sent.extend(cards) or {}) == []
    [delivery] = sent
    assert len(delivery["members"]) == 3
    assert not inbox.confirm("other-channel", delivery["delivery_id"], "read-back")
    assert records(
        ledger, "SELECT task_id, status FROM delivery_receipts ORDER BY rowid"
    ) == [("first", "unknown"), ("second", "unknown"), ("third", "unknown")]
    # Approving the anchor changes membership while receipt recovery is pending.
    ledger.record_approval(
        "gate-first",
        scope(first, SECOND),
        idempotency_key="approved-first",
        expires_at=NOW + timedelta(minutes=5),
    )
    pending, status = inbox.cards("p")
    assert [member["task_id"] for member in pending["members"]] == ["second", "third"]
    assert (
        status["task_id"] == "first"
        and status["waiting_state"] == WaitingState.EXECUTION
    )
    inbox.deliver(
        "p", "local", lambda _: pytest.fail("unknown receipts fence each member")
    )
    assert inbox.confirm("local", delivery["delivery_id"], "read-back")
    assert (
        records(
            ledger, "SELECT status, external_ref FROM delivery_receipts ORDER BY rowid"
        )
        == [("delivered", "read-back")] * 3
    )
    now += timedelta(minutes=120)
    assert (
        len(
            inbox.deliver(
                "p",
                "local",
                lambda cards: {card["delivery_id"]: "confirmed" for card in cards},
            )
        )
        == 1
    )
    assert records(ledger, "SELECT task_id FROM delivery_receipts ORDER BY rowid") == [
        ("first",),
        ("second",),
        ("third",),
        ("second",),
        ("third",),
    ]


def rejected_run(ledger, task, epoch):
    run_id = f"{task.id}-{epoch}"
    with ledger._write() as db:
        db.execute(
            """
            INSERT INTO runs (
                id, task_id, spec_version, fencing_epoch, role, runner_type, dispatch_state,
                base_commit, head_commit, requested_provider, requested_model, requested_effort,
                observation_status, summary_json
            ) VALUES (?, ?, ?, ?, 'verifier', 'fixture', 'failed', ?, ?,
                      'codex', 'fixture', 'high', 'verified',
                      '{"review_rejection":"assertion_failed","failed_assertions":["total"]}')
            """,
            (run_id, task.id, task.spec_version, epoch, FIRST, FIRST),
        )
    return run_id


@pytest.mark.slow
def test_ledger_guard_and_attested_review_fuse(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: NOW)
    inbox = DecisionInbox(ledger)
    project(ledger)
    acceptance = start(ledger, "acceptance", review=True)
    with pytest.raises(ApprovalDenied, match="why_not_automated"):
        open_gate(inbox, acceptance, acceptance=True, why_not_automated=" ")
    why = "本地服务和浏览器只能验证计算，无法确认结算是否符合业务约定。"
    waiting = open_gate(inbox, acceptance, acceptance=True, why_not_automated=why)
    ledger.record_approval(
        "gate-acceptance",
        scope(acceptance, acceptance=True),
        idempotency_key="original",
        expires_at=NOW + timedelta(minutes=5),
    )
    revised = ledger.revise_task(
        acceptance.id,
        expected_version=waiting.version,
        changed_by="owner",
        change_reason="Update the instructions",
        diff={"instructions": "clarify context"},
    )
    with pytest.raises(ApprovalDenied, match="new exact commit"):
        open_gate(
            inbox, revised, acceptance=True, gate="recheck", why_not_automated=why
        )
    assert (
        open_gate(
            inbox,
            revised,
            commit=SECOND,
            acceptance=True,
            gate="recheck",
            why_not_automated=why,
        ).state
        == TaskState.WAITING_HUMAN
    )
    with pytest.raises(ApprovalDenied, match="scope"):
        ledger.record_approval(
            "recheck",
            scope(revised, FIRST, acceptance=True),
            idempotency_key="wrong",
            expires_at=NOW + timedelta(minutes=5),
        )

    dispatcher = Dispatcher(ledger, object())

    def reject_twice(task):
        for epoch in (1, 2):
            task = dispatcher.apply_review_rejection(
                task.id,
                rejected_run(ledger, task, epoch),
                expected_version=task.version,
            )
            if epoch == 1:
                assert task.state == TaskState.IN_PROGRESS
                task = ledger.transition_task(
                    task.id, TaskState.IN_REVIEW, expected_version=task.version
                )
        return task

    healthy = start(ledger, "review", review=True)
    blocked = start(ledger, "blocked-review", review=True)
    upstream = start(ledger, "repair")
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
            (blocked.id, upstream.id),
        )
    assert reject_twice(healthy).state == TaskState.BLOCKED
    assert reject_twice(blocked).state == TaskState.BLOCKED
    assert not records(
        ledger,
        "SELECT id FROM decision_gates WHERE task_id IN (?, ?)",
        (healthy.id, blocked.id),
    )
    assert records(
        ledger,
        "SELECT source_ref FROM tasks WHERE source_type = 'graph_analysis' ORDER BY source_ref",
    ) == [(blocked.id,), (healthy.id,)]
    cards = {card["task_id"]: card for card in inbox.cards("p")}
    assert healthy.id not in cards and blocked.id not in cards
    business = ledger.get_task(acceptance.id)
    dispatcher.recover_legacy_review_gate(business.id, expected_version=business.version)
    assert ledger.get_task(business.id) == business
    assert cards[acceptance.id]["waiting_state"] == WaitingState.HUMAN

    legacy = start(ledger, "legacy-review", review=True)
    run_id = rejected_run(ledger, legacy, 1)
    with ledger._write() as db:
        db.execute(
            """INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary)
               VALUES (?, ?, ?, ?, 'independent_review_rejection', ?, 0,
                       '{"reason":"assertion_failed","failed_assertions":["total"]}')""",
            (f"rejection-{run_id}", legacy.id, run_id, legacy.spec_version, FIRST),
        )
        db.execute(
            """INSERT INTO decision_gates (id, task_id, spec_version, gate_type, action_headline,
                   reason, resume_condition, target_resume_state, approver_id, action_kind,
                   target_env, exact_commit_sha, scope_json, status)
               VALUES (?, ?, ?, 'decision', '再次补正', '旧版', '批准后继续', 'InProgress', 'owner',
                       'approve_decision', 'local', ?, ?, 'approved')""",
            (
                f"verification-{run_id}",
                legacy.id,
                legacy.spec_version,
                FIRST,
                json.dumps({"review_run": run_id}),
            ),
        )
        db.execute(
            "UPDATE tasks SET state = 'WaitingHuman', version = version + 1 WHERE id = ?",
            (legacy.id,),
        )
    waiting = ledger.get_task(legacy.id)
    dispatcher.recover_legacy_review_gate(waiting.id, expected_version=waiting.version)
    assert ledger.get_task(legacy.id).state == TaskState.BLOCKED
    assert records(
        ledger, "SELECT status FROM decision_gates WHERE task_id = ?", (legacy.id,)
    ) == [("expired",)]
    assert records(
        ledger, "SELECT state FROM tasks WHERE source_ref = ?", (legacy.id,)
    ) == [("Ready",)]

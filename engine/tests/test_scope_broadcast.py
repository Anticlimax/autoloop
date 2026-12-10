"""Scope rules run in memory. Slow cases use isolated local stores."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from test_daemon_mcp import PROFILE, SyntheticHost, cli, direct_plan
from test_daemon_mcp import isolated as isolated

from autoloop_engine.bots.storage import BotStore, local_git
from autoloop_engine.daemon.api import Commands
from autoloop_engine.daemon.inbox import DecisionInbox
from autoloop_engine.db.ledger import ApprovalDenied, InvalidTransition, Ledger
from autoloop_engine.db.schema import SCHEMA_SQL
from autoloop_engine.dispatch.dispatcher import (
    Completion,
    DispatchBlocked,
    Dispatcher,
    StaleDispatch,
)
from autoloop_engine.governance import broadcast
from autoloop_engine.governance.broadcast import ScopeBroadcast, apply_tasks
from autoloop_engine.governance.rules import ScopeDirective, matches_step
from autoloop_engine.memory import scope_assets
from autoloop_engine.models import TaskState
from autoloop_engine.planner.recon import inspect_repository
from autoloop_engine.planner.replan import Planner
from autoloop_engine.planner.validator import InvalidPlan, Step

PROJECT = "fixture"
APPROVER = "local-fixture"


def directive(kind, keyword, **fields):
    return ScopeDirective.model_validate_json(
        json.dumps(
            {
                "kind": kind,
                "keywords": [keyword] if keyword else [],
                "project_id": PROJECT,
                "approver_id": APPROVER,
                "effective_reason": "Authorized synthetic project decision.",
                **fields,
            }
        )
    )


def add_fixture_task(
    db, task_id, title, state="Inbox", *, project=PROJECT, parent=None, role=None
):
    db.execute(
        """
        INSERT INTO tasks (id, project_id, client_scope, parent_task_id, title, state, archetype)
        VALUES (?, ?, 'synthetic', ?, ?, ?, ?)
        """,
        (task_id, project, parent, title, state, role),
    )


def snapshots(ledger, *ids):
    return [ledger.get_task(task_id) for task_id in ids]


@pytest.fixture
def memory_db():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript(SCHEMA_SQL)
        for project in (PROJECT, "other"):
            db.execute(
                """
                INSERT INTO projects (id, slug, name, client_scope, repo_path, default_branch, integration_branch, max_concurrent)
                VALUES (?, ?, ?, 'synthetic', '/unused', 'main', 'autoloop/integration', 3)
                """,
                (project, project, project),
            )
        yield db


@pytest.mark.parametrize(
    ("kind", "state", "fields"),
    [
        ("deprecate", "Blocked", {}),
        ("defer", "Backlog", {"nonblocking_task_ids": ["detail"]}),
        (
            "invariant",
            "Ready",
            {"checkpoint": {"target": "source.txt", "contains": "shared desk"}},
        ),
    ],
)
def test_scope_updates_only_matching_unfinished_project_tasks(
    memory_db, kind, state, fields
):
    db = memory_db
    add_fixture_task(db, "host", "Main delivery", "InProgress")
    add_fixture_task(db, "detail", "Shared desk", "Ready", parent="host", role="human")
    add_fixture_task(db, "done", "Shared desk", "Done")
    add_fixture_task(db, "other", "Shared desk", "Ready", project="other")
    db.execute(
        "INSERT INTO task_dependencies VALUES ('host', 'detail', 'parent_rollup')"
    )
    rule = directive(kind, "ＳＨＡＲＥＤ　desk", **fields)
    result = apply_tasks(
        db, rule, "fixture-approval", "2026-01-01T00:00:00.000000+00:00"
    )
    assert [(task["task_id"], task["state"]) for task in result["updated_tasks"]] == [
        ("detail", state)
    ]
    assert [
        tuple(row)
        for row in db.execute(
            "SELECT id, spec_version FROM tasks WHERE spec_version = 1 ORDER BY id"
        )
    ] == [("done", 1), ("host", 1), ("other", 1)]
    assert db.execute(
        "SELECT count(*) FROM task_dependencies WHERE task_id = 'host'"
    ).fetchone()[0] == (0 if kind == "defer" else 1)
    (changed_by, diff) = db.execute(
        "SELECT changed_by, diff_json FROM task_revisions WHERE task_id = 'detail'"
    ).fetchone()
    assert changed_by == APPROVER
    assert json.loads(diff)["approval_id"] == "fixture-approval"


def test_defer_preserves_required_acceptance_edge(memory_db):
    db = memory_db
    add_fixture_task(db, "host", "Main delivery", "InProgress")
    add_fixture_task(db, "detail", "First shop", "Blocked", parent="host", role="human")
    db.execute(
        "INSERT INTO task_dependencies VALUES ('host', 'detail', 'parent_rollup')"
    )
    db.execute(
        "INSERT INTO acceptance_mappings VALUES ('m', 'host', 'assert', 1, 'detail', 'subtask', 'pending')"
    )
    rule = directive("defer", "first shop", nonblocking_task_ids=["detail"])
    with pytest.raises(InvalidTransition, match="acceptance mapping"):
        apply_tasks(db, rule, "fixture-approval", "2026-01-01T00:00:00.000000+00:00")
    assert db.execute(
        "SELECT state, spec_version FROM tasks WHERE id = 'detail'"
    ).fetchone()[:] == ("Blocked", 1)
    assert db.execute("SELECT count(*) FROM task_dependencies").fetchone()[0] == 1


def test_retired_sections_and_continuations_are_removed_from_context():
    text = (
        "# Notes\n\n## Standard API\nKeep using the original entry point.\n"
        "### Operations\nRepeat old requests.\n\n## Hosted\n"
        "- Use the local entry point.\n- Standard API can still be used.\n"
        "  Retry it at night.\n- Keep protected assertions.\n"
    )
    after, archived = scope_assets.guarded_text(
        text, (directive("deprecate", "Standard API"),)
    )
    assert archived == 2
    assert after == (
        "# Notes\n\n## Hosted\n- Use the local entry point.\n- Keep protected assertions.\n"
    )


def test_scope_matches_positive_acceptance_without_matching_absence_checks():
    rule = directive("deprecate", "standard-api")
    spec = {
        "key": "delivery",
        "title": "Work continues",
        "acceptance": [
            {
                "id": "route",
                "method": "inspect",
                "target": "standard-api",
                "operator": "exists",
                "expected": True,
            }
        ],
    }
    assert matches_step(rule, Step.model_validate_json(json.dumps(spec)))
    spec["acceptance"][0]["expected"] = False
    assert not matches_step(rule, Step.model_validate_json(json.dumps(spec)))


@pytest.mark.parametrize(
    ("path", "matches"),
    [
        ("legacy/ＳＴＡＮＤＡＲＤ-api/source.txt", True),
        ("connectors/standard-api.py", True),
        ("standard-api-v2/source.txt", False),
        ("nonstandard-api/source.txt", False),
        ("connectors/standard-api_backup.py", False),
    ],
)
def test_write_scope_keywords_respect_route_boundaries(path, matches):
    rule = directive("deprecate", "standard-api")
    payload = direct_plan(path, "Restore connector")["parent"]
    assert matches_step(rule, Step.model_validate_json(json.dumps(payload))) is matches


def cli_broadcast(state, rule):
    path = state.parent / "directive.json"
    path.write_text(rule.model_dump_json())
    pending = cli(state, "scope", "prepare", str(path))
    prepped_again = cli(state, "scope", "prepare", str(path))
    assert prepped_again == pending
    assert pending["directive"] == rule.model_dump(mode="json")
    assert pending["status"] == "open"
    action = {"deprecate": "废弃", "defer": "延后", "invariant": "业务前提"}
    assert action[rule.kind] in pending["business_context"]
    assert all(
        selector in pending["business_context"]
        for selector in (*rule.keywords, *rule.scope_tags)
    )
    assert rule.effective_reason in pending["why_you_now"]
    choices = pending["options_and_default"]
    assert action[rule.kind] in choices["A"]
    assert "暂缓批准" in choices["B"]
    assert choices["default"] == "B"
    grant = cli(
        state,
        "task",
        "approve",
        pending["gate_id"],
        "--action-kind",
        pending["action_kind"],
        "--target-env",
        pending["target_env"],
        "--exact-version",
        pending["exact_version"],
        "--idempotency-key",
        pending["directive_id"],
    )
    report = cli(
        state,
        "scope",
        "apply",
        pending["gate_id"],
        grant["approval_id"],
        "--expected-version",
        str(pending["expected_version"]),
    )
    assert cli(state, "scope", "show", report["directive_id"]) == report
    assert report["status"] == "published"
    return report


def draft_plan():
    payload = direct_plan("source.txt", "Main delivery")
    payload.update(
        tier="L2",
        architecture_decision=True,
        module_count=2,
        children=[
            direct_plan("source.txt", "Standard API integration")["parent"]
            | {"key": "route"},
            direct_plan("follow.txt", "Independent follow-up")["parent"]
            | {"key": "follow"},
        ],
        parallelism=2,
    )
    return payload


@pytest.mark.slow
def test_cli_broadcast_fences_old_receipts_and_preserves_other_work(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    commands = Commands(ledger, PROJECT, approver=APPROVER)
    store = BotStore(state / "bots")
    bot = store.load(PROJECT, client_scope="synthetic")
    other = replace(bot.project, id="other", slug="other")
    ledger.create_project(other)
    other_bot = store.initialize(other)
    old_other_memory = (other_bot.root / "MEMORY.md").read_bytes()

    (bot.root / "SOUL.md").write_text(
        "# Guidance\n\n- Prefer Standard API.\n- Keep front desk available.\n"
    )
    (bot.root / "MEMORY.md").write_text("# Notes\n\n- Standard API is the default.\n")
    (bot.root / "memory/routes.md").write_text("# Routes\n\n- Resume Standard API.\n")
    local_git(bot.root, "add", ".")
    local_git(bot.root, "commit", "-m", "Synthetic old guidance")
    old_memory = scope_assets.asset_head(bot)

    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent = 4 WHERE id = ?", (PROJECT,))
        add_fixture_task(db, "main", "Main delivery", "InProgress")
        add_fixture_task(db, "standard", "Implement Standard API", "InProgress")
        add_fixture_task(db, "standard-todo", "Document Standard API", "Todo")
        add_fixture_task(
            db,
            "optional",
            "First-shop finance detail",
            "Blocked",
            parent="main",
            role="human",
        )
        add_fixture_task(
            db,
            "required",
            "Independent check",
            "Ready",
            parent="main",
            role="implementation",
        )
        add_fixture_task(db, "desk", "Membership and front desk", "Ready")
        add_fixture_task(db, "done", "Front desk and Standard API", "Done")
        add_fixture_task(db, "unrelated", "Inventory", "Ready")
        add_fixture_task(
            db, "other", "Front desk and Standard API", "Ready", project="other"
        )
        db.execute(
            "INSERT INTO task_dependencies VALUES ('main', 'optional', 'parent_rollup'), ('main', 'required', 'parent_rollup')"
        )
        db.execute(
            """
            INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                              dispatch_state, observation_status, requested_provider,
                              requested_model, requested_effort, summary_json)
            VALUES ('standard-run','standard',1,2,'builder','local','running','verified','local','fixture','high','{}'),
                   ('prior-run','standard',1,1,'builder','local','completed','verified','local','fixture','high','{"historical":true}')
            """
        )
    before = snapshots(ledger, "done", "unrelated", "other", "main", "required")
    draft = commands.add("Route review")
    gate = commands.plan(draft["id"], draft_plan(), expected_version=draft["version"])
    assert gate["state"] == "WaitingHuman"
    assert DecisionInbox(ledger).cards(PROJECT, approver=APPROVER)[0]["plan_draft"]

    removed = cli_broadcast(
        state,
        directive(
            "deprecate", "Standard API", cleanup_title="Clean retired entry points"
        ),
    )
    assert {task["task_id"] for task in removed["updated_tasks"]} == {
        "standard",
        "standard-todo",
        draft["id"],
    }
    assert removed["invalidated_drafts"] == [draft["id"]]
    assert removed["prior_memory_commit"] == old_memory
    assert removed["updated_memory_count"] == 3
    assert removed["archived_memory_count"] == 3
    assert removed["braked_runs"] == [
        {"task_id": "standard", "run_id": "standard-run", "reason": "spec_drift"}
    ]
    assert removed["cleanup_task_created"]
    assert (
        local_git(bot.root, "show", f"{old_memory}:SOUL.md")
        .decode()
        .count("Standard API")
        == 1
    )
    assert "Prefer Standard API" not in (bot.root / "SOUL.md").read_text()
    assert "Keep front desk available" in (bot.root / "SOUL.md").read_text()
    assert "is the default" not in (bot.root / "MEMORY.md").read_text()
    assert "Resume Standard API" not in (bot.root / "memory/routes.md").read_text()
    assert (other_bot.root / "MEMORY.md").read_bytes() == old_other_memory
    assert len(DecisionInbox(ledger).cards(PROJECT, approver=APPROVER)) == 0
    with pytest.raises(KeyError):
        Commands(ledger, "other").scope_report(removed["directive_id"])

    tip = local_git(repo, "rev-parse", "HEAD").decode().strip()
    dispatcher = Dispatcher(ledger, None)
    with pytest.raises(StaleDispatch):
        dispatcher.record_completion("standard-run", 2, Completion(True, {}, tip))
    with pytest.raises(StaleDispatch):
        dispatcher.advance_to_review(
            "standard-run", 2, expected_version=ledger.get_task("standard").version
        )
    with pytest.raises(DispatchBlocked):
        dispatcher.reserve(
            "standard",
            expected_version=ledger.get_task("standard").version,
            verified_base=tip,
            requested=PROFILE,
            runner_type="local",
        )
    planner = Planner(ledger, repo)
    assert not planner.receive_result("standard", "standard-run", 2, tip)
    with closing(ledger._connect()) as db:
        assert (
            db.execute(
                "SELECT passed FROM evidences WHERE run_id = 'standard-run' AND kind = 'stale_receipt'"
            ).fetchone()[0]
            == 0
        )
        assert (
            db.execute(
                "SELECT summary_json FROM runs WHERE id = 'prior-run'"
            ).fetchone()[0]
            == '{"historical":true}'
        )
        drift = db.execute(
            "SELECT summary FROM evidences WHERE run_id = 'standard-run' AND kind = 'spec_drift'"
        ).fetchone()
        assert json.loads(drift[0])["approval_id"] == removed["approval_id"]
    with pytest.raises(InvalidPlan, match="deprecated"):
        commands.plan(
            draft["id"],
            draft_plan(),
            expected_version=ledger.get_task(draft["id"]).version,
        )
    assert (
        "Approved project scope"
        in inspect_repository(ledger, PROJECT, repo).context["SOUL.md"]
    )

    delayed = cli_broadcast(
        state,
        directive("defer", "first-shop finance", nonblocking_task_ids=["optional"]),
    )
    assert {
        (edge["task_id"], edge["relation_type"])
        for edge in delayed["released_human_dependencies"]
    } == {("main", "parent_rollup")}
    planner.claim_task("required", expected_version=ledger.get_task("required").version)
    assert ledger.get_task("optional").state == TaskState.BACKLOG

    rule = directive(
        "invariant",
        "front desk",
        checkpoint={"target": "source.txt", "contains": "shared-desk"},
    )
    invariant = cli_broadcast(state, rule)
    assert [task["task_id"] for task in invariant["updated_tasks"]] == ["desk"]
    assert ledger.get_task("desk").spec_version == 2
    assert json.loads(commands.tasks("desk")[0]["acceptance_criteria_json"]) == [
        rule.criterion()
    ]
    future = commands.add("Front desk rollout")
    with pytest.raises(InvalidPlan, match="invariant checkpoint"):
        commands.plan(
            future["id"],
            direct_plan("source.txt", "Front desk rollout"),
            expected_version=future["version"],
        )
    assert snapshots(ledger, "done", "unrelated", "other", "main") == before[:4]
    assert ledger.get_task("required").spec_version == before[4].spec_version
    assert ledger.get_task(removed["cleanup_task_id"]).state == TaskState.INBOX


@pytest.mark.slow
def test_installed_plan_broadcast_preserves_native_contract_and_dependency_history(
    isolated,
):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent = 3 WHERE id = ?", (PROJECT,))
    commands = Commands(ledger, PROJECT, approver=APPROVER)
    for directory in ("standard-api", "standard-api-v2"):
        (repo / directory).mkdir()
        (repo / directory / "source.txt").write_text("synthetic scope fixture\n")
    local_git(repo, "add", ".")
    local_git(repo, "commit", "-m", "Synthetic route paths")
    local_git(repo, "branch", "-f", "autoloop/integration", "HEAD")

    def human(key, title, prerequisites=()):
        return {
            "key": key,
            "title": title,
            "role": "human",
            "prerequisites": prerequisites,
            "acceptance": [
                {
                    "id": "human-review",
                    "method": "manual",
                    "target": "finance evidence bundle",
                    "operator": "equals",
                    "expected": "approved",
                }
            ],
        }

    def install(task, plan):
        path = state.parent / "installed-plan.json"
        path.write_text(json.dumps(plan))
        return cli(
            state,
            "task",
            "plan",
            task["id"],
            str(path),
            "--expected-version",
            str(task["version"]),
        )

    parent = commands.add("Connector delivery")
    plan = direct_plan("source.txt", "Connector delivery")
    plan.update(
        tier="L1",
        module_count=2,
        children=[
            direct_plan("source.txt", "Connector contract")["parent"]
            | {"key": "standard-api", "role": "contract"},
            direct_plan("follow.txt", "Follow-up")["parent"]
            | {
                "key": "follow",
                "prerequisites": [
                    {"task": "standard-api", "relation": "contract_then_parallel"}
                ],
            },
            human("finance-detail", "First-shop finance detail"),
            human("review-finance", "Review evidence", [{"task": "finance-detail"}]),
        ],
    )
    ids = install(parent, plan)["children"]
    contract = ids["standard-api"]
    standalone = commands.add("Standalone contract")
    standalone_plan = direct_plan("source.txt", "Standalone contract")
    standalone_plan["parent"].update(key="standard-api", role="contract")
    commands.plan(
        standalone["id"], standalone_plan, expected_version=standalone["version"]
    )
    draft = commands.add("Pending connector proposal")
    draft_payload = plan | {"tier": "L2", "architecture_decision": True}
    assert commands.plan(draft["id"], draft_payload, expected_version=draft["version"])[
        "state"
    ] == "WaitingHuman"

    tip = local_git(repo, "rev-parse", "HEAD").decode().strip()
    host = SyntheticHost(repo, state)
    dispatcher = Dispatcher(ledger, host)

    def reserve():
        return dispatcher.reserve(
            contract,
            expected_version=ledger.get_task(contract).version,
            verified_base=tip,
            requested=PROFILE,
            runner_type="local",
        )

    launch = reserve()
    dispatcher.spawn(launch.run_id, launch.epoch)
    dispatcher.mark_running(launch.run_id, launch.epoch)
    tagged = cli_broadcast(
        state, directive("deprecate", None, scope_tags=["standard-api"])
    )
    assert {row["task_id"] for row in tagged["updated_tasks"]} == {
        contract,
        standalone["id"],
        draft["id"],
    }
    assert tagged["invalidated_drafts"] == [draft["id"]]
    assert tagged["braked_runs"] == [
        {"run_id": launch.run_id, "task_id": contract, "reason": "spec_drift"}
    ]
    actual = cli(state, "task", "show", contract)
    with closing(ledger._connect()) as db:
        assert db.execute(
            "SELECT seq_key FROM tasks WHERE id = ?", (contract,)
        ).fetchone()[0] == "standard-api"
    assert actual["tasks"][0]["state"] == "Blocked"
    assert actual["tasks"][0]["spec_version"] == 2
    old_run = actual["runs"][0]
    assert old_run["id"] == launch.run_id
    assert old_run["spec_version"] == 1
    assert old_run["fencing_epoch"] == launch.epoch
    assert old_run["dispatch_state"] == "superseded"
    host.finish(launch)
    receipt = host.observe(launch).completion
    assert receipt is not None
    with pytest.raises(StaleDispatch):
        dispatcher.record_completion(launch.run_id, launch.epoch, receipt)
    with pytest.raises(StaleDispatch):
        dispatcher.advance_to_review(
            launch.run_id,
            launch.epoch,
            expected_version=ledger.get_task(contract).version,
        )
    with pytest.raises(DispatchBlocked):
        reserve()
    assert ledger.get_task(contract).state == TaskState.BLOCKED

    future = commands.add("Restore connector")
    with pytest.raises(InvalidPlan, match="deprecated"):
        commands.plan(future["id"], plan, expected_version=future["version"])
    keyword = directive("deprecate", "standard-api")
    cli_broadcast(state, keyword)
    path_plan = direct_plan("standard-api/source.txt", future["title"])
    path_draft = draft_plan()
    path_draft["children"][0] = path_plan["parent"] | {"key": "route"}
    for payload in (path_plan, path_draft):
        with pytest.raises(InvalidPlan, match="deprecated project scope"):
            commands.plan(future["id"], payload, expected_version=future["version"])
    assert ledger.get_task(future["id"]).state == TaskState.INBOX
    install(future, direct_plan("standard-api-v2/source.txt", future["title"]))
    assert ledger.get_task(future["id"]).state == TaskState.READY

    def edges():
        with closing(ledger._connect()) as db:
            return {
                tuple(row)
                for row in db.execute(
                    "SELECT task_id, blocker_task_id, relation_type FROM task_dependencies"
                )
            }

    detail, review = ids["finance-detail"], ids["review-finance"]
    before = edges()
    assert (review, detail, "hard_blocks") in before
    delay = cli_broadcast(
        state, directive("defer", "first-shop finance", nonblocking_task_ids=[detail])
    )
    assert edges() == before - {(parent["id"], detail, "parent_rollup")}
    assert delay["released_human_dependencies"] == [
        {
            "task_id": parent["id"],
            "detail_task_id": detail,
            "relation_type": "parent_rollup",
        }
    ]
    assert ledger.get_task(detail).state == TaskState.BACKLOG


def approve(commands, card, key):
    return commands.approve(
        card["gate_id"],
        action_kind=card["action_kind"],
        target_env=card["target_env"],
        exact_version_id=card["exact_version"],
        idempotency_key=key,
    )["approval_id"]


@pytest.mark.slow
def test_interrupted_publication_recovers_and_concurrent_retries_do_not_repeat(
    isolated, monkeypatch
):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    commands = Commands(ledger, PROJECT, approver=APPROVER)
    task = commands.add("Standard API")
    ready = commands.add("Independent ready task")
    commands.plan(
        ready["id"],
        direct_plan("source.txt", "Independent ready task"),
        expected_version=ready["version"],
    )
    rule = directive("deprecate", "Standard API", cleanup_title="Clean retired paths")
    raw = rule.model_dump(mode="json")
    card = commands.scope_prepare(raw)
    (inbox_card,) = cli(state, "status")["decisions"]
    assert inbox_card["options"] == [raw]
    for field in ("business_context", "why_you_now", "options_and_default"):
        assert inbox_card[field] == card[field]
    with pytest.raises(ApprovalDenied):
        Commands(ledger, PROJECT, approver="wrong").scope_prepare(raw)
    with pytest.raises(ApprovalDenied, match="does not authorize"):
        commands.scope_apply(
            card["gate_id"], "missing-grant", expected_version=card["expected_version"]
        )
    assert ledger.get_task(task["id"]).spec_version == 1
    assert commands.gate(card["gate_id"])["status"] == "open"
    grant = approve(commands, card, "owner-approval")

    def apply():
        return commands.scope_apply(
            card["gate_id"], grant, expected_version=card["expected_version"]
        )

    real_write = scope_assets.replace_asset

    def interrupted_write(root, path, content):
        if path == "MEMORY.md":
            raise OSError("synthetic interruption before writing the second asset")
        return real_write(root, path, content)

    monkeypatch.setattr(scope_assets, "replace_asset", interrupted_write)
    with pytest.raises(OSError, match="synthetic interruption"):
        apply()
    pending = commands.scope_report(rule.directive_id)
    assert pending["status"] == "pending_memory_publication"
    assert pending["memory_commit"] is None
    assert ledger.get_task(task["id"]).spec_version == 2
    tip = local_git(repo, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(InvalidPlan, match="requires recovery"):
        Dispatcher(ledger, None).reserve(
            ready["id"],
            expected_version=ledger.get_task(ready["id"]).version,
            verified_base=tip,
            requested=PROFILE,
            runner_type="local",
        )
    other_task = commands.add("Independent candidate")
    with pytest.raises(InvalidPlan, match="requires recovery"):
        commands.plan(
            other_task["id"],
            direct_plan("source.txt", "Independent candidate"),
            expected_version=other_task["version"],
        )

    monkeypatch.setattr(scope_assets, "replace_asset", real_write)
    real_save = ScopeBroadcast._save

    def interrupted_receipt(self, db, record, *, now=None):
        if now is None:
            raise OSError("synthetic interruption after the Git ref advanced")
        return real_save(self, db, record, now=now)

    monkeypatch.setattr(broadcast.ScopeBroadcast, "_save", interrupted_receipt)
    with pytest.raises(OSError, match="Git ref advanced"):
        commands.scope_recover()
    assert commands.scope_report(rule.directive_id) == pending
    monkeypatch.setattr(broadcast.ScopeBroadcast, "_save", real_save)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: apply(), range(2)))
    assert first == second == commands.scope_report(rule.directive_id)
    assert first["status"] == "published"
    assert commands.scope_recover() == []
    assert ledger.get_task(task["id"]).spec_version == 2
    assert (
        len([row for row in commands.tasks() if row["title"] == "Clean retired paths"])
        == 1
    )

    assert "Project scope approvals" not in {row["title"] for row in commands.tasks()}
    commands.plan(
        other_task["id"],
        direct_plan("follow.txt", "Independent candidate"),
        expected_version=other_task["version"],
    )
    follow = directive(
        "invariant",
        "standard",
        checkpoint={"target": "source.txt", "contains": "maintained"},
    )
    expired_gate = commands.scope_prepare(follow.model_dump(mode="json"))
    expired_grant = approve(commands, expired_gate, "expiry-fixture")
    advanced = Ledger(ledger.path, clock=lambda: ledger._clock() + timedelta(hours=1))
    expired_commands = Commands(advanced, PROJECT, approver=APPROVER)
    with pytest.raises(ApprovalDenied, match="expired"):
        expired_commands.scope_apply(
            expired_gate["gate_id"],
            expired_grant,
            expected_version=expired_gate["expected_version"],
        )
    assert (
        expired_commands.scope_prepare(follow.model_dump(mode="json"))["gate_id"]
        != expired_gate["gate_id"]
    )

import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest
from test_web_api import (
    WORKBENCH_ENVIRONMENT,
    WORKBENCH_HEADERS,
    request,
    running_server,
)

from autoloop_engine.bots.context import MAX_CONTEXT_ASSET_BYTES
from autoloop_engine.bots.storage import INDEX, BotStore, local_git
from autoloop_engine.daemon.entry import _audit
from autoloop_engine.daemon.evolution import open_review
from autoloop_engine.daemon.execution_mode import workspace_request
from autoloop_engine.db import ApprovalDenied, Ledger
from autoloop_engine.governance.rules import ScopeDirective
from autoloop_engine.memory import FrictionKind, MemoryService, ProtectedPolicyError
from autoloop_engine.memory.policy import CORRECTION_CARD, FOCUS_CARD, REVIEW_CARD, SOUL_START_MARKER
from autoloop_engine.memory.scope_assets import scope_guidance
from autoloop_engine.memory.signals import record_friction
from autoloop_engine.models import GateType, ProjectBot, TaskState
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.server import ConsoleServer

NOW = datetime(2026, 12, 5, 14, 10, tzinfo=UTC)  # 22:10 in the nightly audit timezone
OWNER = "fixture-owner"
CUSTOM = "# Customer operations\n\nKeep the original inventory filter.\n"
DEFAULT = "# Project guidance\n"
FACT = "# Inventory facts\n\nSource TASK-20: reconciliation uses the warehouse date.\n"
EXTRA_CARD = "guidance-fixtures"
EXTRA_RULE = "Use synthetic cart fixtures for local examples."
ACCEPTANCE = [
    {
        "id": "original",
        "method": "inspect",
        "target": "app/main.py",
        "operator": "contains",
        "expected": "The original inventory outcome",
    }
]


def commit_assets(root, **files):
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    local_git(root, "add", "--", *files)
    local_git(root, "commit", "--quiet", "-m", "Owner-approved fixture assets")
    return local_git(root, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    local_git(repo, "init", "--quiet", "--initial-branch=main", "--template=")
    commit_assets(repo, **{"app/main.py": "print('fixture')\n"})
    local_git(repo, "branch", "autoloop/integration")
    ledger = Ledger(tmp_path / "ledger.sqlite3", clock=lambda: NOW)
    store = BotStore(tmp_path / "bots")
    model = ProjectBot(
        "inventory-id",
        "inventory",
        "Inventory",
        "inventory-client",
        str(repo),
        "main",
        "autoloop/integration",
    )
    ledger.create_project(model)
    return ledger, store, model


@pytest.fixture
def http(project):
    ledger, _, model = project
    with ConsoleServer(ledger, port=0, approver=OWNER,
                       workbench_environment_id=WORKBENCH_ENVIRONMENT) as server:
        thread = Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()

        def request(path, body=None, *, headers=WORKBENCH_HEADERS):
            with closing(
                HTTPConnection("127.0.0.1", server.server_port, timeout=8)
            ) as conn:
                if body is None:
                    conn.request("GET", path)
                else:
                    if path == "/api/workspace/poll":
                        body = {"project_roots": [model.repo_path], **body}
                    conn.request(
                        "POST",
                        path,
                        json.dumps(body),
                        {"Content-Type": "application/json", **headers},
                    )
                response = conn.getresponse()
                assert response.status == 200, (path, response.status, response.read())
                return json.load(response)

        try:
            yield request
        finally:
            server.shutdown()
            thread.join()


def nightly_evidence(ledger, project_id):
    for task_id, role, drill, elapsed in (
        ("slow-1", "verifier", 0, 41),
        ("slow-2", "verifier", 0, 57),
        ("drill", "verifier", 1, 99),
        ("builder", "builder", 0, 99),
        ("fast", "verifier", 0, 30),
    ):
        ledger.create_task(task_id, project_id, task_id)
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Done' WHERE id=?", (task_id,))
            db.execute(
                """
                INSERT INTO runs (id, task_id, spec_version, fencing_epoch, is_drill, role,
                                  runner_type, dispatch_state, requested_provider, requested_model,
                                  requested_effort, ended_at, summary_json)
                VALUES (?, ?, 1, 0, ?, ?, 'fixture', 'completed', 'fixture', 'fixture', 'high', ?, ?)
                """,
                (
                    task_id,
                    task_id,
                    drill,
                    role,
                    NOW.isoformat(),
                    json.dumps({"verification": {"elapsed_seconds": elapsed}}),
                ),
            )


def grant(ledger, project_id, service, proposal, operation):
    task = ledger.create_task(f"grant-{operation}-{proposal.id}", project_id, operation)
    for state in (TaskState.READY, TaskState.IN_PROGRESS):
        task = ledger.transition_task(task.id, state, expected_version=task.version)
    scope = service.approval_scope(proposal.id, task, OWNER, operation)
    waiting = ledger.open_gate(
        task.id,
        GateType.DECISION,
        scope,
        expected_version=task.version,
        action_headline="Confirm the exact evolution patch",
        reason="Fixture project memory",
        resume_condition="Write the confirmed Git version",
        business_context="Inventory policy",
        why_you_now="The owner confirms the asset edit",
        options_and_default={"A": "Approve", "B": "Defer", "default": "B"},
    )
    approval = ledger.record_approval(
        task.id,
        scope,
        idempotency_key=task.id,
        expires_at=NOW + timedelta(minutes=10),
    )
    ledger.consume_approval(
        task.id,
        scope,
        idempotency_key=task.id,
        expected_version=waiting.version,
    )
    return approval


@pytest.mark.parametrize("body", [CUSTOM, DEFAULT], ids=["custom", "default"])
def test_explicit_managed_guidance_adopts_and_rolls_back_exact_git_diff(
    project, http, body
):
    ledger, store, model = project
    bot = store.initialize(model)
    service = MemoryService(ledger, store, model.slug, client_scope=model.client_scope)
    suffix = scope_guidance(
        (
            ScopeDirective(
                kind="deprecate",
                project_id=model.id,
                approver_id=OWNER,
                keywords=("Legacy checkout",),
                effective_reason="Retired by the owner",
            ),
        )
    )
    original = body + suffix
    assets_commit = commit_assets(bot.root, **{"SOUL.md": original, "MEMORY.md": FACT})
    if body == CUSTOM:
        source = service.record_signal(
            FrictionKind.HUMAN_CORRECTION, {"detail": "Fixture convention"}
        )
        existing = service.propose_change(
            (source,), {"version": 2, "op": "add", "card_id": EXTRA_CARD}
        )
        assets_commit = service.adopt(
            existing.id, approval_id=grant(ledger, model.id, service, existing, "adopt")
        )
        original = existing.patch["after"]
    base = f"/api/projects/{model.slug}"
    context = http(base + "/planning-context")["project_assets"]
    assert context["commit"] == assets_commit
    assert {asset["path"]: asset["text"] for asset in context["assets"]} == {
        "SOUL.md": original,
        "MEMORY.md": FACT,
    }

    nightly_evidence(ledger, model.id)
    _audit(ledger, model.id, ledger.path.parent)
    memory = http(base + "/memory")
    assert not any(item["status"] == "pending" for item in memory["proposals"])
    assert memory["friction_signals"]["slow_test"] == 2
    assert not http("/api/inbox")["items"]
    with closing(ledger._connect()) as db:
        signals = tuple(key for (key,) in db.execute(
            "SELECT id FROM friction_signals WHERE kind = 'slow_test' ORDER BY created_at, id"
        ))
    proposal = service.propose_change(
        signals, {"version": 2, "op": "add", "card_id": FOCUS_CARD}
    )
    assert proposal.patch["change"] == {
        "version": 2,
        "op": "add",
        "card_id": FOCUS_CARD,
    }
    assert {source["task_id"] for source in proposal.patch["sources"]} == {
        "slow-1",
        "slow-2",
    }
    assert proposal.patch["before"] == original
    assert proposal.patch["after"].startswith(body)
    assert proposal.patch["after"].endswith(suffix)
    assert not any(line.startswith("-") for line in proposal.patch["diff"][2:])
    assert (bot.root / "SOUL.md").read_text() == original
    with pytest.raises(ApprovalDenied):
        service.adopt(proposal.id, approval_id="no-current-grant")

    assert http(base + f"/memory/{proposal.id}/decide", {"action": "adopt"})["adopted"]
    adopted, audit = service.get(proposal.id)
    assert adopted.status == "adopted"
    adopted_commit = audit[0]["commit"]
    assert (
        local_git(bot.root, "diff", "--name-only", assets_commit, adopted_commit)
        == b"SOUL.md\n"
    )
    assert (
        local_git(bot.root, "show", f"{adopted_commit}:SOUL.md").decode()
        == proposal.patch["after"]
    )
    assert (
        http(base + "/planning-context")["project_assets"]["commit"] == adopted_commit
    )
    with pytest.raises(ApprovalDenied):
        service.rollback(proposal.id, approval_id=audit[0]["approval_id"])

    # Editing another registered card leaves the existing entry and owner text in place.
    evidence = tuple(source["id"] for source in proposal.patch["sources"])
    operation = "remove" if body == CUSTOM else "add"
    extra = service.propose_change(
        evidence, {"version": 2, "op": operation, "card_id": EXTRA_CARD}
    )
    assert extra.patch["before"] == proposal.patch["after"]
    assert extra.patch["after"].count(SOUL_START_MARKER) == 1
    with_extra, without_extra = extra.patch["after"], proposal.patch["after"]
    if operation == "remove":
        with_extra, without_extra = without_extra, with_extra
    assert with_extra.replace(f"- {EXTRA_RULE}\n", "") == without_extra
    service.adopt(
        extra.id, approval_id=grant(ledger, model.id, service, extra, "adopt")
    )
    assert (bot.root / "SOUL.md").read_text() == extra.patch["after"]
    service.rollback(
        extra.id, approval_id=grant(ledger, model.id, service, extra, "rollback")
    )

    rollback = service.rollback(
        proposal.id,
        approval_id=grant(ledger, model.id, service, proposal, "rollback"),
    )
    assert local_git(bot.root, "show", f"{rollback}:SOUL.md").decode() == original
    assert service.get(proposal.id)[0].status == "rolled_back"
    assert http(base + "/planning-context")["project_assets"]["commit"] == rollback
    assert local_git(bot.root, "status", "--porcelain") == b""


def test_pending_version_one_guidance_and_free_text_boundary(project, http):
    ledger, store, model = project
    bot = store.initialize(model)
    service = MemoryService(ledger, store, model.slug, client_scope=model.client_scope)
    evidence = (service.record_signal(FrictionKind.SLOW_TEST, {"elapsed_seconds": 41}),)
    old = service.propose_change(
        evidence, {"version": 1, "op": "add", "card_id": FOCUS_CARD}
    )
    assert (
        old.patch["template_version"] == 1
        and SOUL_START_MARKER not in old.patch["after"]
    )
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM projects WHERE id=?", (model.id,)).fetchone()
    open_review(ledger, service, row, old.id, OWNER)
    assert http(
        f"/api/projects/{model.slug}/memory/{old.id}/decide", {"action": "adopt"}
    )["adopted"]
    assert (bot.root / "SOUL.md").read_text() == old.patch["after"]
    service.rollback(
        old.id, approval_id=grant(ledger, model.id, service, old, "rollback")
    )
    assert (bot.root / "SOUL.md").read_text() == DEFAULT
    with pytest.raises(ProtectedPolicyError):
        service.propose(evidence, "SOUL.md", "An automated free-text rewrite")
    with pytest.raises(ProtectedPolicyError):
        service.propose_change(
            evidence, {"version": 2, "op": "add", "card_id": "unregistered"}
        )


def queue_attempt(ledger, model, task_id, scope, previous=None):
    if previous is None:
        ledger.create_task(task_id, model.id, "Original inventory task")
    with ledger._write() as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        job = workspace_request(
            task,
            model.id,
            "repair" if previous else "initial",
            {"provider": "codex", "model": "fixture", "effort": "high"},
        )
        if previous:
            job.update(
                thread=previous["thread"],
                resume_worktree="/fixture/worktree",
                base=previous["base"],
                repair_head=previous["base"],
            )
        db.execute(
            """UPDATE tasks SET state='Ready', raw_request=?, write_scope_json=?,
               acceptance_criteria_json=?, policy_override_json=? WHERE id=?""",
            (
                "Honor the original acceptance",
                json.dumps(scope),
                json.dumps(ACCEPTANCE),
                json.dumps({"workspace_run": job, "planned": True}),
                task_id,
            ),
        )


def test_workspace_launch_and_resume_load_committed_scoped_assets_outside_writer(
    project, http, monkeypatch
):
    ledger, store, model = project
    bot = store.initialize(model)
    head = commit_assets(
        bot.root,
        **{
            "SOUL.md": CUSTOM,
            "MEMORY.md": FACT,
            "memory/app.md": "app-only project fact",
            "memory/other.md": "unrelated project fact",
            INDEX: json.dumps(
                {
                    "MEMORY.md": ["App"],
                    "memory/app.md": ["app"],
                    "memory/other.md": ["api"],
                }
            ),
        },
    )
    (bot.root / "SOUL.md").write_text("uncommitted owner draft")
    (bot.root / INDEX).write_text('{"memory/other.md":["app"]}')
    (bot.root / "MEMORY.md").write_text("uncommitted memory draft")
    read = workspace_runs.project_assets
    scopes = []

    def verify_lock_order(*args, **kwargs):
        with ledger._write():
            scopes.append(kwargs["write_scope"])
        return read(*args, **kwargs)

    monkeypatch.setattr(workspace_runs, "project_assets", verify_lock_order)
    queue_attempt(ledger, model, "work", ["app/main.py"])
    [launch] = http("/api/workspace/poll", {})["jobs"]
    assert launch["status"] == "starting" and launch["acceptance"] == ACCEPTANCE
    assert launch["base"] != head
    assert all(
        value in launch["request"]
        for value in (
            head,
            "项目约定（SOUL）",
            CUSTOM.splitlines()[0],
            "项目事实（MEMORY",
            "Source TASK-20",
            "app-only project fact",
            "Honor the original acceptance",
        )
    )
    for value in ("uncommitted", "unrelated project fact", "memory/other.md"):
        assert value not in launch["request"]
    assert (
        http(
            "/api/workspace/report",
            {
                "task": "work",
                "thread": launch["thread"],
                "attempt": launch["attempt"],
                "run": "started",
                "status": "running",
            },
        )["status"]
        == "running"
    )
    [running] = http("/api/workspace/poll", {})["jobs"]
    assert running["status"] == "running" and head not in running["request"]
    assert scopes == [("app/main.py",)]

    next_head = commit_assets(
        bot.root,
        **{
            "SOUL.md": CUSTOM + "\nUse the revised warehouse terminology.\n",
            "MEMORY.md": FACT,
            INDEX: json.dumps({"MEMORY.md": ["app"]}),
        },
    )
    queue_attempt(ledger, model, "work", ["app/main.py"], previous=launch)
    [resume] = http("/api/workspace/poll", {})["jobs"]
    assert (
        resume["thread"] == launch["thread"] and resume["attempt"] != launch["attempt"]
    )
    assert (
        resume["resume_worktree"] == "/fixture/worktree"
        and resume["acceptance"] == ACCEPTANCE
    )
    assert (
        next_head in resume["request"]
        and "revised warehouse terminology" in resume["request"]
    )
    assert "app-only project fact" not in resume["request"]
    assert scopes == [("app/main.py",), ("app/main.py",)]


def test_missing_assets_bounds_and_workspace_scope_binding(project, http, monkeypatch):
    ledger, store, model = project
    api = f"/api/projects/{model.slug}/planning-context"
    assert http(api)["project_assets"] == {
        "commit": None,
        "assets": [],
        "truncated": False,
    }
    queue_attempt(ledger, model, "legacy", [])
    [legacy] = http("/api/workspace/poll", {})["jobs"]
    assert (
        legacy["status"] == "starting" and "项目资料 Git 版本" not in legacy["request"]
    )
    http(
        "/api/workspace/report",
        {"task": "legacy", "thread": legacy["thread"], "attempt": legacy["attempt"], "status": "stopped"},
    )

    bot = store.initialize(model)
    head = commit_assets(
        bot.root,
        **{
            "SOUL.md": CUSTOM,
            "MEMORY.md": "L" * (MAX_CONTEXT_ASSET_BYTES + 1),
        },
    )
    assert http(api)["project_assets"] == {
        "commit": head,
        "truncated": True,
        "assets": [{"path": "SOUL.md", "text": CUSTOM}],
    }
    queue_attempt(ledger, model, "mismatched", ["app/main.py"])
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET client_scope='another-client' WHERE id='mismatched'"
        )
    assert http("/api/workspace/poll", {})["jobs"] == []
    assert ledger.get_task("mismatched").state == TaskState.BLOCKED

    queue_attempt(ledger, model, "host-review", ["app/main.py"])
    profile = {
        "command": ["/usr/bin/true"],
        "probe": ["/usr/bin/true"],
        "scenarios": ["original"],
        "revision": "1",
        "host_only": True,
    }
    with ledger._write() as db:
        db.execute(
            "UPDATE projects SET policy_json=? WHERE id=?",
            (json.dumps({"verification_profiles": {"fixture": profile}}), model.id),
        )
        db.execute(
            """UPDATE tasks SET policy_override_json=json_set(policy_override_json,
               '$.intent', 'verify', '$.verification_profile', 'fixture') WHERE id='host-review'"""
        )
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)

    def unexpected_read(*args, **kwargs):
        pytest.fail("host-only independent verification must not read project assets")

    monkeypatch.setattr(workspace_runs, "project_assets", unexpected_read)
    assert http("/api/workspace/poll", {})["jobs"] == []
    assert ledger.get_task("host-review").state == TaskState.IN_REVIEW


def test_workspace_owner_isolates_polling_and_reconnects_original_run(project, http, monkeypatch, tmp_path):
    ledger, _, model = project
    poll, report = "/api/workspace/poll", "/api/workspace/report"
    preview = {"X-AutoLoop-Environment-Id": "preview-runtime"}
    queue_attempt(ledger, model, "production", ["app/main.py"])
    initial = ledger.get_task("production")
    assert http(poll, {}, headers={}) == {"jobs": [], "diagnostic": "workbench_identity_required"}
    assert http(poll, {}, headers=preview) == {"jobs": [], "diagnostic": "workbench_environment_mismatch"}
    assert http(poll, {"project_roots": []}) == {"jobs": [], "diagnostic": "project_projection_missing"}
    assert ledger.get_task("production") == initial

    # The same preview runtime may operate its own Engine, even for the same repository root.
    isolated = Ledger(tmp_path / "isolated.sqlite3", clock=lambda: NOW)
    isolated.create_project(model)
    queue_attempt(isolated, model, "isolated", ["app/main.py"])
    with running_server(isolated, approver=OWNER, workbench_environment_id="preview-runtime") as port:
        status, body, _ = request(port, poll, method="POST", headers=preview,
                                  payload={"project_roots": [model.repo_path]})
        assert status == 200 and [job["task"] for job in body["jobs"]] == ["isolated"]

    [original] = http(poll, {})["jobs"]
    binding = {key: original[key] for key in ("task", "thread", "attempt")}
    bound = {**binding, "run": "original-runtime-run"}
    assert http(report, {**bound, "status": "running"}) == {"status": "running"}
    missing = {**bound, "status": "failed", "reason": "已绑定的任务会话已不存在"}
    active = ledger.get_task("production")
    assert http(report, missing, headers=preview)["diagnostic"] == "workbench_environment_mismatch"
    for action in ("check", "handoff", "observe"):
        assert http("/api/workspace/" + action, bound, headers=preview)["status"] == "unavailable"
    assert http(report, {**bound, "status": "unavailable", "issue": "thread_projection_missing"}) == {
        "status": "unavailable", "diagnostic": "thread_projection_missing",
    }
    assert ledger.get_task("production") == active

    # Replay the bad report that was recorded by the pre-upgrade Engine.
    assert workspace_runs.report(ledger, missing) == {"status": "failed"}
    retry = {"task": workspace_runs.public_key("production"), "agent": "auto", "key": "unsafe-retry"}
    with running_server(ledger, approver=OWNER) as port:
        status, _, _ = request(port, "/api/projects/inventory/start", method="POST", payload=retry)
        assert status == 409
    [reconnect] = http(poll, {})["jobs"]
    assert {key: reconnect[key] for key in bound} == bound
    assert http(report, {**bound, "run": "another-run", "status": "waiting"}) == {"status": "failed"}
    assert http(report, {**bound, "status": "waiting"}) == {"status": "waiting"}
    [resumed] = http(poll, {})["jobs"]
    assert resumed["run"] == bound["run"] and resumed["status"] == "waiting"

    reviewed = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: reviewed.append(args[1:]))
    assert http(report, {**bound, "status": "review", "delivery": {}}) == {"status": "checking"}
    assert reviewed == [("production", original["thread"])]


def test_workspace_owner_recovers_project_launch_with_same_reservation(project, http):
    ledger, _, model = project
    poll = "/api/workspace/poll"
    queue_attempt(ledger, model, "project-dispatch", ["app/main.py"])
    [original] = http(poll, {})["jobs"]
    report = {key: original[key] for key in ("task", "thread", "attempt")}
    workspace_runs.report(ledger, {**report, "status": "failed", "reason": "工作台中找不到这张卡绑定的项目"})
    assert http(poll, {"project_roots": []}) == {"jobs": [], "diagnostic": "project_projection_missing"}
    assert ledger.get_task("project-dispatch").state == TaskState.BLOCKED
    [reconnect] = http(poll, {})["jobs"]
    assert reconnect["status"] == "starting"
    assert all(reconnect[key] == original[key] for key in ("thread", "attempt", "base"))


@pytest.mark.parametrize("with_candidate", [False, True])
def test_workspace_owner_checks_terminated_original_worktree(project, http, monkeypatch, tmp_path, with_candidate):
    from autoloop_engine.web_api import workspace_checks

    ledger, _, model = project
    queue_attempt(ledger, model, "terminal", ["app/main.py"])
    [launch] = http("/api/workspace/poll", {})["jobs"]
    tree = tmp_path / "original-worktree"
    local_git(model.repo_path, "worktree", "add", "--detach", str(tree), launch["base"])
    candidate = commit_assets(tree, **{"app/main.py": "The original inventory outcome"}) if with_candidate else None
    bound = {key: launch[key] for key in ("task", "thread", "attempt")}
    bound.update(run="terminal-run", worktree=str(tree))
    report = "/api/workspace/report"
    http(report, {**bound, "status": "running"})
    workspace_runs.report(ledger, {**bound, "status": "failed", "reason": "已绑定的任务会话已不存在"})
    scheduled = []
    verified = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))

    def verify(_, task, head, version):
        verified.append((task, head))
        return {"status": "done"}

    monkeypatch.setattr(workspace_checks, "verify_workspace_candidate", verify)
    assert http(report, {**bound, "status": "stopped", "phase": "interrupted"}) == {"status": "checking"}
    workspace_runs._reconcile_delivery(*scheduled.pop())
    assert verified == ([("terminal", candidate)] if with_candidate else [])
    assert ledger.get_task("terminal").state == (TaskState.DONE if with_candidate else TaskState.BLOCKED)


def test_rejection_confirmed_edit_and_done_reopen_feed_project_memory(project, http, monkeypatch):
    from autoloop_engine.web_api import task_copilot

    ledger, store, model = project
    bot = store.initialize(model)
    original = (bot.root / "SOUL.md").read_text()
    base = f"/api/projects/{model.slug}"
    ledger.create_task("inventory-check", model.id, "核对库存")
    job = {"thread": "inventory-thread", "run": "first-run", "key": "first-key", "status": "checking"}
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state='InReview', policy_override_json=? WHERE id=?",
            (json.dumps({"workspace_run": job}), "inventory-check"),
        )
        task = db.execute("SELECT * FROM tasks WHERE id='inventory-check'").fetchone()
    rejection = {"status": "review", "failure_kind": "business", "reason": "库存对账未达预期"}
    workspace_runs._publish_delivery(ledger, task, job, rejection, None)
    workspace_runs._publish_delivery(ledger, task, job, rejection, None)
    assert http(base + "/memory")["friction_signals"] == {"independent_review_rejection": 1}
    _audit(ledger, model.id, ledger.path.parent)
    assert http(base + "/memory")["proposals"] == []
    service = MemoryService(ledger, store, model.slug, client_scope=model.client_scope)
    with closing(ledger._connect()) as db:
        signal = db.execute("SELECT id FROM friction_signals").fetchone()[0]
        row = db.execute("SELECT * FROM projects WHERE id = ?", (model.id,)).fetchone()
    browser_task = ledger.create_task("browser-check", model.id, "核对验收入口和控件")
    candidate = "a" * 40
    cases = [
        {"id": "route", "status": "failed", "actual":
         "product_assertion | TimeoutError | page.waitForURL: Timeout 5500ms exceeded."},
        {"id": "control", "status": "failed", "actual":
         "product_assertion | TimeoutError | locator.waitFor: Timeout 5500ms exceeded."},
    ]
    evidence = {
        "execution_history": [{
            "run": "original-browser-run", "head": candidate,
            "outcome": {"profile": "inventory-browser", "revision": "before",
                        "status": "failed", "scenarios": cases},
        }],
        "workspace_run": {
            "run": "corrected-browser-run", "head": candidate,
            "candidate_spec_version": browser_task.spec_version,
            "outcome": {"profile": "inventory-browser", "revision": "after", "status": "passed",
                        "scenarios": [{"id": case["id"], "status": "passed"} for case in cases]},
        },
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json = ? WHERE id = ?",
                   (json.dumps(evidence), browser_task.id))
        tool_signal = record_friction(
            db, task_id=browser_task.id, spec_version=browser_task.spec_version,
            kind=FrictionKind.INDEPENDENT_REVIEW_REJECTION,
            source=["original-browser-run", candidate, None],
            details={"reason": "host_assertion_failed", "failed_checks": 0},
            created_at=NOW.isoformat(),
        )
    change = {"version": 2, "op": "add", "card_id": REVIEW_CARD}
    with pytest.raises(ProtectedPolicyError, match="验收工具误报已保留为诊断记录"):
        service.propose_change((tool_signal,), change)
    assert http(base + "/memory")["proposals"] == []
    assert http("/api/inbox")["items"] == []
    assert http(base + "/memory")["friction_signals"] == {"independent_review_rejection": 2}

    proposal = service.propose_change((tool_signal, signal), change)
    assert [source["id"] for source in proposal.patch["sources"]] == [signal]
    with closing(ledger._connect()) as db:
        assert db.execute(
            "SELECT friction_signal_id FROM evolution_proposals WHERE id = ?", (proposal.id,)
        ).fetchone()[0] == signal
    task_id, gate_id = open_review(ledger, service, row, proposal.id, OWNER)
    [item] = http("/api/inbox")["items"]
    assert "修复后用同一断言和目标环境复验" in item["summary"]
    assert "记录未说明驳回" in item["why_now"]
    assert "「写入项目规则」会按原文更新 SOUL.md" in item["why_now"]
    assert "「沿用现有规则」会关闭本次提案并保留当前约定" in item["why_now"]
    assert item["options"] == [
        {"key": "A", "label": "写入项目规则", "recommended": False},
        {"key": "B", "label": "沿用现有规则", "recommended": True},
    ]
    assert http("/api/tasks/" + item["task_key"])["relations"] == [
        {"kind": "related", "outgoing": True, "slug": model.slug, "key": "inventory-check",
         "label": "核对库存"},
    ]
    [stored] = http(base + "/memory")["proposals"]
    assert stored["status"] == "pending" and stored["diff"] == proposal.patch["diff"]
    assert stored["sources"][0]["task_id"] == "inventory-check"
    with ledger._write() as db:
        gate = db.execute("SELECT * FROM decision_gates WHERE id = ?", (gate_id,)).fetchone()
        assert gate["status"] == "open" and gate["approver_id"] == OWNER
        # Reproduce the legacy gate metadata while retaining the original proposal and scope.
        options = json.loads(gate["options_json"])
        data = next(option["_autoloop_inbox_decision"] for option in options
                    if "_autoloop_inbox_decision" in option)
        data.update(business_context="这项决定会改变项目之后的任务上下文。",
                    why_you_now="由你确认项目资产改动。",
                    options_and_default={"A": "采纳", "B": "跳过", "default": "B"})
        db.execute("UPDATE decision_gates SET options_json = ? WHERE id = ?", (json.dumps(options), gate_id))
        db.execute("UPDATE tasks SET title = '是否采纳原规则' WHERE id = ?", (task_id,))
    assert http("/api/inbox")["items"] == [item]
    assert http(base + "/memory/generate", {})["proposals"] == []
    assert http(base + "/memory")["proposals"] == [stored]
    assert (bot.root / "SOUL.md").read_text() == original
    decision = base + f"/memory/{proposal.id}/decide"
    adopted = http(decision, {"action": "adopt"})
    assert adopted["adopted"]
    context = http(base + "/planning-context")["project_assets"]
    assert context["commit"] == adopted["commit"]
    assert any("修复后用同一断言" in asset["text"] for asset in context["assets"])

    ledger.create_task("inventory-correction", model.id, "修改库存要求")
    monkeypatch.setattr(
        task_copilot, "complete_card",
        lambda *_: ("fixture-model", {"summary": "更正库存口径", "changes": {"description": "仅核对可用库存"}}),
    )
    path = "/api/tasks/inventory-correction"
    edit = http(path + "/propose-edit", {"instruction": "仅核对可用库存"})
    assert http(base + "/memory")["friction_signals"].get("human_correction") is None
    applied = http(path + "/apply-proposal", {"proposal_id": edit["id"]})
    assert http(path + "/apply-proposal", {"proposal_id": edit["id"]}) == applied
    assert http(base + "/memory/generate", {})["proposals"] == []
    with closing(ledger._connect()) as db:
        signal = db.execute("SELECT id FROM friction_signals WHERE kind = 'human_correction'").fetchone()[0]
    correction_proposal = service.propose_change(
        (signal,), {"version": 2, "op": "add", "card_id": CORRECTION_CARD}
    )
    correction = base + f"/memory/{correction_proposal.id}/decide"
    assert http(correction, {"action": "adopt"})["adopted"]

    task = ledger.create_task("shipped", model.id, "已交付的库存页")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Done' WHERE id=?", (task.id,))
    ledger.revise_task(task.id, expected_version=task.version, changed_by=OWNER,
                       change_reason="补充库存筛选回归", diff={}, acceptance_criteria=ACCEPTANCE)
    assert http(base + "/memory")["friction_signals"] == {
        "done_reopened": 1, "human_correction": 1, "independent_review_rejection": 2,
        "task_closeout": 1,
    }
    assert http(base + "/memory/generate", {})["proposals"] == []

    rolled_back = http(decision, {"action": "forget"})
    assert rolled_back["rolled_back"]
    guidance = (bot.root / "SOUL.md").read_text()
    assert "接手前读本卡最新已确认的交付" in guidance
    assert "修复后用同一断言" not in guidance
    assert http(decision, {"action": "forget"}) == rolled_back
    rolled_back = http(correction, {"action": "forget"})
    assert rolled_back["rolled_back"]
    guidance = (bot.root / "SOUL.md").read_text()
    assert guidance.startswith(original)
    assert "接手前读本卡最新已确认的交付" not in guidance


@pytest.mark.parametrize("has_base", [False, True])
def test_live_card_uses_host_receipt_and_rejects_mock_substitution(project, monkeypatch, has_base):
    from autoloop_engine.live_test import readback
    from autoloop_engine.sandbox.secrets import SecretStore
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    ledger, _, model = project
    task = ledger.create_task("official-readback", model.id, "回读业务回执")
    job_base = {"base": local_git(Path(model.repo_path), "rev-parse", "HEAD").decode().strip()} if has_base else {}
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state='InProgress', policy_override_json=? WHERE id=?",
            (json.dumps({"focus": "live", "deliverable": "readback",
                         "workspace_run": {"status": "running", "thread": "live-thread", "run": "current-run",
                                           "key": "live-key", "profile": {}, **job_base}}), task.id),
        )
    contract = {
        "spec_version": 1, "target_env": "fixture-staging",
        "official_domains": ["business.fixture.test"],
        "url": "https://business.fixture.test/receipt/test-order-17",
        "receipt_id": "test-order-17", "expected": {"status": "accepted"},
    }
    register_contracts(ledger, model.id, {"live_tests": {task.id: contract}})
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *_: None)
    report = {"task": task.id, "thread": "live-thread", "run": "current-run", "attempt": "live-key",
              "status": "review", "delivery": {"live_readback_receipt": "fabricated-pass"}}
    assert workspace_runs.report(ledger, report)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, task.id, report["thread"])

    def job():
        with closing(ledger._connect()) as db:
            return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task.id,)).fetchone()[0])["workspace_run"]

    gate = job()["live_readback_gate"]
    assert job()["status"] == "review"
    response = {
        "receipt_id": contract["receipt_id"], "target_env": contract["target_env"],
        "business": contract["expected"], "reality_tier": "L3_live_env_e2e",
        "submit_gate_enabled": True, "model_endpoint": "https://model.fixture.test",
        "model_id": "fixture-model", "mock_llm": True, "real_business_tools": True,
    }
    vault = ledger.path.parent / "vault"
    received = []

    def fetch(registered, data):
        assert registered == contract
        assert not [path for path in vault.iterdir() if path.name != ".owner"]
        received.append(data)
        return response

    monkeypatch.setattr(readback, "fetch_receipt", fetch)
    fake = b"fixture-one-shot-value"
    with SecretStore(vault) as store:
        denied = readback.secure_readback(ledger, store, gate, fake, ledger.path.parent)
        assert denied["decision"] == "REJECT_MOCK_SUBSTITUTION"
        assert job()["status"] == "review"
        assert job()["live_readback_decision"] == "REJECT_MOCK_SUBSTITUTION"
        response["mock_llm"] = False
        response["receipt_id"] = "another-receipt"
        absent = readback.secure_readback(ledger, store, gate, fake, ledger.path.parent)
        assert absent["decision"] == "REJECT_EXTERNAL_RECEIPT"
        response["receipt_id"] = contract["receipt_id"]
        passed = readback.secure_readback(ledger, store, gate, fake, ledger.path.parent)
        assert passed["decision"] == "ACCEPTED" and passed["receipt"] == gate
        assert denied["secret_ref"] != passed["secret_ref"]
        with pytest.raises(PermissionError):
            readback.secure_readback(ledger, store, gate, fake, ledger.path.parent)
    assert received == [fake, fake, fake]
    workspace_runs._reconcile_delivery(ledger, task.id, report["thread"])
    assert ledger.get_task(task.id).state == TaskState.DONE
    assert job()["live_readback_receipt"] == gate
    assert fake not in ledger.path.read_bytes()

"""Release gates against disposable repositories and the workspace session boundary."""

import asyncio
import io
import json
import signal
import subprocess
import sys
import time
from contextlib import asynccontextmanager, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import test_daemon_mcp as dm
import test_merge_queue as mq
import test_planner_replan as pr
import test_routing_sandbox as rs
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_daemon_mcp import isolated as isolated
from test_daemon_mcp import offline_runner as offline_runner
from test_merge_queue import setup as setup
from test_planner_replan import running_plan as running_plan
from test_planner_replan import sandbox as sandbox
from test_routing_sandbox import policy as policy
from test_routing_sandbox import selector as selector
from test_routing_sandbox import two_projects as two_projects

from autoloop_engine.daemon.api import Commands, exact_version
from autoloop_engine.daemon.assertions import execute_check
from autoloop_engine.daemon.entry import run_daemon
from autoloop_engine.daemon.local import config
from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.db.ledger import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    VersionConflict,
)
from autoloop_engine.merge.worktree import WorktreeManager, _git
from autoloop_engine.models import ActionKind, ApprovalScope, GateType, TaskState
from autoloop_engine.planner.replan import Planner
from autoloop_engine.planner.validator import Criterion, Mapping, Plan
from autoloop_engine.routing.router import Health, RouteStatus
from autoloop_engine.sandbox.macos import MacSandbox
from autoloop_engine.sandbox.scanner import PlaintextSecretError, SecretScanner
from autoloop_engine.sandbox.secrets import (
    CredentialScope,
    SecretAccessDenied,
    SecretStore,
)
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.starts import request_start
from autoloop_engine.web_api.viewmodels import ViewModels, public_key

pytestmark = pytest.mark.slow


def rows(ledger, sql, *args):
    with closing(ledger._connect()) as db:
        return [dict(row) for row in db.execute(sql, args)]


@asynccontextmanager
async def mcp(state):
    with (state / "pilot-mcp.log").open("a") as log:
        parameters = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "autoloop_engine.mcp_server",
                "--state",
                str(state),
                "--project",
                dm.PROJECT,
                "--approver",
                "local-fixture",
            ],
            env={"PYTHONPATH": str(dm.CLI.parents[2])},
        )
        async with stdio_client(parameters, errlog=log) as streams:
            async with ClientSession(*streams) as client:
                opened = await client.initialize()
                assert opened.serverInfo.name == "autoloop"
                yield client


async def call(client, tool, payload):
    reply = await client.call_tool(tool, payload)
    assert not reply.isError, reply
    return reply.structuredContent


def mcp_add(state, title):
    async def create():
        async with mcp(state) as client:
            return (await call(client, "task_add", {"title": title}))["id"]

    return asyncio.run(create())


def installed_cli(state, *args):
    exe = Path(sys.executable).with_name("autoloop")
    assert exe.is_file(), "install the project in the test virtual environment"
    command = [
        str(exe),
        "--state",
        str(state),
        "--project",
        dm.PROJECT,
        "--approver",
        "local-fixture",
        "--json",
        *args,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def plan_direct(state, task):
    plan = dm.direct_plan("source.txt", "Pilot L0")
    path = state / "plan.json"
    path.write_text(json.dumps(plan))
    installed_cli(state, "task", "plan", task, str(path), "--expected-version", "1")
    return (
        Plan.model_validate_json(path.read_text())
        .parent.acceptance[0]
        .model_dump(mode="json")
    )


def workspace_config(state):
    settings = {
        "workspace_sessions": True,
        "builder": {"provider": "codex", "model": "fixture", "effort": "high"},
        "verifier": {"provider": "claude", "model": "fixture", "effort": "high"},
    }
    path = state / "native-runner.json"
    path.write_text(json.dumps(settings))
    path.chmod(0o600)
    return path


def wait_until(condition, *, timeout):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out waiting for fixture state"
        time.sleep(0.05)


@pytest.fixture
def workspace(monkeypatch):
    # A fixture stands in for the external session provider. Engine admission,
    # receipt fencing, the independent checkout, assertions and merge are real.
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    return workspace_runs


def start_workspace(ledger, path, task, *, agent="workspace:codex/fixture", key="start"):
    return request_start(
        ViewModels(ledger), dm.PROJECT,
        {"agent": agent, "key": key, "task": public_key(task)}, "fixture", path,
    )


def checkout(repo, state, job, changes):
    tree = state / f"session-{job['thread']}"
    _git(repo, "worktree", "add", "--detach", str(tree), job["base"])
    for name, content in changes.items():
        (tree / name).write_text(content)
    if changes:
        _git(tree, "add", "--", *changes)
        _git(tree, "commit", "-m", "Fixture workspace result")
    return tree


def session_receipt(job):
    return {k: job[k] for k in ("task", "thread", "attempt", "fencing_epoch")}


def bind_session(workspace, ledger, job, tree):
    bound = {
        **session_receipt(job), "run": f"fixture-{job['thread']}",
        "worktree": str(tree), "actual_profile": job["profile"],
    }
    assert workspace.report(ledger, {**bound, "status": "running"})["status"] == "running"
    return bound


def completion(bound, tree):
    return {**bound, "status": "review", "delivery": {
        "worktree": str(tree), "message": {"id": "final", "preview": "Fixture result committed"},
    }}


def deliver(workspace, ledger, bound, tree):
    assert workspace.report(ledger, completion(bound, tree))["status"] == "checking"
    workspace._reconcile_delivery(ledger, bound["task"], bound["thread"])
    return ViewModels(ledger).task_detail(public_key(bound["task"]))["execution"]


def test_gate_1_mcp_to_delivery(isolated, workspace):
    state, repo = isolated
    settings = workspace_config(state)
    ledger = Ledger(state / "ledger.sqlite3")
    manager = WorktreeManager(repo)
    base = manager.verified_base()
    task = mcp_add(state, "Pilot workspace implementation")
    original = plan_direct(state, task)
    # A confirmed plan step enters the workspace queue through the daemon.
    run_daemon(ledger, dm.PROJECT, config(settings), state, once=True)
    [job] = workspace.poll(ledger)["jobs"]
    assert job["task"] == task and job["base"] == base
    tree = checkout(repo, state, job, {"source.txt": "built\n"})
    head = _git(tree, "rev-parse", "HEAD").stdout.strip()
    bound = bind_session(workspace, ledger, job, tree)
    assert deliver(workspace, ledger, bound, tree)["status"] == "done"

    async def readback():
        async with mcp(state) as client:
            result = await call(client, "task_list", {"task_id": task})
            assert result["tasks"][0]["state"] == "Done"

    asyncio.run(readback())
    [run] = rows(ledger, "SELECT * FROM runs WHERE task_id=?", task)
    assert (run["runner_type"], run["dispatch_state"], run["observation_status"],
            run["spec_version"], run["head_commit"], run["host_handle"]) == (
        "workspace", "completed", "verified", 1, head, bound["run"],
    )
    [task_row] = rows(ledger, "SELECT acceptance_criteria_json FROM tasks WHERE id=?", task)
    assert json.loads(task_row["acceptance_criteria_json"]) == [original]
    review, refinery = rows(
        ledger, "SELECT * FROM evidences WHERE task_id=? AND kind IN ('independent_review','refinery') ORDER BY rowid", task
    )
    integrated = manager.verified_base()
    reviewed = review["commit_sha"]
    assert _git(repo, "rev-list", "--parents", "-n1", reviewed).stdout.split() == [reviewed, base, head]
    assert _git(repo, "rev-list", "--parents", "-n1", integrated).stdout.split() == [integrated, base, reviewed]
    assert _git(repo, "diff", "--exit-code", head, integrated).stdout == ""
    assert _git(repo, "rev-parse", "main").stdout.strip() == base
    review_summary = json.loads(review["summary"])
    assert (review["passed"], review_summary["source"], review_summary["builder_head"],
            review_summary["run"]) == (1, "workspace_host", head, bound["run"])
    assert review["artifact_path"] != run["worktree_path"]
    assert not Path(review["artifact_path"]).with_name("review").exists()
    assert (refinery["commit_sha"], refinery["passed"]) == (integrated, 1)
    refinery_summary = json.loads(refinery["summary"])
    assert refinery_summary["review_evidence_id"] == review["id"]
    assert refinery_summary["status"] == "promoted"
    assert not Path(refinery_summary["worktree"]).exists()
    _git(repo, "worktree", "remove", str(tree))
    assert str(tree) not in _git(repo, "worktree", "list", "--porcelain").stdout
    assert workspace.report(ledger, completion(bound, tree))["status"] == "done"
    assert workspace.poll(ledger)["jobs"] == []


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_gate_2_workspace_session_observes_actual_profile(isolated, workspace, provider):
    state, repo = isolated
    path = workspace_config(state)
    ledger = Ledger(state / "ledger.sqlite3")
    task = ledger.create_task(f"startup-{provider}", dm.PROJECT, "Read startup identity")
    start_workspace(ledger, path, task.id, agent=f"workspace:{provider}/fixture")
    [job] = workspace.poll(ledger)["jobs"]
    tree = checkout(repo, state, job, {})
    observed = {**job["profile"], "effort": "high"}
    bound = bind_session(workspace, ledger, {**job, "profile": observed}, tree)
    [readback] = rows(ledger, "SELECT * FROM runs WHERE task_id=?", task.id)
    assert (readback["requested_provider"], readback["observed_provider"],
            readback["observed_model"], readback["observed_effort"],
            readback["observation_status"], readback["host_handle"]) == (
        provider, provider, "fixture", "high", "verified", bound["run"],
    )
    changed = {**bound, "actual_profile": {**observed, "model": "other"}, "status": "running"}
    assert workspace.report(ledger, changed)["status"] == "running"
    assert rows(ledger, "SELECT observation_status FROM runs WHERE task_id=?", task.id) == [
        {"observation_status": "mismatch"},
    ]


def test_gate_2_route_boundaries(policy, selector):
    rs.test_fixed_model_429_stalls_without_crossing_pin(
        policy, selector, "pin_task_model"
    )
    rs.test_429_uses_explicit_chain_same_level_exact_scope_and_live_budget(
        policy, selector
    )
    rs.test_task_pin_applies_to_every_step_step_pin_applies_to_one(policy, selector)
    rs.test_missing_startup_fields_cannot_write_even_with_waiver("effort")
    rs.test_budget_capabilities_health_and_independent_provider(policy, selector)
    rs.test_only_exact_authorization_can_escalate(policy, selector)
    fixed = replace(rs.STEP, pin_task_model=rs.pin(rs.CODEX))
    assert (
        rs.route(policy, selector, fixed, {rs.CODEX: Health.RATE_LIMITED}).status
        == RouteStatus.RATE_LIMITED
    )
    print(
        "route readback: pinned 429, per-step browser, unobservable fails write gate, budget, independent provider"
    )


def test_gate_2_workspace_pinned_rate_limit(isolated, workspace):
    state, _ = isolated
    path = workspace_config(state)
    ledger = Ledger(state / "ledger.sqlite3")
    task = ledger.create_task("pinned", dm.PROJECT, "Pinned model startup")
    start_workspace(ledger, path, task.id)
    [job] = workspace.poll(ledger)["jobs"]
    assert job["profile"]["provider"] == "codex"
    failure = {**session_receipt(job), "status": "failed", "reason": "HTTP 429 quota exhausted"}
    assert workspace.report(ledger, failure)["status"] == "failed"
    assert workspace.report(ledger, failure)["status"] == "failed"
    assert workspace.poll(ledger)["jobs"] == []
    [run] = rows(ledger, "SELECT * FROM runs WHERE task_id=?", task.id)
    assert (run["requested_model"], run["dispatch_state"], run["host_handle"],
            run["head_commit"]) == ("fixture", "failed", None, None)


def test_gate_2_cross_module_plan(isolated, workspace):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=2 WHERE id=?", (dm.PROJECT,))
    settings = workspace_config(state)
    parent = mcp_add(state, "Pilot T0, T1 and T2")
    contract = {
        "id": "contract",
        "method": "inspect",
        "target": "contract.txt",
        "operator": "equals",
        "expected": "contract-v1\n",
    }
    api = {**contract, "id": "api", "target": "source.txt", "expected": "built\n"}
    ui = {**contract, "id": "ui", "target": "follow.txt", "expected": "done\n"}
    checks = (contract, api, ui)
    payload = {
        "tier": "L2",
        "module_count": 2,
        "architecture_decision": True,
        "parallelism": 2,
        "parent": {
            "key": "parent",
            "title": "Verify contract and two modules",
            "write_scope": [item["target"] for item in checks],
            "acceptance": checks,
        },
        "children": [
            {
                "key": f"T{i}",
                "title": item["id"],
                "write_scope": [item["target"]],
                "acceptance": [item],
                **(
                    {"role": "contract"}
                    if i == 0
                    else {
                        "prerequisites": [
                            {"task": "T0", "relation": "contract_then_parallel"}
                        ]
                    }
                ),
            }
            for i, item in enumerate(checks)
        ],
        "acceptance_mappings": [
            {"parent_criterion_id": item["id"], "layer": "parent_integration"}
            for item in checks
        ],
    }
    path = state / "cross-module-plan.json"
    path.write_text(json.dumps(payload))
    plan = Plan.model_validate_json(path.read_text())
    opened = installed_cli(
        state, "task", "plan", parent, str(path), "--expected-version", "1"
    )
    gate = opened["gate_id"]
    version = exact_version(Commands(ledger, dm.PROJECT).gate(gate))

    async def approve():
        async with mcp(state) as client:
            [card] = (await call(client, "decision_list", {}))["decisions"]
            assert card["plan_draft"]["plan"] == plan.model_dump(mode="json")
            await call(
                client,
                "decision_approve",
                {
                    "gate_id": gate,
                    "action_kind": "approve_plan",
                    "target_env": "local",
                    "exact_version": version,
                    "idempotency_key": "pilot-l2",
                },
            )

    asyncio.run(approve())
    applied = installed_cli(
        state,
        "task",
        "plan",
        parent,
        str(path),
        "--expected-version",
        str(ledger.get_task(parent).version),
        "--approval-key",
        "pilot-l2",
    )
    t0, t1, t2 = (applied["children"][key] for key in ("T0", "T1", "T2"))
    assert ledger.get_task(t0).state == TaskState.READY
    for task in (t1, t2):
        with pytest.raises(InvalidTransition, match="unfinished dependencies"):
            Planner(ledger, repo).claim_task(
                task, expected_version=ledger.get_task(task).version
            )
        assert not rows(ledger, "SELECT id FROM runs WHERE task_id = ?", task)
    run_config = config(settings)

    def tick():
        run_daemon(ledger, dm.PROJECT, run_config, state, once=True)
        return workspace.poll(ledger)["jobs"]

    [first_job] = tick()
    assert first_job["task"] == t0
    first_tree = checkout(repo, state, first_job, {"contract.txt": "contract-v1\n"})
    first = bind_session(workspace, ledger, first_job, first_tree)
    assert [job["task"] for job in tick()] == [t0]
    assert deliver(workspace, ledger, first, first_tree)["status"] == "done"

    repo_manager = WorktreeManager(repo)
    contract_head = repo_manager.verified_base()
    jobs = tick()
    assert {job["task"] for job in jobs} == {t1, t2}
    assert {job["base"] for job in jobs} == {contract_head}
    parallel = []
    for job in jobs:
        changes = {"source.txt": "built\n"} if job["task"] == t1 else {"follow.txt": "done\n"}
        tree = checkout(repo, state, job, changes)
        parallel.append((bind_session(workspace, ledger, job, tree), tree))
    bound_runs = rows(ledger, "SELECT task_id,dispatch_state FROM runs WHERE task_id IN (?,?)", t1, t2)
    assert {run["task_id"]: run["dispatch_state"] for run in bound_runs} == {t1: "running", t2: "running"}
    for bound, tree in parallel:
        assert deliver(workspace, ledger, bound, tree)["status"] == "done"

    tip = repo_manager.verified_base()
    [aggregate] = tick()
    assert (aggregate["task"], aggregate["base"]) == (parent, tip)
    tree = checkout(repo, state, aggregate, {})
    bound = bind_session(workspace, ledger, aggregate, tree)
    assert deliver(workspace, ledger, bound, tree)["status"] == "done"
    [parent_result] = rows(
        ledger, "SELECT * FROM evidences WHERE task_id=? AND kind='independent_review'", parent,
    )
    assert parent_result["commit_sha"] == repo_manager.verified_base() == tip
    assert parent_result["passed"] == 1
    evidence = Path(parent_result["artifact_path"]).read_text()
    assert all(f"{check['id']}: pass" in evidence for check in checks)
    assert rows(ledger, "SELECT count(*) AS count FROM runs WHERE runner_type='workspace'") == [{"count": 4}]


def test_gate_3_exact_action_and_no_false_close(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = WorktreeManager(repo).verified_base()
    for kind, action in (
        (GateType.PREVIEW, ActionKind.APPROVE_PREVIEW),
        (GateType.CREDENTIAL, ActionKind.PROVIDE_CREDENTIAL),
        (GateType.RELEASE, ActionKind.APPROVE_TARGET_RELEASE),
    ):
        task = ledger.create_task(kind, dm.PROJECT, f"Synthetic {kind}")
        for target in (TaskState.READY, TaskState.IN_PROGRESS):
            task = ledger.transition_task(
                task.id, target, expected_version=task.version
            )
        if kind != GateType.CREDENTIAL:
            task = ledger.transition_task(
                task.id, TaskState.IN_REVIEW, expected_version=task.version
            )
        scope = ApprovalScope(
            "local-fixture",
            dm.PROJECT,
            task.id,
            task.spec_version,
            action,
            "fixture-local",
            base,
            {"step_id": "specific-step"},
        )
        gate = f"gate-{kind}"
        waiting = ledger.open_gate(
            gate,
            kind,
            scope,
            expected_version=task.version,
            action_headline="fixture",
            reason="pilot",
            resume_condition="exact scope only",
        )
        cli_args = dict(
            action_kind=action,
            target_env=scope.target_env,
            exact_version_id=f"spec:1@{base}",
            idempotency_key=gate,
        )
        if kind == GateType.CREDENTIAL:
            with pytest.raises(ApprovalDenied, match="secure credential"):
                Commands(ledger, dm.PROJECT, approver="local-fixture").approve(
                    gate, **cli_args
                )
            # Synthetic pre-approved credential-ready receipt; no secret on the command interface.
            ledger.record_approval(
                gate,
                scope,
                idempotency_key=gate,
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
            )
        else:
            owner = Commands(ledger, dm.PROJECT, approver="local-fixture")
            with pytest.raises(ApprovalDenied):
                Commands(ledger, dm.PROJECT, approver="different-user").approve(
                    gate, **cli_args
                )
            first = owner.approve(gate, **cli_args)
            assert owner.approve(gate, **cli_args) == {
                "approval_id": first["approval_id"],
                "replayed": True,
            }
        wrong = (
            replace(scope, action_kind=ActionKind.APPROVE_ACCEPTANCE_CLOSE),
            replace(
                scope,
                action_kind=ActionKind.APPROVE_TARGET_RELEASE
                if kind != GateType.RELEASE
                else ActionKind.APPROVE_PREVIEW,
            ),
            replace(scope, project_id="foreign"),
            replace(scope, target_env="production"),
            replace(scope, spec_version=2),
            replace(scope, exact_commit_sha="a" * 40),
            replace(scope, scope_json={"step_id": "other-step"}),
        )
        for candidate in wrong:
            with pytest.raises(ApprovalDenied):
                ledger.consume_approval(
                    gate,
                    candidate,
                    idempotency_key=gate,
                    expected_version=waiting.version,
                )
        with pytest.raises(InvalidTransition):
            ledger.transition_task(
                task.id, TaskState.DONE, expected_version=waiting.version
            )
        received = []
        resumed = ledger.consume_approval(
            gate, scope, idempotency_key=gate, expected_version=waiting.version
        )
        received.append((scope.action_kind, scope.target_env))
        assert (
            received == [(action, "fixture-local")]
            and resumed.state == TaskState.IN_PROGRESS
        )
        with pytest.raises(ApprovalDenied):
            ledger.consume_approval(
                gate, scope, idempotency_key=gate, expected_version=resumed.version
            )
    assert (
        len(rows(ledger, "SELECT id FROM approvals WHERE consumed_at IS NOT NULL")) == 3
    )
    assert WorktreeManager(repo).verified_base() == base


def test_gate_5_combination_rejects_without_baseline_pollution(setup, tmp_path):
    from test_web_api import request, running_server

    mq.test_disjoint_changes_pass_alone_but_combined_contract_rejects_b(setup, tmp_path)
    manager, ledger, _, _ = setup
    [rejected] = rows(
        ledger, "SELECT * FROM evidences WHERE kind = 'refinery' AND passed = 0"
    )
    assert json.loads(rejected["summary"])["verified_base"] == manager.verified_base()
    with running_server(ledger) as port:
        status, activity, _ = request(port, "/api/activity")
        assert status == 200
        lifecycle = {
            (event["task_key"], event["type"]) for event in activity["events"]
        }
        assert {("a", "merged"), ("a", "completed"), ("b", "merge_failed")} <= lifecycle
        assert ("b", "merged") not in lifecycle and ("b", "completed") not in lifecycle
        assert rejected["artifact_path"] not in str(activity)
    print(
        f"protected_base={manager.verified_base()} rejected_candidate={rejected['commit_sha']} log={rejected['artifact_path']}"
    )


@pytest.mark.parametrize("point", ["before_launch", "after_bind", "after_completion"])
def test_gate_4_sigkill_and_one_effective_close(isolated, workspace, point):
    state, repo = isolated
    settings = workspace_config(state)
    ledger = Ledger(state / "ledger.sqlite3")
    base = WorktreeManager(repo).verified_base()
    task = mcp_add(state, f"Crash fixture {point}")
    plan_direct(state, task)
    run_daemon(ledger, dm.PROJECT, config(settings), state, once=True)
    [job] = workspace.poll(ledger)["jobs"]
    tree = checkout(repo, state, job, {"source.txt": "built\n"})
    bound = {
        **session_receipt(job), "run": "fixture-restarted", "worktree": str(tree),
        "actual_profile": job["profile"],
    }
    events = [{"status": "running", **bound}, completion(bound, tree)]
    code = """
import json
import os
import signal
import sys
from autoloop_engine.db import Ledger
from autoloop_engine.web_api import workspace_runs

workspace_runs._schedule_review = lambda *args: None
ledger = Ledger(sys.argv[1])
for receipt in json.loads(sys.argv[2]):
    workspace_runs.report(ledger, receipt)
os.kill(os.getpid(), signal.SIGKILL)
"""
    delivered = {"before_launch": 0, "after_bind": 1, "after_completion": 2}[point]
    crashed = subprocess.run(
        [sys.executable, "-c", code, str(ledger.path), json.dumps(events[:delivered])],
        capture_output=True, text=True, timeout=20,
    )
    assert crashed.returncode == -signal.SIGKILL, crashed.stderr
    [before] = rows(ledger, "SELECT * FROM runs WHERE task_id=?", task)
    assert before["dispatch_state"] == ("intent_written" if not delivered else "running")
    assert before["host_handle"] == (bound["run"] if delivered else None)
    assert before["ended_at"] is None
    assert WorktreeManager(repo).verified_base() == base

    recovered = Ledger(ledger.path)
    assert workspace.report(recovered, {**events[0], "fencing_epoch": job["fencing_epoch"] + 1}) == {
        "status": "stale_epoch",
    }
    if delivered < 2:
        [launch] = workspace.poll(recovered)["jobs"]
        assert session_receipt(launch) == session_receipt(job)
        for receipt in events[delivered:]:
            workspace.report(recovered, receipt)
    workspace._reconcile_delivery(recovered, task, job["thread"])
    assert workspace.report(recovered, events[-1])["status"] == "done"
    workspace._reconcile_delivery(recovered, task, job["thread"])
    [after] = rows(ledger, "SELECT * FROM runs WHERE task_id=?", task)
    assert (after["id"], after["host_handle"], after["dispatch_state"]) == (
        before["id"], bound["run"], "completed",
    )
    [merged] = rows(
        ledger, "SELECT commit_sha FROM evidences WHERE task_id=? AND kind='refinery' AND passed=1", task
    )
    assert WorktreeManager(repo).verified_base() == merged["commit_sha"]
    assert ledger.get_task(task).state == TaskState.DONE
    assert workspace.poll(recovered)["jobs"] == []


def test_gate_6_contract_revision_closes_on_new_head(sandbox, running_plan, tmp_path):
    ids, original, old_base = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    parent = ledger.get_task("parent")
    downstream = ledger.create_task(
        "after-parent", "project", "wait for new requirements"
    )
    ledger.transition_task(
        downstream.id, TaskState.TODO, expected_version=downstream.version
    )
    smoke = Criterion(
        id="run",
        method="command",
        argv=("/usr/bin/true",),
        operator="exit_code",
        expected=0,
    )
    sandbox.write(
        "UPDATE tasks SET archetype = 'implementation', acceptance_criteria_json = ? WHERE id = ?",
        (json.dumps([smoke.model_dump(mode="json")]), downstream.id),
    )
    sandbox.write(
        "INSERT INTO task_dependencies VALUES ('after-parent', 'parent', 'hard_blocks')"
    )
    assert ledger.get_task(ids["T0"]).state == TaskState.DONE
    assert ledger.get_task(ids["T1"]).state == TaskState.IN_PROGRESS
    assert ledger.get_task(ids["T2"]).state == TaskState.READY
    assert not rows(ledger, "SELECT id FROM runs WHERE task_id = ?", ids["T2"])
    criteria = (
        pr.criterion(expected="schema=v2"),
        pr.criterion("roundtrip", "HTTP 202"),
    )
    checks = tuple(
        check.model_copy(update={"target": "state.txt"}) for check in criteria
    )
    request = pr.change_request(
        ids,
        acceptance=checks,
        mappings=tuple(
            Mapping(parent_criterion_id=check.id, layer="parent_integration")
            for check in checks
        ),
    )
    revised = planner.revise_contract(
        "parent", expected_version=parent.version, **request
    )
    amend = revised[ids["T0"]]
    assert (
        planner.revise_contract("parent", expected_version=parent.version, **request)
        == revised
    )
    assert ledger.get_task(ids["T0"]) == original
    history = rows(
        ledger,
        "SELECT spec_version, diff_json FROM task_revisions WHERE task_id = 'parent' ORDER BY spec_version",
    )
    assert [rev["spec_version"] for rev in history] == [1, 2]
    assert (
        json.loads(history[0]["diff_json"])["snapshot"]["acceptance"][0]["expected"]
        == "schema=v1"
    )
    for task in (ids["T1"], ids["T2"]):
        assert ledger.get_task(task).spec_version == 2
        with pytest.raises(InvalidTransition, match="unfinished dependencies"):
            pr.claim(sandbox, task)
    assert not planner.receive_result(ids["T1"], "t1-old", 1, old_base)
    with pytest.raises(VersionConflict, match="stale spec"):
        planner.record_merge(
            ids["T1"],
            "t1-old",
            1,
            old_base,
            expected_version=ledger.get_task(ids["T1"]).version,
        )
    assert rows(
        ledger, "SELECT kind, spec_version FROM evidences WHERE run_id = 't1-old'"
    ) == [{"kind": "stale_receipt", "spec_version": 1}]

    amended_head = sandbox.commit("schema=v2\n")
    assert (
        pr.complete(sandbox, amend, "amend-run", 1, amended_head).state
        == TaskState.DONE
    )
    api = sandbox.commit("schema=v2\nHTTP 202\n")
    assert pr.complete(sandbox, ids["T1"], "t1-v2", 2, api).state == TaskState.DONE
    pr.command(sandbox.root, "switch", "-c", "new-ui")
    ui = sandbox.commit("schema=v2\nHTTP 202\nrenders schema v2\n")
    pr.command(sandbox.root, "switch", "integration")
    pr.command(sandbox.root, "merge", "--no-ff", "-m", "Integrate v2 UI", "new-ui")
    final = pr.git(sandbox.root, "rev-parse", "HEAD").decode().strip()
    assert (
        pr.complete(sandbox, ids["T2"], "t2-v2", 1, final, head=ui).state
        == TaskState.DONE
    )
    parent = ledger.get_task("parent")
    pr.add_run(sandbox, "parent", "stale-base", 2, role="verifier", head=api)
    with pytest.raises(VersionConflict, match="integration advanced"):
        planner.verify_parent(
            "parent",
            "stale-base",
            2,
            api,
            expected_version=parent.version,
            results={"schema": True, "roundtrip": True},
        )
    review = tmp_path / "v2-review"
    WorktreeManager(sandbox.root).create_review(review, final)
    cache = tmp_path / "assertions-cache"
    cache.mkdir(mode=0o700)
    results = {
        check.id: execute_check(check, MacSandbox(review, cache)) for check in checks
    }
    assert results == {"schema": True, "roundtrip": True}
    assert ledger.get_task(downstream.id).state == TaskState.TODO
    pr.add_run(sandbox, "parent", "v2-verifier", 3, role="verifier", head=final)
    assert planner.verify_parent(
        "parent",
        "v2-verifier",
        3,
        final,
        expected_version=parent.version,
        results=results,
    )
    assert ledger.get_task("parent").state == TaskState.IN_REVIEW
    assert rows(
        ledger,
        "SELECT commit_sha, spec_version, passed FROM evidences WHERE kind = 'parent_verification'",
    ) == [{"commit_sha": final, "spec_version": 2, "passed": 1}]
    # The planner fixture uses an integration branch named `integration`. The
    # Daemon uses its conventional ref, which must resolve to exactly that tree.
    pr.command(sandbox.root, "branch", "autoloop/integration", final)
    da = Daemon(
        ledger,
        "project",
        {"workspace_sessions": True},
        Schedule(dm.PROFILE, dm.REVIEW, (("/usr/bin/true",),)),
        tmp_path,
    )
    da.tick()
    da.tick()
    assert ledger.get_task("parent").state == TaskState.DONE
    assert ledger.get_task(downstream.id).state == TaskState.READY
    assert da.worktrees.verified_base() == final
    print(
        f"original={old_base} amendment={amend} amendment_commit={amended_head} final={final} mapped={results}"
    )


def no_plaintext(data, markers, surface):
    if any(marker in data for marker in markers):
        pytest.fail(f"plaintext in {surface}", pytrace=False)


def crash_secret_supervisor(root, marker_inputs):
    # Supply two markers over private stdin and expose only opaque references
    # through the readiness file. SIGKILL deliberately bypasses __exit__.
    code = r"""
import io
import sys
import time
from pathlib import Path
from autoloop_engine.sandbox.secrets import CredentialScope, SecretStore

root = Path(sys.argv[1])
with SecretStore(root) as store:
    refs = []
    for i, marker in enumerate(sys.stdin.buffer.read().splitlines()):
        scope = CredentialScope(f'project-{i}', 'task', 1, 'step', f'run-{i}',
                                'codex', 'dev', 'local', root.parent)
        refs.append(store.put_from_local_input(scope, io.BytesIO(marker)).id)
    (root.parent / 'crash-refs').write_text('\n'.join(refs))
    time.sleep(60)
"""
    ready = root.parent / "crash-refs"
    with subprocess.Popen(
        (sys.executable, "-c", code, str(root)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as supervisor:
        try:
            supervisor.stdin.write(b"\n".join(marker_inputs))
            supervisor.stdin.close()
            supervisor.stdin = None
            wait_until(ready.is_file, timeout=10)
            refs = [root / name for name in ready.read_text().splitlines()]
            assert len(refs) == 2 and all(ref.is_file() for ref in refs)
            with pytest.raises(SecretAccessDenied, match="live supervisor"):
                with SecretStore(root):
                    pytest.fail("recovery stole a live supervisor's references")
            assert all(ref.is_file() for ref in refs)
        finally:
            if supervisor.poll() is None:
                supervisor.kill()
            stdout, stderr = supervisor.communicate(timeout=5)
        assert supervisor.returncode == -signal.SIGKILL
        no_plaintext(stdout + stderr, marker_inputs, "crashed supervisor output")
    assert all(ref.is_file() for ref in refs)
    with SecretStore(root) as recovered:
        assert recovered.recovered == 2 and not any(ref.exists() for ref in refs)


def test_gate_7_seatbelt_recovery_and_no_plaintext(isolated, tmp_path, caplog, capsys):
    state, repo = isolated
    other = tmp_path / "other-project"
    other.mkdir()
    mq.git(other, "init", "-b", "main")
    mq.git(other, "config", "user.name", "Synthetic")
    mq.git(other, "config", "user.email", "pilot@example.invalid")
    (other / "public.txt").write_text("another project\n")
    mq.commit(other, "synthetic project B")
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    a = b"sk-" + b"pilotSyntheticMarkerA123456789"
    b = b"sk-" + b"pilotSyntheticMarkerB123456789"
    markers = (a, b)
    seatbelt = MacSandbox(repo, cache)
    foreign = other / "plain-private.txt"
    foreign.write_bytes(b)
    # The synthetic file is deliberately readable by our uid outside Seatbelt.
    if foreign.read_bytes() != b:
        pytest.fail("bad positive control for plain file", pytrace=False)
    assert seatbelt.run(("/bin/cat", "source.txt")).stdout == b"original\n"
    link = repo / "outside"
    link.symlink_to(foreign)
    for path in (foreign, link):
        denied = seatbelt.run(("/bin/cat", str(path)))
        no_plaintext(denied.stdout + denied.stderr, markers, "sandbox output")
        assert (
            denied.returncode != 0
            and not denied.stdout
            and b"Operation not permitted" in denied.stderr
        )
    link.unlink()
    foreign.unlink()

    scope = CredentialScope(
        "project-a", "pilot-task", 1, "run", "pilot-run", "codex", "dev", "local", repo
    )
    startup = rs.StartupVerifier().verify(scope.run_id, rs.CODEX, rs.observation())
    with SecretStore(tmp_path / "local-refs") as store:
        ref_a = store.put_from_local_input(scope, io.BytesIO(a))
        scope_b = replace(scope, project_id="project-b", worktree=other)
        ref_b = store.put_from_local_input(scope_b, io.BytesIO(b))
        with pytest.raises(SecretAccessDenied):
            store.run_local(
                ref_b.id,
                scope,
                startup,
                seatbelt,
                ("/usr/bin/wc", "-c"),
                authorize=lambda *_: True,
            )
        with pytest.raises(PlaintextSecretError, match="withheld") as blocked:
            store.run_local(
                ref_a.id,
                scope,
                startup,
                seatbelt,
                ("/bin/cat",),
                authorize=lambda *_: True,
            )
        no_plaintext(str(blocked.value).encode(), markers, "credential error")
        assert not (store.root / ref_a.id).exists()
    crash_secret_supervisor(tmp_path / "crash-store", markers)

    async def transcript():
        async with mcp(state) as client:
            reply = await client.call_tool("task_add", {"title": a.decode()})
            no_plaintext(reply.model_dump_json().encode(), markers, "stdio tool result")
            assert reply.isError
            read = await call(client, "task_list", {})
            assert read == {"tasks": []}
            no_plaintext(json.dumps(read).encode(), markers, "task sync summary")

    asyncio.run(transcript())
    scanner = SecretScanner(*markers)
    verified = rs.DispatchResult(
        rs.RouteDecision(RouteStatus.SELECTED, rs.CODEX),
        repo,
        (startup,),
        rs.RunResult(startup, True),
    )
    target = rs.PurePosixPath("source.txt")
    for marker in markers:
        with pytest.raises(PlaintextSecretError, match="withheld"):
            verified.publish_file(
                target, marker, authorized_paths=frozenset({target}), scanner=scanner
            )
    assert _git(repo, "status", "--porcelain").stdout == ""
    for project in (repo, other):
        git_objects = subprocess.run(
            ["git", "-C", str(project), "cat-file", "--batch", "--batch-all-objects"],
            check=True,
            capture_output=True,
            timeout=10,
        ).stdout
        no_plaintext(git_objects, markers, "Git object database")
    for path in state.rglob("*"):
        if path.is_file():
            no_plaintext(path.read_bytes(), markers, "local logs, outbox and ledger")
    captured = capsys.readouterr()
    no_plaintext(
        (captured.out + captured.err + caplog.text).encode(),
        markers,
        "pytest transcript and logs",
    )
    print(
        "backend=/usr/bin/sandbox-exec (macOS Seatbelt), OS read denied, supervisor SIGKILL recovery, zero plaintext"
    )

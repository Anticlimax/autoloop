import asyncio
import json
import os
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session

from autoloop_engine.daemon import entry
from autoloop_engine.daemon.api import Commands
from autoloop_engine.daemon.inbox import DecisionInbox
from autoloop_engine.daemon.local import LocalHost
from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.db.ledger import ApprovalDenied, Ledger
from autoloop_engine.dispatch.dispatcher import (
    Completion,
    Dispatcher,
    HostExecution,
    HostState,
    Observation,
)
from autoloop_engine.mcp_server import build_server
from autoloop_engine.merge.worktree import WorktreeManager, _git
from autoloop_engine.models import (
    ActionKind,
    ApprovalScope,
    GateType,
    RoleProfile,
    TaskState,
    WorkerRole,
)
from autoloop_engine.planner import spec_compiler
from autoloop_engine.planner.replan import _digest
from autoloop_engine.planner.validator import Plan

CLI = Path(__file__).resolve().parents[1] / "src/autoloop_engine/cli/autoloop"
PROFILE = RoleProfile(WorkerRole.BUILDER, "codex", "fixture", "high")
REVIEW = RoleProfile(WorkerRole.VERIFIER, "codex", "fixture", "high")
ASSERT = ("/usr/bin/grep", "-Fx", "built", "source.txt")
PLAINTEXT = "sk-" + "syntheticRejection1234567890"
PROJECT = "fixture"


@pytest.fixture
def isolated(tmp_path):
    path = tmp_path.resolve()
    repo = path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Synthetic")
    _git(repo, "config", "user.email", "fixture@example.invalid")
    (repo / "source.txt").write_text("original\n")
    (repo / "follow.txt").write_text("todo\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "synthetic baseline")
    _git(repo, "branch", "autoloop/integration")
    state = path / "state"
    assert (
        cli(
            state,
            "init",
            "--repo",
            str(repo),
            "--slug",
            "fixture",
            "--client-scope",
            "synthetic",
        )["state"]
        == "initialized"
    )
    return state, repo


def cli(state, *argv, json_output=True, approver="local-fixture"):
    result = subprocess.run(
        [
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--approver",
            approver,
            *(("--json",) if json_output else ()),
            *argv,
        ],
        env={
            **os.environ,
            "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if json_output else result.stdout


def direct_plan(filename, title):
    criterion = {
        "id": "check",
        "method": "command",
        "argv": ASSERT,
        "operator": "exit_code",
        "expected": 0,
    }
    return {
        "tier": "L0",
        "module_count": 1,
        "parent": {
            "key": "work",
            "title": title,
            "write_scope": [filename],
            "acceptance": [criterion],
        },
        "acceptance_mappings": [
            {"parent_criterion_id": "check", "layer": "parent_integration"}
        ],
    }


class SyntheticHost:
    def __init__(self, repo, root, *, same_session=False):
        self.repo = repo
        self.root = root
        self.launches = []
        self.records = {}
        self.same_session = same_session

    def start(self, launch):
        assert launch.run_id not in self.records
        self.launches.append(launch)
        tree = self.root / launch.worktree_label
        WorktreeManager(self.repo).create_review(tree, launch.base_commit)
        execution = HostExecution(f"fixture:{launch.run_id}", tree)
        self.records[launch.run_id] = Observation(HostState.LIVE, execution)
        return execution

    def observe(self, launch):
        return self.records.get(launch.run_id, Observation(HostState.NOT_STARTED))

    def finish(self, launch):
        execution = self.records[launch.run_id].execution
        assert execution is not None
        tree = execution.worktree
        reviewer = launch.requested.role == WorkerRole.VERIFIER
        if not reviewer:
            (tree / "source.txt").write_text("built\n")
            _git(tree, "add", "source.txt")
            _git(tree, "commit", "-m", "synthetic work")
        head = _git(tree, "rev-parse", "HEAD").stdout.strip()
        self.records[launch.run_id] = Observation(
            HostState.FINISHED,
            execution,
            Completion(
                True,
                {
                    "run_id": launch.run_id,
                    "epoch": launch.epoch,
                    "verdict": "pass",
                    "startup": {
                        "status": "verified",
                        "provider": launch.requested.provider,
                        "model": launch.requested.model,
                        "effort": launch.requested.effort,
                        "session_id": "reused" if self.same_session else launch.run_id,
                    },
                },
                head,
            ),
        )
        return head


@pytest.mark.parametrize("same_session", [False, True])
def test_lifecycle_from_cli_reconciles_and_fences_review(isolated, same_session):
    state, repo = isolated
    ledger = Ledger(
        state / "ledger.sqlite3", clock=lambda: datetime(2026, 12, 3, 2, tzinfo=UTC)
    )
    parent = cli(state, "task", "add", "write source fixture")
    plan = state / "plan.json"
    plan.write_text(json.dumps(direct_plan("source.txt", "write source")))
    cli(state, "task", "plan", parent["id"], str(plan), "--expected-version", "1")
    child = ledger.create_task("downstream", PROJECT, "downstream fixture")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state = 'Todo' WHERE id = ?", (child.id,))
        db.execute(
            """
            INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')
        """,
            (child.id, parent["id"]),
        )
    host = SyntheticHost(repo, state, same_session=same_session)
    schedule = Schedule(PROFILE, REVIEW, (ASSERT,))
    base = WorktreeManager(repo).verified_base()
    # Phase A persisted before the first daemon process sees the queue.
    intent = Dispatcher(ledger, host).reserve(
        parent["id"],
        expected_version=2,
        verified_base=base,
        requested=PROFILE,
        runner_type="fixture",
    )
    sent = []

    def send(cards):
        sent.extend(cards)
        return {card["delivery_id"]: "fixture:" + card["delivery_id"] for card in cards}

    daemon = Daemon(ledger, PROJECT, host, schedule, state, send=send)
    assert daemon.startup() == {intent.run_id: "spawned"}
    assert host.launches == [intent]
    head = host.finish(intent)
    daemon.tick()
    assert ledger.get_task(parent["id"]).state == TaskState.IN_REVIEW
    assert ledger.get_task(child.id).state == TaskState.TODO
    assert WorktreeManager(repo).verified_base() == base
    daemon.tick()
    review = host.launches[-1]
    assert review.requested.role == WorkerRole.VERIFIER
    assert review.base_commit == head and review.epoch > intent.epoch
    host.finish(review)
    # New daemon instance adopts the completed verifier's exact receipt.
    daemon = Daemon(ledger, PROJECT, host, schedule, state, send=send)
    assert daemon.startup() == {review.run_id: "completed"}
    daemon.tick()
    daemon.tick()
    assert len(host.launches) == 2
    assert _git(repo, "rev-parse", "main").stdout.strip() == base
    if same_session:
        assert ledger.get_task(parent["id"]).state == TaskState.BLOCKED
        assert ledger.get_task(child.id).state == TaskState.TODO
        assert WorktreeManager(repo).verified_base() == base
        assert not sent
        return
    manager = WorktreeManager(repo)
    merged = manager.verified_base()
    assert merged != base and manager.is_ancestor(head, merged)
    assert ledger.get_task(parent["id"]).state == TaskState.DONE
    assert ledger.get_task(child.id).state == TaskState.READY
    assert len(sent) == 1 and sent[0]["task_id"] == parent["id"]
    with closing(ledger._connect()) as db:
        evidence = db.execute("SELECT * FROM evidences ORDER BY rowid").fetchall()
    assert [(row["kind"], row["passed"]) for row in evidence] == [
        ("independent_review", 1),
        ("refinery", 1),
    ]
    assert evidence[0]["run_id"] == review.run_id
    assert (
        Path(evidence[1]["artifact_path"]).read_text().endswith('result "promoted"\n')
    )
    assert not Path(json.loads(evidence[1]["summary"])["worktree"]).exists()
    assert not host.records[intent.run_id].execution.worktree.exists()
    assert not host.records[review.run_id].execution.worktree.exists()


def gate(ledger, name, *, priority=3, action=ActionKind.APPROVE_DECISION, commit=None):
    task = ledger.create_task(name, PROJECT, "确认 fixture " + name)
    ready = ledger.transition_task(name, TaskState.READY, expected_version=task.version)
    doing = ledger.transition_task(
        name, TaskState.IN_PROGRESS, expected_version=ready.version
    )
    gate_type = GateType.DECISION
    if action == ActionKind.APPROVE_PREVIEW:
        doing = ledger.transition_task(
            name, TaskState.IN_REVIEW, expected_version=doing.version
        )
        gate_type = GateType.PREVIEW
    with ledger._write() as db:
        db.execute("UPDATE tasks SET priority = ? WHERE id = ?", (priority, name))
    scope = ApprovalScope(
        "local-fixture", PROJECT, name, 1, action, "fixture-preview", commit, {}
    )
    DecisionInbox(ledger).open(
        "gate-" + name,
        gate_type,
        scope,
        expected_version=doing.version,
        headline="确认本地夹具结果",
        reason="隔离测试需要确认",
        resume="记录夹具回执",
        business_context="本地夹具用于验证提醒和送达回执。",
        why_you_now="隔离测试需要本人确认执行结果。",
        options_and_default={"A": "确认结果", "B": "暂停确认", "default": "B"},
    )


def test_inbox_batches_cooldown_quiet_unknown_and_readback(isolated):
    state, _ = isolated
    now = datetime(2026, 12, 3, 14, 59, tzinfo=UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    inbox = DecisionInbox(ledger)
    gate(ledger, "first")
    called = []

    def send(cards):
        called.append(cards)
        return {card["delivery_id"]: "actual-" + card["delivery_id"] for card in cards}

    first = inbox.deliver(PROJECT, "fixture", send)
    assert len(first) == 1
    now += timedelta(minutes=1)  # 23:00 Shanghai
    gate(ledger, "ordinary")
    gate(ledger, "urgent", priority=1)
    assert len(inbox.deliver(PROJECT, "fixture", send)) == 1
    assert called[-1][0]["task_id"] == "urgent"
    now += timedelta(hours=2)
    assert inbox.deliver(PROJECT, "fixture", send) == []
    now += timedelta(hours=8)  # 09:00 Shanghai
    unknown = []
    assert (
        inbox.deliver(PROJECT, "fixture", lambda cards: unknown.extend(cards) or {})
        == []
    )
    assert {item["task_id"] for item in unknown} == {"first", "ordinary", "urgent"}
    assert inbox.deliver(PROJECT, "fixture", send) == []
    token = unknown[0]["delivery_id"]
    assert not inbox.confirm("wrong-channel", token, "confirmation")
    assert inbox.confirm("fixture", token, "confirmation")
    assert not inbox.confirm("fixture", token, "confirmation")
    now += timedelta(minutes=119, seconds=59)
    assert inbox.deliver(PROJECT, "fixture", send) == []
    now += timedelta(seconds=1)
    assert len(inbox.deliver(PROJECT, "fixture", send)) == 1
    task = ledger.create_task("headline", PROJECT, "headline fixture")
    ready = ledger.transition_task(task.id, TaskState.READY, expected_version=1)
    ledger.transition_task(
        task.id, TaskState.IN_PROGRESS, expected_version=ready.version
    )
    scope = ApprovalScope(
        "fixture", PROJECT, task.id, 1, ActionKind.APPROVE_DECISION, "local", None, {}
    )
    for headline in ("字" * 61, "两行\n操作", " ", PLAINTEXT):
        with pytest.raises(ValueError):
            inbox.open(
                "headline",
                GateType.DECISION,
                scope,
                expected_version=3,
                headline=headline,
                reason="fixture",
                resume="fixture",
            )
    gate(ledger, "closed")
    with ledger._write() as db:
        db.execute("UPDATE decision_gates SET status='expired' WHERE id='gate-closed'")
    assert all(item["task_id"] != "closed" for item in inbox.cards(PROJECT))


def test_stdio_tool_contract_and_exact_scope(isolated, tmp_path):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    sha = WorktreeManager(repo).verified_base()
    gate(ledger, "preview", action=ActionKind.APPROVE_PREVIEW, commit=sha)
    gate(ledger, "other", action=ActionKind.APPROVE_PREVIEW, commit=sha)
    log = tmp_path / "mcp-stderr.log"

    async def scenario():
        args = [
            "-m",
            "autoloop_engine.mcp_server",
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--approver",
            "local-fixture",
        ]
        with log.open("w") as err:
            async with stdio_client(
                StdioServerParameters(
                    command=sys.executable,
                    args=args,
                    env={"PYTHONPATH": str(CLI.parents[2])},
                ),
                errlog=err,
            ) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    initialized = await client.initialize()
                    assert initialized.serverInfo.name == "autoloop"
                    tools = {
                        tool.name: tool for tool in (await client.list_tools()).tools
                    }
                    schema = tools["decision_approve"].inputSchema
                    assert set(schema["required"]) >= {
                        "action_kind",
                        "target_env",
                        "exact_version",
                        "idempotency_key",
                    }
                    assert schema["additionalProperties"] is False
                    assert not (
                        await client.call_tool(
                            "task_add", {"title": "MCP fixture task"}
                        )
                    ).isError
                    cards = await client.call_tool("decision_list", {})
                    assert len(cards.structuredContent["decisions"]) == 2
                    exact = {
                        "gate_id": "gate-preview",
                        "action_kind": "approve_preview",
                        "target_env": "fixture-preview",
                        "exact_version": "spec:1@" + sha,
                        "idempotency_key": "message-123",
                    }
                    for edited in (
                        {**exact, "action_kind": "approve_target_release"},
                        {**exact, "target_env": "production"},
                        {**exact, "exact_version": "spec:1@" + "a" * 40},
                        {
                            key: value
                            for key, value in exact.items()
                            if key != "target_env"
                        },
                        {**exact, "password": "short"},
                        {**exact, "approver_id": "spoof"},
                    ):
                        outcome = await client.call_tool("decision_approve", edited)
                        assert outcome.isError
                        assert PLAINTEXT not in str(outcome)
                    injected = await client.call_tool("task_add", {"title": PLAINTEXT})
                    assert injected.isError and PLAINTEXT not in str(injected)
                    rejected = await client.call_tool(
                        "secure_input_instructions", {"secret": "short"}
                    )
                    assert rejected.isError
                    hint = await client.call_tool("secure_input_instructions", {})
                    assert "secret-input" in hint.structuredContent["command"]
                    first = (
                        await client.call_tool("decision_approve", exact)
                    ).structuredContent
                    repeat = (
                        await client.call_tool("decision_approve", exact)
                    ).structuredContent
                    assert repeat == {
                        "approval_id": first["approval_id"],
                        "replayed": True,
                    }
                    cross = await client.call_tool(
                        "decision_approve", {**exact, "gate_id": "gate-other"}
                    )
                    assert cross.isError
                    assert (
                        await client.call_tool("run_list", {})
                    ).structuredContent == {"runs": []}
                    assert (
                        len(
                            (await client.call_tool("task_list", {})).structuredContent[
                                "tasks"
                            ]
                        )
                        == 3
                    )

    asyncio.run(scenario())
    assert PLAINTEXT not in log.read_text()
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 1
        assert (
            db.execute(
                "SELECT count(*) FROM tasks WHERE title = ?", (PLAINTEXT,)
            ).fetchone()[0]
            == 0
        )
        assert db.execute("SELECT count(*) FROM secret_refs").fetchone()[0] == 0
    assert ledger.get_task("preview").state == TaskState.WAITING_HUMAN
    assert Commands(ledger, PROJECT).gate("gate-preview")["status"] == "approved"


def test_mcp_spec_compile_uses_project_recon_and_scans_inputs_and_output(isolated, monkeypatch):
    state, repo = isolated
    commands = Commands(Ledger(state / "ledger.sqlite3"), PROJECT)
    baseline = WorktreeManager(repo).verified_base()
    (repo / "untracked.txt").write_text("local only\n")
    worktree_status = _git(repo, "status", "--porcelain").stdout
    received = []

    def respond(config, prompt, *, policy):
        assert config == state / "native-runner.json"
        assert "source.txt" in prompt["context"]["modules"]
        assert "untracked.txt" not in prompt["context"]["modules"]
        received.append((prompt["raw_request"], prompt["clarification"]))
        summary = PLAINTEXT if prompt["raw_request"] == "bad output" else "店员可查看库存。"
        return "fixture", {
            "goal_and_requirements": "显示库存。",
            "prohibitions": "保留现有权限。",
            "write_boundaries": "限库存展示。",
            "acceptance": "店员能查看可售库存。",
            "dependencies_and_context": "复用现有库存数据。",
            "confirmation_summary": summary,
            "write_scope": ["source.txt", "untracked.txt", "../outside.txt"],
        }

    monkeypatch.setattr(spec_compiler, "complete_readonly", respond)

    async def scenario():
        async with create_connected_server_and_client_session(build_server(commands)) as client:
            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            schema = tools["spec_compile"].inputSchema
            assert schema["required"] == ["raw_request"]
            assert set(schema["properties"]) == {"raw_request", "notes"}
            compiled = await client.call_tool(
                "spec_compile", {"raw_request": "显示库存", "notes": "保留权限"}
            )
            assert not compiled.isError, compiled
            result = compiled.structuredContent
            assert result["baseline"] == baseline
            assert len(result["spec"]) == result["description"].count("## ") == 5
            assert result["confirmation_summary"] == "店员可查看库存。"
            assert result["write_scope"] == ["source.txt"]
            assert result["rejected_write_scope"] == ["untracked.txt", "../outside.txt"]
            for arguments in (
                {"raw_request": PLAINTEXT},
                {"raw_request": "显示库存", "notes": PLAINTEXT},
                {"raw_request": "bad output"},
            ):
                rejected = await client.call_tool("spec_compile", arguments)
                assert rejected.isError and rejected.structuredContent is None
                assert json.loads(rejected.content[0].text)["error"] == "plaintext_rejected"
                assert PLAINTEXT not in str(rejected)

    asyncio.run(scenario())
    assert received == [("显示库存", "保留权限"), ("bad output", "")]
    assert commands.tasks() == []
    assert _git(repo, "status", "--porcelain").stdout == worktree_status


def test_cli_start_status_audit_and_local_host_restart(isolated):
    state, repo = isolated
    settings = {
        role: {
            "provider": "codex",
            "model": "fixture",
            "effort": "high",
            "account": "fixture",
            "gateway_port": 17001,
        }
        for role in ("builder", "verifier")
    }
    settings["assertions"] = [ASSERT]
    config = state / "runner.json"
    config.write_text(json.dumps(settings))
    config.chmod(0o600)
    assert cli(state, "start", "--config", str(config), "--once") == {"reconciled": {}}
    assert cli(state, "status") == {"tasks": [], "runs": [], "decisions": []}
    assert cli(state, "audit")["findings"] == []
    assert "AutoLoop status" in cli(state, "status", json_output=False)
    ledger = Ledger(state / "ledger.sqlite3")
    host = LocalHost(state, ledger, settings, PROJECT)
    task = cli(state, "task", "add", "local host synthetic failure")
    plan = state / "plan.json"
    plan.write_text(json.dumps(direct_plan("source.txt", "local host")))
    cli(state, "task", "plan", task["id"], str(plan), "--expected-version", "1")
    assert cli(state, "task", "show", task["id"])["tasks"][0]["state"] == "Ready"
    dispatch = Dispatcher(ledger, host)
    launch = dispatch.reserve(
        task["id"],
        expected_version=2,
        verified_base=WorktreeManager(repo).verified_base(),
        requested=PROFILE,
        runner_type="local",
    )
    assert dispatch.spawn(launch.run_id, launch.epoch) == "spawned"
    assert len(host.children) == 1
    # The deliberately incomplete route fails before attempting a real adapter.
    assert host.children[0].wait(timeout=10) == 1
    restarted = LocalHost(state, ledger, settings, PROJECT)
    observation = restarted.observe(launch)
    assert observation.state == HostState.FINISHED
    assert observation.completion.summary["error_type"] == "KeyError"
    assert restarted.start(launch) == observation.execution
    assert len(restarted.children) == 0
    assert cli(state, "start", "--config", str(config), "--once") == {
        "reconciled": {launch.run_id: "failed"},
    }
    assert ledger.get_task(task["id"]).state == TaskState.BLOCKED


def test_foreground_cli_event_wakes_before_fallback(isolated):
    import signal
    import time

    from autoloop_engine.daemon.entry import endpoint

    state, _ = isolated
    settings = {
        role: {
            "provider": "codex",
            "model": "fixture",
            "effort": "high",
            "account": "fixture",
            "gateway_port": 17001,
        }
        for role in ("builder", "verifier")
    }
    settings["assertions"] = [ASSERT]
    config = state / "runner.json"
    config.write_text(json.dumps(settings))
    config.chmod(0o600)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--json",
            "start",
            "--config",
            str(config),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def until(predicate):
        deadline = time.monotonic() + 12
        while not predicate():
            assert proc.poll() is None
            if time.monotonic() >= deadline:
                pytest.fail("event was not processed before the fallback interval")
            time.sleep(0.05)

    try:
        until(lambda: endpoint(state).exists())
        task = cli(state, "task", "add", "event wake fixture")
        plan = state / "event-plan.json"
        plan.write_text(json.dumps(direct_plan("source.txt", "event wake")))
        cli(state, "task", "plan", task["id"], str(plan), "--expected-version", "1")
        ledger = Ledger(state / "ledger.sqlite3")
        until(lambda: ledger.get_task(task["id"]).state == TaskState.BLOCKED)
        runs = Commands(ledger, PROJECT).runs(task["id"])
        assert len(runs) == 1 and runs[0]["dispatch_state"] == "failed"
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, stderr
        assert json.loads(stdout)["stopped"] is True
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=10)
    assert not endpoint(state).exists()


@pytest.fixture
def offline_runner(isolated):
    import shutil

    state, _ = isolated
    compiler = shutil.which("clang")
    if not compiler or sys.platform != "darwin":
        pytest.skip("offline macOS runner fixture needs clang and Seatbelt")
    binaries = state.parent / "offline-bin"
    binaries.mkdir()
    source = binaries / "fixture.c"
    source.write_text(r"""
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(void) {
    char line[16384], session[64];
    snprintf(session, sizeof(session), "offline-%ld", (long)getpid());
    int builder = 0, follow = 0;
    while (fgets(line, sizeof(line), stdin)) {
        char *id = strstr(line, "\"id\":");
        if (!id) continue;
        int request = 0;
        if (sscanf(id, "\"id\": %d", &request) != 1) return 2;
        if (strstr(line, "thread/start")) {
            printf("{\"id\":%d,\"result\":{\"modelProvider\":\"autoloop_gateway\",\"model\":\"fixture\",\"reasoningEffort\":\"high\",\"thread\":{\"id\":\"%s\"}}}\n", request, session);
        } else if (strstr(line, "account/read")) {
            printf("{\"id\":%d,\"result\":{\"userId\":\"fixture\"}}\n", request);
        } else if (strstr(line, "config/read")) {
            printf("{\"id\":%d,\"result\":{\"config\":{\"features\":{\"shell_tool\":false,\"apps\":false,\"plugins\":false}}}}\n", request);
        } else if (strstr(line, "turn/start")) {
            if (strstr(line, "offline activity failure")) return 7;
            if (strstr(line, "offline full lifecycle")) usleep(400000);
            builder = strstr(line, "Propose file contents") != NULL;
            follow = strstr(line, "follow.txt") != NULL;
            printf("{\"id\":%d,\"result\":{\"turn\":{\"id\":\"turn\"}}}\n", request);
            printf("{\"method\":\"item/completed\",\"params\":{\"threadId\":\"%s\",\"item\":{\"type\":\"agentMessage\",\"text\":\"%s\"}}}\n", session,
                builder ? (follow ? "{\\\"files\\\":{\\\"follow.txt\\\":\\\"done\\\\n\\\"}}"
                                  : "{\\\"files\\\":{\\\"source.txt\\\":\\\"built\\\\n\\\"}}")
                        : "{\\\"verdict\\\":\\\"pass\\\"}");
            printf("{\"method\":\"turn/completed\",\"params\":{\"threadId\":\"%s\",\"turn\":{\"id\":\"turn\",\"status\":\"completed\"}}}\n", session);
        } else {
            printf("{\"id\":%d,\"result\":{}}\n", request);
        }
        fflush(stdout);
    }
    return 0;
}""")
    subprocess.run(
        [compiler, str(source), "-o", str(binaries / "codex")],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    settings = {
        role: {
            "provider": "codex",
            "model": "fixture",
            "effort": "high",
            "account": "fixture",
            "gateway_port": 17001,
            "estimated_cost": 0,
            "budget": 0,
            "executable_dirs": [str(binaries)],
        }
        for role in ("builder", "verifier")
    }
    return binaries, settings


@pytest.mark.slow
def test_actual_cli_daemon_lifecycle_with_offline_runner(isolated, offline_runner):
    import signal
    import time

    from test_web_api import request, running_server

    from autoloop_engine.daemon.entry import endpoint

    state, repo = isolated
    binaries, settings = offline_runner
    settings["assertions"] = [ASSERT]
    settings_path = state / "full-runner.json"
    settings_path.write_text(json.dumps(settings))
    settings_path.chmod(0o600)
    task = cli(state, "task", "add", "offline full lifecycle")
    plan = state / "offline-plan.json"
    payload = direct_plan("source.txt", "offline full lifecycle")
    payload["parent"]["acceptance"].extend(
        (
            {
                "id": "exact-file",
                "method": "inspect",
                "operator": "equals",
                "target": "source.txt",
                "expected": "built\n",
            },
            {
                "id": "compare-output",
                "method": "command",
                "operator": "contains",
                "argv": ASSERT,
                "expected": "built",
            },
        )
    )
    payload["acceptance_mappings"].extend(
        {"parent_criterion_id": item, "layer": "parent_integration"}
        for item in ("exact-file", "compare-output")
    )
    plan.write_text(json.dumps(payload))
    ledger = Ledger(state / "ledger.sqlite3")
    with running_server(ledger) as port:
        status, first, _ = request(port, "/api/activity")
        assert status == 200 and first["events"] == []
        watermark = first["next_after"]
    proc = subprocess.Popen(
        [
            sys.executable,
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--json",
            "start",
            "--config",
            str(settings_path),
            "--interval",
            "0.05",
        ],
        env={**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 25
        while not endpoint(state).exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        cli(state, "task", "plan", task["id"], str(plan), "--expected-version", "1")
        ledger = Ledger(state / "ledger.sqlite3")
        while (actual := ledger.get_task(task["id"]).state) not in (
            TaskState.DONE,
            TaskState.BLOCKED,
        ):
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        receipts = [
            json.loads(path.read_text())
            for path in (state / "runs").glob("*/receipt.json")
        ]
        assert actual == TaskState.DONE, receipts
        assert len(receipts) == 2 and all(receipt["succeeded"] for receipt in receipts)
        assert (
            len({receipt["summary"]["startup"]["session_id"] for receipt in receipts})
            == 2
        )
        assert _git(repo, "show", "autoloop/integration:source.txt").stdout == "built\n"
        assert _git(repo, "show", "main:source.txt").stdout == "original\n"
        while list((state / "worktrees").iterdir()):
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        failing_title = "offline activity failure"
        failing = cli(state, "task", "add", failing_title)
        human = ledger.create_task("needs-confirmation", PROJECT, "确认下一步")
        for status in (TaskState.READY, TaskState.IN_PROGRESS):
            human = ledger.transition_task(
                human.id, status, expected_version=human.version
            )
        with ledger._write() as db:
            db.execute(
                "UPDATE tasks SET priority = 1 WHERE id IN (?, ?)",
                (human.id, failing["id"]),
            )
        waiting_task = DecisionInbox(ledger).open(
            "offline-confirm",
            GateType.DECISION,
            ApprovalScope(
                "local-fixture",
                PROJECT,
                human.id,
                1,
                ActionKind.APPROVE_DECISION,
                "local",
                None,
                {},
            ),
            expected_version=human.version,
            headline="确认下一步",
            reason="本机样本等待负责人决定",
            resume="确认后继续",
            business_context="选择是否继续本机验证",
            why_you_now="下一步需要负责人决定",
            options_and_default={"A": "继续验证", "B": "暂缓验证", "default": "B"},
        )
        plan.write_text(json.dumps(direct_plan("follow.txt", failing_title)))
        cli(state, "task", "plan", failing["id"], str(plan), "--expected-version", "1")
        while ledger.get_task(failing["id"]).state != TaskState.BLOCKED:
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        with running_server(ledger) as port:
            status, feed, _ = request(
                port, f"/api/activity?after={watermark}&limit=100"
            )
            assert status == 200
            events = feed["events"]
            assert len(events) == len({event["event_id"] for event in events})
            assert all(event["project_slug"] == PROJECT for event in events)
            completed = [
                event
                for event in events
                if event["task_title"] == "offline full lifecycle"
            ]
            assert {
                "claimed",
                "started",
                "running",
                "result",
                "review_pending",
                "merging",
                "merged",
                "completed",
            } <= {event["type"] for event in completed}
            assert {
                (event["task_title"], event["type"])
                for event in events
                if event["notify_eligible"]
            } == {(failing_title, "failed"), ("确认下一步", "waiting_human")}
            assert (
                request(port, f"/api/activity?after={watermark}&limit=100")[1] == feed
            )
            assert (
                request(port, f"/api/activity?after={feed['next_after']}")[1]["events"]
                == []
            )
            initial = request(port, "/api/activity")[1]["events"]
            assert {item["event_id"] for item in initial} == {
                item["event_id"] for item in events
            }
            assert all(not item["notify_eligible"] for item in initial)
            status, detail, _ = request(port, f"/api/tasks/{completed[0]['task_key']}")
            assert status == 200 and detail["task"]["status_label"] == "已完成"
            assert (
                detail["recent_events"]
                == [
                    item
                    for item in initial
                    if item["task_key"] == completed[0]["task_key"]
                ][:3]
            )
            overview = request(port, "/api/overview")[1]
            board = request(port, f"/api/projects/{PROJECT}/board")[1]
            by_column = {column["key"]: column["tasks"] for column in board["columns"]}
            assert by_column["done"] == [detail["task"]]
            assert overview["projects"][0]["done"] == len(by_column["done"]) == 1
            waiting = request(port, f"/api/tasks/{human.id}")[1]
            assert waiting["task"] in by_column["waiting_human"]
            assert (
                waiting["pending_decisions"] == request(port, "/api/inbox")[1]["items"]
            )
            assert (
                overview["summary"]["pending_decisions"]
                == len(waiting["pending_decisions"])
                == 1
            )
            assert set(events[0]) == {
                "event_id",
                "project_slug",
                "project_name",
                "task_key",
                "task_title",
                "type",
                "title",
                "summary",
                "occurred_at",
                "urgency",
                "notify_eligible",
            }
            assert all(
                receipt["summary"]["startup"]["session_id"] not in str(events)
                for receipt in receipts
            )
            (state / "console-readback.json").write_text(
                json.dumps(
                    {
                        "activity": feed,
                        "overview": overview,
                        "board": board,
                        "detail": detail,
                        "waiting": waiting,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            ledger.revise_task(
                human.id,
                expected_version=waiting_task.version,
                changed_by="synthetic",
                change_reason="修订本机样本",
                diff={},
            )
            updated_feed = request(port, f"/api/activity?after={watermark}&limit=100")[
                1
            ]
            [expired] = [
                event
                for event in updated_feed["events"]
                if event["task_key"] == human.id
            ]
            [original] = [event for event in events if event["task_key"] == human.id]
            assert expired == {**original, "notify_eligible": False}
            print(
                "HTTP activity counts:",
                {
                    kind: sum(item["type"] == kind for item in events)
                    for kind in sorted({item["type"] for item in events})
                },
            )
        proc.send_signal(signal.SIGINT)
        _, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0, stderr
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=10)


@pytest.mark.parametrize("parent_passes", [True, False])
def test_l2_plan_card_and_aggregate_review(
    isolated, offline_runner, monkeypatch, parent_passes
):
    import time

    state, repo = isolated
    binaries, settings = offline_runner
    monkeypatch.setenv("PATH", f"{binaries}:{os.environ['PATH']}")
    settings["assertions"] = [["/usr/bin/true"]]
    config = state / "split-runner.json"
    config.write_text(json.dumps(settings))
    config.chmod(0o600)
    ledger = Ledger(state / "ledger.sqlite3")
    parent = cli(state, "task", "add", "two-step aggregate")["id"]
    base = WorktreeManager(repo).verified_base()
    first = {
        "id": "source",
        "method": "inspect",
        "operator": "equals",
        "target": "source.txt",
        "expected": "built\n",
    }
    second = {**first, "id": "follow", "target": "follow.txt", "expected": "done\n"}
    payload = {
        "tier": "L2",
        "module_count": 2,
        "architecture_decision": True,
        "parent": {
            "key": "parent",
            "title": "aggregate",
            "write_scope": ["source.txt", "follow.txt"],
            "acceptance": [
                first,
                second if parent_passes else {**second, "expected": "wrong\n"},
            ],
        },
        "children": [
            {
                "key": "first",
                "title": "first stage",
                "write_scope": ["source.txt"],
                "acceptance": [first],
            },
            {
                "key": "second",
                "title": "second stage",
                "write_scope": ["follow.txt"],
                "acceptance": [second],
                "prerequisites": [{"task": "first"}],
            },
        ],
        "acceptance_mappings": [
            {"parent_criterion_id": "source", "layer": "subtask", "task": "first"},
            {"parent_criterion_id": "follow", "layer": "parent_integration"},
        ],
    }
    draft = state / "split-plan.json"
    draft.write_text(json.dumps(payload))
    opened = cli(state, "task", "plan", parent, str(draft), "--expected-version", "1")
    expected_plan = Plan.model_validate_json(draft.read_text()).model_dump(mode="json")
    exact_version = "spec:1#" + _digest(expected_plan, base)
    args = {
        "gate_id": opened["gate_id"],
        "action_kind": "approve_plan",
        "target_env": "local",
        "exact_version": exact_version,
        "idempotency_key": "reviewed-draft",
    }
    log = state / "split-mcp.log"

    async def read_card(approver):
        mcp = [
            "-m",
            "autoloop_engine.mcp_server",
            "--state",
            str(state),
            "--project",
            PROJECT,
        ]
        if approver:
            mcp.extend(("--approver", approver))
        with log.open("a") as err:
            async with stdio_client(
                StdioServerParameters(
                    command=sys.executable,
                    args=mcp,
                    env={"PYTHONPATH": str(CLI.parents[2])},
                ),
                errlog=err,
            ) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    response = await client.call_tool("decision_list", {})
                    assert not response.isError
                    assert PLAINTEXT not in str(response)
                    [card] = response.structuredContent["decisions"]
                    assert card["exact_version"] == exact_version
                    assert card["options"] == []
                    if approver != "local-fixture":
                        assert "plan_draft" not in card
                        assert (
                            await client.call_tool("decision_approve", args)
                        ).isError
                        return
                    assert card["plan_draft"] == {
                        "baseline_commit": base,
                        "plan": expected_plan,
                    }
                    denied = await client.call_tool(
                        "decision_approve", {**args, "idempotency_key": PLAINTEXT}
                    )
                    assert denied.isError and PLAINTEXT not in str(denied)
                    for edit in (
                        {"exact_version": "spec:1#" + "a" * 64},
                        {"target_env": "other"},
                    ):
                        assert (
                            await client.call_tool("decision_approve", {**args, **edit})
                        ).isError
                    accepted = await client.call_tool("decision_approve", args)
                    replay = await client.call_tool("decision_approve", args)
                    assert not accepted.isError and not replay.isError
                    assert replay.structuredContent == {
                        **accepted.structuredContent,
                        "replayed": True,
                    }

    assert "plan_draft" not in cli(state, "status")["decisions"][0]
    for approver in (None, "other-local-approver", "local-fixture"):
        asyncio.run(read_card(approver))
    assert PLAINTEXT not in log.read_text()
    assert not Commands(ledger, PROJECT).runs()
    with pytest.raises(ApprovalDenied, match="differs from the exact gate"):
        Commands(ledger, PROJECT).plan(
            parent,
            {**payload, "parent": {**payload["parent"], "title": "changed draft"}},
            expected_version=ledger.get_task(parent).version,
            approval_key=args["idempotency_key"],
        )
    applied = cli(
        state,
        "task",
        "plan",
        parent,
        str(draft),
        "--expected-version",
        str(ledger.get_task(parent).version),
        "--approval-key",
        args["idempotency_key"],
    )
    first_id, second_id = (applied["children"][key] for key in ("first", "second"))
    ledger.create_task("downstream", PROJECT, "downstream fixture")
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET state = 'Todo', archetype = 'implementation', "
            "acceptance_criteria_json = ? WHERE id = 'downstream'",
            (json.dumps([first]),),
        )
        db.execute(
            "INSERT INTO task_dependencies VALUES ('downstream', ?, 'hard_blocks')",
            (parent,),
        )

    def tick():
        cli(state, "start", "--config", str(config), "--once")

    deadline = time.monotonic() + 45
    while ledger.get_task(first_id).state != TaskState.DONE:
        assert time.monotonic() < deadline
        tick()
    assert ledger.get_task(second_id).state != TaskState.DONE
    assert ledger.get_task(parent).state == TaskState.IN_PROGRESS
    assert ledger.get_task("downstream").state == TaskState.TODO
    assert Commands(ledger, PROJECT).runs(parent) == []
    while not (runs := Commands(ledger, PROJECT).runs(parent)):
        assert time.monotonic() < deadline
        tick()
    [pending] = runs
    receipt = state / "runs" / pending["id"] / "receipt.json"
    while not receipt.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    # The worker is finished, but the next daemon startup owns settlement.
    assert ledger.get_task(parent).state == TaskState.IN_PROGRESS
    assert ledger.get_task("downstream").state == TaskState.TODO
    assert all(
        ledger.get_task(child).state == TaskState.DONE
        for child in (first_id, second_id)
    )
    expected_state = TaskState.DONE if parent_passes else TaskState.BLOCKED
    while ledger.get_task(parent).state != expected_state:
        assert time.monotonic() < deadline
        tick()
    final = WorktreeManager(repo).verified_base()
    for _ in range(3):
        tick()
    assert (
        ledger.get_task(first_id).state
        == ledger.get_task(second_id).state
        == TaskState.DONE
    )
    assert ledger.get_task(parent).state == expected_state
    assert ledger.get_task("downstream").state == (
        TaskState.READY if parent_passes else TaskState.TODO
    )
    assert _git(repo, "rev-parse", "main").stdout.strip() == base
    assert WorktreeManager(repo).verified_base() == final
    with closing(ledger._connect()) as db:
        [run] = db.execute("SELECT * FROM runs WHERE task_id = ?", (parent,)).fetchall()
        assert (
            run["role"],
            run["dispatch_state"],
            run["base_commit"],
            run["head_commit"],
        ) == (
            "verifier",
            "completed",
            final,
            final,
        )
        [evidence] = db.execute(
            "SELECT * FROM evidences WHERE task_id = ?", (parent,)
        ).fetchall()
        assert (
            evidence["kind"],
            evidence["run_id"],
            evidence["commit_sha"],
            evidence["passed"],
        ) == (
            "parent_verification",
            run["id"],
            final,
            int(parent_passes),
        )
        assert dict(
            db.execute(
                "SELECT parent_criterion_id, status FROM acceptance_mappings "
                "WHERE parent_task_id = ?",
                (parent,),
            )
        ) == {
            "source": "passed",
            "follow": "passed" if parent_passes else "failed",
        }
        sessions = db.execute(
            "SELECT DISTINCT json_extract(summary_json, '$.startup.session_id') "
            "FROM runs WHERE task_id IN (?, ?, ?)",
            (parent, first_id, second_id),
        ).fetchall()
        assert len(sessions) == 5 and all(session[0] for session in sessions)
        deliveries = db.execute(
            "SELECT count(*) FROM delivery_receipts WHERE task_id = ?",
            (parent,),
        ).fetchone()[0]
        assert deliveries <= int(parent_passes)
    if parent_passes:
        assert not Path(run["worktree_path"]).exists()


def test_cli_exact_plan_gate_and_readonly_drill_evolution(isolated):
    from autoloop_engine.bots.storage import BotStore
    from autoloop_engine.memory.service import FrictionKind, MemoryService

    state, repo = isolated
    task = cli(state, "task", "add", "L2 planning fixture")
    payload = direct_plan("source.txt", "separate synthetic modules")
    payload.update(tier="L2", architecture_decision=True, module_count=2)
    check = payload["parent"]["acceptance"]
    payload["children"] = [
        {
            "key": "first",
            "title": "first fixture",
            "acceptance": check,
            "write_scope": ["source.txt"],
        },
        {
            "key": "second",
            "title": "second fixture",
            "acceptance": check,
            "write_scope": ["follow.txt"],
            "prerequisites": [{"task": "first"}],
        },
    ]
    path = state / "l2-plan.json"
    path.write_text(json.dumps(payload))
    gate = cli(state, "task", "plan", task["id"], str(path), "--expected-version", "1")
    card = cli(state, "status")["decisions"][0]
    assert card["gate_id"] == gate["gate_id"] and card["gate_type"] == "plan"
    assert card["exact_version"].startswith("spec:1#")
    approval_arguments = (
        "task",
        "approve",
        card["gate_id"],
        "--action-kind",
        "approve_plan",
        "--target-env",
        "local",
        "--exact-version",
        card["exact_version"],
        "--idempotency-key",
        "exact-l2-reply",
    )
    approval = cli(state, *approval_arguments)
    assert cli(state, *approval_arguments) == {**approval, "replayed": True}
    ledger = Ledger(state / "ledger.sqlite3")
    current = ledger.get_task(task["id"])
    assert current.state == TaskState.WAITING_HUMAN
    wrong_plan = {**payload, "parent": {**payload["parent"], "title": "different plan"}}
    with pytest.raises(ValueError, match="differs"):
        Commands(ledger, PROJECT).plan(
            task["id"],
            wrong_plan,
            expected_version=current.version,
            approval_key="exact-l2-reply",
        )
    actual = cli(
        state,
        "task",
        "plan",
        task["id"],
        str(path),
        "--expected-version",
        str(current.version),
        "--approval-key",
        "exact-l2-reply",
    )
    assert set(actual["children"]) == {"first", "second"}
    assert cli(state, "status")["decisions"] == []
    base = WorktreeManager(repo).verified_base()
    drill = state / "drill.json"
    drill.write_text(
        json.dumps(
            {
                "kind": "onboarding",
                "cases": [
                    {
                        "id": "offline-drill",
                        "spec_version": 1,
                        "commit": base,
                        "steps": [{"action": "assert", "argv": ["/usr/bin/true"]}],
                    }
                ],
            }
        )
    )
    if sys.platform == "darwin":
        result = cli(state, "drill", str(drill))
        assert result["is_drill"] and result["passed"]
        assert Path(result["report_path"]).exists()
    service = MemoryService(
        ledger, BotStore(state / "bots"), "fixture", client_scope="synthetic"
    )
    source = service.record_signal(
        FrictionKind.HUMAN_CORRECTION, {"detail": "offline fixture"}, task_id=task["id"]
    )
    evolution = state / "evolution.json"
    evolution.write_text(
        json.dumps(
            {
                "signal_ids": [source],
                "change": {
                    "version": 1,
                    "op": "add",
                    "card_id": "cart-fixture-directory",
                },
            }
        )
    )
    proposal = cli(state, "evolve", "propose", str(evolution))
    observed = cli(state, "evolve", "show", proposal["id"])
    assert observed["proposal"]["id"] == proposal["id"]
    assert WorktreeManager(repo).verified_base() == base


def test_secure_local_socket_returns_scoped_reference_without_ledger_plaintext(
    isolated,
):
    import signal
    import socket
    import stat
    import time

    from autoloop_engine.daemon.entry import endpoint

    state, repo = isolated
    settings = {
        role: {
            "provider": "codex",
            "model": "fixture",
            "effort": "high",
            "account": "fixture",
            "gateway_port": 17001,
        }
        for role in ("builder", "verifier")
    }
    settings["assertions"] = [ASSERT]
    setting_file = state / "secure-runner.json"
    setting_file.write_text(json.dumps(settings))
    setting_file.chmod(0o600)
    proc = subprocess.Popen(
        [
            sys.executable,
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--json",
            "start",
            "--config",
            str(setting_file),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    def submit(address, gate_id, raw):
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(5)
            conn.connect(str(address))
            conn.sendall(
                (json.dumps({"gate_id": gate_id, "length": len(raw)}) + "\n").encode()
                + raw
            )
            with conn.makefile("rb") as stream:
                return json.loads(stream.readline())

    try:
        address = endpoint(state)
        deadline = time.monotonic() + 10
        while not address.exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.05)
        ledger = Ledger(state / "ledger.sqlite3")
        fake = PLAINTEXT.encode()
        assert submit(address, "missing", fake) == {"error": "secure input rejected"}
        task = ledger.create_task(
            "credential-fixture", PROJECT, "offline secure-input fixture"
        )
        ledger.transition_task(task.id, TaskState.READY, expected_version=1)
        ledger.transition_task(task.id, TaskState.IN_PROGRESS, expected_version=2)
        with ledger._write() as db:
            db.execute(
                """
                INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                    dispatch_state, worktree_path, requested_provider, requested_model, requested_effort)
                VALUES ('offline-run', ?, 1, 1, 'builder', 'local', 'running', ?, 'codex', 'fixture', 'high')
            """,
                (task.id, str(repo)),
            )
        scope = ApprovalScope(
            "fixture",
            PROJECT,
            task.id,
            1,
            ActionKind.PROVIDE_CREDENTIAL,
            "local",
            None,
            {"step_id": "offline-step", "run_id": "offline-run", "account": "fixture"},
        )
        DecisionInbox(ledger).open(
            "fixture-credential-gate",
            GateType.CREDENTIAL,
            scope,
            expected_version=3,
            headline="在本机录入夹具值",
            reason="离线检查",
            resume="生成短期引用",
        )
        response = submit(address, "fixture-credential-gate", fake)
        ref = state / "vault" / response["secret_ref"]
        assert stat.S_IMODE(ref.stat().st_mode) == 0o600
        assert ref.read_bytes() and fake not in ref.read_bytes()
        assert fake not in (state / "ledger.sqlite3").read_bytes()
        wal = state / "ledger.sqlite3-wal"
        assert not wal.exists() or fake not in wal.read_bytes()
        assert (
            b"secret_ref" in json.dumps(response).encode()
            and fake not in json.dumps(response).encode()
        )
        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=10)
        assert proc.returncode == 0 and fake not in stdout + stderr
        assert not ref.exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=10)


@pytest.fixture
def local_outbox_settings():
    return {
        role: {"provider": "codex", "model": "fixture", "effort": "high"}
        for role in ("builder", "verifier")
    }


@pytest.mark.parametrize("after_write", [False, True], ids=["before-write", "lost-receipt"])
@pytest.mark.parametrize("restart", [False, True], ids=["live-tick", "restart"])
def test_local_outbox_unknown_recovery(
    isolated, monkeypatch, local_outbox_settings, after_write, restart
):
    state, _ = isolated
    now = datetime(2026, 12, 3, 2, 10, tzinfo=UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    for name in ("first", "second"):
        gate(ledger, name)
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET policy_override_json = ?",
            (json.dumps({"inbox": {"business_topics": ["same topic"]}}),),
        )
    writes = []

    def receipts():
        with closing(ledger._connect()) as db:
            return [tuple(row) for row in db.execute(
                """SELECT task_id, idempotency_key, status, external_ref, pending_local_json
                   FROM delivery_receipts ORDER BY rowid"""
            )]

    def interrupted_write(path, card, **kwargs):
        writes.append(path)
        if len(writes) == 1:
            anchor, peer = receipts()
            assert [anchor[2], peer[2]] == ["unknown", "unknown"]
            assert anchor[1] == card["delivery_id"] and json.loads(anchor[4]) == card
            assert peer[4] is None
            assert [member["task_id"] for member in card["members"]] == ["first", "second"]
            if after_write:
                write_record(path, card, **kwargs)
            raise OSError("fixture interruption")
        write_record(path, card, **kwargs)

    def loop(daemon, *_args):
        nonlocal now, pending, original_inode
        daemon.tick()
        pending = receipts()
        [path] = writes
        assert path.exists() == after_write
        original_inode = path.stat().st_ino if after_write else None
        # Current card text and grouping can change while the exact delivery is pending.
        with ledger._write() as db:
            db.execute("UPDATE tasks SET title = 'changed', policy_override_json = '{}'")
        now += timedelta(minutes=30)
        if not restart:
            active = daemon.daemons[PROJECT][1]
            daemon.tick()
            assert daemon.daemons[PROJECT][1] is active
            now += timedelta(minutes=30)
            daemon.tick()

    pending, original_inode = None, None
    write_record = entry.write_record
    monkeypatch.setattr(entry, "write_record", interrupted_write)
    monkeypatch.setattr(entry, "_loop", loop)
    entry.run_daemon(ledger, PROJECT, local_outbox_settings, state)
    if restart:
        reopened = Ledger(ledger.path, clock=lambda: now)
        entry.run_daemon(reopened, PROJECT, local_outbox_settings, state, once=True)
        now += timedelta(minutes=30)
        entry.run_daemon(reopened, PROJECT, local_outbox_settings, state, once=True)

    path = writes[0]
    assert writes == ([path] if after_write else [path, path])
    assert list(path.parent.iterdir()) == [path]
    assert path.read_text(encoding="utf-8") == pending[0][4]
    if after_write:
        assert path.stat().st_ino == original_inode
    ref = "local:" + pending[0][1]
    assert receipts() == [
        (task_id, key, "delivered", ref, None) for task_id, key, *_ in pending
    ]


def test_local_outbox_unknown_recovery_preserves_legacy_and_ambiguous(
    isolated, local_outbox_settings
):
    state, _ = isolated
    now = datetime(2026, 12, 3, 2, 10, tzinfo=UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    inbox = DecisionInbox(ledger)
    outbox = entry.private(state / "outbox")
    for name in ("legacy-absent", "legacy-present", "ambiguous", "other-channel"):
        gate(ledger, name)
    sent = []
    assert inbox.deliver(PROJECT, "local", lambda cards: sent.extend(cards) or {}) == []
    cards = {card["task_id"]: card for card in sent}
    legacy = cards["legacy-present"]
    entry.write_record(outbox / f"{legacy['delivery_id']}.json", legacy)
    with ledger._write() as db:
        db.execute("ALTER TABLE delivery_receipts DROP COLUMN pending_local_json")
    ledger = Ledger(ledger.path, clock=lambda: now)
    with ledger._write() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 7
        assert not db.execute(
            "SELECT 1 FROM delivery_receipts WHERE pending_local_json IS NOT NULL"
        ).fetchone()
        ambiguous = cards["ambiguous"]
        db.execute(
            "UPDATE delivery_receipts SET pending_local_json = ? WHERE task_id = 'ambiguous'",
            (inbox.scanner.json_bytes(ambiguous).decode(),),
        )
        db.execute("UPDATE delivery_receipts SET channel = 'fixture' WHERE task_id = 'other-channel'")
    path = outbox / f"{ambiguous['delivery_id']}.json"
    path.mkdir()  # Unreadable as a record.
    entry.run_daemon(ledger, PROJECT, local_outbox_settings, state, once=True)
    assert path.is_dir()
    path.rmdir()
    entry.write_record(path, {**ambiguous, "action": "different content"})
    conflict = path.read_bytes()
    entry.run_daemon(ledger, PROJECT, local_outbox_settings, state, once=True)
    assert path.read_bytes() == conflict
    assert len(list(outbox.iterdir())) == 2
    with closing(ledger._connect()) as db:
        assert dict(db.execute("SELECT task_id, status FROM delivery_receipts")) == {
            "legacy-absent": "unknown",
            "legacy-present": "delivered",
            "ambiguous": "unknown",
            "other-channel": "unknown",
        }


def test_inbox_half_hour_batches_and_daily_audit(isolated):
    from autoloop_engine.daemon.entry import _audit

    state, _ = isolated
    now = datetime(2026, 12, 3, 2, 10, tzinfo=UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    inbox = DecisionInbox(ledger)
    outbox = state / "outbox"
    outbox.mkdir()
    gate(ledger, "early")
    send = lambda cards: {card["delivery_id"]: "receipt" for card in cards}  # noqa: E731
    assert len(inbox.deliver(PROJECT, "fixture", send, half_hour_batches=True)) == 1
    gate(ledger, "later")
    assert not inbox.deliver(PROJECT, "fixture", send, half_hour_batches=True)
    now += timedelta(minutes=20)
    assert len(inbox.deliver(PROJECT, "fixture", send, half_hour_batches=True)) == 1
    now = now.replace(hour=14, minute=0)
    _audit(ledger, PROJECT, state)
    _audit(ledger, PROJECT, state)
    assert list(outbox.iterdir()) == []
    with ledger._write() as db:
        db.execute("""
            INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                    dispatch_state, requested_provider, requested_model, requested_effort)
                VALUES ('audit-fixture', 'early', 1, 1, 'builder', 'local',
                        'frozen_unreconciled', 'codex', 'fixture', 'high')
        """)
    now += timedelta(days=1)
    _audit(ledger, PROJECT, state)
    _audit(ledger, PROJECT, state)
    files = list(outbox.iterdir())
    assert (
        len(files) == 1
        and json.loads(files[0].read_text())["findings"][0]["severity"] == "P1"
    )
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM audit_reports").fetchone()[0] == 2


def test_rate_limited_builder_retries_same_task_once(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    task = cli(state, "task", "add", "recover a throttled builder")
    plan = state / "rate-limit-plan.json"
    plan.write_text(json.dumps(direct_plan("source.txt", "recover a throttled builder")))
    cli(state, "task", "plan", task["id"], str(plan), "--expected-version", "1")
    host = SyntheticHost(repo, state)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state)
    daemon.tick()
    first, = host.launches

    def throttle(run):
        execution = host.records[run.run_id].execution
        host.records[run.run_id] = Observation(
            HostState.FINISHED, execution,
            Completion(False, {
                "run_id": run.run_id, "epoch": run.epoch,
                "route_status": "rate_limited", "provider_rate_limit": True,
            }),
        )

    throttle(first)
    daemon.tick()
    assert len(host.launches) == 2
    retry = host.launches[-1]
    assert retry.task_id == first.task_id and retry.spec_version == first.spec_version
    assert retry.epoch > first.epoch
    throttle(retry)
    daemon.tick()
    daemon.tick()
    assert len(host.launches) == 2


def test_ready_queue_uses_original_submit_time_for_native_intake(isolated):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    # The earlier request confirms later and must keep its place in the queue.
    first_to_confirm = cli(state, "task", "add", "submitted later")
    first_to_submit = cli(state, "task", "add", "submitted earlier")
    for item, submitted in (
        (first_to_confirm, "2026-12-03T00:02:00+00:00"),
        (first_to_submit, "2026-12-03T00:01:00+00:00"),
    ):
        plan = state / f"{item['id']}.json"
        plan.write_text(json.dumps(direct_plan("source.txt", item["id"])))
        cli(state, "task", "plan", item["id"], str(plan), "--expected-version", "1")
        with ledger._write() as db:
            db.execute(
                "UPDATE tasks SET source_type = 'panel_intake', description = ? WHERE id = ?",
                (json.dumps({"first_submitted_at": submitted}), item["id"]),
            )
    host = SyntheticHost(repo, state)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state)
    daemon.tick()
    claimed, = host.launches
    assert claimed.task_id == first_to_submit["id"]
    from autoloop_engine.web_api.viewmodels import ViewModels, public_key

    waiting = ViewModels(ledger).task_detail(public_key(first_to_confirm["id"]))
    assert waiting["waiting_reason"] == "等待可用执行名额"


def test_project_start_selects_eligible_work_and_single_start_preserves_scope(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    cards = create_cards(
        views, PROJECT,
        {"cards": [
            {"key": "first", "title": "更新基线", "description": "source.txt 写入 built"},
            {"key": "blocked", "title": "更新后续", "description": "follow.txt 写入 done", "after": ["first"]},
            {"key": "manual", "title": "核对样例", "description": "follow.txt 写入 sample"},
        ]}, "local-fixture"
    )["cards"]
    ids = [card["task_key"] for card in cards]
    config = state / "native-runner.json"
    config.write_text(json.dumps({
        "builder": {"provider": "codex", "model": "fixture", "effort": "high"},
        "builders": {"precise": {"provider": "codex", "model": "fixture-selected", "effort": "medium"}},
    }))
    config.chmod(0o600)
    selected = RoleProfile(WorkerRole.BUILDER, "codex", "fixture-selected", "medium")
    host = SyntheticHost(repo, state)
    host.builders = lambda: (PROFILE, selected)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state,
                    local_assertions=lambda checks: (ASSERT,))
    payload = {"agent": "precise", "key": "single", "task": ids[2]}
    single = request_start(views, PROJECT, payload, "local-fixture", config)
    assert request_start(views, PROJECT, payload, "local-fixture", config) == single
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM activity_events WHERE kind='queued'").fetchone()[0] == 1
    assert [card["task_key"] for card in single["cards"]] == [ids[2]]
    daemon.tick()
    assert len(host.launches) == 1 and host.launches[0].requested == selected
    detail = views.task_detail(ids[2])
    assert detail["execution"]["run_id"]
    assert detail["state"] == "InProgress"
    assert views.task_detail(ids[0])["state"] == "Backlog"
    assert "execution" not in views.task_detail(ids[0])

    batch = request_start(views, PROJECT, {"agent":"precise","key":"batch"}, "local-fixture", config)
    assert [card["task_key"] for card in batch["cards"]] == ids[:2]
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=2 WHERE id=?", (PROJECT,))
        db.execute("UPDATE tasks SET priority=1 WHERE id=?", (host.launches[0].task_id,))
        db.execute("UPDATE tasks SET priority=1 WHERE title='更新后续'")
    daemon.tick()
    assert len(host.launches) == 2 and host.launches[1].requested == selected
    assert views.task_detail(ids[0])["state"] == "InProgress"
    assert views.task_detail(ids[1])["execution"]["status"] == "queued"


def test_registered_regression_runs_without_a_diff_and_soft_pause_drains(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import control_queue, preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.daemon.local import LocalHost

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (
            json.dumps({"panel_checks":[{"paths":["source.txt"],"argv":["/usr/bin/grep","-Fx","original","source.txt"]}],
                        "verification_environment":"fixture-v1"}), PROJECT))
    views = ViewModels(ledger)
    records = create_cards(views, PROJECT, {"cards":[
        {"key":"one","title":"复跑登记测试","mode":"regression"},
        {"key":"two","title":"复用同树回执","mode":"regression","after":["one"]},
    ]}, "local-fixture")["cards"]
    task,dependent = [card["task_key"] for card in records]
    config = state / "native-runner.json"
    config.write_text(json.dumps({"builder":{"provider":"codex","model":"fixture","effort":"high"}}))
    config.chmod(0o600)
    request_start(views, PROJECT, {"agent":"local-checks","key":"regression"}, "local-fixture",config)
    host = LocalHost(state, ledger, {"assertion_executable_dirs":["/usr/bin"],"assertions":[]}, PROJECT)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, ()), state)
    control_queue(views, PROJECT, {"action":"pause"}, "local-fixture")
    assert preflight(views, PROJECT, config)["paused"]
    daemon.tick()
    assert views.task_detail(task)["state"] == "Backlog"
    control_queue(views, PROJECT, {"action":"resume"}, "local-fixture")
    daemon.tick()
    control_queue(views, PROJECT, {"action":"pause"}, "local-fixture")
    for child in host.children:
        assert child.wait(timeout=15) == 0
    daemon.tick()
    assert views.task_detail(task)["state"] == "Done"
    assert views.task_detail(dependent)["state"] == "Backlog"
    control_queue(views, PROJECT, {"action":"resume"}, "local-fixture")
    daemon.tick()
    for child in host.children:
        assert child.wait(timeout=15) == 0
    daemon.tick()
    assert views.task_detail(dependent)["state"] == "Done"
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM verification_receipts").fetchone()[0] == 1
        summaries = [json.loads(row[0]) for row in db.execute("SELECT summary_json FROM runs ORDER BY rowid")]
    assert summaries[1]["reused_receipt"] == summaries[0]["verification_receipt"]


def test_registered_regression_stop_terminates_current_check(isolated):
    from autoloop_engine.daemon.local import LocalHost
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.steering import LiveRuns
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        policy = {"panel_checks": [{"paths": ["source.txt"], "argv": ["/bin/sleep", "15"]}]}
        db.execute("UPDATE projects SET policy_json=? WHERE id=?", (json.dumps(policy), PROJECT))
    views = ViewModels(ledger)
    card = create_cards(views, PROJECT, {"cards": [
        {"key": "stop", "title": "停止指定回归", "mode": "regression"},
    ]}, "local-fixture")["cards"][0]
    task_key = card["task_key"]
    config = state / "native-runner.json"
    config.write_text(json.dumps({"builder": {"provider": "codex", "model": "fixture", "effort": "high"}}))
    config.chmod(0o600)
    request_start(views, PROJECT, {"agent": "local-checks", "key": "stop-regression"}, "local-fixture", config)
    host = LocalHost(state, ledger, {"assertion_executable_dirs": ["/bin"], "assertions": []}, PROJECT)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, ()), state)
    daemon.tick()
    live = LiveRuns(ledger, state, "local-fixture")
    run, = live.list()
    assert run["task"] == task_key and not run["can_steer"]
    assert live.stop_task(views, PROJECT, task_key, "a" * 32) == {"accepted": True}
    assert host.children[0].wait(timeout=5) == 1
    daemon.tick()
    assert views.task_detail(task_key)["execution"]["issue"] == "执行已停止，运行记录及现有工作树已保留"


def test_workspace_preflight_and_automatic_start_allow_unlisted_new_files(isolated):
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import preflight, request_start
    from autoloop_engine.web_api.viewmodels import ViewModels

    state, _ = isolated
    views = ViewModels(Ledger(state / "ledger.sqlite3"))
    card, = create_cards(views, PROJECT, {"cards": [{
        "key": "new-output", "title": "生成摘要", "description": "创建尚不存在的 report.md",
    }]}, "local-fixture")["cards"]
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True}))
    config.chmod(0o600)
    assert views.task_detail(card["task_key"])["delivery"]["reworks"] == 0
    rows = preflight(views, PROJECT, config)["cards"]
    assert next(r for r in rows if r["task_key"] == card["task_key"])["issue"] is None
    started = request_start(views, PROJECT, {"agent": "auto", "key": "first", "task": card["task_key"]},
                            "local-fixture", config)
    assert started["cards"][0]["agent"]["provider"] == "workspace"


def test_workspace_upgrade_preserves_existing_authorizations_and_running_tasks(isolated):
    from autoloop_engine.daemon.queued_starts import migrate_authorized_queue
    from autoloop_engine.web_api.backlog import create_cards
    from autoloop_engine.web_api.starts import request_start
    from autoloop_engine.web_api.viewmodels import ViewModels
    from autoloop_engine.web_api.workspace_runs import poll

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    views = ViewModels(ledger)
    cards = create_cards(views, PROJECT, {"cards": [
        {"key": "running", "title": "更新基线", "description": "source.txt 写入 built"},
        {"key": "waiting", "title": "等前置", "description": "follow.txt 写入 done", "after": ["running"]},
        {"key": "waiting2", "title": "等前置二", "description": "follow.txt 写入 example", "after": ["waiting"]},
    ]}, "local-fixture")["cards"]
    config = state / "native-runner.json"
    config.write_text(json.dumps({"builder": {"provider": "codex", "model": "fixture", "effort": "high"}}))
    config.chmod(0o600)
    request_start(views, PROJECT, {"agent": "default", "key": "previous-project"}, "local-fixture", config)
    create_cards(views, PROJECT, {"cards": [{"key":"manual","title":"未授权的卡"}]}, "local-fixture")
    host = SyntheticHost(repo, state)
    daemon = Daemon(ledger, PROJECT, host, Schedule(PROFILE, REVIEW, (ASSERT,)), state,
                    local_assertions=lambda checks: (ASSERT,))
    daemon.tick()
    assert len(host.launches) == 1
    task_ids = [card["task_key"] for card in cards]
    with closing(ledger._connect()) as db:
        before = {row["id"]: json.loads(row["policy_override_json"])["start_request"]
                  for row in db.execute("SELECT * FROM tasks WHERE json_type(policy_override_json,'$.start_request')='object'")}
    assert migrate_authorized_queue(ledger, PROJECT, {}) == []
    host.settings = {"workspace_sessions": True}
    daemon.tick()
    assert len(host.launches) == 1
    with closing(ledger._connect()) as db:
        migrated = {row["id"]: json.loads(row["policy_override_json"])
                    for row in db.execute("SELECT * FROM tasks WHERE json_type(policy_override_json,'$.workspace_run')='object'")}
    assert set(migrated) == set(task_ids[1:])
    for task_id, policy in migrated.items():
        assert policy["start_request"] == before[task_id]
        assert policy["workspace_run"]["key"] == "previous-project"
        assert policy["workspace_run"]["profile"] == before[task_id]["profile"]
    assert poll(ledger) == {"jobs": []}
    assert migrate_authorized_queue(ledger, PROJECT, host.settings) == []

import json
import os
import signal
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep

import pytest
from test_daemon_mcp import PROFILE as BUILDER_PROFILE
from test_daemon_mcp import REVIEW
from test_panel_intake import _git
from test_panel_intake import loopback as loopback
from test_panel_intake import service as service
from test_plan_card_confirmation import ACTIVATION, PROFILE, read_receipt, step, submit

from autoloop_engine.daemon.entry import endpoint
from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import public_key

PROJECT = "/api/projects/engine"


def _configure(ledger, seats):
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=?,policy_json=?",
                   (seats, json.dumps({"auto_pickup": ACTIVATION})))

    def restart():
        return Daemon(ledger, "project", {"workspace_sessions": True},
                      Schedule(BUILDER_PROFILE, REVIEW, ()), ledger.path.parent)

    return restart


def _steps(overlap=False):
    a = step("a", "提供订单状态", "订单状态字段", "srv/feed.py")
    b = step("b", "显示订单回执", "回执展示订单状态", "srv/report.py", after=[{
        "step_id": "a", "input": "delivery", "reason": "回执读取订单状态字段", "consumes": "订单状态字段",
    }])
    c = step("c", "维护帮助入口", "帮助入口说明", "srv/feed.py" if overlap else "web/overview.ts")
    for item in (a, b, c):
        item["checks"] = [{"id": item["id"], "method": "inspect", "target": item["paths"][0],
                           "operator": "contains", "expected": "SHELL-READY"}]
    return a, b, c


def _ids(ledger, receipt):
    keys = {member["task_key"]: member["step_id"] for member in receipt["members"]}
    with closing(ledger._connect()) as db:
        return {keys[public_key(row[0])]: row[0] for row in db.execute("SELECT id FROM tasks")
                if public_key(row[0]) in keys}


def _advance(daemon):
    # A Ready task and an unblocked Todo are handled in separate passes.
    daemon.tick()
    daemon.tick()


def _report(ledger, job, status, **data):
    binding = {field: job[field] for field in ("task", "thread", "attempt", "fencing_epoch")}
    return workspace_runs.report(ledger, {**binding, "run": "host-" + job["task"], "status": status, **data})


def _deliver(ledger, job, repo, tree, path):
    _git(repo, "worktree", "add", "--detach", str(tree), job["base"])
    (tree / path).write_text("SHELL-READY\n")
    assert _report(ledger, job, "review", delivery={"worktree": str(tree)})["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, job["task"], job["thread"])
    assert _report(ledger, job, "review")["status"] == "done"


@pytest.mark.parametrize(("seats", "overlap", "reason"),
                         [(2, False, None), (1, False, "project_slots"), (2, True, "scope_overlap")])
def test_confirmed_dispatch_respects_dependencies_slots_and_scope(
    loopback, service, tmp_path, monkeypatch, seats, overlap, reason,
):
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *_: None)
    ledger = service.ledger
    restart = _configure(ledger, seats)
    a, b, c = _steps(overlap)
    submit(loopback, [a, b, c], acceptance="包含：SHELL-READY")
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    with ledger._write() as db:
        db.executemany("UPDATE tasks SET priority=? WHERE id=?",
                       [(1, ids["b"]), (2, ids["a"]), (4, ids["c"])])
    _advance(restart())
    jobs = workspace_runs.poll(ledger)["jobs"]
    assert [job["task"] for job in jobs] == ([ids["a"]] if reason else [ids["a"], ids["c"]])
    assert all(job["profile"] == PROFILE for job in jobs)
    first = jobs[0]
    if reason:
        with closing(ledger._connect()) as db:
            status = db.execute("SELECT state,policy_override_json FROM tasks WHERE id=?", (ids["c"],)).fetchone()
        assert status["state"] == "Ready"
        assert json.loads(status["policy_override_json"])["workspace_run"]["queue_wait"] == reason
        if reason == "project_slots":
            c_key = next(m["task_key"] for m in receipt["members"] if m["step_id"] == "c")
            assert "等待项目执行名额" in json.dumps(loopback("/api/tasks/" + c_key)[1], ensure_ascii=False)

    assert _report(ledger, first, "running", actual_profile=PROFILE,
                   actual_profile_source="provider_turn")["status"] == "running"
    _advance(restart())
    repeated = workspace_runs.poll(ledger)["jobs"]
    assert [job["attempt"] for job in repeated] == [job["attempt"] for job in jobs]
    with closing(ledger._connect()) as db:
        row, = db.execute("SELECT * FROM runs WHERE task_id=?", (ids["a"],)).fetchall()
        assert row["observation_status"] == "verified"
        assert {field: row[f"observed_{field}"] for field in PROFILE} == PROFILE
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["b"],)).fetchone()[0] == 0
    repo = tmp_path / "repo"
    _deliver(ledger, first, repo, tmp_path / "a", a["paths"][0])
    _advance(restart())
    following = workspace_runs.poll(ledger)["jobs"]
    assert ids["b"] in {job["task"] for job in following}
    b_job = next(job for job in following if job["task"] == ids["b"])
    assert b_job["base"] != first["base"]
    assert b_job["profile"] == PROFILE
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["b"],)).fetchone()[0] == 1


@pytest.mark.parametrize("input_kind", ["delivery", "behavior"])
def test_external_wait_receipt_wakes_plan_and_is_bound_to_spec(
    loopback, service, tmp_path, monkeypatch, input_kind,
):
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *_: None)
    ledger = service.ledger
    restart = _configure(ledger, 1)
    _, b, c = _steps()
    decision = step("decision", "确认订单日期口径", "财务签认的订单日期",
                    lane="external_wait", intent="artifact")
    b["after"][0].update(step_id="decision", input=input_kind, consumes="订单日期口径")
    b["after"][0]["reason"] = "回执采用财务签认口径"
    submit(loopback, [b, decision, c], acceptance="包含：SHELL-READY")
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    daemon = restart()
    _advance(daemon)
    job, = workspace_runs.poll(ledger)["jobs"]
    assert job["task"] == ids["c"]
    _deliver(ledger, job, tmp_path / "repo", tmp_path / "c", c["paths"][0])
    _advance(daemon)
    assert workspace_runs.poll(ledger)["jobs"] == []

    member = next(item for item in receipt["members"] if item["step_id"] == "decision")
    endpoint = f"{PROJECT}/tasks/{member['task_key']}/complete-external-wait"
    body = {"receipt": "财务确认按订单创建日统计。"}
    fifo = tmp_path / "wake"
    os.mkfifo(fifo, 0o600)
    wake_reader = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    try:
        accepted = loopback(endpoint, body)
        assert accepted[0] == 200 and accepted[1]["state"] == "Done", accepted
        assert os.read(wake_reader, 4096) == b"+"
        assert loopback(endpoint, body) == accepted
    finally:
        os.close(wake_reader)
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM audit_reports WHERE json_extract(report_json,'$.task_id')=?",
                          (ids["decision"],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["decision"],)).fetchone()[0] == 0

    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=spec_version+1 WHERE id=?", (ids["decision"],))
    _advance(restart())
    assert workspace_runs.poll(ledger)["jobs"] == []
    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=spec_version-1 WHERE id=?", (ids["decision"],))
    _advance(restart())
    if input_kind == "behavior":
        assert workspace_runs.poll(ledger)["jobs"] == []
        with ledger._write() as db:
            db.execute("""INSERT INTO evidences(id,task_id,spec_version,kind,commit_sha,passed,summary)
                          SELECT 'business-check',id,spec_version,'independent_review',?,1,'{"business_checks":true}'
                          FROM tasks WHERE id=?""", (job["base"], ids["decision"]))
        _advance(restart())
    downstream, = workspace_runs.poll(ledger)["jobs"]
    assert downstream["task"] == ids["b"]
    assert downstream["profile"] == PROFILE
    inputs = json.loads(next(line.split("：", 1)[1] for line in downstream["request"].splitlines()
                             if line.startswith("已交付的前置产物：")))
    assert inputs[0]["result"] == body["receipt"]
    _advance(restart())
    assert workspace_runs.poll(ledger)["jobs"] == [downstream]
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["b"],)).fetchone()[0] == 1


def test_live_human_wait_releases_seat_only_after_stop_ack(loopback, service, tmp_path):
    ledger = service.ledger
    restart = _configure(ledger, 1)
    a, b, c = _steps()
    submit(loopback, [a, b, c], acceptance="包含：SHELL-READY")
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    _advance(restart())
    job, = workspace_runs.poll(ledger)["jobs"]
    assert job["task"] == ids["a"]
    tree = tmp_path / "parked-a"
    _git(tmp_path / "repo", "worktree", "add", "--detach", str(tree), job["base"])
    candidate = tree / a["paths"][0]
    candidate.write_text("等待财务确认前已保留的修改")
    assert _report(ledger, job, "waiting", worktree=str(tree))["status"] == "waiting"

    key = public_key(ids["a"])
    endpoint = f"{PROJECT}/tasks/{key}"
    graph = f"{PROJECT}/graph"

    def park():
        status, current = loopback(graph)
        assert status == 200, current
        return loopback(graph + "/apply-proposal", {
            "key": "park-a", "revision": current["revision"],
            "actions": [{"op": "set_lane", "task": key, "lane": "external_wait", "reason": "等待财务签认"}],
        })

    assert park()[0] == 409
    assert loopback(endpoint + "/stop", {"key": "stop-a"})[1]["status"] == "stopping"
    _advance(restart())
    assert [current["task"] for current in workspace_runs.poll(ledger)["jobs"]] == [ids["a"]]
    assert park()[0] == 409
    assert _report(ledger, job, "stopped", worktree=str(tree))["status"] == "stopped"
    status, parked = park()
    assert status == 200 and parked["applied"][0]["state"] == "Blocked", parked

    _advance(restart())
    next_job, = workspace_runs.poll(ledger)["jobs"]
    assert next_job["task"] == ids["c"]
    assert candidate.read_text() == "等待财务确认前已保留的修改"
    with closing(ledger._connect()) as db:
        policy = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (ids["a"],)).fetchone()[0])
        assert "workspace_run" not in policy
        assert policy["execution_history"][-1]["run"] == "host-" + ids["a"]
        assert policy["execution_history"][-1]["check_worktree"] == str(tree)
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["b"],)).fetchone()[0] == 0


def test_daemon_loop_advances_confirmed_plan_on_committed_receipts(loopback, service, tmp_path):
    ledger = service.ledger
    _configure(ledger, 2)
    a, b, c = _steps()
    decision = step("decision", "确认订单日期口径", "财务签认的订单日期",
                    lane="external_wait", intent="artifact")
    b["after"].append({"step_id": "decision", "input": "delivery", "reason": "采用签认口径",
                       "consumes": "订单日期口径"})
    submit(loopback, [a, b, c, decision], acceptance="包含：SHELL-READY")
    settings = {"workspace_sessions": True, "builder": PROFILE,
                "verifier": {field: getattr(REVIEW, field) for field in PROFILE}}
    daemon_script = """
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, sys.argv[4])
from autoloop_engine.daemon.entry import run_daemon
from autoloop_engine.db.ledger import Ledger

path = Path(sys.argv[1])
clock = datetime.fromisoformat(sys.argv[2])
run_daemon(Ledger(path, clock=lambda: clock), "project", json.loads(sys.argv[3]), path.parent, interval=60)
"""
    with subprocess.Popen(
        [sys.executable, "-c", daemon_script, str(ledger.path), ledger._clock().isoformat(), json.dumps(settings),
         str(Path(__file__).resolve().parents[1] / "src")],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        def wait_for(read, ready):
            deadline = monotonic() + 15
            while monotonic() < deadline and process.poll() is None:
                value = read()
                if ready(value):
                    return value
                sleep(0.05)
            if process.poll() is not None:
                pytest.fail(process.communicate()[1])
            pytest.fail("timed out waiting for the daemon to wake")

        repo = tmp_path / "repo"

        def poll():
            status, result = loopback("/api/workspace/poll", {"project_roots": [str(repo.resolve())]})
            assert status == 200 and "diagnostic" not in result, result
            return result["jobs"]

        def deliver(job, name, path):
            worktree = tmp_path / name
            _git(repo, "worktree", "add", "--detach", str(worktree), job["base"])
            if path:
                (worktree / path).write_text("SHELL-READY\n")
            data = {field: job[field] for field in ("task", "thread", "attempt", "fencing_epoch")}
            assert loopback("/api/workspace/report", {
                **data, "run": "bridge-" + name, "status": "review", "delivery": {"worktree": str(worktree)},
            }) == (200, {"status": "checking"})

        def state(task):
            return ledger.get_task(task).state

        try:
            wait_for(endpoint(tmp_path).exists, bool)
            receipt = read_receipt(loopback)
            ids = _ids(ledger, receipt)
            jobs = wait_for(poll, lambda jobs: len(jobs) == 2)
            assert {job["task"] for job in jobs} == {ids["a"], ids["c"]}
            for job in jobs:
                deliver(job, "a" if job["task"] == ids["a"] else "c",
                        a["paths"][0] if job["task"] == ids["a"] else c["paths"][0])
            wait_for(lambda: (state(ids["a"]), state(ids["c"])), lambda states: states == ("Done", "Done"))
            assert poll() == []
            decision_key = public_key(ids["decision"])
            assert loopback(f"{PROJECT}/tasks/{decision_key}/complete-external-wait",
                            {"receipt": "财务确认按订单创建日统计。"})[0] == 200
            downstream, = wait_for(poll, bool)
            assert downstream["task"] == ids["b"] and downstream["profile"] == PROFILE
            deliver(downstream, "b", b["paths"][0])
            parent, = wait_for(poll, bool)
            assert public_key(parent["task"]) == receipt["execution_task_key"]
            assert "这是整合验收" in parent["request"] and parent["profile"] == PROFILE
            deliver(parent, "parent", None)
            wait_for(lambda: state(parent["task"]), lambda state: state == "Done")
            assert poll() == []
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                process.wait(timeout=10)


def test_recovered_child_and_independent_branch_drive_parent_host_check(loopback, service, tmp_path, monkeypatch):
    ledger = service.ledger
    restart = _configure(ledger, 1)
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    a, b, c = _steps()
    command = tmp_path / "project-check"
    a["checks"] = [{"id": "original-a", "method": "command", "argv": [str(command), a["paths"][0]],
                    "operator": "exit_code", "expected": 0}]
    final = {"id": "combined-order", "method": "command",
             "argv": [str(command), *(s["paths"][0] for s in (a, b, c))],
             "operator": "exit_code", "expected": 0}
    submit(loopback, [a, b, c], checks=[final])
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    repo = tmp_path / "repo"

    def poll():
        status, response = loopback("/api/workspace/poll", {"project_roots": [str(repo)]})
        assert status == 200, response
        return response["jobs"]

    def report_candidate(job, path, worktree):
        _git(repo, "worktree", "add", "--detach", str(worktree), job["base"])
        (worktree / path).write_text("SHELL-READY\n")
        _git(worktree, "commit", "-am", "deliver " + path)
        binding = {field: job[field] for field in ("task", "thread", "attempt", "fencing_epoch")}
        assert loopback("/api/workspace/report", {
            **binding, "run": "run-" + path, "status": "review", "delivery": {"worktree": str(worktree)},
        }) == (200, {"status": "checking"})

    def job_for(task):
        with closing(ledger._connect()) as db:
            stored = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()[0]
        return json.loads(stored)["workspace_run"]

    _advance(restart())
    [first] = poll()
    assert first["task"] == ids["a"]
    report_candidate(first, a["paths"][0], tmp_path / "first")
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    failed = job_for(first["task"])
    assert failed["failure_kind"] == "environment" and failed["candidate_spec_version"] == 1
    [independent] = poll()
    assert independent["task"] == ids["c"]
    report_candidate(independent, c["paths"][0], tmp_path / "independent")
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    assert ledger.get_task(ids["c"]).state == "Done" and poll() == []

    command.write_text('#!/bin/sh\nfor file do /usr/bin/grep -qx SHELL-READY "$file" || exit 1; done\n')
    command.chmod(0o700)
    assert poll() == []
    pending = scheduled.pop(0)
    # Recover a pass after Refinery moved the branch but the review worker stopped before write-back.
    with monkeypatch.context() as interrupted:
        interrupted.setattr(workspace_runs, "_publish_delivery", lambda *_: None)
        workspace_runs._reconcile_delivery(*pending)
    assert ledger.get_task(first["task"]).state == "Done"
    assert job_for(first["task"])["status"] == "checking"
    assert workspace_runs.poll(type(ledger)(ledger.path, clock=ledger._clock)) == {"jobs": []}
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    recovered = job_for(first["task"])
    assert recovered["status"] == "done" and recovered["head"] == failed["head"]
    assert recovered["integration"] and len(recovered["rechecks"]) == 1

    _advance(restart())
    [downstream] = poll()
    assert downstream["task"] == ids["b"]
    report_candidate(downstream, b["paths"][0], tmp_path / "downstream")
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    _advance(restart())
    assert poll() == [] and len(scheduled) == 1
    _, parent_id, _ = scheduled[0]
    assert public_key(parent_id) == receipt["execution_task_key"]
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    parent = job_for(parent_id)
    assert ledger.get_task(parent_id).state == "Done" and parent["business_checks"]
    assert json.dumps(final["argv"], separators=(",", ":")) in Path(parent["evidence"]).read_text()
    assert poll() == []
    with closing(ledger._connect()) as db:
        [gate] = db.execute("SELECT action_kind,status FROM decision_gates").fetchall()
        assert tuple(gate) == ("approve_plan", "resolved")


CHOICE = {
    "question": "订单运费按吨还是按整单计算？",
    "impact": "影响订单回执的运费结果",
    "options": [{"value": "tonne", "label": "按吨"}, {"value": "order", "label": "按整单"}],
    "recommended": "tonne",
}


def _decision(loopback, choice):
    items = loopback("/api/inbox")[1]["items"]
    [gate] = items
    assert gate["summary"] == CHOICE["question"]
    assert [(option["key"], option["label"]) for option in gate["options"]] == [
        (option["value"], option["label"]) for option in CHOICE["options"]
    ]
    return "/api/inbox/" + gate["gate_id"] + "/decide", {
        "option_key": choice, "approver_id": "local-owner",
        "device_id": "intake-fixture", "idempotency_key": "one-answer",
    }


@pytest.mark.parametrize(("seats", "choice"), [(1, "tonne"), (2, "order")])
def test_business_choice_drives_selected_value_and_parent(
    loopback, service, tmp_path, monkeypatch, seats, choice,
):
    ledger = service.ledger
    restart = _configure(ledger, seats)
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    a, b, c = _steps()
    decision = step("pricing", "选择计价口径", "财务签认的运费口径",
                    lane="external_wait", intent="artifact", focus="decision", business_choice=CHOICE)
    b["after"].append({"step_id": "pricing", "input": "delivery", "reason": "按签认口径计算运费",
                       "consumes": "计价口径"})
    price = "21" if choice == "tonne" else "7"
    b["checks"][0]["expected"] = price
    repo = tmp_path / "repo"
    final = {"id": "verify-combined-price", "method": "command",
             "argv": ["/bin/sh", "-c", 'test "$(cat srv/report.py)" = "$1" && '
                      '/usr/bin/grep -qx SHELL-READY srv/feed.py web/overview.ts', "check", price],
             "operator": "exit_code", "expected": 0}
    submit(loopback, [a, b, c, decision], checks=[final])
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    _advance(restart())

    def poll():
        status, payload = loopback("/api/workspace/poll", {"project_roots": [str(repo)]})
        assert status == 200, payload
        return payload["jobs"]

    def deliver(job, node, value):
        worktree = tmp_path / node["id"]
        _git(repo, "worktree", "add", "--detach", str(worktree), job["base"])
        target, = node["paths"]
        (worktree / target).write_text(value + "\n")
        _git(worktree, "commit", "-am", "deliver " + node["id"])
        assert _report(ledger, job, "review", delivery={"worktree": str(worktree)})["status"] == "checking"
        workspace_runs._reconcile_delivery(*scheduled.pop(0))
        assert ledger.get_task(job["task"]).state == "Done"

    initial = poll()
    assert {job["task"] for job in initial} == ({ids["a"], ids["c"]} if seats == 2 else {ids["a"]})
    a_job = next(job for job in initial if job["task"] == ids["a"])
    deliver(a_job, a, "SHELL-READY")
    _advance(restart())
    [independent] = poll()
    assert independent["task"] == ids["c"]
    deliver(independent, c, "SHELL-READY")
    assert poll() == []
    url, reply = _decision(loopback, choice)
    status, result = loopback(url, reply)
    assert (status, result["status"], result["replayed"]) == (200, "resolved", False)
    assert loopback(url, reply)[1]["replayed"]
    assert loopback("/api/inbox")[1]["items"] == []
    _advance(restart())
    [job] = poll()
    assert job["task"] == ids["b"] and poll() == [job]
    context = json.loads(next(line.split("：", 1)[1] for line in job["request"].splitlines()
                              if line.startswith("已交付的前置产物：")))
    [answer] = [item["business_choice"] for item in context if "business_choice" in item]
    assert answer["value"] == choice and answer["source"]["request"] == receipt["request_key"]
    deliver(job, b, str(7 * (3 if answer["value"] == "tonne" else 1)))
    _advance(restart())
    assert poll() == [] and len(scheduled) == 1
    _, parent, _ = scheduled[0]
    workspace_runs._reconcile_delivery(*scheduled.pop(0))
    assert public_key(parent) == receipt["execution_task_key"]
    assert ledger.get_task(parent).state == "Done"
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM runs WHERE task_id=?", (ids["b"],)).fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM approvals WHERE gate_id=?",
                          (answer["gate"],)).fetchone()[0] == 0
    with ledger._write() as db:
        db.execute("UPDATE tasks SET spec_version=spec_version+1 WHERE id=?", (ids["pricing"],))
    assert loopback(url, reply)[0] in (409, 412)


@pytest.mark.parametrize("entrance", ["inbox", "session", "expired"])
def test_runtime_business_request_keeps_binding_across_poll_and_restart(
    loopback, service, tmp_path, entrance,
):
    ledger = service.ledger
    restart = _configure(ledger, 2)
    a, _, c = _steps()
    submit(loopback, [a, c], acceptance="包含：SHELL-READY")
    receipt = read_receipt(loopback)
    ids = _ids(ledger, receipt)
    _advance(restart())
    jobs = workspace_runs.poll(ledger)["jobs"]
    job = next(job for job in jobs if job["task"] == ids["a"])
    binding = {key: job[key] for key in ("task", "thread", "attempt", "fencing_epoch")}

    def report(status, **fields):
        return loopback("/api/workspace/report", {**binding, "run": "runtime", "status": status, **fields})

    assert report("waiting") == (200, {"status": "waiting"})
    assert loopback("/api/inbox")[1]["items"] == []
    question = {"request": "question-1", "question_id": "pricing", "choice": CHOICE}
    assert report("waiting", business_question=question) == (200, {"status": "waiting"})
    assert report("waiting", business_question=question) == (200, {"status": "waiting"})
    url, reply = _decision(loopback, "order")
    if entrance == "inbox":
        assert loopback(url, reply)[1]["status"] == "resolved"
        reopened = type(ledger)(ledger.path, clock=ledger._clock)
        resumed = workspace_runs.poll(reopened)["jobs"]
        [answer] = [item["business_answer"] for item in resumed if "business_answer" in item]
        assert answer["value"] == "order" and answer["source"]["request"] == "question-1"
        assert any(item["task"] == ids["c"] for item in resumed)
    status = "waiting" if entrance == "expired" else "running"
    value = None if entrance == "expired" else "order"
    assert report(status, business_response={"request": "question-1", "value": value}) == (
        200, {"status": status},
    )
    assert loopback("/api/inbox")[1]["items"] == []
    assert "business_answer" not in next(item for item in workspace_runs.poll(ledger)["jobs"]
                                         if item["task"] == ids["a"])
    with closing(ledger._connect()) as db:
        [gate] = db.execute("SELECT status,decision_note FROM decision_gates WHERE task_id=?",
                            (ids["a"],)).fetchall()
    if entrance == "expired":
        assert gate["status"] == "expired" and gate["decision_note"] is None
        assert loopback(url, reply)[0] == 400
    else:
        assert gate["status"] == "resolved" and json.loads(gate["decision_note"])["value"] == "order"

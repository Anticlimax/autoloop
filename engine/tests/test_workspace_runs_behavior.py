"""Characterize workspace execution against a temporary ledger and Git repository."""

from pathlib import Path

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_workspace_delivery import workspace_reconcile_infra, workspace_reuse_builder_check  # noqa: F401
from test_workspace_project_pickup import _pickup_policy, dispatch_pickup  # noqa: F401

from autoloop_engine.db import Ledger
from autoloop_engine.merge import worktree
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import ViewModels, public_key
from autoloop_engine.web_api.workspace_checks import check_workspace_builder


def test_poll_reserves_the_only_slot_before_returning_a_launch(dispatch_pickup):
    ledger, create, start, _ = dispatch_pickup
    first, second = create({}, {})
    with ledger._write() as db:
        db.execute("UPDATE projects SET max_concurrent=1 WHERE id=?", (PROJECT,))
        db.execute("UPDATE tasks SET state='Todo' WHERE id IN (?,?)", (first, second))
        db.execute("UPDATE tasks SET priority=1 WHERE id=?", (first,))

    assert workspace_runs.poll(ledger) == {"jobs": []}
    assert start("enable")["auto_pickup"] is True
    for task in (first, second):
        assert "workspace_run" not in _pickup_policy(ledger, task)

    [launch] = workspace_runs.poll(ledger)["jobs"]
    assert (launch["task"], launch["status"], launch["run"]) == (first, "starting", None)
    reserved = _pickup_policy(ledger, first)["workspace_run"]
    assert (reserved["status"], reserved["thread"], reserved["key"]) == (
        "starting", launch["thread"], launch["attempt"],
    )

    [replayed] = workspace_runs.poll(ledger)["jobs"]
    assert (replayed["task"], replayed["thread"], replayed["attempt"]) == (
        first, launch["thread"], launch["attempt"],
    )
    assert "workspace_run" not in _pickup_policy(ledger, second)

    running = {**launch, "status": "running", "run": "first-run"}
    assert workspace_runs.report(ledger, running) == {"status": "running"}
    assert [job["task"] for job in workspace_runs.poll(ledger)["jobs"]] == [first]
    assert workspace_runs.report(ledger, {**running, "status": "stopped"}) == {"status": "stopped"}
    [next_launch] = workspace_runs.poll(ledger)["jobs"]
    assert (next_launch["task"], next_launch["status"]) == (second, "starting")


def test_handoff_requires_a_pass_and_pins_the_accepted_candidate(workspace_reconcile_infra, monkeypatch):
    views, repo, checkout, binding, _, _, head, completion, saved = workspace_reconcile_infra
    ledger = views.ledger
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    payload = {**binding, "summary": "候选已提交，等待宿主验收"}

    rejected = workspace_runs.handoff(ledger, payload)
    assert (rejected["status"], rejected["candidate"]) == ("unavailable", None)
    assert saved()[2]["status"] == "running" and scheduled == []

    receipt = check_workspace_builder(ledger, binding)
    assert (receipt["status"], receipt["candidate"]) == ("passed", head)
    accepted = {"status": "checking", "accepted": True, "candidate": head}
    assert workspace_runs.handoff(ledger, payload) == accepted
    handoff = saved()[2]["handoff"]
    assert (handoff["candidate"], handoff["receipt"]) == (head, receipt["receipt"])

    (checkout / "source.txt").write_text("later version\n")
    worktree._git(checkout, "commit", "-am", "later change")
    assert workspace_runs.handoff(ledger, {**payload, "summary": "重复交回"}) == accepted
    assert workspace_runs.report(ledger, completion) == {"status": "checking"}
    assert saved()[2]["handoff"] == handoff
    assert scheduled == [(ledger, completion["task"], binding["thread"])]

    workspace_runs._reconcile_delivery(*scheduled.pop())
    assert workspace_runs.handoff(ledger, payload) == {**accepted, "status": "done"}
    assert saved()[2]["head"] == head
    assert worktree._git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"
    assert scheduled == []


@pytest.mark.parametrize(
    "content, execution_status, card_state",
    [("candidate", "done", "Done"), ("rejected", "failed", "Blocked")],
    ids=["host-accepts", "host-rejects"],
)
def test_report_reads_back_the_host_result_without_republishing(
    workspace_reconcile_infra, monkeypatch, content, execution_status, card_state,
):
    views, repo, checkout, binding, launch, checks, _, completion, saved = workspace_reconcile_infra
    ledger = views.ledger
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    if content == "rejected":
        (checkout / "source.txt").write_text(f"{content}\n")
        worktree._git(checkout, "commit", "-am", "candidate fails the registered assertion")

    assert workspace_runs.report(ledger, {**completion, "run": "stale-run"}) == {"status": "running"}
    assert workspace_runs.report(ledger, completion) == {"status": "checking"}
    assert workspace_runs.report(ledger, completion) == {"status": "checking"}
    assert scheduled == [(ledger, completion["task"], binding["thread"])]
    workspace_runs._reconcile_delivery(*scheduled.pop())

    row, _, result = saved()
    assert (result["status"], row["state"]) == (execution_status, card_state), result
    integrated = worktree._git(repo, "rev-parse", "autoloop/integration").stdout.strip()
    if execution_status == "done":
        assert worktree._git(repo, "show", f"{integrated}:source.txt").stdout == f"{content}\n"
    else:
        assert integrated == launch["base"]
    invocations = checks.read_text().splitlines()
    assert len(invocations) == 1

    task = public_key(completion["task"])
    detail = views.task_detail(task)
    assert detail["execution"]["status"] == execution_status
    for _ in range(2):
        assert workspace_runs.report(ledger, completion) == {"status": execution_status}
        assert views.task_detail(task) == detail
    assert saved()[0]["version"] == row["version"]
    assert checks.read_text().splitlines() == invocations and scheduled == []


def test_stop_cancels_a_queued_card_and_waits_for_a_running_card(dispatch_pickup):
    ledger, create, start, _ = dispatch_pickup
    views = ViewModels(ledger)
    queued, active = create({}, {})
    start("queued", queued)
    assert workspace_runs.stop(views, PROJECT, queued) == {"accepted": True, "status": "stopped"}
    assert workspace_runs.stop(views, PROJECT, queued) == {"accepted": False, "status": "stopped"}

    start("active", active)
    [launch] = workspace_runs.poll(ledger)["jobs"]
    assert launch["task"] == active
    running = {**launch, "status": "running", "run": "active-run"}
    assert workspace_runs.report(ledger, running) == {"status": "running"}
    assert workspace_runs.stop(views, PROJECT, active) == {"accepted": True, "status": "stopping"}

    [signal] = workspace_runs.poll(ledger)["jobs"]
    assert (signal["task"], signal["run"], signal["status"]) == (active, "active-run", "stopping")
    assert workspace_runs.report(ledger, running) == {"status": "stopping"}
    assert workspace_runs.report(ledger, {**running, "status": "stopped"}) == {"status": "stopped"}
    assert workspace_runs.stop(views, PROJECT, active) == {"accepted": False, "status": "stopped"}
    assert workspace_runs.poll(ledger) == {"jobs": []}


def test_poll_after_restart_resumes_the_same_reserved_recheck(workspace_reconcile_infra, monkeypatch):
    views, repo, checkout, binding, _, _, head, completion, saved = workspace_reconcile_infra
    ledger = views.ledger
    task = completion["task"]
    task_key = public_key(task)
    project = public_key(PROJECT)
    thread = binding["thread"]
    run = binding["run"]
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))

    def missing_checkout_tool(self, checkout, baseline):
        # A timeout is already retried by the persisted host backoff.
        raise FileNotFoundError("git unavailable to checkout the original candidate")

    assert workspace_runs.report(ledger, completion) == {"status": "checking"}
    with monkeypatch.context() as patch:
        patch.setattr(worktree.WorktreeManager, "create_review", missing_checkout_tool)
        workspace_runs._reconcile_delivery(*scheduled.pop())
    _, _, failed = saved()
    assert (failed["status"], failed["failure_kind"], failed["head"]) == ("review", "environment", head)
    evidence = Path(failed["evidence"])
    first_evidence = evidence.read_bytes()

    queued = workspace_runs.recheck(views, project, task_key, "recover")
    assert (queued["status"], queued["run"]) == ("checking", run)
    assert scheduled == [(ledger, task, thread)]
    _, _, reserved = saved()
    assert reserved["recheck_head"] == head
    [attempt] = reserved["rechecks"]
    assert (attempt["key"], attempt["head"], attempt["evidence"]) == ("recover", head, str(evidence))
    assert workspace_runs.recheck(views, project, task_key, "recover") == {"status": "checking", "run": run}
    assert scheduled == [(ledger, task, thread)]

    # Drop the old process's work queue before the worker starts.
    scheduled.clear()
    (checkout / "source.txt").write_text("rejected\n")
    worktree._git(checkout, "commit", "-am", "advance the task worktree after reservation")
    restarted = Ledger(ledger.path)
    assert workspace_runs.poll(restarted) == {"jobs": []}
    assert scheduled == [(restarted, task, thread)]
    workspace_runs._reconcile_delivery(*scheduled.pop())

    row, policy, final = saved()
    assert (row["state"], final["status"], final["head"]) == ("Done", "done", head), final
    assert (final["thread"], final["run"], final["key"]) == (thread, run, reserved["key"])
    assert final["rechecks"] == [attempt] and not policy.get("execution_history")
    assert evidence.read_bytes() == first_evidence
    assert worktree._git(repo, "show", "autoloop/integration:source.txt").stdout == "candidate\n"
    assert workspace_runs.recheck(ViewModels(restarted), project, task_key, "recover") == {
        "status": "done", "run": run,
    }
    assert workspace_runs.poll(restarted) == {"jobs": []}
    assert scheduled == []

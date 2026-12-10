"""Exercise recovery using the same frozen assertions as the original delivery."""

import json
import os
import subprocess
from contextlib import closing
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from shutil import which
from threading import Thread

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401

from autoloop_engine.db import Ledger
from autoloop_engine.live_test.browser import BrowserCheckError, _chrome
from autoloop_engine.merge.worktree import _git
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import ViewModels
from autoloop_engine.web_api.workspace_evidence import observe


def test_browser_business_failure_queues_same_card(isolated, monkeypatch):  # noqa: F811
    try:
        _chrome()
    except BrowserCheckError as exc:
        pytest.skip(str(exc))
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    checkout = state / "import-candidate"
    _git(repo, "worktree", "add", "--detach", str(checkout), base)
    code = """
const records = JSON.parse(localStorage.getItem('records') || '[]');
for (const id of ['ext-1', 'ext-1', '']) {
    if (!id) continue;
    records.push(id);
}
localStorage.setItem('records', JSON.stringify(records));
document.body.innerText = '外部编号 ext-1：' + records.length + ' 条';
"""
    (checkout / "import.html").write_text(
        "<!doctype html><meta charset=utf-8><link rel=icon href=data:,><body><script>"
        + code + "</script></body>"
    )
    (checkout / "import.js").write_text(code)
    node = which("node")
    if not node:
        pytest.skip("requires Node to check the JavaScript syntax")
    subprocess.run([node, "--check", checkout / "import.js"], check=True)
    _git(checkout, "add", ".")
    _git(checkout, "commit", "-m", "Import entries without deduplicating them")
    candidate = _git(checkout, "rev-parse", "HEAD").stdout.strip()
    handler = partial(SimpleHTTPRequestHandler, directory=checkout)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            target = f"http://127.0.0.1:{server.server_port}/import.html"
            assertion = {"id": "deduplicate-import", "method": "browser", "target": target,
                         "field": "visibleText", "operator": "equals", "expected": "外部编号 ext-1：1 条"}
            task = "entry-import"
            ledger.create_task(task, PROJECT, "导入重复编号只保留一条")
            policy = {
                "deliverable": "code", "intent": "change_behavior", "observations": [assertion],
                "start_request": {"key": "approved"},
                "workspace_run": {"thread": "thread", "run": "original", "key": "approved",
                                  "status": "running", "base": base,
                                  "profile": {"provider": "codex", "model": "fixture", "effort": "high"}},
            }
            with ledger._write() as db:
                db.execute(
                    "UPDATE tasks SET state='InProgress',policy_override_json=?,write_scope_json=? WHERE id=?",
                    (json.dumps(policy), json.dumps(["import.html", "import.js"]), task),
                )
            observation = observe(ViewModels(ledger), {"thread": "thread", "observation": assertion["id"]})
            monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
            delivery = {"task": task, "thread": "thread", "run": "original", "attempt": "approved",
                        "status": "review", "delivery": {"worktree": str(checkout),
                                                       "message": {"id": "msg", "preview": "候选已提交"}}}
            for _ in range(3):
                workspace_runs.report(ledger, delivery)
                workspace_runs._reconcile_delivery(ledger, task, "thread")
            with closing(ledger._connect()) as db:
                row = db.execute("SELECT * FROM tasks WHERE id=?", (task,)).fetchone()
            saved = json.loads(row["policy_override_json"])
            jobs = workspace_runs.poll(ledger)["jobs"]
            if evidence := os.environ.get("AUTOLOOP_RECOVERY_EVIDENCE"):
                browser = json.loads(Path(observation["observation"]["evidence"]).read_text())
                Path(evidence).write_text(json.dumps(
                    {"candidate": candidate, "compile_exit": 0, "assertion": assertion,
                     "observation": observation, "browser": browser, "state": row["state"],
                     "active": saved["workspace_run"], "history": saved.get("execution_history", []),
                     "next_jobs": jobs}, ensure_ascii=False, indent=2) + "\n")
            assert row["state"] == "Ready", saved["workspace_run"]
            assert len(saved["execution_history"]) == 1
            [failure] = saved["execution_history"]
            assert failure["head"] == candidate and failure["failure_kind"] == "business"
            assert failure["observations"][0]["actual"] == "外部编号 ext-1：2 条"
            assert failure["observations"][0]["expected"] == assertion["expected"]
            [repair] = jobs
            assert repair["task"] == task and repair["base"] == candidate
            assert repair["observations"] == [assertion]
        finally:
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("checkpoint", ["clean", "none", "dirty", "outside"])
def test_interruption_recovers_attempt_once_after_broker_restart(isolated, monkeypatch, checkpoint):  # noqa: F811
    state, repo = isolated
    db_path = state / "ledger.sqlite3"
    ledger = Ledger(db_path)
    task = "interrupted-import"
    ledger.create_task(task, PROJECT, "完成原始导入")
    first = {"provider": "codex", "model": "primary", "effort": "high"}
    second = {"provider": "codex", "model": "alternate", "effort": "medium"}
    policy = {
        "deliverable": "code", "intent": "change_behavior",
        "start_request": {"key": "confirmed", "agent": "auto",
                          "auto_candidates": [{**first, "index": 0}, {**second, "index": 1}]},
        "workspace_run": {"thread": "source-thread", "status": "queued", "key": "confirmed", "profile": first},
    }
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='Ready',policy_override_json=?,write_scope_json=? WHERE id=?",
                   (json.dumps(policy), json.dumps(["import.py"]), task))

    def choose(row, policy, candidates, history, snapshot, now):
        profile = {key: candidates[0][key] for key in ("provider", "model", "effort")}
        return profile, {"reason": "fixture selects first authorized alternative"}

    monkeypatch.setattr(workspace_runs.service, "decide", choose)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    [start] = workspace_runs.poll(ledger)["jobs"]
    first_base = start["base"]
    old_tree = state / "original-execution"
    _git(repo, "worktree", "add", "--detach", str(old_tree), first_base)
    if checkpoint in ("clean", "dirty"):
        (old_tree / "import.py").write_text("value = 1\n")
    if checkpoint == "outside":
        (old_tree / "unapproved.py").write_text("value = 1\n")
    if checkpoint in ("clean", "outside"):
        _git(old_tree, "add", ".")
        _git(old_tree, "commit", "-m", "interrupted checkpoint")
    head = _git(old_tree, "rev-parse", "HEAD").stdout.strip()
    old = {**start, "run": "provider-run", "worktree": str(old_tree)}
    assert workspace_runs.report(ledger, {**old, "status": "running", "selected_profile": first}) == {"status": "running"}
    terminal = {**old, "status": "failed", "interruption": "provider_exit",
                "reason": "provider terminated", "actual_profile": {"model": "unexpected"},
                "actual_profile_source": "provider_turn"}
    for _ in range(3):
        assert workspace_runs.report(ledger, terminal) == {"status": "checking"}

    restarted = Ledger(db_path)
    workspace_runs._reconcile_delivery(restarted, task, start["thread"])
    [takeover] = workspace_runs.poll(restarted)["jobs"]
    assert takeover["profile"] == second
    assert takeover["thread"] != start["thread"]
    assert takeover["fencing_epoch"] == start["fencing_epoch"] + 1
    assert takeover["resume_worktree"] is None
    assert takeover["base"] == (head if checkpoint == "clean" else first_base)
    assert workspace_runs.report(restarted, {**old, "status": "review",
                                             "delivery": {"worktree": str(old_tree)}}) == {"status": "stale_epoch"}
    with closing(restarted._connect()) as db:
        row = db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()
        runs = db.execute("SELECT * FROM runs WHERE task_id=? ORDER BY fencing_epoch", (task,)).fetchall()
    assert len(json.loads(row[0])["execution_history"]) == 1
    original, approved = runs
    assert original["dispatch_state"] == "superseded"
    assert original["observed_model"] == "unexpected" and original["observed_effort"] is None
    assert original["observation_status"] == "mismatch"
    assert json.loads(original["summary_json"])["actual_profile_source"] == "provider_turn"
    assert approved["requested_model"] == "alternate" and approved["observed_model"] is None


def test_unavailable_browser_rechecks_original_candidate_after_backoff(isolated, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from autoloop_engine.live_test.browser import BrowserUnavailable
    from autoloop_engine.web_api import workspace_evidence

    state, repo = isolated
    now = datetime.now(UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    task = "temporarily-unavailable"
    ledger.create_task(task, PROJECT, "读取导入报告")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = state / "candidate"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    (tree / "report.py").write_text("stored = True\n")
    _git(tree, "add", ".")
    _git(tree, "commit", "-m", "Keep import report")
    head = _git(tree, "rev-parse", "HEAD").stdout.strip()
    criterion = {"id": "saved", "method": "browser", "operator": "equals", "expected": "存档成功",
                 "target": "http://127.0.0.1/entries", "field": "title"}
    job = {"thread": "thread", "run": "run", "status": "running", "key": "approved", "base": base,
           "profile": {"provider": "codex", "model": "fixture"}}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=?,write_scope_json=? WHERE id=?",
                   (json.dumps({"deliverable": "code", "intent": "change_behavior",
                                "observations": [criterion], "workspace_run": job,
                                "start_request": {"key": "approved"}}), json.dumps(["report.py"]), task))

    ready = False

    def read(check, evidence):
        if not ready:
            raise BrowserUnavailable("Chromium CDP 已断开")
        assert check == criterion
        return "存档成功"

    monkeypatch.setattr(workspace_evidence, "observe_browser", read)
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    observe(ViewModels(ledger), {"thread": "thread", "observation": criterion["id"]})
    receipt = {"task": task, "thread": "thread", "run": "run", "attempt": "approved", "status": "review",
               "delivery": {"worktree": str(tree), "message": {"id": "complete", "preview": "提交候选"}}}
    assert workspace_runs.report(ledger, receipt) == {"status": "checking"}
    workspace_runs._reconcile_delivery(ledger, task, "thread")
    assert ledger.get_task(task).state == "InReview"
    assert workspace_runs.poll(ledger)["jobs"] == []
    ready = True
    now += timedelta(seconds=16)
    restarted = Ledger(ledger.path, clock=lambda: now)
    workspace_runs._reconcile_delivery(restarted, task, "thread")
    with closing(restarted._connect()) as db:
        row = db.execute("SELECT state,policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()
    final = json.loads(row["policy_override_json"])
    assert row["state"] == "Done"
    assert final["workspace_run"]["head"] == head
    assert final["workspace_run"]["run"] == "run"
    assert final["workspace_run"]["last_review_retry"]["failures"] == 1
    assert "repair_attempt" not in final


def test_startup_rate_limit_keeps_other_project_and_rotates_only_authorized_models(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.models import ProjectBot

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    other = state / "other-project"
    _git(repo, "clone", "--local", str(repo), str(other))
    _git(other, "branch", "autoloop/integration")
    ledger.create_project(ProjectBot("other", "other", "Other", "synthetic", str(other),
                                     "main", "autoloop/integration"))
    first = {"provider": "codex", "model": "primary", "effort": "high"}
    second = {"provider": "codex", "model": "alternate", "effort": "medium"}
    for task, project in (("rate-limited", PROJECT), ("healthy", "other")):
        ledger.create_task(task, project, task)
        profile = first if task == "rate-limited" else second
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Ready',write_scope_json='[\"code.py\"]',policy_override_json=? WHERE id=?",
                       (json.dumps({"start_request": {"key": task, "agent": "auto",
                           "auto_candidates": [{**first, "index": 0}, {**second, "index": 1}]},
                           "workspace_run": {"thread": task, "key": task, "status": "queued", "profile": profile}}), task))
    jobs = {task["task"]: task for task in workspace_runs.poll(ledger)["jobs"]}
    assert jobs.keys() == {"rate-limited", "healthy"}
    first_job, healthy = jobs["rate-limited"], jobs["healthy"]
    failure = {**first_job, "status": "failed", "reason": "HTTP 429: Rate limit reached"}
    assert workspace_runs.report(ledger, failure) == {"status": "queued"}
    assert workspace_runs.report(ledger, {**healthy, "status": "running", "run": "healthy-run"}) == {"status": "running"}
    jobs = {task["task"]: task for task in workspace_runs.poll(ledger)["jobs"]}
    assert jobs["healthy"]["run"] == "healthy-run"
    retry = jobs["rate-limited"]
    assert retry["fencing_epoch"] == first_job["fencing_epoch"] + 1
    assert retry["profile"]["model"] != first_job["profile"]["model"]
    assert retry["profile"] in (first, second)
    assert workspace_runs.report(ledger, failure) == {"status": "stale_epoch"}


def test_confirmed_siblings_consume_the_same_root_attempt_budget(isolated):  # noqa: F811
    from autoloop_engine.db.automatic_budget import budget_reason

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    for task in ("implemented", "sibling", "unrelated"):
        ledger.create_task(task, PROJECT, task)
    now = ledger._clock()
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"automatic_execution_budget": {"max_root_attempts": 1}}), PROJECT))
        db.execute("UPDATE tasks SET source_type='panel_intake',source_ref='approved-root' WHERE id IN ('implemented','sibling')")
        db.execute("INSERT INTO workspace_automatic_attempts(task_id,attempt_key,started_at,ended_at) VALUES(?,?,?,?)",
                   ("implemented", "approved-first", now.isoformat(), now.isoformat()))
        sibling = db.execute("SELECT * FROM tasks WHERE id='sibling'").fetchone()
        unrelated = db.execute("SELECT * FROM tasks WHERE id='unrelated'").fetchone()
        assert "原需求已用完 1 次" in budget_reason(db, sibling, {}, now, new_attempt=True)
        assert budget_reason(db, unrelated, {}, now, new_attempt=True) is None


def test_project_activation_freezes_only_registered_model_and_effort(isolated):  # noqa: F811
    from autoloop_engine.web_api.starts import request_start

    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    first = {"provider": "codex", "model": "one", "effort": "high"}
    second = {"provider": "codex", "model": "two", "effort": "medium"}
    runtime = state / "native-runner.json"
    runtime.write_text(json.dumps({"workspace_sessions": True, "builder": first, "builders": {"second": second}}))
    runtime.chmod(0o600)
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"require_registered_automatic_models": True}), PROJECT))
    candidates = [first, {"provider": "codex", "model": "two"}, {"provider": "codex", "model": "new"}]
    payload = {"key": "activate", "agent": "auto", "candidates": candidates}
    assert request_start(ViewModels(ledger), PROJECT, payload, "owner", runtime)["auto_pickup"]
    assert request_start(ViewModels(ledger), PROJECT, payload, "owner", runtime)["auto_pickup"]
    with closing(ledger._connect()) as db:
        saved = json.loads(db.execute("SELECT policy_json FROM projects WHERE id=?", (PROJECT,)).fetchone()[0])
    assert saved["auto_pickup"]["candidates"] == [first, second]


@pytest.mark.parametrize("legacy", [False, True])
def test_host_recovers_original_command_without_relaunch(isolated, legacy):  # noqa: F811
    from datetime import datetime, timezone

    from test_web_api import request, running_server

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: datetime(2026, 12, 9, tzinfo=timezone.utc))
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    candidate_tree = state / "submitted"
    _git(repo, "worktree", "add", "--detach", str(candidate_tree), base)
    (candidate_tree / "source.txt").write_text("accepted by original command\n")
    _git(candidate_tree, "commit", "-am", "original candidate")
    head = _git(candidate_tree, "rev-parse", "HEAD").stdout.strip()
    tool = state / "project-check"
    command = [str(tool), "source.txt", "accepted by original command"]
    assertion = {"id": "original-behavior", "method": "command", "argv": command,
                 "operator": "exit_code", "expected": 0}
    job = {"key": "existing-key", "thread": "original-thread", "run": "original-run",
           "profile": {"provider": "codex", "model": "fixture", "effort": "medium"},
           "base": base, "head": head, "candidate_spec_version": 1, "worktree": str(candidate_tree)}
    if legacy:
        job.update(status="review", reason="缺少对应的原始业务验收断言",
                   delivery_checked_at="2026-12-08T00:00:00+00:00")
    else:
        job.update(status="checking", recheck_head=head)
    ledger.create_task("original", PROJECT, "原始候选验收")
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='InReview',acceptance_criteria_json=?,
            write_scope_json='["source.txt"]',policy_override_json=? WHERE id='original'""",
            (json.dumps([assertion]), json.dumps({"deliverable": "code", "workspace_run": job})))

    def current():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id='original'").fetchone()
        return row["state"], json.loads(row["policy_override_json"])["workspace_run"]

    if not legacy:
        workspace_runs._reconcile_delivery(ledger, "original", "original-thread")
        state_before, failed = current()
        assert state_before == "Blocked" and failed["failure_kind"] == "environment", failed
        assert failed["head"] == head and failed["command_recovery"]["next_at"] is None
        assert str(tool) in Path(failed["evidence"]).read_text()
        assert workspace_runs.poll(ledger)["jobs"] == []
        assert not current()[1].get("rechecks")

    tool.write_text('#!/bin/sh\nexec /usr/bin/grep -Fx "$2" "$1"\n')
    tool.chmod(0o700)
    with running_server(ledger, approver="host") as port:
        from time import monotonic, sleep

        end = monotonic() + 10
        while monotonic() < end:
            status, result, _ = request(port, "/api/workspace/poll", method="POST",
                                        payload={"project_roots": [str(repo)]})
            assert status == 200 and result == {"jobs": []}, result
            if current()[1]["status"] == "done":
                break
            sleep(0.05)

    state_after, finished = current()
    assert state_after == "Done", finished
    assert finished["run"] == "original-run" and finished["head"] == head
    assert finished["candidate_spec_version"] == 1 and len(finished["rechecks"]) == 1
    assert [str(tool), "source.txt", "accepted by original command"] in [
        json.loads(line) for line in Path(finished["evidence"]).read_text().splitlines() if line.startswith('["')
    ]
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM decision_gates").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM evidences WHERE kind='refinery' AND passed=1").fetchone()[0] == 1
    assert workspace_runs.poll(ledger)["jobs"] == []
    assert len(current()[1]["rechecks"]) == 1


def test_selected_pytest_requires_each_named_scenario(tmp_path):
    import sys

    from autoloop_engine.web_api.workspace_checks import _run_project_pytest

    (tmp_path / "test_scenarios.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('scenario', ['S03', 'S05'])\n"
        "def test_scenario(scenario):\n"
        "    if scenario == 'S05':\n"
        "        pytest.skip('configured scenario not available')\n"
    )
    command = (sys.executable, "-m", "pytest", "-q", "test_scenarios.py", "-k", "S03 or S05 or M02")
    log_file = tmp_path / "evidence.log"
    with log_file.open("wb") as log:
        result = _run_project_pytest(command, tmp_path, dict(os.environ), 30, log)
    assert result.returncode != 0
    assert b"pytest evidence missing: M02, S05" in result.stderr
    summary = json.loads(log_file.read_text())
    assert summary["pytest"] == {"passed": 1, "skipped": 1, "errors": 0, "failed": 0}


def test_business_selector_requires_reissue_case_and_accepts_inherited_markers(tmp_path):
    import sys

    from autoloop_engine.web_api.workspace_checks import _run_project_pytest

    suite = tmp_path / "test_orders.py"
    suite.write_text("import pytest\n@pytest.mark.amend\ndef test_owner_changes_order(): pass\n")
    argv = (sys.executable, "-m", "pytest", "-q", suite.name, "-k", "amend or reissue")
    result = _run_project_pytest(argv, tmp_path, dict(os.environ), 30, None)
    assert result.returncode == 5 and b"pytest evidence missing: reissue" in result.stderr
    with suite.open("a") as stream:
        stream.write("def test_reissue(): pass\n")
    assert _run_project_pytest(argv, tmp_path, dict(os.environ), 30, None).returncode == 0


def test_command_timeout_retains_partial_output_for_retry(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api import workspace_checks

    state, repo = isolated
    command = ("pytest", "-q", "tests/test_scenarios.py")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    def timeout(argv, checkout, log, seconds, *args):
        assert (argv, checkout, seconds) == (command, repo, 300)
        raise subprocess.TimeoutExpired(argv, seconds, output=b"........")

    monkeypatch.setattr(workspace_checks, "_workspace_command", timeout)
    log = state / "partial-scenarios.log"
    result = workspace_checks._run_workspace_commands(repo, head, [command], log, ["named-scenarios"])
    assert result["failure_kind"] == "environment" and result["transient_retry"]
    assert result["next_command_timeout"] == 600 and result["failed_command"] == command
    assert "........" in log.read_text()


def test_missing_required_profile_preserves_candidate_until_original_scenario_runs(isolated, monkeypatch):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = state / "candidate"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    (tree / "source.txt").write_text("reissued\n")
    _git(tree, "commit", "-am", "Implement reissue")
    head = _git(tree, "rev-parse", "HEAD").stdout.strip()
    job = {"key": "reissue", "thread": "reissue-thread", "run": "reissue-run",
           "profile": {"provider": "codex", "model": "fixture", "effort": "medium"},
           "status": "checking", "base": base, "head": head, "recheck_head": head,
           "candidate_spec_version": 1, "worktree": str(tree)}
    policy = {"deliverable": "code", "verification_profile": "hosted", "workspace_run": job}
    assertion = {"id": "code-present", "method": "inspect", "target": "source.txt",
                 "operator": "contains", "expected": "reissued"}
    ledger.create_task("reissue", PROJECT, "改价后重发")
    with ledger._write() as db:
        db.execute("""UPDATE tasks SET state='InReview',write_scope_json='["source.txt"]',
                   acceptance_criteria_json=?,policy_override_json=? WHERE id='reissue'""",
                   (json.dumps([assertion]), json.dumps(policy)))
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: scheduled.append(args))
    workspace_runs._reconcile_delivery(ledger, "reissue", "reissue-thread")

    def current():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT state,policy_override_json FROM tasks WHERE id='reissue'").fetchone()
        return row["state"], json.loads(row["policy_override_json"])["workspace_run"]

    state_before, blocked = current()
    assert state_before != "Done" and blocked["failure_kind"] == "environment"
    assert blocked["head"] == head and "hosted" in blocked["reason"]
    assert workspace_runs.poll(ledger)["jobs"] == [] and not scheduled
    driver = state / "verify-profile"
    driver.write_text('#!/bin/sh\nset -eu\n/usr/bin/grep -qx reissued source.txt\n'
                      'echo \'<testsuite><testcase name="reissue"/></testsuite>\' > "$AUTOLOOP_JUNIT"\n')
    driver.chmod(0o700)
    profile = {"revision": "1", "probe": ["/usr/bin/true"], "command": [str(driver)],
               "scenarios": ["reissue"]}
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {"hosted": profile}}), PROJECT))
    assert workspace_runs.poll(ledger)["jobs"] == [] and len(scheduled) == 1
    workspace_runs._reconcile_delivery(*scheduled.pop())
    state_after, passed = current()
    assert state_after == "Done" and passed["head"] == head
    assert passed["outcome"]["scenarios"][0]["status"] == "passed"

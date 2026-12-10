import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_workspace_delivery import _integrate_availability_card

from autoloop_engine.db import Ledger
from autoloop_engine.merge.worktree import _git
from autoloop_engine.planner.target_availability import availability
from autoloop_engine.release import t3_server, workspace
from autoloop_engine.release.workspace import publish_workspace
from autoloop_engine.web_api import workspace_runs


@pytest.fixture
def slow_prewarm(isolated, monkeypatch):  # noqa: F811
    state, repo = isolated
    staging = state / "staging"
    releases = state / "t3-releases"
    releases.mkdir()
    agent = state / "t3.plist"
    agent.touch()
    config = {"project": PROJECT, "target": {"environment": "t3_test", "entrypoint": "http://127.0.0.1:8770/"},
              "commands": {"readback": [sys.executable]}, "assertions": {},
              "launchd": {"component": "t3", "agents": [str(agent)], "staging_dir": str(staging),
                          "releases_dir": str(releases), "sessions_db": str(state / "sessions.sqlite3")}}
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("queued-t3", PROJECT, "queued-t3")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='queued-t3'", (json.dumps({
            "workspace_release_managed": True, "workspace_run": {"status": "queued"},
        }),))
    copying, finish = Event(), Event()
    monkeypatch.setattr(t3_server, "_baseline", lambda *_: {"path": str(releases)})

    def clone(_baseline, snapshot):
        assert not copying.is_set(), "publisher started a second optional copy"
        copying.set()
        if not finish.wait(timeout=15):
            raise TimeoutError("test did not release the optional copy")
        snapshot.mkdir()

    monkeypatch.setattr(t3_server, "_clone_baseline", clone)
    args = SimpleNamespace(repo=repo, launch_agent=agent, staging_dir=staging)
    with ThreadPoolExecutor(max_workers=1) as executor:
        job = executor.submit(t3_server.prewarm, args, releases)
        try:
            assert copying.wait(timeout=3)
            yield config
            assert not job.done()
        finally:
            finish.set()
        assert job.result()["status"] == "prewarmed"


@pytest.mark.parametrize("reject", [False, True])
def test_workspace_release_waits_batches_and_reads_endpoint(isolated, monkeypatch, reject, slow_prewarm):  # noqa: F811
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    served = state / "served"
    served.write_text(base)
    settled = state / "settled"
    history = state / "release.log"
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)

    class Endpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            commit = served.read_text()
            payload = json.dumps({"commit": commit, "visible": "old" if commit == base else "new"}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            target = {"environment": "release_test", "entrypoint": f"http://127.0.0.1:{server.server_port}/"}
            config = {"project": PROJECT, "target": target, "commands": {}, "assertions": {}}
            for task in ("first", "second"):
                ledger.create_task(task, PROJECT, task)
                if task == "second":
                    with ledger._write() as db:
                        db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                                   (json.dumps({"availability_target": target}), task))
                _integrate_availability_card(ledger, repo, state, task, task + "-run")
                integration = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
                entry = {"spec_version": 1, "scenarios": ["original-visible-text"]}
                if task == "first":
                    entry["backfill_integration"] = integration
                config["assertions"][task] = entry

            fixture = state / "release-driver.py"
            fixture.write_text('''
import json, sys
from pathlib import Path
from urllib.request import urlopen
phase, served, settled, history, reject = sys.argv[1:]
served = Path(served)
ctx = json.load(sys.stdin)
with open(history, "a") as stream:
    stream.write(phase + "\\n")
if phase == "prepare":
    proof = {"commit": ctx["commit"]}
elif phase == "quiescent":
    proof = {"idle": Path(settled).exists()}
elif phase in ("activate", "rollback"):
    served.write_text(ctx["commit" if phase == "activate" else "previous_commit"])
    proof = {}
else:
    with urlopen(ctx["target"]["entrypoint"], timeout=3) as response:
        actual = json.load(response)
    proof = {"target": ctx["target"], "commit": actual["commit"]}
    if phase == "readback":
        outcome = "passed" if actual["visible"] == "new" and reject == "False" else "failed"
        proof["tasks"] = {card["id"]: {case: {"status": outcome, "evidence": actual["visible"]}
                                      for case in card["scenarios"]} for card in ctx["cards"]}
print(json.dumps(proof))
''')
            for phase in ("prepare", "quiescent", "activate", "rollback", "health", "readback"):
                config["commands"][phase] = [sys.executable, str(fixture), phase, str(served), str(settled),
                                            str(history), str(reject)]
            settings = {"workspace_releases": [slow_prewarm, config]}
            warm, pending = publish_workspace(ledger, settings)["targets"]
            assert warm["status"] == "idle"
            assert pending["status"] == "waiting_for_sessions"
            assert served.read_text() == base
            settled.touch()
            result = publish_workspace(ledger, settings)["targets"][1]
            assert result["status"] == ("rolled_back" if reject else "readback")
            assert served.read_text() == (base if reject else integration)
            with closing(ledger._connect()) as db:
                second = db.execute("SELECT * FROM tasks WHERE id='second'").fetchone()
                current = availability(db, second, json.loads(second["policy_override_json"]))
                assert current["status"] == ("waiting_for_availability" if reject else "available")
                receipts = db.execute("SELECT summary FROM evidences WHERE kind='target_availability'").fetchall()
                assert [json.loads(row[0])["observed_commit"] for row in receipts] == ([] if reject else [integration] * 2)
            publish_workspace(ledger, settings)
            phases = history.read_text().splitlines()
            assert phases.count("prepare") == phases.count("activate") == phases.count("readback") == 1
            assert phases.count("rollback") == int(reject)
        finally:
            server.shutdown()
            thread.join()


def test_workspace_browser_recovers_original_candidate_after_contract_registration(isolated, monkeypatch):  # noqa: F811
    from autoloop_engine.web_api import workspace_evidence

    ledger_path, repo = isolated
    ledger = Ledger(ledger_path / "ledger.sqlite3")
    ledger.create_task("browser", PROJECT, "显示发布状态")
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    tree = ledger_path / "task-worktree"
    _git(repo, "worktree", "add", "--detach", str(tree), base)
    (tree / "source.txt").write_text("发布状态\n")
    job = {"thread": "original-thread", "run": "original-run", "status": "running",
           "profile": {}, "base": base}
    policy = {"deliverable": "browser", "intent": "change_behavior", "workspace_run": job}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id='browser'",
                   (json.dumps(policy),))
    assert workspace_runs.report(ledger, {
        "task": "browser", "thread": job["thread"], "run": job["run"], "status": "review",
        "delivery": {"worktree": str(tree)},
    })["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, "browser", job["thread"])

    def original():
        with closing(ledger._connect()) as db:
            return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id='browser'").fetchone()[0])

    retained = original()["workspace_run"]
    assert retained["status"] == "review" and retained["missing_browser_contract"]
    assert retained["head"] == _git(tree, "rev-parse", "HEAD").stdout.strip()
    assert "first_delivery" not in original()
    observation = {"id": "status", "method": "browser", "target": "http://127.0.0.1:8770/autoloop",
                   "field": "visibleText", "operator": "contains", "expected": "发布状态"}
    from autoloop_engine.web_api.viewmodels import public_key
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    register_contracts(ledger, PROJECT, {
        "workspace_checks": {public_key("browser"): {"spec_version": 1, "observations": [observation]}},
    })
    monkeypatch.setattr(workspace_evidence, "observe_browser", lambda check, evidence: "实际发布状态")
    assert workspace_runs.poll(ledger) == {"jobs": []}
    workspace_runs._reconcile_delivery(ledger, "browser", job["thread"])
    resumed = original()["workspace_run"]
    assert resumed["status"] == "done"
    assert (resumed["thread"], resumed["run"], resumed["head"]) == (job["thread"], job["run"], retained["head"])
    assert resumed["observed"][0]["value"] == "发布状态"


@pytest.mark.parametrize("repair", [False, True])
def test_corrected_browser_profile_rechecks_before_starting_repair(isolated, monkeypatch, repair):  # noqa: F811
    from autoloop_engine.web_api.verification_profiles import profile_key
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("browser", PROJECT, "核对完整工作台")
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    profile = {"channel": "browser", "revision": "1", "scenarios": ["layout"],
               "probe": [sys.executable], "command": [sys.executable]}
    policy = {"deliverable": "browser", "intent": "change_behavior", "workspace_run": {
        "failure_kind": "environment", "profile": {}, "thread": "original-thread",
        "profile_key": profile_key("desktop", profile),
    }}
    if repair:
        policy["workspace_run"].update(status="failed", run=None, repair_head=head, resume_worktree=str(repo))
        policy["execution_history"] = [{"head": head, "thread": "original-thread", "run": "original-run",
                                        "outcome": {"profile": "desktop", "revision": "1",
                                                    "scenarios": [{"id": "layout", "status": "failed"}]}}]
    else:
        policy["workspace_run"].update(status="review", run="original-run", head=head, candidate_spec_version=1,
                                      delivery_checked_at="2026-12-06T00:00:00+00:00", browser_unverified=True)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state=?,policy_override_json=? WHERE id='browser'",
                   ("Blocked" if repair else "InReview", json.dumps(policy)))
    register_contracts(ledger, PROJECT, {"workspace_checks": {
        "browser": {"spec_version": 1, "verification_profile": "desktop"}},
        "verification_profiles": {"desktop": {**profile, "revision": "2"}},
    })
    calls = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, *args: calls.append(args))
    assert workspace_runs.poll(ledger, project_roots={str(repo)}) == {"jobs": []}
    assert calls == [("browser", "original-thread")]
    with closing(ledger._connect()) as db:
        current = json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id='browser'").fetchone()[0])
    job = current["workspace_run"]
    assert (job["status"], job["run"], job["head"], job["recheck_head"]) == ("checking", "original-run", head, head)
    assert current.get("execution_history") == policy.get("execution_history")
    assert current["environment_failures"][0]["profile_key"] == profile_key("desktop", profile)


@pytest.mark.parametrize("revised_passes", [True, False])
def test_explicit_business_recheck_requires_revised_browser_profile(isolated, monkeypatch, revised_passes):  # noqa: F811
    from pathlib import Path

    from test_web_api import request, running_server

    from autoloop_engine.web_api.viewmodels import public_key
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("browser", PROJECT, "核对项目总览")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    checkout = state / "candidate"
    _git(repo, "worktree", "add", "--detach", str(checkout), base)
    (checkout / "source.txt").write_text("项目总览\n")
    calls = state / "browser-calls"
    driver = state / "browser.py"
    driver.write_text("""import os, sys
from pathlib import Path
calls, revision, result = sys.argv[1:]
with open(calls, 'a') as stream:
    stream.write(revision + '\\n')
failure = '<failure message="wrong route"/>' if result == 'fail' else ''
Path(os.environ['AUTOLOOP_JUNIT']).write_text(
    '<testsuite><testcase name="overview">' + failure + '</testcase></testsuite>')
sys.exit(bool(failure))
""")

    def register(revision, result, scenarios=None):
        register_contracts(ledger, PROJECT, {"verification_profiles": {"desktop": {
            "channel": "browser", "revision": revision, "scenarios": scenarios or ["overview"],
            "probe": ["/usr/bin/true"], "command": [sys.executable, str(driver), str(calls), revision, result],
        }}})

    register("1", "fail")
    job = {"thread": "original-thread", "run": "original-run", "base": base, "key": "original",
           "profile": {}, "status": "running"}
    policy = {"intent": "change_behavior", "deliverable": "browser", "verification_profile": "desktop",
              "workspace_run": job}
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state='InProgress',policy_override_json=? WHERE id='browser'",
                   (json.dumps(policy),))
    scheduled = []
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda _, *args: scheduled.append(args))

    def saved():
        with closing(ledger._connect()) as db:
            return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id='browser'").fetchone()[0])

    assert workspace_runs.report(ledger, {"task": "browser", "thread": job["thread"], "run": job["run"],
                                          "status": "review", "delivery": {"worktree": str(checkout)}})["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, *scheduled.pop())
    original = saved()
    failed = original["workspace_run"]
    assert failed["failure_kind"] == "business"
    report = Path(failed["evidence"]).with_name("scenarios.xml")
    old_report = report.read_bytes()

    with running_server(ledger, approver="host") as port:
        path = f"/api/projects/{public_key(PROJECT)}/tasks/{public_key('browser')}/recheck"

        def recheck(key, revision=None):
            payload = {"key": key}
            if revision is not None:
                payload["verification_revision"] = revision
            return request(port, path, method="POST", payload=payload)

        assert recheck("same")[0] == 400
        assert recheck("same", "1")[0] == 400
        register("2", "pass", ["other"])
        assert recheck("different-scenario", "2")[0] == 400
        register("2", "pass" if revised_passes else "fail")
        report.unlink()
        assert recheck("missing-report", "2")[0] == 400
        report.write_bytes(old_report)
        assert saved() == original and scheduled == [] and calls.read_text().splitlines() == ["1"]

        status, result, _ = recheck("revised", "2")
        assert status == 200 and result["status"] == "checking"
        assert recheck("revised", "2")[1]["status"] == "checking"
        assert recheck("duplicate", "2")[0] == 400
        assert len(scheduled) == 1
        workspace_runs._reconcile_delivery(ledger, *scheduled.pop())

        final = saved()
        resumed = final["workspace_run"]
        assert resumed["status"] == ("done" if revised_passes else "failed")
        assert resumed["failure_kind"] == (None if revised_passes else "business")
        assert resumed["outcome"]["revision"] == "2"
        assert (resumed["thread"], resumed["run"], resumed["head"]) == (job["thread"], job["run"], failed["head"])
        assert resumed["rechecks"][0]["outcome"] == failed["outcome"]
        assert resumed["rechecks"][0]["evidence"] == failed["evidence"]
        assert final["first_delivery"] == original["first_delivery"] and report.read_bytes() == old_report
        assert "repair_attempt" not in final
        assert recheck("again", "2")[0] == 400
        assert calls.read_text().splitlines() == ["1", "2"] and scheduled == []


@pytest.mark.parametrize("card_profile", [False, True])
def test_project_queue_resumes_original_attempt_after_browser_preflight_repair(isolated, card_profile):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from test_web_api import request, running_server

    from autoloop_engine.routing.usage import UsageSnapshot
    from autoloop_engine.web_api.workspace_contracts import register_contracts

    state, repo = isolated
    now = datetime.now(UTC)
    ledger = Ledger(state / "ledger.sqlite3", clock=lambda: now)
    codex = {"provider": "codex", "model": "gpt-codex", "effort": "high"}
    config = state / "native-runner.json"
    config.write_text(json.dumps({"workspace_sessions": True, "builder": codex}))
    config.chmod(0o600)
    probes = state / "probes"

    def profile(revision, exit_code):
        return {"channel": "browser", "revision": revision, "scenarios": ["layout"],
                "probe": [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(sys.argv[2]); sys.exit(int(sys.argv[3]))",
                          str(probes), revision, str(exit_code)],
                "command": ["/usr/bin/true"]}

    used = 7
    reads = []

    def snapshot():
        reads.append(used)
        return UsageSnapshot(now, ({"instanceId": "codex", "driver": "codex", "status": "ready",
                                   "usageLimits": {"checkedAt": now.isoformat(), "windows": [
                                       {"id": "primary", "kind": "session", "usedPercent": used,
                                        "resetsAt": (now + timedelta(hours=1)).isoformat()},
                                   ]}},))

    register_contracts(ledger, PROJECT, {"verification_profiles": {"browser": profile("1", 1)}})
    with running_server(ledger, approver="host", usage_snapshot=snapshot) as port:
        def post(path, payload):
            status, body, _ = request(port, path, method="POST", payload=payload)
            assert status == 200, body
            return body

        def poll_jobs():
            return post("/api/workspace/poll", {"project_roots": [str(repo)]})["jobs"]

        def saved():
            with closing(ledger._connect()) as db:
                return json.loads(db.execute("SELECT policy_override_json FROM tasks WHERE id=?", (task,)).fetchone()[0])

        root = f"/api/projects/{PROJECT}"
        spec = {"key": "browser", "title": "恢复原验收队列", "deliverable": "browser",
                "intent": "change_behavior", "lane": "run_queue", "description": "检查原布局",
                "write_scope": ["source.txt"], "acceptance": [{"id": "layout-source", "method": "inspect",
                    "target": "source.txt", "operator": "contains", "expected": "layout"}]}
        if card_profile:
            spec["verification_profile"] = "browser"
        card, = post(root + "/backlog", {"cards": [spec]})["cards"]
        task = card["task_key"]
        if not card_profile:
            register_contracts(ledger, PROJECT, {"workspace_checks": {
                task: {"spec_version": 1, "verification_profile": "browser"},
            }})
        post(root + "/start", {"key": "original-project-start", "agent": "auto", "candidates": [codex]})
        assert poll_jobs() == []
        before = saved()
        assert before["start_request"]["scope"] == "project"
        failed = saved()["workspace_run"]
        assert (failed["status"], failed["failure_kind"], failed["run"]) == ("failed", "environment", None)
        assert failed["routing_receipt"]["windows"][0]["remaining"] == 93
        assert poll_jobs() == []
        assert probes.read_text() == "1" and reads == [7]

        with ledger._write() as db:
            db.execute("UPDATE projects SET paused=1 WHERE id=?", (PROJECT,))
        register_contracts(ledger, PROJECT, {"verification_profiles": {"browser": profile("2", 0)}})
        assert poll_jobs() == []
        assert probes.read_text() == "1"
        with ledger._write() as db:
            db.execute("UPDATE projects SET paused=0 WHERE id=?", (PROJECT,))

        used = 12
        launch, = poll_jobs()
        assert (launch["thread"], launch["attempt"], launch["profile"]) == (failed["thread"], failed["key"], codex)
        assert launch["status"] == "starting"
        recovered = saved()
        assert recovered["start_request"]["auto_candidates"] == before["start_request"]["auto_candidates"]
        job = recovered["workspace_run"]
        failure, = recovered["environment_failures"]
        assert failure["routing_receipt"] == failed["routing_receipt"]
        assert (failure["reason"], failure["profile_key"]) == (failed["reason"], failed["profile_key"])
        assert job["routing_receipt"]["windows"][0]["remaining"] == 88
        assert post("/api/workspace/report", {**launch, "status": "running", "run": "original-run"}) == {"status": "running"}
        for _ in range(2):
            resumed, = poll_jobs()
            assert (resumed["status"], resumed["thread"], resumed["attempt"], resumed["run"]) == (
                "running", launch["thread"], launch["attempt"], "original-run",
            )
        assert probes.read_text() == "12" and reads == [7, 12]


def test_cold_prepare_allows_other_target_to_publish(isolated, monkeypatch):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    copying, finish = Event(), Event()
    served = {"cold": base, "engine": base}
    readbacks = []

    def plan(name, port):
        target = {"environment": name, "entrypoint": f"http://127.0.0.1:{port}/"}
        ledger.create_task(name, PROJECT, name)
        with ledger._write() as db:
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps({"availability_target": target}), name))
        _integrate_availability_card(ledger, repo, state, name, name + "-run")
        return {"project": PROJECT, "target": target,
                "commands": {phase: [sys.executable] for phase in workspace._PHASES},
                "assertions": {name: {"spec_version": 1, "scenarios": ["original"]}}}

    def host_call(plan, phase, ctx, directory, **options):
        name = plan["target"]["environment"]
        if phase == "prepare":
            if name == "cold":
                assert not copying.is_set(), "the original target is already preparing"
                copying.set()
                assert finish.wait(15)
            return {"commit": ctx["commit"]}
        if phase == "quiescent":
            return {"idle": True}
        if phase == "activate":
            served[name] = ctx["commit"]
        proof = {"target": plan["target"], "commit": served[name]}
        if phase == "readback":
            readbacks.append(name)
            proof["tasks"] = {name: {"original": {"status": "passed", "evidence": served[name]}}}
        return proof

    monkeypatch.setattr(workspace, "_host_call", host_call)
    cold = plan("cold", 8770)
    with ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(publish_workspace, ledger, {"workspace_releases": [cold]})
        try:
            assert copying.wait(5)
            engine = plan("engine", 8765)
            settings = {"workspace_releases": [cold, engine]}
            cold_tick, engine_tick = publish_workspace(ledger, settings)["targets"]
            assert cold_tick["status"] == "busy"
            assert engine_tick["status"] == "readback"
            assert not pending.done()
            assert readbacks == ["engine"]
        finally:
            finish.set()
        assert pending.result()["targets"][0]["status"] == "readback"

    assert [target["status"] for target in publish_workspace(ledger, settings)["targets"]] == ["idle", "idle"]
    assert readbacks == ["engine", "cold"]
    with closing(ledger._connect()) as db:
        receipts = db.execute("""SELECT task_id, count(*) FROM evidences WHERE kind='target_availability'
            GROUP BY task_id ORDER BY task_id""")
        assert [tuple(receipt) for receipt in receipts] == [("cold", 1), ("engine", 1)]


@pytest.mark.parametrize("specific", [False, True])
def test_workspace_release_uses_verified_default_for_unregistered_cards(isolated, monkeypatch, specific):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    live = _git(repo, "rev-parse", "HEAD").stdout.strip()
    target = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8765/api/projects"}
    plan = {"project": PROJECT, "target": target, "commands": {"readback": [sys.executable]},
            "assertions": {}, "default_assertions": ["default-target-health"],
            "launchd": {"component": "engine", "agents": [str(state / "console"), str(state / "daemon")],
                        "releases_dir": str(state), "staging_dir": str(state),
                        "sessions_db": str(state / "sessions.sqlite3"), "health_url": target["entrypoint"]}}
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    for name in ("unregistered", "second"):
        ledger.create_task(name, PROJECT, name)
        with ledger._write() as db:
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?",
                       (json.dumps({"availability_target": target}), name))
        _integrate_availability_card(ledger, repo, state, name, name + "-run")

    integration = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
    if specific:
        plan["assertions"]["second"] = {"spec_version": 1, "scenarios": ["original-business-result"]}
    called = []

    def host(_plan, phase, ctx, _directory, **_kwargs):
        nonlocal live
        if phase == "health":
            return {"commit": live, "target": target}
        if phase == "prepare":
            return {"commit": ctx["commit"]}
        if phase == "quiescent":
            return {"idle": True}
        if phase == "activate":
            live = ctx["commit"]
            return {}
        assert phase == "readback"
        assert ctx["observed_commit"] == integration == live
        assert [(card["id"], card["scenarios"]) for card in ctx["cards"]] == [
            ("second", ["original-business-result"])]
        called.append(phase)
        return {"commit": live, "target": target, "tasks": {
            "second": {"original-business-result": {"status": "passed", "evidence": "specific receipt"}}
        }}

    monkeypatch.setattr(workspace, "_host_call", host)
    result = publish_workspace(ledger, {"workspace_releases": [plan]})["targets"][0]
    assert result["outcomes"] == {"unregistered": "passed", "second": "passed"}
    assert result["commit"] == integration
    assert called == (["readback"] if specific else [])
    proof = json.loads(Path(result["evidence"]).read_text())
    assert "HTTP 200" in proof["report"]["tasks"]["unregistered"]["default-target-health"]["evidence"]
    with closing(ledger._connect()) as db:
        for name in ("unregistered", "second"):
            row = db.execute("SELECT * FROM tasks WHERE id=?", (name,)).fetchone()
            current = availability(db, row, json.loads(row["policy_override_json"]))
            assert current["status"] == "available" and current["observed_commit"] == integration
    assert publish_workspace(ledger, {"workspace_releases": [plan]})["targets"][0]["status"] == "idle"



def test_engine_release_keeps_manual_t3_sessions_running(isolated):
    from autoloop_engine.release import launchd

    state, _ = isolated
    sessions = state / "sessions.sqlite3"
    with closing(sqlite3.connect(sessions)) as db, db:
        db.execute("CREATE TABLE orchestration_v2_projection_runs (status TEXT)")
        db.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('running')")
    ctx = {"ledger": str(state / "ledger.sqlite3")}
    for component, idle in (("engine", True), ("t3", False)):
        plan = {"launchd": {"component": component, "sessions_db": str(sessions)}}
        assert launchd.quiescent(plan, ctx, state) == {"idle": idle}

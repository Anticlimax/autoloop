import json
import sys
from contextlib import closing
from pathlib import Path

from test_project_asset_workflow import (
    CUSTOM,
    FACT,
    commit_assets,
    http,  # noqa: F401
    project,  # noqa: F401
    queue_attempt,
)

from autoloop_engine.bots.storage import local_git
from autoloop_engine.daemon.execution_mode import workspace_request
from autoloop_engine.models import ProjectBot
from autoloop_engine.web_api import workspace_runs
from autoloop_engine.web_api.viewmodels import public_key

ORIGINAL = "inventory-original"
PROFILE = "warehouse-fixture"
HEADER = "## 自动验收事实（宿主账本）"
MARKER = "启用隔离库存驱动"


def card(ledger, identifier):
    with closing(ledger._connect()) as db:
        row = db.execute("SELECT * FROM tasks WHERE id=?", (identifier,)).fetchone()
    return row, json.loads(row["policy_override_json"])


def set_card(ledger, identifier, policy, *, state="Done"):
    with ledger._write() as db:
        db.execute("UPDATE tasks SET state=?,policy_override_json=? WHERE id=?",
                   (state, json.dumps(policy), identifier))


def start_original(ledger, model, tmp_path):
    check = tmp_path / "warehouse_check.py"
    check.write_text(
        """import os
from pathlib import Path

ready = "fixed" in Path("app/main.py").read_text()
first = '<testcase name="test_inventory[W01]">'
first += '' if ready else '<failure message="wrong quantity returned"/>'
first += '</testcase>'
second = '<testcase name="test_inventory[W02]"/>'
Path(os.environ["AUTOLOOP_JUNIT"]).write_text("<testsuite>" + first + second + "</testsuite>")
raise SystemExit(0 if ready else 1)
"""
    )
    profile = {
        "revision": "isolated-v1",
        "probe": ["/usr/bin/true"],
        "command": [sys.executable, str(check)],
        "scenarios": ["W01", "W02"],
        "host_only": True,
        "reuse_pass": True,
    }
    ledger.create_task(ORIGINAL, model.id, "Check warehouse quantities")
    row, policy = card(ledger, ORIGINAL)
    job = workspace_request(row, model.id, "initial", {"provider": "host"})
    policy.update(intent="verify", task_number="STOCK-015", workspace_run=job,
                  verification_profile=PROFILE, target_environment=MARKER)
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {PROFILE: profile}}), model.id))
    set_card(ledger, ORIGINAL, policy, state="Ready")
    assert workspace_runs.poll(ledger) == {"jobs": []}
    workspace_runs._reconcile_delivery(ledger, ORIGINAL, job["thread"])
    _, result = card(ledger, ORIGINAL)
    assert result["workspace_run"]["outcome"]["status"] == "failed"
    with closing(ledger._connect()) as db:
        [fix] = db.execute("SELECT id FROM tasks WHERE source_type='verification_defect'").fetchone()
    return fix, profile


def try_repair(ledger, model, fix, checkout, *, passed):
    repo = Path(model.repo_path)
    local_git(repo, "worktree", "add", "--quiet", "--detach", str(checkout), "main")
    commit_assets(checkout, **{"app/main.py": "'fixed'\n" if passed else "'still wrong'\n"})
    row, policy = card(ledger, fix)
    job = workspace_request(row, model.id, checkout.name, {"provider": "codex"})
    policy.update(workspace_run=job, task_number="STOCK-016")
    set_card(ledger, fix, policy, state="Ready")
    [launch] = workspace_runs.poll(ledger)["jobs"]
    assert launch["task"] == fix
    posted = {
        "task": fix, "thread": job["thread"], "run": checkout.name, "status": "review",
        "delivery": {"worktree": str(checkout), "message": {"id": "summary", "preview": "模型声称全数通过"}},
    }
    assert workspace_runs.report(ledger, posted)["status"] == "checking"
    workspace_runs._reconcile_delivery(ledger, fix, job["thread"])
    _, result = card(ledger, fix)
    assert result["workspace_run"]["status"] == ("done" if passed else "failed")
    return result


def test_host_receipts_reach_memory_planning_and_only_relevant_launches(
    project, http, monkeypatch, tmp_path  # noqa: F811
):
    ledger, store, model = project
    bot = store.initialize(model)
    correct_commit = commit_assets(bot.root, **{"SOUL.md": CUSTOM, "MEMORY.md": FACT})
    memory_api = f"/api/projects/{model.slug}/memory"
    planning_api = f"/api/projects/{model.slug}/planning-context"
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)

    fix, profile = start_original(ledger, model, tmp_path)
    assert http(memory_api)["memory"] == FACT
    assert "verification_facts" not in http(planning_api)["project_assets"]
    try_repair(ledger, model, fix, tmp_path / "failed-repair", passed=False)
    assert http(memory_api)["memory"] == FACT

    repair = try_repair(ledger, model, fix, tmp_path / "passed-repair", passed=True)
    memory = http(memory_api)
    planning = http(planning_api)["project_assets"]
    facts = planning["verification_facts"]
    assert memory["memory"] == f"{FACT}\n\n{facts}" and memory["soul"] == CUSTOM
    assert planning["commit"] == correct_commit
    assert {"path": "MEMORY.md", "text": FACT} in planning["assets"]
    assert facts.count(HEADER) == facts.count("修复复验") == 1
    for match in ("STOCK-015", "STOCK-016", public_key(fix), "W01", "首次 1/2",
                  "修复复验 2/2", "2026-12-05", MARKER, PROFILE, "isolated-v1",
                  repair["workspace_run"]["reviewed_tree"]):
        assert match in facts
    assert facts.count("scenarios.xml") == 2
    assert "模型声称" not in facts and "wrong quantity returned" not in facts
    assert http(memory_api) == memory and http(planning_api)["project_assets"] == planning
    assert (bot.root / "MEMORY.md").read_text() == FACT
    assert (bot.root / "SOUL.md").read_text() == CUSTOM
    assert local_git(bot.root, "status", "--porcelain") == b""
    parked_bot = bot.root.rename(tmp_path / "parked-bot")
    assert http(memory_api)["memory"] == facts
    assert http(planning_api)["project_assets"]["verification_facts"] == facts
    parked_bot.rename(bot.root)

    # Accept older cards written before source binding and host fingerprint fields existed.
    _, original_policy = card(ledger, ORIGINAL)
    legacy_repair = json.loads(json.dumps(repair))
    legacy_repair.pop("verification_origin")
    legacy_repair["workspace_run"].pop("profile_environment")
    set_card(ledger, fix, legacy_repair)
    assert http(memory_api) == memory
    set_card(ledger, fix, repair)

    for change in (
        {"status": "failed"},
        {"profile_key": "a different command or probe"},
        {"profile_environment": "a different observed host"},
        {"evidence": "/tmp/model-said-it-passed.log"},
    ):
        set_card(ledger, fix, {**repair, "workspace_run": {**repair["workspace_run"], **change}})
        assert http(memory_api)["memory"] == FACT
        assert "verification_facts" not in http(planning_api)["project_assets"]
    set_card(ledger, fix, {**repair, "target_environment": "another database"})
    assert http(memory_api)["memory"] == FACT
    set_card(ledger, fix, repair)
    original_xml = Path(original_policy["workspace_run"]["evidence"]).with_name("scenarios.xml")
    parked = original_xml.rename(original_xml.with_suffix(".missing"))
    assert http(memory_api)["memory"] == FACT
    parked.rename(original_xml)
    assert http(memory_api) == memory

    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {PROFILE: {**profile, "revision": "next"}}}), model.id))
    assert http(memory_api)["memory"] == FACT
    with ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=? WHERE id=?",
                   (json.dumps({"verification_profiles": {PROFILE: profile}}), model.id))

    other = ProjectBot("another", "another", "Another", "another-client", model.repo_path,
                       "main", "autoloop/integration")
    ledger.create_project(other)
    store.initialize(other)
    with ledger._write() as db:
        db.execute("UPDATE tasks SET project_id=?,client_scope=? WHERE id=?",
                   (other.id, other.client_scope, fix))
    assert HEADER not in (http("/api/projects/another/memory")["memory"] or "")
    assert http(memory_api)["memory"] == FACT
    with ledger._write() as db:
        db.execute("UPDATE tasks SET project_id=?,client_scope=?,write_scope_json=? WHERE id=?",
                   (model.id, model.client_scope, '["app/main.py"]', fix))

    queue_attempt(ledger, model, "unrelated", ["docs"])
    [launch] = http("/api/workspace/poll", {})["jobs"]
    assert HEADER not in launch["request"]
    binding = {key: launch[key] for key in ("task", "thread", "attempt")}
    http("/api/workspace/report", {**binding, "status": "stopped"})
    queue_attempt(ledger, model, "related", ["app"])
    [launch] = http("/api/workspace/poll", {})["jobs"]
    assert facts in launch["request"]
    binding = {key: launch[key] for key in ("task", "thread", "attempt")}
    http("/api/workspace/report", {**binding, "run": "active", "status": "running"})
    def unexpected_read(*args, **kwargs):
        raise AssertionError("running tasks must not read receipt facts")

    monkeypatch.setattr(workspace_runs, "receipt_facts", unexpected_read)
    [running] = http("/api/workspace/poll", {})["jobs"]
    assert running["status"] == "running" and HEADER not in running["request"]

    for identifier in (fix, ORIGINAL):
        row, _ = card(ledger, identifier)
        ledger.revise_task(identifier, expected_version=row["version"], changed_by="owner",
                           change_reason="new regression assertion", diff={},
                           acceptance_criteria=[{"id": "new-regression"}])
        assert http(memory_api)["memory"] == FACT
        with ledger._write() as db:
            db.execute("UPDATE tasks SET state='Done' WHERE id=?", (identifier,))
        # A stale status or copied receipt cannot certify the revised specification.
        assert http(memory_api)["memory"] == FACT
        with ledger._write() as db:
            db.execute("UPDATE tasks SET spec_version=? WHERE id=?", (row["spec_version"], identifier))

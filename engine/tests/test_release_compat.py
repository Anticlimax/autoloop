import json
import sys
from contextlib import closing
from pathlib import Path

import pytest
from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_web_api import running_server
from test_workspace_delivery import _integrate_availability_card

from autoloop_engine.db import Ledger
from autoloop_engine.merge.worktree import _git
from autoloop_engine.planner.target_availability import availability
from autoloop_engine.release import workspace
from autoloop_engine.release.drain import active_drain
from autoloop_engine.web_api import server, workspace_runs


def _commit_versions(repo, engine, t3):
    for relative, source in (
        ("src/autoloop_engine/web_api/server.py", f"_WORKSPACE_CONTRACT_VERSION = {engine}\n"),
        ("apps/server/src/autoloop/taskSessions.ts", "// legacy T3\n" if t3 is None else
         f"export const WORKSPACE_CONTRACT_VERSION = {t3} as const;\n"),
    ):
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    _git(repo, "add", ".")
    _git(repo, "commit", "--allow-empty", "-m", "declare workspace versions")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("component, engine_major, t3_major, expected", [
    ("engine", 2, 1, "incompatible"),
    ("engine", 2, 2, "compatible"),
    ("engine", 2, None, "unknown"),
    ("t3", 1, 2, "incompatible"),
    ("t3", 2, 2, "compatible"),
    ("t3", 1, None, "unknown"),
    ("t3", None, 2, "unknown"),
])
def test_workspace_release_checks_candidate_against_live_peer(
    isolated, monkeypatch, caplog, component, engine_major, t3_major, expected,  # noqa: F811
):
    state, repo = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    monkeypatch.setattr(workspace_runs, "_schedule_review", lambda *args: None)
    monkeypatch.setattr(server, "_WORKSPACE_CONTRACT_VERSION", engine_major)

    base = _commit_versions(repo, 1, t3_major if component == "engine" else 1)
    revision = _commit_versions(repo, engine_major if component == "engine" else 1,
                                engine_major if component == "engine" else t3_major)
    _git(repo, "update-ref", "refs/heads/autoloop/integration", revision)
    live = {"engine": base, "t3": base}
    events = []

    def host_call(plan, phase, ctx, directory, **options):
        name = plan["launchd"]["component"]
        if phase == "health":
            return {"commit": live[name], "target": plan["target"]}
        events.append((name, phase))
        if phase == "prepare":
            return {"commit": ctx["commit"]}
        if phase == "quiescent":
            return {"idle": True}
        assert phase == "activate"
        assert ctx["protocol_compatibility"]["status"] != "incompatible"
        live[name] = ctx["commit"]
        return {}

    monkeypatch.setattr(workspace, "_host_call", host_call)

    def plan(name, entrypoint):
        return {
            "project": PROJECT,
            "target": {"environment": "formal_workbench", "entrypoint": entrypoint},
            "commands": {"readback": [sys.executable]},
            "assertions": {},
            "default_assertions": ["default-target-health"],
            "launchd": {
                "component": name,
                "agents": [str(state / "console"), str(state / "daemon")] if name == "engine" else [str(state / "t3")],
                "releases_dir": str(state),
                "staging_dir": str(state),
                "sessions_db": str(state / "sessions.sqlite3"),
                "health_url": entrypoint,
            },
        }

    with running_server(ledger) as port:
        plans = {"engine": plan("engine", f"http://127.0.0.1:{port}/api/projects"),
                 "t3": plan("t3", "http://127.0.0.1:8770/autoloop")}
        candidate = plans[component]
        ledger.create_task("release", PROJECT, "release")
        policy = {"availability_target": candidate["target"]}
        with ledger._write() as db:
            db.execute("UPDATE tasks SET policy_override_json=? WHERE id='release'", (json.dumps(policy),))
        _integrate_availability_card(ledger, repo, state, "release", "release-run")
        integration = _git(repo, "rev-parse", "autoloop/integration").stdout.strip()
        settings = {"workspace_releases": list(plans.values())}

        def publish():
            return next(result for result in workspace.publish_workspace(ledger, settings)["targets"]
                        if result["target"] == candidate["target"])

        result = publish()
        receipt = json.loads(Path(result["evidence"]).read_text())
        compat = receipt["protocol_compatibility"]
        assert (compat["status"], compat["engine_major"], compat["t3_major"]) == (expected, engine_major, t3_major)
        assert active_drain(ledger, ledger._clock()) is None
        assert not list((state / "workspace-releases").glob("*/switch.json"))

        if expected == "incompatible":
            assert result["status"] == receipt["phase"] == "protocol_incompatible"
            assert result["error"] == receipt["error"] == compat["error"]
            assert f"Engine v{engine_major}, T3 v{t3_major}" in result["error"]
            assert live[component] == base
            assert events == [(component, "prepare"), (component, "quiescent")]
            with closing(ledger._connect()) as db:
                task = db.execute("SELECT * FROM tasks WHERE id='release'").fetchone()
                current = availability(db, task, policy)
                assert current["status"] == "waiting_for_availability"
                assert current["release"]["error"] == result["error"]

            # The next tick rechecks the running peer and can use the same prepared release.
            if component == "engine":
                live["t3"] = revision
            else:
                monkeypatch.setattr(server, "_WORKSPACE_CONTRACT_VERSION", t3_major)
            result = publish()
            assert events.count((component, "prepare")) == 1

        assert result["status"] == "readback"
        assert result["outcomes"] == {"release": "passed"}
        assert live[component] == integration
        assert events.count((component, "activate")) == 1
        if expected == "unknown":
            assert compat["warning"] in caplog.text
        else:
            assert "compatibility unknown" not in caplog.text

import json
import plistlib
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

from autoloop_engine.release import launchd, t3_server, workspace
from autoloop_engine.release.contracts import DEFAULT_HEALTH
from autoloop_engine.release.hosts.commands import CommandReleaseHost
from autoloop_engine.release.hosts.t3 import t3_server as native_release
from autoloop_engine.release.hosts.t3.t3_dependencies import DEPENDENCY_REFERENCE

BASE = "a" * 40
CANDIDATE = "b" * 40
TARGET = {"environment": "formal_workbench", "entrypoint": "http://127.0.0.1:8765/api/projects"}


def _command(source):
    return [sys.executable, "-c", source]


def _plan():
    unused = _command("raise SystemExit(1)")
    return {
        "project": "engine",
        "target": TARGET,
        "assertions": {"card": {"spec_version": 1, "scenarios": ["original"]}},
        "commands": {phase: unused for phase in (
            "health", "prepare", "quiescent", "activate", "rollback", "readback",
        )},
    }


def test_command_host_reads_exact_version_and_restores_previous_version(tmp_path):
    current = tmp_path / "current"
    current.write_text(CANDIDATE)
    plan = _plan()
    plan["commands"].update(
        health=_command(
            "import json, sys; from pathlib import Path; ctx = json.load(sys.stdin); "
            "print(json.dumps(dict(target=ctx['target'], commit=Path('current').read_text())))"
        ),
        readback=_command(
            "import json, sys; ctx = json.load(sys.stdin); "
            "print(json.dumps(dict(target=ctx['target'], commit=ctx['observed_commit'], tasks={"
            "'card': {'original': {'status': 'failed', 'evidence': 'record missing'}}})))"
        ),
        rollback=_command(
            "import json, sys; from pathlib import Path; "
            "Path('current').write_text(json.load(sys.stdin)['previous_commit']); print('{}')"
        ),
    )
    ctx = {"target": TARGET, "commit": CANDIDATE, "observed_commit": CANDIDATE,
           "previous_commit": BASE}

    assert type(workspace.release_host(plan)) is CommandReleaseHost
    workspace._host_plan(plan)
    assert workspace._health(plan, ctx, tmp_path) == CANDIDATE
    assert workspace._readback(plan, ctx, tmp_path)["tasks"]["card"]["original"]["status"] == "failed"
    workspace._host_call(plan, "rollback", ctx, tmp_path)
    assert workspace._health(plan, ctx, tmp_path) == BASE

    with pytest.raises(ValueError, match="different live release or target"):
        workspace._readback(plan, {**ctx, "target": {**TARGET, "entrypoint": "http://localhost/other"}}, tmp_path)


def test_native_host_uses_original_settings_and_target_health(tmp_path, monkeypatch):
    plan = _plan()
    plan["commands"] = {"readback": plan["commands"]["readback"]}
    plan["default_assertions"] = [DEFAULT_HEALTH]
    plan["launchd"] = {
        "component": "engine",
        "agents": [str(tmp_path / name) for name in ("console.plist", "daemon.plist")],
        "releases_dir": str(tmp_path),
        "staging_dir": str(tmp_path / "staging"),
        "sessions_db": str(tmp_path / "sessions.sqlite3"),
        "health_url": TARGET["entrypoint"],
    }
    monkeypatch.setitem(launchd.PHASES, "health", lambda *_: {"target": TARGET, "commit": BASE})

    assert workspace._host_plan(plan) is plan
    assert workspace._health(plan, {}, tmp_path) == BASE
    assert TARGET["entrypoint"] in workspace.release_host(plan).default_health_evidence(
        {"target": TARGET, "commit": BASE}
    )

    plan["launchd"]["health_url"] += "/other"
    with pytest.raises(ValueError, match="exact target entrypoint"):
        workspace._host_plan(plan)


def test_installed_release_command_keeps_registered_dependency(tmp_path):
    releases = tmp_path / "releases"
    provider = releases / BASE
    active = releases / CANDIDATE
    expired = releases / ("d" * 40)
    provider.mkdir(parents=True)
    active.mkdir()
    expired.mkdir()
    (active / DEPENDENCY_REFERENCE).write_text(json.dumps({
        "commit": BASE, "device": 1, "inode": 2, "lock_sha256": "c" * 64,
    }))
    agent = tmp_path / "service.plist"
    agent.write_bytes(plistlib.dumps({"Label": "fixture", "WorkingDirectory": str(active)}))
    executable = Path(sysconfig.get_path("scripts")) / "autoloop-t3-release"
    result = subprocess.run(
        [str(executable), "--launch-agent", str(agent), "--releases-dir", str(releases),
         "gc", "--apply", "--keep", "1"],
        check=True, capture_output=True, text=True, cwd=tmp_path,
    )

    assert t3_server is native_release
    retained = json.loads(result.stdout)["releases"][0]["retained"]
    assert any(record["name"] == BASE and record["reason"] == "registered_t3_dependency"
               and record["referenced_by"] == [CANDIDATE] for record in retained)
    assert provider.is_dir()
    assert not expired.exists()


def test_release_core_has_no_native_packaging_or_service_implementation():
    root = Path(workspace.__file__).parent
    adapter = root / "hosts" / "t3"
    for source in sorted(root.rglob("*.py")):
        if not source.is_relative_to(adapter):
            assert all(term not in source.read_text().lower() for term in ("pnpm", "launchd")), source

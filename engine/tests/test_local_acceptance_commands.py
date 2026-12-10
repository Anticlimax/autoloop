import json
import shutil

import pytest

from autoloop_engine.daemon.assertions import acceptance_checks
from autoloop_engine.planner.delivery_contract import workspace_host_check, workspace_host_check_note
from autoloop_engine.web_api.workspace_checks import _run_workspace_commands


def test_uninstalled_command_can_start_then_run_from_candidate(tmp_path, monkeypatch):
    argv = ["vp", "run", "typecheck"]
    criterion = {"id": "typecheck", "method": "command", "argv": argv,
                 "operator": "exit_code", "expected": 0}
    row = {"id": "test", "spec_version": 1, "source_type": "manual", "execution_mode": None, "task_number": None, "write_scope_json": "[]",
           "acceptance_criteria_json": json.dumps([criterion])}
    policy = {"intent": "change_behavior", "deliverable": "code"}
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    entry = workspace_host_check(row, policy, {})
    assert entry["commands"] == [argv]
    assert workspace_host_check_note(row, policy, {}, entry=entry) == ""
    checks, missing = acceptance_checks(row["acceptance_criteria_json"], ())
    assert not missing and checks[0].argv == tuple(argv)

    monkeypatch.setattr("autoloop_engine.web_api.workspace_checks._checkout_intact", lambda *_: True)
    log = tmp_path / "checks.log"
    result = _run_workspace_commands(tmp_path, "head", [argv], log)
    assert result["failure_kind"] == "environment"
    assert "vp" in log.read_text()
    tool = tmp_path / "node_modules/.bin/vp"
    tool.parent.mkdir(parents=True)
    tool.write_text('#!/bin/sh\n[ "$1" = run ] && [ "$2" = typecheck ]\n')
    tool.chmod(0o755)
    assert _run_workspace_commands(tmp_path, "head", [argv], log) is None


@pytest.mark.skipif(not shutil.which("npm"), reason="npm unavailable")
def test_npm_test_prepares_candidate_dependencies_from_the_lockfile(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate"
    fixture = candidate / "fixture-check"
    fixture.mkdir(parents=True)
    package = {"name": "fixture-check", "version": "1.0.0", "main": "index.cjs"}
    (fixture / "package.json").write_text(json.dumps(package))
    (fixture / "index.cjs").write_text("module.exports = true;\n")
    project = {"name": "candidate", "dependencies": {"fixture-check": "file:fixture-check"}}
    (candidate / "test.cjs").write_text("if (!require('fixture-check')) process.exit(1);\n")
    (candidate / "package.json").write_text(json.dumps({
        **project,
        "scripts": {"test": "node test.cjs"},
    }))
    lock = candidate / "package-lock.json"
    lock.write_text(json.dumps({
        "name": project["name"],
        "lockfileVersion": 3,
        "requires": True,
        "packages": {
            "": project,
            "fixture-check": {"version": package["version"]},
            "node_modules/fixture-check": {"resolved": "fixture-check", "link": True},
        },
    }))
    original_lock = lock.read_bytes()
    (candidate / ".npmrc").write_text("offline=true\naudit=false\nfund=false\n")
    monkeypatch.setattr("autoloop_engine.web_api.workspace_checks._checkout_intact", lambda *_: True)
    log = tmp_path / "checks.log"
    assert _run_workspace_commands(candidate, "head", [("npm", "test")], log) is None
    assert (candidate / "node_modules" / "fixture-check").is_dir()
    assert lock.read_bytes() == original_lock
    assert json.loads(log.read_text().splitlines()[1]) == ["npm", "test"]


def test_new_command_binds_but_sandboxed_writes_cannot_escape(tmp_path, monkeypatch):
    outside = tmp_path / "external-record"
    checkout = tmp_path / "candidate"
    checkout.mkdir()
    criterion = {"id": "external-action", "method": "command", "argv": ["/usr/bin/touch", str(outside)],
                 "operator": "exit_code", "expected": 0}
    content = json.dumps([criterion])
    row = {"id": "test", "spec_version": 1, "write_scope_json": "[]", "acceptance_criteria_json": content}
    assert workspace_host_check(row, {}, {})["commands"] == [criterion["argv"]]
    checks, missing = acceptance_checks(content, (), project={})
    assert not missing and checks[0].argv == tuple(criterion["argv"])
    monkeypatch.setattr("autoloop_engine.web_api.workspace_checks._checkout_intact", lambda *_: True)
    assert _run_workspace_commands(checkout, "head", [criterion["argv"]], tmp_path / "checks.log")
    assert not outside.exists()
    script = checkout / "check"
    script.write_text('#!/bin/sh\n/usr/bin/touch "$1"\n')
    script.chmod(0o755)
    monkeypatch.setattr("autoloop_engine.web_api.workspace_checks._checkout_intact", lambda *_: True)
    for argv in (["./check", str(outside)], ["/usr/bin/env", str(script), str(outside)]):
        failure = _run_workspace_commands(checkout, "head", [argv], tmp_path / "checks.log")
        assert failure and not outside.exists()


def test_candidate_tool_resolution_uses_only_the_reviewed_checkout(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from autoloop_engine.daemon.assertions import assertion_argv

    root = tmp_path / "candidate"
    root.mkdir()
    tools = tmp_path / "ambient"
    tools.mkdir()
    executable = tools / "fixture-command"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    with pytest.raises(FileNotFoundError):
        assertion_argv(("fixture-command",), SimpleNamespace(worktree=root))
    (root / "approved").symlink_to(executable)
    with pytest.raises(PermissionError):
        assertion_argv(("./approved",), SimpleNamespace(worktree=root))


def test_exact_project_test_driver_runs_with_its_registered_runtime(tmp_path, monkeypatch):
    from autoloop_engine.web_api.workspace_checks import _workspace_command

    checkout = tmp_path / "candidate"
    checkout.mkdir()
    marker = tmp_path / "private-fixture"
    marker.write_text("fixture only")
    script = tmp_path / "host-driver"
    script.write_text(f'if cat "{marker}" >/dev/null 2>&1; then exit 82; fi\ncat value\n')
    (checkout / "value").write_text("original")
    command = ["/bin/sh", str(script)]
    policy = {"panel_checks": [{"paths": [], "argv": command, "runtime_rule": "vp"}],
              "panel_check_rules": {"vp": "/fixture/vp"}}
    with (tmp_path / "result").open("wb") as log:
        assert _workspace_command(command, checkout, log, 5, policy) == 0
    assert b"original" in (tmp_path / "result").read_bytes()


def test_shell_project_scripts_use_host_tools_and_stop_at_original_failure(tmp_path, monkeypatch):
    from autoloop_engine.web_api.workspace_checks import _project_command

    tree = tmp_path / "repo"
    tree.mkdir()
    (tree / "package.json").write_text(json.dumps({"scripts": {"build": "build", "test": "test"}}))
    tools = tmp_path / "tools"
    tools.mkdir()
    manager = tools / "pnpm"
    manager.write_text('#!/bin/sh\necho "$1" >> calls\n[ "$1" != test ] || exit 23\n')
    manager.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + ":/usr/bin:/bin")
    result = _project_command(("sh", "-c", "pnpm build && pnpm test && pnpm build"), tree, 5)
    assert result.returncode == 23
    assert (tree / "calls").read_text().splitlines() == ["build", "test"]


def test_candidate_script_can_call_host_cli_without_per_card_binding(tmp_path, monkeypatch):
    from autoloop_engine.web_api.workspace_checks import _project_command

    tree = tmp_path / "candidate"
    tools = tmp_path / "host-tools"
    tree.mkdir()
    tools.mkdir()
    script = tree / "verify"
    script.write_text("#!/bin/sh\nfixture-cli\n")
    script.chmod(0o755)
    tool = tools / "fixture-cli"
    tool.write_text("#!/bin/sh\nprintf verified\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools) + ":/usr/bin:/bin")
    result = _project_command(("./verify",), tree, 5)
    assert result.returncode == 0 and result.stdout == b"verified"

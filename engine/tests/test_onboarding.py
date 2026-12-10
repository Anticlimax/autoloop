import json
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest

from autoloop_engine.cli import main
from autoloop_engine.onboarding import (
    LEGACY_AUTOMATION_ID,
    ORCA_REPO_ID,
    PROJECT_ID,
    TEST_COMMAND,
    WORKSPACE_ID,
    OrcaRepoIdentityUnavailable,
    Registration,
    _orca_repo_root,
    validate,
)

PIN = ("codex", "gpt-6.2-sol", "high")


def bindings(repo):
    return {
        "workspaces": {"jacob": {"id": WORKSPACE_ID}},
        "projects": {
            "autoloop_engine": {
                "repoPath": str(repo),
                "linearProjectId": PROJECT_ID,
                "workspace": "jacob",
                "automationId": LEGACY_AUTOMATION_ID,
                "orcaRepoId": ORCA_REPO_ID,
                "humanGateActions": ["scheduler-switch"],
            },
            "other": {"linearProjectId": "unrelated", "automationId": "other"},
        },
        "policy": {
            "allowSelfReleaseDefault": False,
            "continuation": {"integrationBranch": "autoloop/integration"},
            "models": {
                role: dict(zip(("provider", "model", "effort"), PIN, strict=True))
                for role in ("development", "independentReview")
            },
        },
    }


def settings(executable):
    route = dict(zip(("provider", "model", "effort"), PIN, strict=True))
    route.update(argv=[str(executable)], transport="acp", account="test", tools=[])
    return {
        "workspace_id": WORKSPACE_ID,
        "project_id": PROJECT_ID,
        "legacy_automation_id": LEGACY_AUTOMATION_ID,
        "scheduler_mode": "legacy-only",
        "write_paths": ["src/autoloop_engine/onboarding/__init__.py"],
        "verification_tier": "T2",
        "independent_review": True,
        "test_command": list(TEST_COMMAND),
        "routes": {"development": route, "independentReview": deepcopy(route)},
        "allowed_accounts": {"development": ["test"], "independentReview": ["test"]},
    }


@pytest.mark.parametrize(
    "field,value",
    [
        ("workspace_id", "other"),
        ("project_id", "other"),
        ("legacy_automation_id", "other"),
        ("scheduler_mode", "auto-claim"),
        ("write_paths", ["src/autoloop_engine/daemon/api.py"]),
        ("write_paths", ["src/autoloop_engine/onboarding/../db/schema.py"]),
        ("write_paths", ["src/autoloop_engine/onboarding/.git/config"]),
        ("write_paths", ["tests/test_onboarding.py/extra"]),
        ("write_paths", ["src/autoloop_engine/onboarding-other/file"]),
        ("independent_review", False),
        ("test_command", ["python", "-c", "print(1)"]),
    ],
)
def test_registration_policy_is_project_scoped(field, value):
    registration = Registration.from_bindings(bindings(Path("/repo")))
    declaration = settings(Path("/bin/test-acp"))
    assert validate(registration, declaration)["development"].model == PIN[1]
    declaration[field] = value
    with pytest.raises(ValueError):
        validate(registration, declaration)


def test_identity_and_runner_permissions():
    registry = bindings(Path("/repo"))
    registry["projects"]["other"]["automationId"] = LEGACY_AUTOMATION_ID
    with pytest.raises(ValueError, match="binding"):
        Registration.from_bindings(registry)
    registration = Registration.from_bindings(bindings(Path("/repo")))
    for field, value in (
        ("argv", ["/usr/local/bin/orca"]),
        ("transport", "orca"),
        ("model", "unapproved-model"),
        ("account", "other-account"),
    ):
        declaration = settings(Path("/bin/test-acp"))
        declaration["routes"]["development"][field] = value
        with pytest.raises(ValueError):
            validate(registration, declaration)


@pytest.mark.parametrize(
    "response",
    [
        b"not JSON",
        b'{"ok":false}',
        b'{"ok":true,"result":{"repo":{"id":"other","kind":"git","path":"/"}}}',
    ],
)
def test_orca_repo_lookup_rejects_untrusted_response(monkeypatch, response):
    def check_output(command, *, timeout, stderr):
        assert command == (
            "orca",
            "repo",
            "show",
            "--repo",
            f"id:{ORCA_REPO_ID}",
            "--environment",
            "local",
            "--json",
        )
        return response

    monkeypatch.delenv("ORCA_CLI_COMMAND", raising=False)
    monkeypatch.setattr(subprocess, "check_output", check_output)
    with pytest.raises(OrcaRepoIdentityUnavailable):
        _orca_repo_root()


@pytest.mark.slow
def test_preflight_reads_real_git_without_running_acp_or_touching_state(
    tmp_path, capsys, monkeypatch
):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    git("init", "-b", "main")
    git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    git("branch", "autoloop/integration")
    orca = tmp_path / "orca"
    response = json.dumps(
        {
            "ok": True,
            "result": {"repo": {"id": ORCA_REPO_ID, "kind": "git", "path": str(repo)}},
        }
    )
    orca.write_text(f"#!/bin/sh\nprintf '%s\\n' '{response}'\n")
    orca.chmod(0o700)
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(orca))
    registry = tmp_path / "bindings.json"
    alias = tmp_path / "repo-alias"
    alias.symlink_to(repo, target_is_directory=True)
    registry.write_text(json.dumps(bindings(alias)))
    executable = tmp_path / "test-acp"
    marker = tmp_path / "execution-marker"
    executable.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
    executable.chmod(0o700)
    config = tmp_path / "settings.json"
    config.write_text(json.dumps(settings(executable)))
    config.chmod(0o600)
    argv = [
        "onboarding",
        "preflight",
        "--bindings",
        str(registry),
        "--settings",
        str(config),
    ]
    refs = git("show-ref")
    for _ in range(2):
        assert main(argv) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["integration_commit"] == git("rev-parse", "HEAD")
        assert result["runner_startup"] == "pending"
    assert git("show-ref") == refs
    assert git("status", "--porcelain") == ""
    assert not marker.exists()
    assert not list(tmp_path.rglob("*.sqlite3"))
    other = tmp_path / "other"
    git("clone", "--quiet", str(repo), str(other))
    subprocess.run(
        ["git", "-C", str(other), "branch", "autoloop/integration"], check=True
    )
    registry.write_text(json.dumps(bindings(other)))
    for _ in range(2):
        assert main(argv) == 1
        failed = capsys.readouterr()
        assert not failed.out
        assert json.loads(failed.err)["error"] == "OrcaRepoIdentityMismatch"
    registry.write_text(json.dumps(bindings(alias)))
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(tmp_path / "missing-orca"))
    assert main(argv) == 1
    failed = capsys.readouterr()
    assert not failed.out
    assert json.loads(failed.err)["error"] == "OrcaRepoIdentityUnavailable"
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(orca))
    (repo / "src").symlink_to(tmp_path)
    assert main(argv) == 1
    (repo / "src").unlink()
    git("checkout", "autoloop/integration")
    assert main(argv) == 1

"""Trusted baseline profiles for the included AutoLoop projects."""

import shutil
import sys
from pathlib import Path

# A project regression suite is distinct from a card's business assertions.
# Use commands that can run against a detached checkout without starting live services.
PROJECT_SUITES = {
    "autoloop-engine": (
        "engine-foundations", "uv", "run", "--no-project", "--offline", "--with-editable", ".",
        "--with", "pytest>=8,<10", "python", "-m", "pytest", "-q", "tests/test_onboarding.py",
        "tests/test_routing_sandbox.py",
    ),
    "t3code-autoloop": (
        "workbench-session-phase", "bun", "test", "apps/server/src/autoloop/taskSessionPhase.test.ts",
    ),
}


def project_verification(slug, repo_path):
    if slug not in PROJECT_SUITES:
        return None
    name, runner, *args = PROJECT_SUITES[slug]
    if runner == "project-python":
        executable = str(Path(repo_path) / ".venv" / "bin" / "python")
    elif runner in {"bun", "uv"}:
        default_dir = ".bun/bin" if runner == "bun" else ".local/bin"
        executable = shutil.which(runner) or str(Path.home() / default_dir / runner)
    else:
        executable = sys.executable
    if runner == "uv":
        args[1:1] = ["--python", sys.executable]
    argv = (executable, *args)
    if "-m" in args:
        argv = ("/usr/bin/env", "PYTHONPATH=src", *argv)
    return {"name": name, "revision": "1", "method": "command", "command": argv}

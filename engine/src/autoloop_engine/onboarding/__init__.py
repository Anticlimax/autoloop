"""Read-only registration checks for the AutoLoop Engine migration lane."""

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..merge.worktree import INTEGRATION_BRANCH
from ..models import VerificationTier
from ..routing.router import RouteTarget
from ..runners.adapters import create_adapter

WORKSPACE_ID = "f795d93d-6736-4c27-a3e3-b806af2681dc"
PROJECT_ID = "a72d9e35-2425-4f17-8898-5bd97b009b35"
LEGACY_AUTOMATION_ID = "1cce3b74-4ecf-4fc1-9e04-4ace9d7530ec"
ORCA_REPO_ID = "c18500f4-4500-4f19-ac7b-913393321737"
PROJECT_KEY = "autoloop_engine"
WRITE_DIRECTORIES = (
    "src/autoloop_engine/onboarding",
    "src/autoloop_engine/tracker_sync",
    "src/autoloop_engine/cli",
)
WRITE_DOMAINS = (
    *WRITE_DIRECTORIES,
    "tests/test_onboarding.py",
    "tests/test_tracker_import.py",
    "docs/JAC-202-onboarding.md",
)
TEST_COMMAND = (
    "python",
    "-m",
    "pytest",
    "tests/test_onboarding.py",
    "tests/test_tracker_import.py",
)
ROLES = ("development", "independentReview")


@dataclass(frozen=True)
class Registration:
    repo: Path
    default_branch: str
    integration_branch: str
    # Policy is pinned per role even when both roles use the same model.
    pins: dict[str, tuple[str, str, str]]
    write_domains: tuple[str, ...] = WRITE_DOMAINS

    @classmethod
    def from_bindings(cls, bindings: dict) -> "Registration":
        project = bindings["projects"][PROJECT_KEY]
        workspaces = bindings["workspaces"]
        policy = bindings["policy"]
        if (
            workspaces[project["workspace"]]["id"] != WORKSPACE_ID
            or project["linearProjectId"] != PROJECT_ID
            or project["automationId"] != LEGACY_AUTOMATION_ID
            or project["orcaRepoId"] != ORCA_REPO_ID
            or sum(
                p.get("linearProjectId") == PROJECT_ID
                for p in bindings["projects"].values()
            )
            != 1
            or sum(
                p.get("automationId") == LEGACY_AUTOMATION_ID
                for p in bindings["projects"].values()
            )
            != 1
            or "scheduler-switch" not in project.get("humanGateActions", [])
            or project.get("allowSelfRelease", policy["allowSelfReleaseDefault"])
            is not False
        ):
            raise ValueError("invalid AutoLoop Engine binding")
        return cls(
            Path(project["repoPath"]),
            project.get("defaultBranch", "main"),
            policy["continuation"]["integrationBranch"],
            {
                role: tuple(
                    policy["models"][role][field]
                    for field in ("provider", "model", "effort")
                )
                for role in ROLES
            },
        )


def _within(path: str, domains: tuple[str, ...]) -> bool:
    return any(
        path == domain
        or (domain in WRITE_DIRECTORIES and path.startswith(domain + "/"))
        for domain in domains
    )


def validate(registration: Registration, settings: dict) -> dict[str, RouteTarget]:
    """Validate trusted declarations without accessing Git, the Runner, or a ledger."""
    if (
        settings["workspace_id"] != WORKSPACE_ID
        or settings["project_id"] != PROJECT_ID
        or settings["legacy_automation_id"] != LEGACY_AUTOMATION_ID
        or settings["scheduler_mode"] != "legacy-only"
        or not registration.repo.is_absolute()
        or registration.integration_branch != INTEGRATION_BRANCH
        or registration.default_branch != "main"
    ):
        raise ValueError("invalid migration identity or scheduler boundary")
    if not registration.write_domains or not set(registration.write_domains) <= set(
        WRITE_DOMAINS
    ):
        raise ValueError("migration write domains exceed the approved lane")
    paths = settings["write_paths"]
    if (
        not isinstance(paths, list)
        or not paths
        or any(not isinstance(path, str) for path in paths)
        or len(paths) != len(set(paths))
    ):
        raise ValueError("require distinct write paths")
    for path in paths:
        candidate = PurePosixPath(path)
        if (
            candidate.is_absolute()
            or not path
            or candidate.as_posix() != path
            or any(part in {"..", ".git"} for part in candidate.parts)
            or not _within(path, registration.write_domains)
        ):
            raise ValueError("write path outside migration lane")
    if (
        settings["verification_tier"] != VerificationTier.T2
        or settings["independent_review"] is not True
        or settings["test_command"] != list(TEST_COMMAND)
        or set(settings["routes"]) != set(ROLES)
        or set(settings["allowed_accounts"]) != set(ROLES)
    ):
        raise ValueError("invalid test, review or route policy")

    result = {}
    for name in ROLES:
        route = settings["routes"][name]
        argv = route["argv"]
        if (
            route["transport"] != "acp"
            or not isinstance(argv, list)
            or not argv
            or not all(
                isinstance(arg, str) and arg and "\x00" not in arg for arg in argv
            )
            or not Path(argv[0]).is_absolute()
            or Path(argv[0]).name
            in {"orca", "orca-dev", "orca-ide", "bash", "sh", "zsh", "env"}
        ):
            raise ValueError("require a direct ACP executable")
        tools = route["tools"]
        if not isinstance(tools, list) or any(
            not isinstance(tool, str) or not tool for tool in tools
        ):
            raise ValueError("require an explicit tool allowlist")
        target = RouteTarget(
            route["provider"],
            route["model"],
            route["effort"],
            route["account"],
            frozenset(tools),
        )
        accounts = settings["allowed_accounts"][name]
        if (
            (target.provider, target.model, target.effort) != registration.pins[name]
            or not isinstance(target.account, str)
            or not target.account.strip()
            or not isinstance(accounts, list)
            or target.account not in accounts
        ):
            raise ValueError("model route is outside the project permissions")
        result[name] = target
    return result


class OrcaRepoIdentityUnavailable(RuntimeError):
    """The local Orca registry did not provide a usable Git repository identity."""


class OrcaRepoIdentityMismatch(ValueError):
    """The actual Git root differs from the registered Orca repository root."""


def _orca_repo_root() -> Path:
    try:
        raw = subprocess.check_output(
            (
                os.environ.get("ORCA_CLI_COMMAND") or "orca",
                "repo",
                "show",
                "--repo",
                f"id:{ORCA_REPO_ID}",
                "--environment",
                "local",
                "--json",
            ),
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
        response = json.loads(raw)
        if response["ok"] is not True:
            raise ValueError
        repo = response["result"]["repo"]
        path = Path(repo["path"])
        if (
            repo["id"] != ORCA_REPO_ID
            or repo["kind"] != "git"
            or not path.is_absolute()
        ):
            raise ValueError
        root = path.resolve(strict=True)
        if not root.is_dir():
            raise ValueError
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ):
        raise OrcaRepoIdentityUnavailable(
            "cannot verify the local Orca repository"
        ) from None
    return root


def preflight(registration: Registration, settings: dict) -> dict:
    """Check the local repo and the declared executable without launching either scheduler."""
    routes = validate(registration, settings)
    repo = registration.repo.resolve(strict=True)

    def git(*args):
        return subprocess.check_output(
            ("git", "-C", str(repo), *args),
            text=True,
            timeout=10,
            stderr=subprocess.DEVNULL,
            env={
                **{
                    key: value
                    for key, value in os.environ.items()
                    if not key.startswith("GIT_")
                },
                "GIT_OPTIONAL_LOCKS": "0",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        ).strip()

    git_root = Path(git("rev-parse", "--show-toplevel")).resolve(strict=True)
    if git_root != repo:
        raise ValueError("local repository must be its worktree root")
    if git_root != _orca_repo_root():
        raise OrcaRepoIdentityMismatch(
            "local Git root differs from the registered Orca repository"
        )
    git("rev-parse", "--verify", f"refs/heads/{registration.default_branch}^{{commit}}")
    commit = git("rev-parse", "--verify", f"refs/heads/{INTEGRATION_BRANCH}^{{commit}}")
    if (
        f"branch refs/heads/{INTEGRATION_BRANCH}"
        in git("worktree", "list", "--porcelain").splitlines()
    ):
        raise ValueError("local integration branch must be unchecked out")
    for path in settings["write_paths"]:
        candidate = repo / path
        if any(
            item.is_symlink()
            for item in (candidate, *candidate.parents)
            if item.is_relative_to(repo)
        ):
            raise ValueError("write path follows a symbolic link")
    for name, target in routes.items():
        executable, *arguments = settings["routes"][name]["argv"]
        adapter = create_adapter(
            target.provider, Path(executable), acp_args=tuple(arguments)
        )
        if (
            adapter.executable.name.startswith("orca")
            or not adapter.executable.is_file()
            or not os.access(adapter.executable, os.X_OK)
        ):
            raise ValueError("direct ACP executable unavailable")
    return {
        "project_id": PROJECT_ID,
        "workspace_id": WORKSPACE_ID,
        "orca_repo_id": ORCA_REPO_ID,
        "integration_branch": INTEGRATION_BRANCH,
        "integration_commit": commit,
        "legacy_automation_id": LEGACY_AUTOMATION_ID,
        "scheduler_mode": "legacy-only",
        "routes": {
            name: {
                "provider": target.provider,
                "model": target.model,
                "effort": target.effort,
            }
            for name, target in routes.items()
        },
        "runner_startup": "pending",
        "test_command": TEST_COMMAND,
        "verification_tier": "T2",
        "independent_review": True,
    }

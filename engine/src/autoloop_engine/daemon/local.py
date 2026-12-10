"""Private daemon state and protected assertions for workspace host checks."""

import fcntl
import json
import os
import re
import stat
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from ..db.ledger import Ledger
from ..dispatch.dispatcher import (
    Completion,
    HostExecution,
    HostState,
    HostUnavailable,
    Launch,
    Observation,
)
from ..merge.worktree import _git
from ..models import RoleProfile, WorkerRole
from ..sandbox.scanner import SecretScanner
from .service import Schedule


def private(path: Path) -> Path:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise PermissionError("daemon state must be a private local directory")
    return path


def sync_directory(path: Path) -> None:
    handle = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_record(path: Path, value: object, *, replace: bool = True) -> None:
    data = SecretScanner().json_bytes(value)
    temporary = path.with_name(f".{uuid4().hex}")
    try:
        with os.fdopen(
            os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            os.link(temporary, path)
            temporary.unlink()
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def wake(state: Path) -> None:
    try:
        fd = os.open(state / "wake", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        if stat.S_ISFIFO(os.fstat(fd).st_mode):
            os.write(fd, b"+")
    except OSError:
        pass
    finally:
        os.close(fd)


def config(path: Path) -> dict:
    info = path.lstat()
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise PermissionError("runner config must be a private local file")
    data = json.loads(path.read_text())
    from .api import scan_input

    scan_input(data)
    return data


def _assertion_command(path: Path, index: int) -> tuple[str, ...]:
    source = str(Path(__file__).resolve().parents[2])
    bootstrap = (
        f"import sys; sys.path.insert(0, {source!r}); "
        "from autoloop_engine.daemon.worker import main; raise SystemExit(main())"
    )
    return (sys.executable, "-I", "-c", bootstrap, "--assert", str(path), str(index))


def schedule(settings: dict) -> Schedule:
    def profile(role: WorkerRole) -> RoleProfile:
        route = settings[role]
        return RoleProfile(role, route["provider"], route["model"], route["effort"])

    def commands(key: str) -> tuple[tuple[str, ...], ...]:
        values = settings.get(key, [])
        if not isinstance(values, list) or any(
            not isinstance(argv, list)
            or not argv
            or any(not isinstance(arg, str) or not arg or "\0" in arg for arg in argv)
            for argv in values
        ):
            raise ValueError(f"{key} must contain argument vectors")
        return tuple(tuple(argv) for argv in values)

    return Schedule(
        profile(WorkerRole.BUILDER),
        profile(WorkerRole.VERIFIER),
        commands("assertions"),
        commands("optional_assertions"),
    )


class LocalHost:
    def __init__(self, state: Path, ledger: Ledger, settings: dict, project_id: str):
        self.state = private(state)
        self.ledger = ledger
        self.settings = settings
        self.project_id = project_id
        self.runs = self.state / "runs"
        self.trees = self.state / "worktrees"

    def _paths(self, launch: Launch) -> tuple[Path, Path]:
        if not re.fullmatch(r"[0-9a-f]{32}", launch.run_id):
            raise HostUnavailable("launch is outside local host namespace")
        return self.runs / launch.run_id, self.trees / launch.worktree_label

    @staticmethod
    def _identity(launch: Launch) -> dict:
        return {
            **asdict(launch),
            "repository": str(launch.repository),
            "requested": asdict(launch.requested),
        }

    def observe(self, launch: Launch) -> Observation:
        directory, tree = self._paths(launch)
        request = directory / "request.json"
        if not request.exists():
            return Observation(
                HostState.UNKNOWN
                if directory.exists() or tree.exists()
                else HostState.NOT_STARTED
            )
        try:
            if json.loads(request.read_text())["launch"] != self._identity(launch):
                return Observation(HostState.UNKNOWN)
            result = directory / "receipt.json"
            execution = HostExecution(f"local:{launch.run_id}:{launch.epoch}", tree)
            if result.exists():
                completion = Completion(**json.loads(result.read_text()))
                return Observation(HostState.FINISHED, execution, completion)
            with (directory / "owner").open("rb") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return Observation(HostState.LIVE, execution)
                failed = directory / "spawn_failed.json"
                if (
                    failed.exists()
                    and not tree.exists()
                    and (json.loads(failed.read_text()) == self._identity(launch))
                ):
                    # Popen failed before handing back a child. An unlocked
                    # owner file alone cannot rule out detached descendants.
                    return Observation(HostState.STOPPED)
        except (OSError, ValueError, KeyError, TypeError):
            return Observation(HostState.UNKNOWN)
        return Observation(HostState.UNKNOWN)

    def protected_assertions(self, checks):
        directory = private(self.state / "assertions")
        with closing(self.ledger._connect()) as db:
            project = json.loads(db.execute(
                "SELECT policy_json FROM projects WHERE id=?", (self.project_id,)
            ).fetchone()[0])
        settings = {
            "runtime_read": self.settings.get("assertion_runtime_read", []),
            "executable_dirs": self.settings.get("assertion_executable_dirs", []),
            "checks": [check.model_dump(mode="json") for check in checks],
            "workspace_project": {key: project[key] for key in (
                "panel_checks", "panel_check_rules", "panel_check_runtimes"
            ) if key in project},
            "repo": str(self.project_repository()),
        }
        path = directory / f"{uuid4().hex}.json"
        write_record(path, settings)
        return tuple(
            _assertion_command(path, i) for i in range(len(checks))
        )

    def project_repository(self) -> Path:
        with closing(self.ledger._connect()) as db:
            return Path(
                db.execute(
                    "SELECT repo_path FROM projects WHERE id = ?", (self.project_id,)
                ).fetchone()[0]
            )


def assert_runtime(settings: dict, tree: Path, cache: Path, repo: Path, state: Path):
    from ..sandbox.macos import MacSandbox

    common_dir = Path(
        _git(
            repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
        ).stdout.strip()
    )
    runtime = tuple(
        Path(item).resolve(strict=True) for item in settings.get("runtime_read", ())
    )
    executables = tuple(
        Path(item).resolve(strict=True) for item in settings.get("executable_dirs", ())
    )
    protected = (repo.resolve(), common_dir.resolve(), state.resolve())
    if any(
        path.is_relative_to(root) or root.is_relative_to(path)
        for path in (*runtime, *executables)
        for root in protected
    ):
        raise PermissionError(
            "sandbox runtime overlaps protected project or local state"
        )
    return MacSandbox(tree, cache, runtime_read=runtime, executable_dirs=executables)

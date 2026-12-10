"""Per-project local Git storage for Project Bot assets."""

import fcntl
import json
import os
import re
import subprocess
import tomllib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import MappingProxyType
from uuid import uuid4

from ..models import ProjectBot
from ..sandbox.scanner import SecretScanner

INDEX = "context.json"
ASSET_DIRS = ("memory", "skills", "drill-reports")
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def local_git(path: Path, *args: str) -> bytes:
    """Run local Git without inheriting user configuration, hooks or Git overrides."""
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(
        [
            "git",
            "--no-replace-objects",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.attributesFile=/dev/null",
            "-c",
            "core.excludesFile=/dev/null",
            "-c",
            "core.autocrlf=false",
            "-c",
            "user.name=AutoLoop Engine",
            "-c",
            "user.email=autoloop@localhost",
            "-C",
            str(path),
            *args,
        ],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise ValueError(f"local Git operation failed ({args[0]})")
    return result.stdout


def relative_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or str(path) != value
        or any(part.casefold() in {"..", ".git"} for part in path.parts)
        or any(c in value for c in "*?[]\\:`")
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValueError("expected a canonical relative path")
    return path


def asset_path(root: Path, relative: str) -> Path:
    path = root
    for part in relative_path(relative).parts:
        path /= part
        if path.is_symlink():
            raise ValueError("symbolic links are forbidden in Project Bot assets")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("expected an ordinary Project Bot asset file")
    return path


def read_asset(root: Path, relative: str, scanner: SecretScanner) -> str | None:
    path = asset_path(root, relative)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    return scanner.check(data).decode("utf-8")


def replace_asset(root: Path, relative: str, content: str | None) -> None:
    path = asset_path(root, relative)
    if content is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temp = path.with_name(f".autoloop-{uuid4().hex}")
    try:
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb"
        ) as handle:
            handle.write(content.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def _lock(path: Path) -> Iterator[None]:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class ProjectDirectory:
    root: Path
    project: ProjectBot
    safety_rules: tuple[str, ...]
    external_sync: Mapping[str, str]


class BotNotInitialized(ValueError):
    """The project has no registered Bot assets yet."""


class BotStore:
    """Open local project assets only after matching the caller's client scope."""

    def __init__(self, home: Path | str, *, scanner: SecretScanner | None = None):
        self.home = Path(home).resolve()
        self.scanner = scanner if scanner is not None else SecretScanner()

    def _root(self, slug: str) -> Path:
        if not _SLUG.fullmatch(slug):
            raise ValueError("invalid Project Bot slug")
        projects = self.home / "projects"
        root = projects / slug
        if projects.is_symlink() or root.is_symlink():
            raise ValueError("Project Bot storage cannot use symbolic links")
        return root

    def initialize(
        self,
        project: ProjectBot,
        *,
        safety_rules: tuple[str, ...] = (),
        external_sync: Mapping[str, str] | None = None,
    ) -> ProjectDirectory:
        config = asdict(project)
        config["safety_rules"] = list(safety_rules)
        config["external_sync"] = dict(external_sync or {})
        self._decode(config)
        root = self._root(project.slug)
        self.scanner.json_bytes(config)
        root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with _lock(root.parent / ".initialize.lock"):
            if not root.exists():
                self._initialize(root, config)
            bot = self.load(project.slug, client_scope=project.client_scope)
            if (
                bot.project != project
                or bot.safety_rules != safety_rules
                or dict(bot.external_sync) != config["external_sync"]
            ):
                raise ValueError("existing Project Bot configuration differs")
            return bot

    def _initialize(self, root: Path, config: dict) -> None:
        def literal(value: object) -> str:
            # JSON's short escapes and quoted strings are also TOML basic strings.
            return json.dumps(value, ensure_ascii=False)

        sync = config["external_sync"]
        serialized = [
            f"{k} = {literal(v)}" for k, v in config.items() if k != "external_sync"
        ]
        serialized.extend(
            (
                "[external_sync]",
                *(f"{literal(k)} = {literal(v)}" for k, v in sync.items()),
            )
        )
        toml = "\n".join(serialized) + "\n"
        self._decode(tomllib.loads(toml))
        with TemporaryDirectory(prefix=".autoloop-", dir=root.parent) as temporary:
            staging = Path(temporary) / "project"
            staging.mkdir(mode=0o700)
            local_git(
                staging, "init", "--quiet", "--initial-branch=assets", "--template="
            )
            for directory in ASSET_DIRS:
                (staging / directory).mkdir(mode=0o700)
                replace_asset(staging, f"{directory}/.gitkeep", "")
            replace_asset(staging, "project.toml", toml)
            replace_asset(staging, ".gitignore", "/drill-reports/*.json\n")
            replace_asset(staging, "SOUL.md", "# Project guidance\n")
            replace_asset(staging, "MEMORY.md", "# Project memory\n")
            replace_asset(staging, INDEX, "{}\n")
            local_git(staging, "add", "--all")
            local_git(
                staging,
                "commit",
                "--quiet",
                "--no-gpg-sign",
                "-m",
                "Initialize Project Bot assets",
            )
            staging.rename(root)

    @staticmethod
    def _decode(config: dict) -> tuple[ProjectBot, tuple[str, ...], Mapping[str, str]]:
        config = config.copy()
        rules = config.pop("safety_rules", [])
        sync = config.pop("external_sync", {})
        project = ProjectBot(**config)
        if (
            any(
                not isinstance(value, str)
                or not value.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in value)
                for key, value in config.items()
                if key not in {"max_concurrent", "paused"}
            )
            or not _SLUG.fullmatch(project.slug)
            or not Path(project.repo_path).is_absolute()
            or type(project.max_concurrent) is not int
            or project.max_concurrent < 1
            or type(project.paused) is not bool
            or not isinstance(rules, list)
            or any(not isinstance(rule, str) for rule in rules)
            or not isinstance(sync, dict)
            or any(not isinstance(v, str) for v in sync.values())
        ):
            raise ValueError("invalid Project Bot configuration")
        return project, tuple(rules), MappingProxyType(sync)

    def load(self, slug: str, *, client_scope: str) -> ProjectDirectory:
        root = self._root(slug)
        raw = read_asset(root, "project.toml", self.scanner)
        if raw is None:
            raise BotNotInitialized("Project Bot has not been initialized")
        try:
            project, rules, sync = self._decode(tomllib.loads(raw))
        except (TypeError, ValueError):
            raise ValueError("invalid Project Bot configuration") from None
        if project.slug != slug or project.client_scope != client_scope:
            raise PermissionError("Project Bot scope mismatch")
        if (
            (root / ".git").is_symlink()
            or not (root / ".git").is_dir()
            or local_git(root, "rev-parse", "--show-toplevel").decode().strip()
            != str(root)
        ):
            raise ValueError("Project Bot requires its own Git repository")
        for name in ASSET_DIRS:
            if (root / name).is_symlink() or not (root / name).is_dir():
                raise ValueError("Project Bot asset directory is missing or invalid")
        return ProjectDirectory(root, project, rules, sync)

    @contextmanager
    def locked(self, slug: str, *, client_scope: str) -> Iterator[ProjectDirectory]:
        bot = self.load(slug, client_scope=client_scope)
        with _lock(bot.root / ".git" / "autoloop-assets.lock"):
            yield self.load(slug, client_scope=client_scope)

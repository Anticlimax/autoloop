"""Seatbelt execution with one worktree and explicitly registered runtime paths."""

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

_SYSTEM_READ = (
    "/System/Library",
    "/usr/lib",
    "/usr/share/icu",
    "/usr/share/locale",
    "/usr/bin",
    "/bin",
)
_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")
_SEATBELT = "/usr/bin/sandbox-exec"
_CODEX_CONFIG_NAMES = ("config.toml", "managed_config.toml", "requirements.toml")


class SandboxError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class ProcessOutput:
    returncode: int
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class LoopbackGateway:
    """A dedicated listener provisioned by the supervisor for one provider and account."""

    provider: str
    account: str
    port: int


def _path_rule(path: Path, *, literal: bool = False) -> str:
    return f"({'literal' if literal else 'subpath'} {json.dumps(str(path), ensure_ascii=False)})"


def _resolve(path: Path) -> Path:
    path = path.resolve(strict=True)
    if path == Path("/") or any(ord(char) < 32 for char in str(path)):
        raise ValueError("sandbox path must be a narrow local path")
    return path


def _overlap(first: Path, second: Path) -> bool:
    return first.is_relative_to(second) or second.is_relative_to(first)


def _codex_system_paths() -> tuple[Path, ...]:
    paths = tuple(Path("/private/etc/codex") / name for name in _CODEX_CONFIG_NAMES)
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            raise SandboxError(
                "Codex host-managed configuration could not be checked"
            ) from None
        raise SandboxError("Codex host-managed configuration needs a dedicated runner")
    return paths + tuple(Path("/etc/codex") / name for name in _CODEX_CONFIG_NAMES)


@dataclass(frozen=True, slots=True)
class MacSandbox:
    """Construct only from trusted project paths and private, per-run caches.

    Runtime paths are for trusted installations, never project or credential roots.
    A loopback port may be reserved for the selected provider's trusted local gateway.
    """

    worktree: Path
    cache: Path
    runtime_read: tuple[Path, ...] = ()
    executable_dirs: tuple[Path, ...] = ()
    gateway: LoopbackGateway | None = None
    child_signals: bool = False

    def __post_init__(self) -> None:
        for name in ("worktree", "cache"):
            path = _resolve(getattr(self, name))
            if not path.is_dir():
                raise ValueError("sandbox worktree and cache must be directories")
            object.__setattr__(self, name, path)
        if _overlap(self.worktree, self.cache):
            raise ValueError("the per-run cache must be outside the worktree")
        info = self.cache.stat()
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError("the per-run cache must be private to its owner")
        for name in ("runtime_read", "executable_dirs"):
            paths = tuple(_resolve(path) for path in getattr(self, name))
            if any(
                _overlap(path, self.worktree)
                or _overlap(path, self.cache)
                or Path.home().resolve().is_relative_to(path)
                for path in paths
            ):
                raise ValueError("runtime paths must be narrow and separate")
            object.__setattr__(self, name, paths)
        if self.gateway is not None and (
            self.gateway.provider not in {"codex", "claude"}
            or not self.gateway.account
            or type(self.gateway.port) is not int
            or not 1 <= self.gateway.port <= 65535
        ):
            raise ValueError("expected a single loopback port")

    def profile(
        self,
        *,
        worktree_write: bool = False,
        cache_write: bool = True,
        codex_startup: bool = False,
    ) -> str:
        readable = (
            self.worktree,
            self.cache,
            *self.runtime_read,
            *self.executable_dirs,
        )
        roots = (*readable, *(Path(path) for path in _SYSTEM_READ))
        ancestor_rules = sorted(
            {
                _path_rule(parent, literal=True)
                for root in roots
                for parent in root.parents
            }
        )
        read_rules = [*(_path_rule(path, literal=path.is_file()) for path in roots)]
        # dyld opens the root directory itself while resolving system images.
        read_rules.extend(
            _path_rule(Path(path), literal=True) for path in ("/", *_DEVICES)
        )
        write_rules = [_path_rule(Path("/dev/null"), literal=True)]
        if cache_write:
            write_rules.append(_path_rule(self.cache))
        if worktree_write:
            write_rules.append(_path_rule(self.worktree))
        rules = [
            "(version 1)",
            "(deny default)",
            "(allow process-exec process-fork sysctl-read)",
            f"(allow file-read-metadata {' '.join(ancestor_rules)})",
            f"(allow file-read* {' '.join(read_rules)})",
            f"(allow file-write* {' '.join(write_rules)})",
        ]
        if self.child_signals:
            rules.append("(allow signal (target children))")
        if codex_startup:
            # The CLI distinguishes ENOENT from a sandbox denial when probing system config.
            # Do not give a worker access to an existing host-managed configuration file.
            rules.extend(
                (
                    '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))',
                    '(allow file-read-metadata (literal "/private/etc") (literal "/private/etc/codex") (literal "/etc"))',
                    "(allow file-read* "
                    + " ".join(
                        _path_rule(path, literal=True) for path in _codex_system_paths()
                    )
                    + ")",
                )
            )
        if self.gateway is not None:
            rules.append(
                f'(allow network-outbound (remote ip "localhost:{self.gateway.port}"))'
            )
        return "\n".join(rules)

    def run(
        self,
        argv: tuple[str, ...],
        *,
        stdin: bytes = b"",
        timeout: float = 30,
        max_output: int = 1_048_576,
        worktree_write: bool = False,
        provider_endpoint_var: str | None = None,
        private_input: bool = False,
        check_private_input: Callable[[], None] | None = None,
        cancel: Callable[[], bool] | None = None,
    ) -> ProcessOutput:
        if timeout <= 0 or max_output < 1:
            raise ValueError("sandbox execution bounds must be positive")
        if check_private_input is not None and not private_input:
            raise ValueError("input validation requires private input")
        with self.open(
            argv,
            worktree_write=worktree_write,
            provider_endpoint_var=provider_endpoint_var,
            private_input=private_input,
        ) as process:
            return _communicate(
                process,
                stdin,
                timeout=timeout,
                max_output=max_output,
                check_private_input=check_private_input,
                cancel=cancel,
            )

    @contextmanager
    def open(
        self,
        argv: tuple[str, ...],
        *,
        worktree_write: bool = False,
        provider_endpoint_var: str | None = None,
        private_input: bool = False,
        codex_startup: bool = False,
    ) -> Iterator[subprocess.Popen[bytes]]:
        if sys.platform != "darwin" or not os.access(_SEATBELT, os.X_OK):
            raise SandboxError("macOS Seatbelt is unavailable")
        env = self._environment(
            argv,
            worktree_write=worktree_write,
            provider_endpoint_var=provider_endpoint_var,
            private_input=private_input,
            codex_startup=codex_startup,
        )
        with self._open_process(
            (
                _SEATBELT,
                "-p",
                self.profile(
                    worktree_write=worktree_write,
                    cache_write=not private_input,
                    codex_startup=codex_startup,
                ),
                *argv,
            ),
            env,
        ) as process:
            yield process

    def _environment(
        self,
        argv: tuple[str, ...],
        *,
        worktree_write: bool,
        provider_endpoint_var: str | None,
        private_input: bool,
        codex_startup: bool,
    ) -> dict[str, str]:
        if not argv or not Path(argv[0]).is_absolute():
            raise ValueError("sandbox command must be an absolute executable path")
        if private_input and (
            worktree_write or self.gateway is not None or codex_startup
        ):
            raise SandboxError(
                "private input requires a read-only worktree and no network"
            )
        tmp = self.cache / "tmp"
        if not private_input:
            for directory in (tmp, self.cache / "codex", self.cache / "claude"):
                directory.mkdir(mode=0o700, exist_ok=True)
                if directory.resolve(strict=True) != directory:
                    raise SandboxError("runtime cache paths cannot be symbolic links")
        env = {
            "PATH": os.pathsep.join(
                map(str, (*self.executable_dirs, "/usr/bin", "/bin"))
            ),
            "HOME": str(self.cache),
            "CFFIXED_USER_HOME": str(self.cache),
            "TMPDIR": str(tmp),
            "CODEX_HOME": str(self.cache / "codex"),
            "CODEX_SQLITE_HOME": str(self.cache / "codex"),
            "CLAUDE_CONFIG_DIR": str(self.cache / "claude"),
            "CLAUDE_CODE_TMPDIR": str(tmp),
            "CLAUDE_CODE_MAX_RETRIES": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "LANG": "C",
        }
        if provider_endpoint_var is not None:
            variables = {"codex": "OPENAI_BASE_URL", "claude": "ANTHROPIC_BASE_URL"}
            if (
                self.gateway is None
                or provider_endpoint_var != variables[self.gateway.provider]
            ):
                raise ValueError(
                    "provider endpoint must use an authorized loopback gateway"
                )
            env[provider_endpoint_var] = f"http://127.0.0.1:{self.gateway.port}"
            # A non-secret marker satisfies clients that require a key. The dedicated
            # local listener, outside the worker sandbox, handles provider authentication.
            key = (
                "ANTHROPIC_API_KEY"
                if self.gateway.provider == "claude"
                else "OPENAI_API_KEY"
            )
            env[key] = "autoloop-local-gateway"
        return env

    @contextmanager
    def _open_process(
        self,
        argv: tuple[str, ...],
        env: dict[str, str],
        *,
        pass_fds: tuple[int, ...] = (),
        cleanup_grace: float = 0,
    ) -> Iterator[subprocess.Popen[bytes]]:
        with subprocess.Popen(
            argv,
            cwd=self.worktree,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=pass_fds,
            start_new_session=True,
            umask=0o077,
        ) as process:
            try:
                yield process
            finally:
                if cleanup_grace and process.poll() is None:
                    try:
                        process.terminate()
                        process.wait(timeout=cleanup_grace)
                    except (ProcessLookupError, subprocess.TimeoutExpired):
                        pass
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Darwin can report EPERM for a group containing only a zombie.
                    if process.poll() is None:
                        process.kill()
                process.wait()


def _communicate(
    process: subprocess.Popen[bytes],
    data: bytes,
    *,
    timeout: float,
    max_output: int,
    check_private_input: Callable[[], None] | None = None,
    cancel: Callable[[], bool] | None = None,
) -> ProcessOutput:
    assert process.stdin and process.stdout and process.stderr
    streams = {process.stdout: bytearray(), process.stderr: bytearray()}
    deadline = time.monotonic() + timeout
    pending = memoryview(data)
    total = 0
    with selectors.DefaultSelector() as selector:
        for stream in streams:
            selector.register(stream, selectors.EVENT_READ)
        if pending:
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE)
        else:
            process.stdin.close()
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if cancel is not None and cancel():
                raise SandboxError("sandbox run stopped")
            if remaining <= 0:
                raise SandboxError("sandbox time limit reached")
            events = selector.select(min(remaining, 0.2) if cancel is not None else remaining)
            for key, event in events:
                stream = key.fileobj
                if event == selectors.EVENT_WRITE:
                    if check_private_input is not None:
                        check_private_input()
                    try:
                        pending = pending[os.write(key.fd, pending[:65536]) :]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        pending = pending[len(pending) :]
                    if not pending:
                        selector.unregister(stream)
                        stream.close()
                    continue
                part = os.read(key.fd, 65536)
                if not part:
                    selector.unregister(stream)
                    continue
                total += len(part)
                if total > max_output:
                    raise SandboxError("sandbox output limit reached")
                streams[stream].extend(part)
    while True:
        if cancel is not None and cancel():
            raise SandboxError("sandbox run stopped")
        remaining = max(0, deadline - time.monotonic())
        try:
            code = process.wait(timeout=min(remaining, 0.2) if cancel else remaining)
            break
        except subprocess.TimeoutExpired:
            if not cancel or remaining == 0:
                raise SandboxError("sandbox time limit reached") from None
    return ProcessOutput(
        code, bytes(streams[process.stdout]), bytes(streams[process.stderr])
    )

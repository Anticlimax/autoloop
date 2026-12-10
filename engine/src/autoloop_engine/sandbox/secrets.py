"""One-shot credential references held by the local execution supervisor."""

import fcntl
import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from typing import BinaryIO
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken

from ..routing.router import StartupReceipt
from .macos import MacSandbox
from .scanner import SecretScanner

_REFERENCE = re.compile(r"[0-9a-f]{32}")
_LIMIT = 64 * 1024


class SecretAccessDenied(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CredentialScope:
    project_id: str
    task_id: str
    spec_version: int
    step_id: str
    run_id: str
    provider: str
    account: str
    target_env: str
    worktree: Path


@dataclass(frozen=True, slots=True)
class SecretRef:
    id: str
    scope: CredentialScope
    expires_at: float


class SecretStore:
    """The owner lock prevents recovery from touching a live supervisor's refs."""

    def __init__(self, root: Path, *, clock: Callable[[], float] = time.time) -> None:
        self.root = root.absolute()
        self._clock = clock
        self._refs: dict[str, SecretRef] = {}
        self._mutex = RLock()
        self._lock: int | None = None
        self._cipher: Fernet | None = None
        self.recovered = 0

    def __enter__(self) -> "SecretStore":
        if self._lock is not None:
            raise SecretAccessDenied("credential store already open")
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._check_private(self.root.lstat(), directory=True)
        self.root = self.root.resolve(strict=True)
        lock = os.open(
            self.root / ".owner", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            self._check_private(os.fstat(lock))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.recovered = 0
            for path in self.root.iterdir():
                if _REFERENCE.fullmatch(path.name):
                    path.unlink()
                    self.recovered += 1
        except BlockingIOError:
            os.close(lock)
            raise SecretAccessDenied(
                "credential store is owned by a live supervisor"
            ) from None
        except BaseException:
            os.close(lock)
            raise
        self._lock = lock
        self._cipher = Fernet(Fernet.generate_key())
        return self

    def __exit__(self, *_exc: object) -> None:
        with self._mutex:
            try:
                for ref in tuple(self._refs.values()):
                    self._destroy(ref)
            finally:
                if self._lock is not None:
                    os.close(self._lock)
                    self._lock = None
                self._cipher = None

    @staticmethod
    def _check_private(info: os.stat_result, *, directory: bool = False) -> None:
        valid_type = (
            stat.S_ISDIR(info.st_mode)
            if directory
            else (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        )
        if not valid_type or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise SecretAccessDenied(
                "credential storage is not a private local file or directory"
            )

    def _require_owner(self) -> None:
        if self._lock is None or self._cipher is None:
            raise SecretAccessDenied("credential store is closed")

    def put_from_local_input(
        self, scope: CredentialScope, source: BinaryIO, *, ttl: int = 300
    ) -> SecretRef:
        """Supply a trusted local stream such as private stdin, never a prompt or MCP payload."""
        if type(ttl) is not int or not 1 <= ttl <= 3600 or scope.spec_version < 1:
            raise ValueError(
                "credential reference needs a valid revision and short lifetime"
            )
        raw = source.read(_LIMIT + 1)
        if not raw or len(raw) > _LIMIT:
            raise SecretAccessDenied("credential input has an invalid size")
        with self._mutex:
            self.reap_expired()
            return self._write_local(scope, ttl, raw)

    def _write_local(self, scope: CredentialScope, ttl: int, raw: bytes) -> SecretRef:
        ref = SecretRef(uuid4().hex, scope, self._clock() + ttl)
        path = self.root / ref.id
        try:
            fd = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
            )
        except FileExistsError:
            raise SecretAccessDenied("credential reference collision") from None
        try:
            with os.fdopen(fd, "wb") as storage:
                storage.write(self._cipher.encrypt(raw))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self._refs[ref.id] = ref
        return ref

    def _destroy(self, ref: SecretRef) -> None:
        (self.root / ref.id).unlink(missing_ok=True)
        self._refs.pop(ref.id, None)

    def reap_expired(self) -> int:
        with self._mutex:
            self._require_owner()
            expired = [
                ref for ref in self._refs.values() if ref.expires_at <= self._clock()
            ]
            for ref in expired:
                self._destroy(ref)
            return len(expired)

    def finish_run(self, project_id: str, run_id: str) -> None:
        with self._mutex:
            self._require_owner()
            for ref in tuple(self._refs.values()):
                if (ref.scope.project_id, ref.scope.run_id) == (project_id, run_id):
                    self._destroy(ref)

    def _take(self, ref_id, scope, authorize):
        with self._mutex:
            self.reap_expired()
            ref = self._refs.get(ref_id)
            if ref is None or ref.scope != scope:
                raise SecretAccessDenied("credential reference does not match the verified run")
            if not authorize(scope, ref.id):
                raise SecretAccessDenied("credential action has no matching authorization")
            try:
                self._require_unexpired(ref)
                fd = os.open(self.root / ref.id, os.O_RDONLY | os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as storage:
                    self._check_private(os.fstat(storage.fileno()))
                    data = self._cipher.decrypt(storage.read(2 * _LIMIT))
                if not data or len(data) > _LIMIT:
                    raise SecretAccessDenied("credential input has an invalid size")
            except InvalidToken:
                raise SecretAccessDenied("credential reference failed integrity verification") from None
            finally:
                self._destroy(ref)
        return ref, data

    def _require_unexpired(self, ref):
        if self._clock() >= ref.expires_at:
            raise SecretAccessDenied("credential reference has expired")

    def run_readback(self, ref_id, scope, *, authorize, readback):
        """Give a trusted HTTPS readback one use of the reference in this supervisor."""
        ref, data = self._take(ref_id, scope, authorize)
        self._require_unexpired(ref)
        return readback(data)

    def run_local(
        self,
        ref_id: str,
        scope: CredentialScope,
        startup: StartupReceipt,
        sandbox: MacSandbox,
        argv: tuple[str, ...],
        *,
        authorize: Callable[[CredentialScope, str], bool],
        timeout: float = 30,
    ) -> int:
        """Consume exact approval and pass private stdin to an offline local action.

        Only an exit status crosses the child output boundary. The authorization
        callback must resolve the supervisor's trusted scope and consume the grant.
        """
        if (
            not startup.may_write
            or startup.run_id != scope.run_id
            or startup.requested.provider != scope.provider
            or startup.requested.account != scope.account
            or scope.worktree.resolve(strict=True) != sandbox.worktree
        ):
            raise SecretAccessDenied(
                "credential reference does not match the verified run"
            )
        if sandbox.gateway is not None or any(
            self.root.is_relative_to(path) or path.is_relative_to(self.root)
            for path in (
                sandbox.worktree,
                sandbox.cache,
                *sandbox.runtime_read,
                *sandbox.executable_dirs,
            )
        ):
            raise SecretAccessDenied(
                "credential execution needs a separate offline sandbox"
            )
        ref, data = self._take(ref_id, scope, authorize)
        self._require_unexpired(ref)
        result = sandbox.run(
            argv,
            stdin=data,
            private_input=True,
            timeout=timeout,
            check_private_input=lambda: self._require_unexpired(ref),
        )
        SecretScanner(data).check(result.stdout + result.stderr)
        return result.returncode

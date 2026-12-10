"""Git worktrees scoped to a repository's common Git directory."""

import fcntl
import json
import os
import re
import select
import signal
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import mkdtemp

INTEGRATION_BRANCH = "autoloop/integration"
INTEGRATION_REF = f"refs/heads/{INTEGRATION_BRANCH}"
DETACHED_CHECKOUT_TIMEOUT = 180
_CHECKOUT_OPTIONS = ("-c", "core.sparseCheckout=false", "-c", "core.fsmonitor=false")


class DetachedCheckoutError(RuntimeError):
    """The pinned revision could not be prepared for verification."""

    def __init__(self, phase: str, commit: str, evidence: Path, cause: BaseException):
        self.phase = phase
        self.evidence = evidence
        reason = str(cause)
        if isinstance(cause, subprocess.TimeoutExpired):
            reason = f"Git timed out after {cause.timeout:g} seconds"
        elif isinstance(cause, subprocess.CalledProcessError):
            code = cause.returncode
            reason = f"Git terminated by signal {-code}" if code < 0 else f"Git exited {code}"
            if cause.stderr:
                reason += f": {cause.stderr.strip()}"
        super().__init__(f"detached checkout {phase} for {commit}: {reason} ({evidence})")


def _git_argv(path: Path, *args: str) -> list[str]:
    return [
        "git",
        "--no-replace-objects",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
        str(path),
        *args,
    ]


def _git_env() -> dict[str, str]:
    return {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }


def _git(
    path: Path, *args: str, check: bool = True, input_text: str | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _git_argv(path, *args),
        env=_git_env(),
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        timeout=timeout,
        check=check,
    )


def _materialize(path: Path, commit: str, workers: tuple[str, ...]) -> None:
    argv = _git_argv(
        path, *_CHECKOUT_OPTIONS, *workers, "reset", "--hard", "--no-recurse-submodules", commit
    )
    with subprocess.Popen(
        argv, env=_git_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="surrogateescape",
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=DETACHED_CHECKOUT_TIMEOUT)
        except BaseException:
            # Git may have checkout workers or filter children holding the pipes.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, argv, stdout, stderr)


class WorktreeManager:
    def __init__(
        self,
        repo: Path | str,
        *,
        default_branch: str = "main",
        protected_paths: tuple[Path, ...] = (),
    ) -> None:
        self.repo = Path(repo).resolve(strict=True)
        self.common_dir = self._common_dir(self.repo)
        self.default_branch = default_branch.removeprefix("refs/heads/")
        self.protected_refs = {
            INTEGRATION_REF,
            "refs/heads/main",
            "refs/heads/master",
            f"refs/heads/{self.default_branch}",
        }
        self.protected_paths = {path.resolve() for path in protected_paths}

    @staticmethod
    def _common_dir(path: Path) -> Path:
        result = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        return Path(result.stdout.removesuffix("\n")).resolve(strict=True)

    @contextmanager
    def lock(self, *, blocking: bool = True) -> Iterator[bool]:
        """Serialize Refinery and cleanup across sibling worktrees and processes."""
        with (self.common_dir / "autoloop-refinery.lock").open("ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                if blocking:
                    raise
                yield False
            else:
                yield True

    def resolve_commit(self, commit: str) -> str:
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError("expected a full Git commit SHA")
        resolved = _git(self.repo, "rev-parse", "--verify", f"{commit}^{{commit}}")
        if resolved.stdout.strip() != commit:
            raise ValueError("expected a commit object")
        return commit

    def verified_base(self) -> str:
        if (
            _git(
                self.repo, "symbolic-ref", "-q", INTEGRATION_REF, check=False
            ).returncode
            == 0
        ):
            raise ValueError("integration must be a direct ref")
        return _git(
            self.repo, "rev-parse", "--verify", f"{INTEGRATION_REF}^{{commit}}"
        ).stdout.strip()

    def default_branch_lag(self) -> int:
        default_ref = f"refs/heads/{self.default_branch}"
        default = _git(
            self.repo, "rev-parse", "--verify", f"{default_ref}^{{commit}}", check=False
        )
        if default.returncode != 0:
            return 0
        integration = self.verified_base()
        count = _git(
            self.repo,
            "rev-list",
            "--count",
            f"{integration}..{default.stdout.strip()}",
            check=False,
        )
        if count.returncode != 0:
            return 0
        return int(count.stdout.strip() or "0")

    @contextmanager
    def _hold_verified_base(self) -> Iterator[str]:
        """Hold a prepared, verify-only Git transaction on the integration tip."""
        tip = self.verified_base()
        argv = _git_argv(self.repo, "update-ref", "--stdin")
        with subprocess.Popen(
            argv,
            env=_git_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as git:
            assert git.stdin is not None and git.stdout is not None
            try:
                git.stdin.write(
                    f"option no-deref\nverify {INTEGRATION_REF} {tip}\nprepare\n"
                )
                git.stdin.flush()
                if not select.select([git.stdout], [], [], 60)[0]:
                    raise subprocess.TimeoutExpired(argv, 60)
                prepared = git.stdout.readline()
                if prepared != "prepare: ok\n":
                    stdout, stderr = git.communicate(timeout=60)
                    raise subprocess.CalledProcessError(
                        git.returncode or 1, argv, prepared + stdout, stderr
                    )
                # Recheck direct-ref identity while Git holds the lock.
                if self.verified_base() != tip:
                    raise ValueError("integration changed while preparing the ref lock")
                yield tip
            finally:
                if git.poll() is None:
                    try:
                        git.communicate("abort\n", timeout=60)
                    except subprocess.TimeoutExpired:
                        git.terminate()
                        try:
                            git.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            git.kill()
                            git.wait()
                        raise

    def _worktrees(self) -> list[dict[str, str]]:
        records = _git(self.repo, "worktree", "list", "--porcelain", "-z").stdout
        return [
            dict(field.partition(" ")[::2] for field in record.split("\0") if field)
            for record in records.rstrip("\0").split("\0\0")
        ]

    def integration_checked_out(self) -> bool:
        return any(tree.get("branch") == INTEGRATION_REF for tree in self._worktrees())

    def create(
        self, path: Path | str, *, branch: str, production_commit: str | None = None
    ) -> Path:
        """Create a development branch from integration or an exact production commit."""
        path = Path(path).resolve()
        ref = f"refs/heads/{branch}"
        if ref in self.protected_refs or branch.startswith("-"):
            raise ValueError("development worktrees require an unprotected branch")
        _git(self.repo, "check-ref-format", ref)
        with self.lock():
            base = (
                self.verified_base()
                if production_commit is None
                else self.resolve_commit(production_commit)
            )
            _git(self.repo, "worktree", "add", "-b", branch, "--", str(path), base)
        return path

    def create_review(self, path: Path | str, commit: str) -> Path:
        """Check out an exact commit detached for an independent review."""
        return self._add_detached(Path(path).absolute(), self.resolve_commit(commit))

    def _add_detached(self, path: Path, commit: str) -> Path:
        if path.is_symlink():
            raise ValueError("detached checkout destination must be a fresh path")
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Independent checkouts touch only their own Git worktree. Serialize their
        # disk work across processes without taking the integration/cleanup lock.
        with (self.common_dir / "autoloop-checkout.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if path.exists() or any(
                Path(tree["worktree"]).resolve() == path for tree in self._worktrees()
            ):
                raise ValueError("detached checkout destination must be a fresh path")
            return self._checkout_detached(path, commit)

    def _checkout_detached(self, path: Path, commit: str) -> Path:
        configured = _git(self.repo, "config", "--get", "checkout.workers", check=False)
        if configured.returncode not in (0, 1):
            configured.check_returncode()
        workers = ()
        if not configured.stdout.strip():
            workers = ("-c", f"checkout.workers={min(os.cpu_count() or 1, 8)}")
        for attempt in range(2):
            stage = Path(mkdtemp(prefix=".checkout-", dir=path.parent))
            try:
                self._checkout_attempt(stage, path, commit, workers)
                return path
            except DetachedCheckoutError as exc:
                if attempt or exc.phase not in ("materialize", "validate"):
                    raise
        raise AssertionError("detached checkout retry did not return")

    def _checkout_attempt(
        self, stage: Path, path: Path, commit: str, workers: tuple[str, ...]
    ) -> None:
        checkout = stage / path.name
        evidence = stage / "checkout.json"

        def record(phase: str, **result: object) -> None:
            pending = stage / "checkout.pending"
            pending.write_text(
                json.dumps({
                    "phase": phase, "commit": commit, "checkout": str(checkout),
                    "destination": str(path), **result,
                }) + "\n",
                encoding="utf-8",
            )
            pending.replace(evidence)

        phase = "register"
        try:
            record(phase)
            _git(
                self.repo, "worktree", "add", "--detach", "--no-checkout",
                "--lock", "--reason", "AutoLoop checkout in preparation", "--",
                str(checkout), commit,
            )
            self._check_detached_identity(checkout, commit)
            phase = "materialize"
            record(phase)
            _materialize(checkout, commit, workers)
            phase = "validate"
            record(phase)
            index = _git(
                checkout, "rev-parse", "--path-format=absolute", "--git-path", "index"
            ).stdout.removesuffix("\n")
            if not Path(index).is_file():
                raise ValueError("Git checkout did not produce an index")
            status = _git(
                checkout, *_CHECKOUT_OPTIONS, "status", "--porcelain=v2", "--branch",
                "-z", "--untracked-files=all", "--ignore-submodules=none",
            ).stdout
            if status != f"# branch.oid {commit}\0# branch.head (detached)\0":
                raise ValueError("Git checkout has an unexpected HEAD, index, or working tree")
            phase = "publish"
            record(phase)
            if path.exists() or path.is_symlink():
                raise ValueError("detached checkout destination appeared during preparation")
            _git(self.repo, "worktree", "unlock", "--", str(checkout))
            _git(self.repo, "worktree", "move", "--", str(checkout), str(path))
            self._check_detached_identity(path, commit)
            if not any(
                tree.get("worktree") == str(path) and tree.get("HEAD") == commit
                and "detached" in tree and "prunable" not in tree
                for tree in self._worktrees()
            ):
                raise ValueError("Git did not register the completed worktree at its destination")
        except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt) as cause:
            error = DetachedCheckoutError(phase, commit, evidence, cause)
            try:
                record(phase, error=str(error), error_type=type(cause).__name__)
            except OSError:
                pass  # Preserve the Git error if the evidence volume is unavailable.
            if isinstance(cause, (InterruptedError, KeyboardInterrupt)):
                raise
            raise error from cause
        evidence.unlink()
        stage.rmdir()

    def _check_detached_identity(self, path: Path, commit: str) -> None:
        identity = _git(
            path, "rev-parse", "--path-format=absolute", "--show-toplevel",
            "--git-common-dir", "HEAD",
        ).stdout
        if (
            not (path / ".git").is_file()
            or identity != f"{path}\n{self.common_dir}\n{commit}\n"
            or _git(path, "symbolic-ref", "-q", "HEAD", check=False).returncode != 1
        ):
            raise ValueError("expected a linked, detached worktree at the pinned commit")

    def is_ancestor(self, commit: str, tip: str) -> bool:
        result = _git(
            self.repo, "merge-base", "--is-ancestor", commit, tip, check=False
        )
        if result.returncode not in (0, 1):
            result.check_returncode()
        return result.returncode == 0

    def _remove_temporary(self, path: Path) -> None:
        """Discard a checkout owned by this operation while the repo lock is held."""
        path = path.parent.resolve() / path.name
        if any(tree["worktree"] == str(path) for tree in self._worktrees()[1:]):
            _git(self.repo, "worktree", "remove", "--force", "--", str(path), timeout=60)

    def _cleanup_protection(self, path: Path) -> str | None:
        for index, tree in enumerate(self._worktrees()):
            if Path(tree["worktree"]).resolve() != path:
                continue
            if (
                index == 0
                or tree.get("branch") in self.protected_refs
                or "locked" in tree
                or "prunable" in tree
                or path in self.protected_paths
                or "/.orca/bots/" in f"{path}/"
            ):
                return "protected"
            return None
        return "unregistered"

    def cleanup(
        self, path: Path | str, *, is_active: Callable[[Path], bool | None]
    ) -> str:
        """Remove one eligible tree without force. None means liveness is unknown.

        Automatic callers select worktrees of closed tasks before invoking this method.
        The liveness check must cover launches for this path. Callers coordinate launches
        with the same repository lock or hold their own exclusion lease.
        """
        path = Path(path).resolve()
        with self.lock():
            protection = self._cleanup_protection(path)
            if protection is not None:
                return protection
            if is_active(path) is not False:
                return "active_or_unknown"
            # The previous worker may have changed the checkout or locked it
            # before the liveness probe confirmed it had finished.
            protection = self._cleanup_protection(path)
            if protection is not None:
                return protection
            status = _git(
                path,
                "status",
                "--porcelain",
                "-z",
                "--untracked-files=all",
                "--ignored",
                "--ignore-submodules=none",
            )
            if status.stdout:
                return "dirty"
            head = _git(path, "rev-parse", "--verify", "HEAD").stdout.strip()
            with self._hold_verified_base() as tip:
                if not self.is_ancestor(head, tip):
                    return "unmerged"
                _git(self.repo, "worktree", "remove", "--", str(path))
        return "removed"

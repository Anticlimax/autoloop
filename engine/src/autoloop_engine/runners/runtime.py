"""The trusted execution boundary for routing and publishing worker results."""

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from uuid import uuid4

from ..routing.router import (
    AllowedPolicy,
    EscalationGrant,
    Health,
    ModelSelector,
    RouteDecision,
    RouteStatus,
    RouteTarget,
    StartupReceipt,
    StepRequest,
)
from ..sandbox.macos import MacSandbox
from ..sandbox.scanner import SecretScanner
from .adapters import RunnerAdapter, RunResult


@dataclass(frozen=True, slots=True)
class DispatchResult:
    decision: RouteDecision
    worktree: Path
    attempts: tuple[StartupReceipt, ...]
    result: RunResult | None

    def publish_file(
        self,
        path: PurePosixPath,
        data: bytes,
        *,
        authorized_paths: frozenset[PurePosixPath],
        scanner: SecretScanner,
    ) -> None:
        """Publish only a verified result through the supervisor's exact write scope."""
        if (
            self.result is None
            or not self.result.success
            or not self.result.startup.may_write
            or self.decision.target != self.result.startup.requested
        ):
            raise PermissionError("worker has no verified write permission")
        if (
            path not in authorized_paths
            or path.is_absolute()
            or not path.parts
            or any(part in {"..", ".git"} for part in path.parts)
        ):
            raise PermissionError("path is outside the authorized write scope")
        scanner.check(data)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(self.worktree, flags)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            mode = 0o644
            try:
                existing = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(existing.st_mode):
                    raise PermissionError("worker can publish only regular files")
                mode = existing.st_mode & 0o777
            temporary = f".autoloop-{uuid4().hex}"
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fchmod(stream.fileno(), mode)
                os.replace(
                    temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory
                )
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory)


class RunnerRuntime:
    def __init__(
        self,
        policy: AllowedPolicy,
        selector: ModelSelector,
        adapters: dict[str, RunnerAdapter],
    ) -> None:
        self._policy = policy
        self._selector = selector
        self._adapters = dict(adapters)

    def dispatch(
        self,
        step: StepRequest,
        run_id: str,
        worktree: Path,
        sandbox_for: Callable[[RouteTarget], MacSandbox],
        prompt: str,
        *,
        health: dict[RouteTarget, Health],
        scanner: SecretScanner,
        grants: frozenset[EscalationGrant] = frozenset(),
        allow_unobservable_readonly: bool = False,
        acp_controls: dict | None = None,
    ) -> DispatchResult:
        worktree = worktree.resolve(strict=True)
        allowed = self._policy.authorize(step, grants)
        health = {
            **health,
            **{
                target: Health.UNAVAILABLE
                for target in allowed
                if target.provider not in self._adapters
            },
        }
        decision = self._selector.select(step, allowed, health)
        attempts: list[StartupReceipt] = []
        while decision.status == RouteStatus.SELECTED:
            assert decision.target is not None
            sandbox = sandbox_for(decision.target)
            if sandbox.worktree != worktree:
                raise PermissionError("sandbox does not match the authorized worktree")
            adapter = self._adapters[decision.target.provider]
            from .acp import AcpRunnerAdapter
            from .adapters import CodexCliAdapter

            controls = (acp_controls or {}) if isinstance(adapter, (AcpRunnerAdapter, CodexCliAdapter)) else {}
            result = adapter.run(
                sandbox,
                decision.target,
                run_id,
                prompt,
                scanner=scanner,
                allow_unobservable_readonly=allow_unobservable_readonly,
                **controls,
            )
            evidence = result.startup
            if evidence.run_id != run_id or evidence.requested != decision.target:
                raise PermissionError(
                    "startup receipt does not match this run and route"
                )
            attempts.append(evidence)
            if (
                not result.rate_limited
                or result.success
                or evidence.observation_status == "mismatch"
            ):
                return DispatchResult(decision, worktree, tuple(attempts), result)
            decision = self._selector.after_rate_limit(step, allowed, health, decision)
        return DispatchResult(decision, worktree, tuple(attempts), None)

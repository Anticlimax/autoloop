"""Bind repository assertions to project commands and read-only local checks."""

import json
import os
import stat
from pathlib import Path, PurePosixPath
from typing import Callable

from ..planner.check_commands import candidate_executable
from ..planner.validator import Criterion, criterion_executable
from ..sandbox.macos import MacSandbox
from ..sandbox.scanner import SecretScanner

_MAX_OUTPUT = 1_048_576


def acceptance_checks(criteria_json, trusted, *, project=None, manual_checks=None, covered=()):
    """Bind each original assertion to exact host evidence or name its blocker."""
    checks, missing = [], []
    for value in json.loads(criteria_json):
        check = Criterion.model_validate_json(json.dumps(value))
        if check.method == "manual":
            if check.id in covered:
                continue
            argv = (manual_checks or {}).get(check.id)
            if argv:
                check = Criterion(id=check.id, method="command", argv=tuple(argv),
                                  operator="exit_code", expected=0)
        if not criterion_executable(check) or check.method == "manual" or (
            check.method == "inspect" and not _target(check.target)
        ):
            missing.append(check.id)
            continue
        checks.append(check)
    return tuple(checks), missing


def checks_for(
    criteria_json: str,
    required_commands: tuple[tuple[str, ...], ...],
    optional_commands: tuple[tuple[str, ...], ...] = (),
) -> tuple[Criterion, ...]:
    checks, missing = acceptance_checks(criteria_json, required_commands + optional_commands)
    if missing or not checks:
        return ()
    existing = {
        check.argv
        for check in checks
        if check.method == "command"
        and check.operator == "exit_code"
        and check.expected == 0
    }
    required = (
        Criterion(
            id=f"integration-{index}",
            method="command",
            argv=argv,
            operator="exit_code",
            expected=0,
        )
        for index, argv in enumerate(dict.fromkeys(required_commands))
        if argv not in existing
    )
    return (*checks, *required)


def _target(value: str) -> tuple[str, ...]:
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or value != path.as_posix()
        or any(part.casefold() in ("..", ".git") for part in path.parts)
        or any(not char.isprintable() for char in value)
    ):
        return ()
    return path.parts


def _inspect(check: Criterion, sandbox: MacSandbox) -> bool:
    parts = _target(check.target)
    if not parts:
        raise ValueError("inspect target must be a scoped repository path")
    directory = os.open(sandbox.worktree, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        item = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        if not (stat.S_ISREG(item.st_mode) or stat.S_ISDIR(item.st_mode)):
            raise ValueError("inspect only follows regular files or directories")
        if check.operator == "exists":
            return check.expected is True
        if not stat.S_ISREG(item.st_mode):
            return False
        descriptor = os.open(
            parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                return False
            data = stream.read(_MAX_OUTPUT + 1)
        if len(data) > _MAX_OUTPUT:
            raise ValueError("inspect file exceeds the assertion read limit")
    except FileNotFoundError:
        return check.operator == "exists" and check.expected is False
    finally:
        os.close(directory)
    text = SecretScanner().check(data).decode()
    if check.operator == "contains":
        return check.expected in text
    if isinstance(check.expected, str):
        return check.expected == text
    observed = json.loads(text)
    return type(observed) is type(check.expected) and observed == check.expected


def assertion_argv(argv, sandbox):
    if not Path(argv[0]).is_absolute():
        executable = candidate_executable(sandbox.worktree, argv[0])
        argv = (str(executable), *argv[1:])
    return argv


def execute_check(
    check: Criterion, sandbox: MacSandbox, *, cancel: Callable[[], bool] | None = None
) -> bool:
    if check.method == "inspect":
        return _inspect(check, sandbox)
    if check.method != "command":
        raise ValueError("manual assertions require a human decision")
    result = sandbox.run(assertion_argv(check.argv, sandbox), timeout=60, max_output=_MAX_OUTPUT, cancel=cancel)
    scanner = SecretScanner()
    stdout = scanner.check(result.stdout)
    scanner.check(result.stderr)
    return command_satisfied(check, result.returncode, stdout)


def command_satisfied(check, returncode, stdout):
    if check.operator == "exit_code":
        return returncode == check.expected
    if returncode:
        return False
    text = stdout.decode()
    return (
        check.expected in text
        if check.operator == "contains"
        else text == check.expected
    )

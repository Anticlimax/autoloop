"""Collect repeatable Git and command facts for a local verification receipt."""

import math
import os
import selectors
import signal
import subprocess
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ..models import JSONObject
from ._scope import out_of_scope

type FilePath = str | os.PathLike[str]

FAILURE_SUMMARY_BYTES = 2048


@dataclass(frozen=True, slots=True)
class CommandEvidence:
    exit_code: int | None
    failure_summary: str = ""
    truncated: bool = False
    timed_out: bool = False

    def to_dict(self) -> JSONObject:
        return {
            "exit_code": self.exit_code,
            "failure_summary": self.failure_summary,
            "truncated": self.truncated,
            "timed_out": self.timed_out,
        }


@dataclass(frozen=True, slots=True)
class MachineEvidencePacket:
    base_commit: str
    head_commit: str
    tree_sha: str
    changed_files: tuple[str, ...]
    out_of_scope_files: tuple[str, ...]
    diff_line_count: int | None
    binary_files: tuple[str, ...] = ()
    commands: tuple[CommandEvidence, ...] = ()

    def to_dict(self) -> JSONObject:
        return {
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "tree_sha": self.tree_sha,
            "changed_files": list(self.changed_files),
            "out_of_scope_files": list(self.out_of_scope_files),
            "diff_line_count": self.diff_line_count,
            "binary_files": list(self.binary_files),
            "commands": [command.to_dict() for command in self.commands],
        }


def _git(repo_path: FilePath, *args: str, attr_source: str | None = None) -> bytes:
    env = {
        name: value for name, value in os.environ.items() if not name.startswith("GIT_")
    }
    env.update(LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    if attr_source is not None:
        env["GIT_ATTR_SOURCE"] = attr_source
    return subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=repo_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


def collect_git_evidence(
    repo_path: FilePath, base_ref: str, allowed_write_scope: Iterable[str]
) -> MachineEvidencePacket:
    """Compare the dispatched base and committed HEAD trees, pinned by full object IDs.

    Uncommitted changes are outside the receipt's snapshot. Disable rename detection
    so both the old and new path must be authorized. The churn is added plus deleted
    lines and is unknown if any binary change cannot be measured by Git.
    """
    base = (
        _git(
            repo_path,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{base_ref}^{{commit}}",
        )
        .decode("ascii")
        .strip()
    )
    head = (
        _git(repo_path, "rev-parse", "--verify", "HEAD^{commit}")
        .decode("ascii")
        .strip()
    )
    tree = (
        _git(repo_path, "rev-parse", "--verify", f"{head}^{{tree}}")
        .decode("ascii")
        .strip()
    )
    records = _git(
        repo_path,
        "diff-tree",
        "--no-commit-id",
        "-r",
        "--numstat",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--diff-algorithm=myers",
        "--no-indent-heuristic",
        "--ignore-submodules=none",
        "--submodule=short",
        base,
        head,
        "--",
        attr_source=head,
    )
    changed = []
    binary = []
    line_count = 0
    for record in records.split(b"\0")[:-1]:
        added, deleted, raw_path = record.split(b"\t", 2)
        path = raw_path.decode("utf-8", errors="surrogateescape")
        changed.append(path)
        if added == deleted == b"-":
            binary.append(path)
        else:
            line_count += int(added) + int(deleted)
    return MachineEvidencePacket(
        base_commit=base,
        head_commit=head,
        tree_sha=tree,
        changed_files=tuple(sorted(changed)),
        out_of_scope_files=out_of_scope(changed, allowed_write_scope),
        diff_line_count=None if binary else line_count,
        binary_files=tuple(sorted(binary)),
    )


def _command_tail(
    process: subprocess.Popen[bytes], deadline: float
) -> tuple[bytes, bool, bool]:
    """Drain a POSIX pipe while retaining a bounded tail and enforcing one deadline."""
    assert process.stdout is not None
    tail = bytearray()
    truncated = False
    with selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not selector.select(remaining):
                return bytes(tail), truncated, True
            chunk = os.read(process.stdout.fileno(), 65536)
            if not chunk:
                break
            tail.extend(chunk)
            if len(tail) > FAILURE_SUMMARY_BYTES:
                del tail[:-FAILURE_SUMMARY_BYTES]
                truncated = True
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return bytes(tail), truncated, True
    return bytes(tail), truncated, False


def collect_command_evidence(
    argv: Sequence[str], cwd: FilePath, timeout_s: float
) -> CommandEvidence:
    """Run a trusted argv in the caller's test environment and summarize failures.

    The summary is the final 2048 bytes of combined output. The caller controls the
    command and is responsible for sandboxing and scrubbing output before sharing.
    """
    if (
        isinstance(argv, str)
        or not argv
        or not math.isfinite(timeout_s)
        or timeout_s <= 0
    ):
        raise ValueError("a nonempty argv and a positive finite timeout are required")
    deadline = time.monotonic() + timeout_s
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        return CommandEvidence(None, f"command could not start (errno {exc.errno})")
    with process:
        try:
            output, truncated, timed_out = _command_tail(process, deadline)
        except BaseException:
            _kill_command_group(process)
            raise
        if timed_out:
            _kill_command_group(process)
        exit_code = process.wait()

    if exit_code == 0 and not timed_out:
        return CommandEvidence(0)
    return CommandEvidence(
        exit_code,
        output.decode("utf-8", errors="replace").strip(),
        truncated,
        timed_out,
    )


def _kill_command_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

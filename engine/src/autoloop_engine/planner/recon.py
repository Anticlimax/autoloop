"""Read committed project metadata and project-local task reservations."""

import json
import os
import select
import subprocess
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..db.ledger import Ledger
from ..governance.rules import AUTHORITY_SOURCE, effective, records
from ..memory.scope_assets import guarded_text, scope_guidance, split_scope


@dataclass(frozen=True)
class Reservation:
    task_id: str
    write_scope: tuple[str, ...]


@dataclass(frozen=True)
class Recon:
    commit: str
    files: frozenset[str]
    directories: frozenset[str]
    special_paths: frozenset[str]
    context: dict[str, str]
    active: tuple[Reservation, ...]
    duplicates: tuple[str, ...]
    max_concurrent: int
    human_gate_actions: frozenset[str]


def _git_argv(root: Path, *args: str) -> list[str]:
    return [
        "git",
        "--no-optional-locks",
        "--no-replace-objects",
        "-C",
        str(root),
        *args,
    ]


def _git_env() -> dict[str, str]:
    return {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        },
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    }


def git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        _git_argv(root, *args),
        env=_git_env(),
        check=True,
        capture_output=True,
        timeout=15,
    ).stdout


@contextmanager
def hold_ref(root: Path, ref: str, expected: str):
    """Verify and lock a direct ref without writing its value."""
    # The verify-only transaction must not run hooks inside the ledger write.
    argv = _git_argv(
        root, "-c", "core.hooksPath=/dev/null", "update-ref", "--stdin", "-z"
    )
    with subprocess.Popen(
        argv,
        env=_git_env(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as transaction:
        assert transaction.stdin is not None and transaction.stdout is not None
        try:
            transaction.stdin.write(
                os.fsencode(f"option no-deref\0verify {ref}\0{expected}\0prepare\0")
            )
            transaction.stdin.flush()
            if not select.select([transaction.stdout], [], [], 15)[0]:
                raise subprocess.TimeoutExpired(argv, 15)
            if transaction.stdout.readline() != b"prepare: ok\n":
                raise subprocess.CalledProcessError(1, argv)

            # A no-deref transaction on a symbolic ref locks only the alias.
            resolved = git(
                root,
                "rev-parse",
                "--symbolic-full-name",
                "--verify",
                "--end-of-options",
                ref,
            )
            if resolved.rstrip(b"\n") != os.fsencode(ref):
                raise ValueError("integration must be a direct ref")
            yield
        finally:
            try:
                # EOF aborts the prepared transaction and releases the ref lock.
                transaction.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                transaction.terminate()
                try:
                    transaction.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    transaction.kill()
                    transaction.wait()


def _normalized(value: str) -> str:
    return " ".join(value.casefold().split())


def inspect_repository(
    ledger: Ledger,
    project_id: str,
    worktree: Path,
    *,
    request: str = "",
    exclude_task_id: str | None = None,
    revision: str = "HEAD",
) -> Recon:
    """Read a committed tree from the project registered in the ledger."""
    worktree = worktree.resolve(strict=True)
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        project = db.execute(
            "SELECT * FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        if project is None:
            raise KeyError(project_id)
        directives = effective(records(db, project_id))
        tasks = db.execute(
            "SELECT id, title, raw_request, state, write_scope_json, policy_override_json FROM tasks "
            "WHERE project_id = ? AND id IS NOT ? AND source_type IS NOT ? ORDER BY id",
            (project_id, exclude_task_id, AUTHORITY_SOURCE),
        ).fetchall()

    if (
        Path(os.fsdecode(git(worktree, "rev-parse", "--show-toplevel").rstrip(b"\n")))
        != worktree
    ):
        raise ValueError("worktree must be the Git root")
    common = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if git(worktree, *common) != git(Path(project["repo_path"]), *common):
        raise ValueError("worktree does not belong to the registered project")

    commit = (
        git(
            worktree,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{commit}}",
        )
        .decode()
        .strip()
    )
    entries: dict[str, tuple[bytes, bytes]] = {}
    directories = {"."}
    for record in git(worktree, "ls-tree", "-rtz", commit).split(b"\0"):
        if not record:
            continue
        header, name = record.split(b"\t", 1)
        mode, kind, oid = header.split()
        path = os.fsdecode(name)
        if kind == b"tree":
            directories.add(path)
        # Symlinks and submodules must never be followed or treated as write paths.
        entries[path] = (mode, oid)

    context = {}
    for name in ("SOUL.md", "MEMORY.md"):
        mode, oid = entries.get(name, (b"", b""))
        if mode in {b"100644", b"100755"}:
            size = int(git(worktree, "cat-file", "-s", oid.decode()))
            if size <= 64 * 1024:
                context[name] = git(worktree, "cat-file", "blob", oid.decode()).decode(
                    "utf-8", errors="replace"
                )
    if directives:
        for name, text in context.items():
            context[name], _ = guarded_text(split_scope(text)[0] or "", directives)
        context["SOUL.md"] = context.get("SOUL.md", "") + scope_guidance(directives)

    active = []
    for task in tasks:
        if task["state"] in {"InProgress", "InReview", "Merging"} and not json.loads(
            task["policy_override_json"]
        ).get("plan_children"):
            scopes = json.loads(task["write_scope_json"])
            if not isinstance(scopes, list) or any(
                not isinstance(scope, str) for scope in scopes
            ):
                raise ValueError(f"invalid recorded write scope for task {task['id']}")
            active.append(Reservation(task["id"], tuple(scopes)))

    request_key = _normalized(request)
    return Recon(
        commit,
        frozenset(
            path
            for path, (mode, _) in entries.items()
            if mode in {b"100644", b"100755"}
        ),
        frozenset(directories),
        frozenset(
            path
            for path, (mode, _) in entries.items()
            if mode in {b"120000", b"160000"}
        ),
        context,
        tuple(active),
        tuple(
            task["id"]
            for task in tasks
            if request_key
            and request_key
            in {_normalized(task["title"]), _normalized(task["raw_request"])}
        ),
        project["max_concurrent"],
        frozenset(json.loads(project["policy_json"]).get("humanGateActions", [])),
    )

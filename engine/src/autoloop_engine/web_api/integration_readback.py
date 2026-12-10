"""Check commit ancestry in a registered local repository without publishing."""

import re
from pathlib import Path
from subprocess import SubprocessError
from time import monotonic

from ..merge.worktree import _git

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def integration_readback(repo_path: str, integration_branch: str, candidate: str) -> dict | None:
    if not isinstance(candidate, str) or not _OID.fullmatch(candidate):
        return None
    branch = integration_branch.removeprefix("refs/heads/")
    ref = "refs/heads/" + branch
    if not branch or "\0" in ref:
        return None
    deadline = monotonic() + 2

    def read(repo, *args, check=True):
        return _git(repo, "--no-lazy-fetch", *args, check=check, timeout=max(0, deadline - monotonic()))

    try:
        repo = Path(repo_path).resolve(strict=True)
        read(repo, "check-ref-format", ref)
        registered_root, shallow, branch_head = read(
            repo, "rev-parse", "--show-toplevel", "--is-shallow-repository",
            "--verify", "--end-of-options", ref + "^{commit}",
        ).stdout.splitlines()
        if Path(registered_root).resolve() != repo or not _OID.fullmatch(branch_head):
            return None
        if read(repo, "cat-file", "-t", candidate).stdout.strip() != "commit":
            return None
        status = read(repo, "merge-base", "--is-ancestor", candidate, branch_head, check=False).returncode
        if status not in (0, 1) or (status == 1 and shallow != "false"):
            return None
    except (OSError, ValueError, RuntimeError, SubprocessError):
        return None
    return {"branch": branch, "candidate": candidate, "branch_head": branch_head,
            "contains_candidate": status == 0}

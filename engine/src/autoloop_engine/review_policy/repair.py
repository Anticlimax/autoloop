"""Validate structured review findings and prepare a bounded Git correction."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..merge.worktree import _git, _git_argv, _git_env
from ..planner.recon import git as git_bytes
from ..sandbox.scanner import SecretScanner
from ._scope import out_of_scope
from .policy import MAX_MICRO_FIX_LINES, ReviewFinding, Severity


def parse_findings(raw):
    if not isinstance(raw, list) or len(raw) > 20:
        raise ValueError("invalid review findings")
    findings = []
    for item in raw:
        if not isinstance(item, dict) or set(item) != {
            "code",
            "severity",
            "summary",
            "paths",
            "estimated_lines",
        }:
            raise ValueError("invalid review finding")
        code, summary, paths, lines = (
            item["code"],
            item["summary"],
            item["paths"],
            item["estimated_lines"],
        )
        if (
            not isinstance(code, str)
            or not code.strip()
            or len(code) > 160
            or not isinstance(summary, str)
            or not summary.strip()
            or len(summary) > 1200
            or not isinstance(paths, list)
            or len(paths) > MAX_MICRO_FIX_LINES
            or any(not isinstance(path, str) or not path for path in paths)
            or (lines is not None and (type(lines) is not int or lines < 0))
        ):
            raise ValueError("invalid review finding details")
        findings.append(
            ReviewFinding(
                code, Severity(item["severity"]), summary, tuple(paths), lines
            )
        )
    if len({finding.code for finding in findings}) != len(findings):
        raise ValueError("duplicate review finding code")
    return tuple(findings)


def prepare_correction(tree, start, edits, findings, scope):
    """Create a commit through a private index without disturbing the active worktree."""
    allowed = {
        path
        for finding in findings
        if finding.severity == Severity.P1_MICRO_FIX
        for path in finding.paths
    }
    if not isinstance(edits, list) or not 0 < len(edits) <= MAX_MICRO_FIX_LINES:
        raise ValueError("a micro-fix needs bounded, exact replacements")
    changes = {}
    modes = {}
    scanner = SecretScanner()
    for edit in edits:
        if not isinstance(edit, dict) or set(edit) != {"path", "before", "after"}:
            raise ValueError("invalid micro-fix replacement")
        path, before, after = edit["path"], edit["before"], edit["after"]
        if (
            not all(isinstance(value, str) for value in (path, before, after))
            or path not in allowed
            or out_of_scope((path,), scope)
            or not before
            or before == after
            or len(before) + len(after) > 12_000
            or any(ord(char) < 32 for char in path)
            or "\\" in path
            or "\0" in before
            or "\0" in after
        ):
            raise ValueError("micro-fix exceeds its approved paths or edit bounds")
        if path not in changes:
            entry = _git(
                tree, "--literal-pathspecs", "ls-tree", start, "--", path
            ).stdout
            mode = entry.split(" ", 1)[0]
            if mode not in ("100644", "100755"):
                raise ValueError("micro-fix requires an existing regular file")
            size = int(_git(tree, "cat-file", "-s", f"{start}:{path}").stdout)
            if size > 256_000:
                raise ValueError("micro-fix source exceeds the text limit")
            modes[path] = mode
            changes[path] = git_bytes(tree, "show", f"{start}:{path}").decode()
        source = changes[path]
        if source.count(before) != 1:
            raise ValueError("micro-fix context must match exactly once")
        changes[path] = source.replace(before, after, 1)
    if changes.keys() != allowed:
        raise ValueError("micro-fix must cover every blocking finding path")

    with TemporaryDirectory(prefix="autoloop-fix-index-") as directory:
        env = {**_git_env(), "GIT_INDEX_FILE": str(Path(directory) / "index")}

        def git(*args, input_text=None):
            return (
                subprocess.run(
                    _git_argv(tree, *args),
                    env=env,
                    input=input_text.encode() if input_text is not None else None,
                    capture_output=True,
                    check=True,
                    timeout=10,
                )
                .stdout.decode()
                .strip()
            )

        git("read-tree", start)
        for path, content in changes.items():
            scanner.check(content.encode())
            blob = git("hash-object", "-w", "--stdin", input_text=content)
            git("update-index", "--cacheinfo", modes[path], blob, path)
        diff = git(
            "diff", "--cached", "--numstat", "--no-renames", "--no-ext-diff", start
        )
        counts = [
            value for line in diff.splitlines() for value in line.split("\t", 2)[:2]
        ]
        if (
            not counts
            or not all(value.isdecimal() for value in counts)
            or sum(map(int, counts)) > MAX_MICRO_FIX_LINES
        ):
            raise ValueError("actual micro-fix exceeds the line budget")
        return git(
            "commit-tree",
            git("write-tree"),
            "-p",
            start,
            "-m",
            "AutoLoop in-place review correction",
        )

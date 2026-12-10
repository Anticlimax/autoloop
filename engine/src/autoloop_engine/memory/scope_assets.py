"""Publish both project guidance assets through the existing Bot Git boundary."""

import hashlib
import re
from html import escape

from ..bots.context import parse_index
from ..bots.storage import INDEX, asset_path, local_git, read_asset, replace_asset
from ..governance.rules import ScopeDirective, normalized

MARKER = "<!-- autoloop scope directives -->\n"
GUIDANCE = ("SOUL.md", "MEMORY.md")
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s")
_ITEM = re.compile(r"^ {0,3}(?:[-+*]|\d+[.)])\s")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def split_scope(content: str | None) -> tuple[str | None, str]:
    if content is None:
        return None, ""
    before, marker, tail = content.partition(MARKER)
    return (before, marker + tail) if marker else (content, "")


def conflict(value: str, directive: ScopeDirective, tags=()) -> bool:
    return directive.matches((value,), tags) or any(
        normalized(tag) in normalized(value) for tag in directive.scope_tags
    )


def guarded_text(text: str, directives: tuple[ScopeDirective, ...]) -> tuple[str, int]:
    """Remove matching entries from live context. Prior revisions retain the entries."""
    active = tuple(rule for rule in directives if rule.kind == "deprecate")
    if not active:
        return text, 0
    kept, entry = [], []
    archived = 0
    discard_section = 0
    fence = ""

    def finish():
        nonlocal archived
        raw = "".join(entry)
        if any(conflict(raw, rule) for rule in active):
            archived += 1
        else:
            kept.append(raw)
        entry.clear()

    for line in text.splitlines(keepends=True):
        if fence:
            entry.append(line)
            if line.strip().startswith(fence):
                fence = ""
                finish()
            continue
        heading = _HEADING.match(line)
        if discard_section:
            if heading is None or len(heading[1]) > discard_section:
                continue
            discard_section = 0
        if heading:
            finish()
            if any(conflict(line, rule) for rule in active):
                discard_section = len(heading[1])
                archived += 1
            else:
                kept.append(line)
        elif match := _FENCE.match(line):
            finish()
            fence = match[1]
            entry.append(line)
        elif line.strip():
            if _ITEM.match(line):
                finish()
            entry.append(line)
        else:
            finish()
            kept.append(line)
    finish()
    return "".join(kept), archived


def scope_guidance(directives: tuple[ScopeDirective, ...]) -> str:
    return (
        MARKER
        + "\n## Approved project scope\n\n"
        + "".join(
            f"- **{rule.kind}** [{escape(', '.join((*rule.keywords, *rule.scope_tags)))}] "
            f"{escape(rule.effective_reason)} (approved by {escape(rule.approver_id)})\n"
            for rule in directives
        )
    )


def _git_assets(root, *args) -> set[str]:
    command, *options = args
    return set(local_git(root, command, "-z", *options).decode().split("\0")) - {""}


def _dirty(root) -> set[str]:
    return (
        _git_assets(root, "diff", "--name-only", "--no-renames")
        | _git_assets(root, "diff", "--cached", "--name-only", "--no-renames")
        | _git_assets(root, "ls-files", "--others", "--exclude-standard")
    )


def asset_head(bot) -> str:
    if (
        local_git(bot.root, "symbolic-ref", "HEAD").decode().strip()
        != "refs/heads/assets"
    ):
        raise ValueError("Project Bot asset branch is not checked out")
    return (
        local_git(bot.root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    )


def _committed(root, sha, path, scanner) -> str:
    asset_path(root, path)
    if not local_git(root, "ls-tree", sha, "--", path).startswith(b"100644 blob "):
        raise ValueError("scope publication requires a regular committed memory asset")
    return scanner.check(local_git(root, "show", f"{sha}:{path}")).decode()


def _hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


def _changed(root, base, target):
    return _git_assets(
        root,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "--no-renames",
        "-r",
        base,
        target,
    )


def prepare_assets(bot, scanner, base, directives):
    if asset_head(bot) != base or _dirty(bot.root):
        raise ValueError("Project Bot memory needs a clean approved baseline")
    index = parse_index(_committed(bot.root, base, INDEX, scanner))
    tracked = _git_assets(
        bot.root, "ls-tree", "-r", "--name-only", base, "--", "memory/"
    )
    memory = {path for path in tracked if path.endswith(".md")}
    if (
        set(index)
        - set(GUIDANCE)
        - memory
        - {path for path in index if path.startswith("skills/")}
    ):
        raise ValueError("Project Bot memory index refers to missing assets")
    paths = (*GUIDANCE, *sorted(memory))
    edits, archived = {}, 0
    for path in paths:
        before = _committed(bot.root, base, path, scanner)
        text, _ = split_scope(before) if path in GUIDANCE else (before, "")
        assert text is not None
        after, conflicts = guarded_text(text, directives)
        if path in GUIDANCE:
            # A dedicated delimiter survives template-based memory evolution.
            if after and not after.endswith("\n"):
                after += "\n"
            after += scope_guidance(directives)
        if after != before:
            scanner.check(after.encode())
            edits[path] = {"prior": _hash(before), "after": after}
            archived += conflicts
    return edits, archived


def publish_assets(bot, scanner, base, directive_id, edits) -> str:
    """Resume only the exact persisted write, including after Git committed it."""
    root = bot.root
    head = asset_head(bot)
    message = f"Project scope directive {directive_id}"
    if head != base:
        if (
            local_git(root, "rev-list", "--parents", "-n", "1", head).decode().split()
            != [head, base]
            or local_git(root, "show", "-s", "--format=%s", head).decode().strip()
            != message
            or _changed(root, base, head) != set(edits)
            or _dirty(root)
            or any(
                _committed(root, head, path, scanner) != edit["after"]
                for path, edit in edits.items()
            )
        ):
            raise ValueError("Project Bot memory diverged from the scope write intent")
        return head
    if _dirty(root) - set(edits):
        raise ValueError("unrelated Project Bot edits prevent scope publication")
    for path, edit in edits.items():
        before = _committed(root, base, path, scanner)
        current = read_asset(root, path, scanner)
        staged = scanner.check(local_git(root, "show", f":{path}")).decode()
        if _hash(before) != edit["prior"] or any(
            value not in (before, edit["after"]) for value in (current, staged)
        ):
            raise ValueError("Project Bot memory changed during scope publication")
    if not edits:
        return base
    for path, edit in edits.items():
        replace_asset(root, path, edit["after"])
    local_git(root, "add", "--", *edits)
    tree = local_git(root, "write-tree").decode().strip()
    if _changed(root, base, tree) != set(edits) or any(
        _committed(root, tree, path, scanner) != edit["after"]
        for path, edit in edits.items()
    ):
        raise ValueError(
            "staged Project Bot memory differs from the scope write intent"
        )
    commit = (
        local_git(root, "commit-tree", tree, "-p", base, "-m", message).decode().strip()
    )
    local_git(root, "update-ref", "refs/heads/assets", commit, base)
    if asset_head(bot) != commit or _dirty(root):
        raise ValueError("Project Bot memory changed while publishing")
    return commit

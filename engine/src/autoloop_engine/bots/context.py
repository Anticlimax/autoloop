"""Compose a short-lived task context from project assets and reusable role guidance."""

import json
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType

from ..models import VerificationTier, WorkerRole, WorkerRun
from .storage import (
    INDEX,
    BotNotInitialized,
    BotStore,
    asset_path,
    local_git,
    relative_path,
)

MAX_CONTEXT_ASSETS = 8
MAX_CONTEXT_ASSET_BYTES = 8 * 1024
MAX_ASSET_INDEX_BYTES = 64 * 1024

GUARDRAILS = (
    "Require fresh-session independent review of the original assertions and exact commit "
    "for T1 and T2. Preserve protected human gates and original assertions at every tier. "
    "Require exact human authorization at protected gates. "
    "Never escalate a model tier automatically without explicit scoped authorization."
)


@dataclass(frozen=True, slots=True)
class RoleTemplate:
    instructions: str
    capabilities: tuple[str, ...]


ROLE_PROFILES = MappingProxyType(
    {
        WorkerRole.PLANNER: RoleTemplate(
            "Inspect the repository, map each original assertion and propose bounded task slices.",
            ("repository_read", "plan"),
        ),
        WorkerRole.BUILDER: RoleTemplate(
            "Implement within the task write scope. Record checks and freeze the exact candidate.",
            ("repository_read", "scoped_write", "test"),
        ),
        WorkerRole.BROWSER_QA: RoleTemplate(
            "Exercise the authorized user flow and capture observed evidence at the target entry point.",
            ("browser", "capture_evidence"),
        ),
        WorkerRole.VERIFIER: RoleTemplate(
            "Start a fresh session. Evaluate original assertions, acceptance_mappings and "
            "project red lines on the read-only exact commit. Report evidence for failed "
            "criteria. Avoid synthetic extreme preconditions outside those requirements.",
            ("repository_read", "test", "capture_evidence"),
        ),
        WorkerRole.AUDITOR: RoleTemplate(
            "Inspect records read-only and prepare findings and proposed patches for review.",
            ("repository_read", "audit"),
        ),
    }
)

_TEST_BUDGET = {
    VerificationTier.T0: "Use applicable static checks. Budget: zero new unit tests.",
    VerificationTier.T1: (
        "Budget: 3–8 core new tests for the main path and key failures. "
        "Run affected modules. Target 15 seconds and keep new tests within 30 seconds."
    ),
    VerificationTier.T2: (
        "Cover applicable core invariants and red lines, including concurrency or real "
        "Git where needed. Keep end-to-end checks to representative cases."
    ),
}


def role_template(role: WorkerRole, tier: VerificationTier) -> RoleTemplate:
    if role in (WorkerRole.BUILDER, WorkerRole.FIX):
        base = ROLE_PROFILES[WorkerRole.BUILDER]
        return RoleTemplate(
            f"{base.instructions} {_TEST_BUDGET[tier]} "
            "Use in-memory parameterization for pure rules and string checks. "
            "Avoid repeating real Git, SQLite or external processes for those checks. "
            "Mark slow end-to-end tests with @pytest.mark.slow.",
            base.capabilities,
        )
    return ROLE_PROFILES[role]


@dataclass(frozen=True, slots=True)
class TaskSlice:
    project_id: str
    client_scope: str
    task_id: str
    spec_version: int
    write_scope: tuple[str, ...]
    verification_tier: VerificationTier = VerificationTier.T1


@dataclass(frozen=True, slots=True)
class ContextAsset:
    path: str
    text: str


@dataclass(frozen=True, slots=True)
class ProjectAssets:
    commit: str | None = None
    assets: tuple[ContextAsset, ...] = ()
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class WorkerContext:
    task: TaskSlice
    run: WorkerRun
    role: RoleTemplate
    guardrails: str
    safety_rules: tuple[str, ...]
    assets: tuple[ContextAsset, ...]


def paths(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError("expected repository path entries")
    return tuple(dict.fromkeys(str(relative_path(value)) for value in values))


def folded(value: str) -> str:
    return unicodedata.normalize("NFC", value.casefold())


def matches(scope: tuple[str, ...], asset_scope: tuple[str, ...]) -> bool:
    requested = {PurePosixPath(folded(value)) for value in scope}
    indexed_paths = {PurePosixPath(folded(value)) for value in asset_scope}
    return any(
        wanted.is_relative_to(indexed) or indexed.is_relative_to(wanted)
        for wanted in requested
        for indexed in indexed_paths
    )


def indexed_asset(relative: str) -> bool:
    parts = relative_path(relative).parts
    return (
        relative == "MEMORY.md"
        or (len(parts) >= 2 and parts[0] == "memory" and parts[-1].endswith(".md"))
        or (len(parts) == 3 and parts[0] == "skills" and parts[-1] == "SKILL.md")
    )


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON fields")
    return fields


def parse_index(raw: str | None) -> dict[str, tuple[str, ...]]:
    if raw is None:
        raise ValueError("Project Bot context index is missing")
    try:
        index = json.loads(raw, object_pairs_hook=unique_fields)
        if (
            not isinstance(index, dict)
            or len({folded(name) for name in index}) != len(index)
            or any(
                not indexed_asset(name) or not isinstance(scope, list) or not scope
                for name, scope in index.items()
            )
        ):
            raise ValueError()
        return {name: paths(scope) for name, scope in index.items()}
    except (TypeError, ValueError):
        raise ValueError("invalid Project Bot context index") from None


def _read_project_assets(
    store, bot, write_scope: tuple[str, ...] | None
) -> ProjectAssets:
    commit = (
        local_git(bot.root, "rev-parse", "--verify", "refs/heads/assets^{commit}")
        .decode()
        .strip()
    )

    def tracked(name: str, limit: int) -> tuple[str | None, bool]:
        asset_path(bot.root, name)
        entry = local_git(bot.root, "ls-tree", "-lz", commit, "--", name)
        if not entry:
            return None, False
        metadata, path = entry.removesuffix(b"\0").split(b"\t", 1)
        mode, kind, oid, size = metadata.split()
        if (
            mode not in (b"100644", b"100755")
            or kind != b"blob"
            or path != name.encode()
        ):
            raise ValueError("expected an ordinary committed Project Bot asset")
        if int(size) > limit:
            return None, True
        raw = local_git(bot.root, "cat-file", "blob", oid.decode())
        return store.scanner.check(raw).decode("utf-8"), False

    selected = ["SOUL.md"]
    if write_scope is None:
        selected.append("MEMORY.md")
    elif scope := paths(write_scope):
        raw, oversized = tracked(INDEX, MAX_ASSET_INDEX_BYTES)
        if oversized:
            raise ValueError("Project Bot context index exceeds the size limit")
        if raw is not None:
            index = parse_index(raw)
            selected.extend(
                name
                for name, indexed in sorted(index.items())
                if matches(scope, indexed)
            )

    assets = []
    truncated = len(selected) > MAX_CONTEXT_ASSETS
    for name in selected[:MAX_CONTEXT_ASSETS]:
        content, oversized = tracked(name, MAX_CONTEXT_ASSET_BYTES)
        truncated |= oversized
        if content is not None:
            assets.append(ContextAsset(name, content))
    return ProjectAssets(commit, tuple(assets), truncated)


def project_assets(
    store: BotStore,
    slug: str,
    *,
    project_id: str,
    client_scope: str,
    repo_path: str,
    write_scope: tuple[str, ...] | None = None,
) -> ProjectAssets:
    """Use the registered Bot's committed snapshot for planning or scoped execution."""
    try:
        with store.locked(slug, client_scope=client_scope) as bot:
            if bot.project.id != project_id or bot.project.repo_path != repo_path:
                raise PermissionError("Project Bot does not match the ledger project")
            return _read_project_assets(store, bot, write_scope)
    except BotNotInitialized:
        return ProjectAssets()


def render_context(
    store: BotStore, slug: str, task: TaskSlice, run: WorkerRun
) -> WorkerContext:
    if run.task_id != task.task_id or run.spec_version != task.spec_version:
        raise PermissionError("worker run does not match the task slice")
    scope = paths(task.write_scope)
    role = role_template(run.requested.role, task.verification_tier)
    with store.locked(slug, client_scope=task.client_scope) as bot:
        if bot.project.id != task.project_id:
            raise PermissionError("task slice does not belong to this Project Bot")
        assets = ()
        # The verifier gets the original assertions and exact commit from its caller.
        if run.requested.role != WorkerRole.VERIFIER:
            assets = _read_project_assets(store, bot, scope).assets
        return WorkerContext(task, run, role, GUARDRAILS, bot.safety_rules, assets)

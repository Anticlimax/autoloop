"""JSON plan protocol and deterministic checks. Assertion commands are data."""

import re
import unicodedata
from collections.abc import Iterable
from graphlib import CycleError, TopologicalSorter
from itertools import combinations
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..models import DependencyType
from .recon import Recon

type Tier = Literal["L0", "L1", "L2"]
Nonempty = Annotated[str, Field(min_length=1)]
KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
Key = Annotated[str, Field(pattern=KEY_PATTERN)]
BLOCKING = (DependencyType.HARD_BLOCKS, DependencyType.CONTRACT_THEN_PARALLEL)


class Protocol(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Criterion(Protocol):
    id: Key
    method: Literal["command", "inspect", "manual"]
    target: str = ""
    argv: tuple[str, ...] = ()
    operator: Literal["equals", "contains", "exit_code", "exists"]
    expected: str | int | bool
    use_case: dict[str, str] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class Prerequisite(Protocol):
    task: Key
    relation: Literal["hard_blocks", "contract_then_parallel", "related"] = (
        "hard_blocks"
    )


class Step(Protocol):
    key: Key
    title: Nonempty
    role: Literal["implementation", "contract", "sample", "batch", "human"] = (
        "implementation"
    )
    write_scope: tuple[Nonempty, ...] = ()
    acceptance: tuple[Criterion, ...]
    prerequisites: tuple[Prerequisite, ...] = ()
    actions: tuple[Nonempty, ...] = ()
    sessions: Annotated[int, Field(ge=1)] = 1
    verification_profile: Key | None = Field(default=None, exclude_if=lambda value: value is None)
    observations: tuple[dict, ...] = Field(default=(), exclude_if=lambda value: not value)


class Mapping(Protocol):
    parent_criterion_id: Key
    layer: Literal["subtask", "parent_integration"]
    task: Key | None = None


class Plan(Protocol):
    tier: Tier
    module_count: Annotated[int, Field(ge=1)]
    architecture_decision: bool = False
    parallelism: Annotated[int, Field(ge=1)] = 1
    parent: Step
    children: tuple[Step, ...] = ()
    acceptance_mappings: tuple[Mapping, ...]


PLAN_SCHEMA = Plan.model_json_schema()


class InvalidPlan(ValueError):
    """A structured plan failed one or more static checks."""


class Finding(Protocol):
    check: str
    detail: str


class Validation(Protocol):
    findings: tuple[Finding, ...]
    human_gates: dict[str, tuple[str, ...]]
    warnings: tuple[Finding, ...] = ()

    def require_valid(self) -> None:
        if self.findings:
            raise InvalidPlan(
                "; ".join(f"{issue.check}: {issue.detail}" for issue in self.findings)
            )


def criterion_executable(criterion: Criterion) -> bool:
    expected = criterion.expected
    if isinstance(expected, str):
        if expected.strip().casefold() in {
            "",
            "ok",
            "works",
            "correct",
            "as expected",
            "tbd",
            "todo",
            "正常",
            "通过",
            "符合预期",
        }:
            return False
    if criterion.method == "command":
        return (
            bool(criterion.argv)
            and bool(criterion.argv[0])
            and all("\0" not in arg for arg in criterion.argv)
            and not criterion.target
            and (
                criterion.operator == "contains"
                and isinstance(expected, str)
                or criterion.operator == "exit_code"
                and type(expected) is int
                and 0 <= expected <= 255
                or criterion.operator == "equals"
                and isinstance(expected, str)
            )
        )
    return (
        not criterion.argv
        and bool(criterion.target.strip())
        and (
            criterion.operator == "equals"
            or criterion.operator == "contains"
            and isinstance(expected, str)
            or criterion.operator == "exists"
            and type(expected) is bool
        )
    )


def valid_path(scope: str, recon: Recon) -> bool:
    path = PurePosixPath(scope)
    if (
        scope in {"", "."}
        or path.is_absolute()
        or path.as_posix() != scope
        or scope in recon.special_paths
        or ".." in path.parts
        or any(part.casefold() == ".git" for part in path.parts)
        or re.search(r"[\\*?\[\]\x00-\x1f]", scope)
    ):
        return False
    # Reject descendants of tracked files, symlinks, and submodule gitlinks.
    return scope in recon.directories or str(path.parent) in recon.directories


def _overlapping_paths(left: Iterable[str], right: Iterable[str]):
    # Consider case and Unicode aliases conservatively across supported filesystems.
    def normalized(paths):
        return [(path, unicodedata.normalize("NFC", path.casefold())) for path in paths]

    right_paths = normalized(right)
    return (
        (left_path, right_path)
        for left_path, a in normalized(left)
        for right_path, b in right_paths
        if a == b or a.startswith(b + "/") or b.startswith(a + "/")
    )


def overlapping_paths(left: Iterable[str], right: Iterable[str]) -> list[tuple[str, str]]:
    return list(_overlapping_paths(left, right))


def scopes_overlap(left: Iterable[str], right: Iterable[str]) -> bool:
    return any(_overlapping_paths(left, right))


def _ancestors(deps: dict[str, set[str]]) -> dict[str, set[str]]:
    result = {}
    for key in TopologicalSorter(deps).static_order():
        result[key] = deps[key] | set().union(*(result[dep] for dep in deps[key]))
    return result


def _width(ancestors: dict[str, set[str]]) -> int:
    # A maximum matching in the dependency order gives the maximum antichain size.
    matched = {}

    def augment(key: str, seen: set[str]) -> bool:
        for dep in sorted(ancestors[key] - seen):
            if dep in seen:
                continue
            seen.add(dep)
            if dep not in matched or augment(matched[dep], seen):
                matched[dep] = key
                return True
        return False

    return len(ancestors) - sum(augment(key, set()) for key in ancestors)


def parallel_pairs(ancestors):
    return [
        (left, right) for left, right in combinations(ancestors, 2)
        if left not in ancestors[right] and right not in ancestors[left]
    ]


def mapping_errors(
    acceptance: tuple[Criterion, ...],
    mappings: tuple[Mapping, ...],
    child_keys: set[str],
) -> list[str]:
    ids = {criterion.id for criterion in acceptance}
    covered = set()
    errors = []
    for mapping in mappings:
        if mapping.parent_criterion_id not in ids or (
            mapping.layer == "subtask"
            and mapping.task not in child_keys
            or mapping.layer == "parent_integration"
            and mapping.task is not None
        ):
            errors.append(
                f"invalid target {mapping.task or mapping.layer} for parent criterion {mapping.parent_criterion_id}"
            )
        else:
            covered.add(mapping.parent_criterion_id)
    errors.extend(f"unmapped parent criterion {key}" for key in sorted(ids - covered))
    return errors


def compare_criteria(parent: Criterion, child: Criterion) -> str:
    if (parent.method, parent.target, parent.argv) != (child.method, child.target, child.argv):
        return "unknown"
    if (parent.operator == child.operator and type(parent.expected) is type(child.expected)
            and parent.expected == child.expected):
        return "covers"
    if child.operator == "exists" and child.expected is True and parent.operator in ("contains", "equals"):
        return "weaker"
    if isinstance(parent.expected, str) and isinstance(child.expected, str):
        if parent.operator == "contains" and child.operator in ("contains", "equals") and parent.expected in child.expected:
            return "covers"
        if child.operator == "contains" and parent.operator in ("contains", "equals") and child.expected in parent.expected:
            return "weaker"
    return "unknown"


def gate_actions(step: Step, configured: frozenset[str]) -> tuple[str, ...]:
    fields = " ".join(
        (
            step.title,
            *step.actions,
            *(arg for criterion in step.acceptance for arg in criterion.argv),
        )
    ).casefold()
    aliases = {
        "production-deploy": (
            "deploy production",
            "deploy to production",
            "生产发布",
            "部署到生产",
        ),
        "external-send": ("send externally", "业务外发", "对外发送"),
        "scheduler-switch": ("switch scheduler", "切换调度器"),
    }
    normalized = re.sub(r"[\s_-]+", " ", fields)
    return tuple(
        action
        for action in sorted(configured)
        if any(
            re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", normalized)
            if phrase.isascii()
            else phrase in normalized
            for phrase in (
                re.sub(r"[\s_-]+", " ", action.casefold()),
                *aliases.get(action, ()),
            )
        )
    )


def validate_plan(plan: Plan, recon: Recon, *, scheduler_manages_conflicts=False) -> Validation:
    findings = []
    warnings = []
    gates = {}

    def report(check: str, detail: str) -> None:
        findings.append(Finding(check=check, detail=detail))

    if len(plan.children) > 50:
        report("granularity", "plan exceeds fifty child tasks")
        return Validation(findings=tuple(findings), human_gates={})

    children = {child.key: child for child in plan.children}
    deps = {key: set() for key in children}
    if len(children) != len(plan.children) or plan.parent.key in children:
        report("dag", "task keys must be unique")
    if plan.parent.prerequisites:
        report("dag", "within-plan dependencies belong to child tasks")
    for child in plan.children:
        for dependency in child.prerequisites:
            if dependency.task not in children or dependency.task == child.key:
                report("dag", f"{child.key} has invalid dependency {dependency.task}")
            elif dependency.relation in BLOCKING:
                if dependency.relation == DependencyType.CONTRACT_THEN_PARALLEL and (
                    children[dependency.task].role != "contract"
                ):
                    report("dag", f"{dependency.task} must be a contract task")
                deps[child.key].add(dependency.task)
    try:
        ancestors = _ancestors(deps)
    except CycleError as exc:
        ancestors = {}
        report("dag", "blocking dependency cycle: " + " → ".join(exc.args[1]))

    steps = plan.children or (plan.parent,)
    for step in (plan.parent, *plan.children):
        for scope in step.write_scope:
            if not valid_path(scope, recon):
                report("path", f"{step.key} has invalid write path {scope!r}")
        if (not step.acceptance and not (scheduler_manages_conflicts and (step.observations or step.verification_profile))) or len({a.id for a in step.acceptance}) != len(
            step.acceptance
        ):
            report(
                "assertion", f"{step.key} needs uniquely identified acceptance criteria"
            )
        for criterion in step.acceptance:
            if not criterion_executable(criterion):
                report(
                    "assertion",
                    f"{step.key}/{criterion.id} lacks a concrete executable check",
                )
        actions = gate_actions(step, recon.human_gate_actions)
        if actions:
            gates[step.key] = actions
            if step.role != "human" or step.write_scope:
                report(
                    "human_gate",
                    f"{step.key} must isolate gated actions in a human step",
                )
        if (
            any(a.method == "manual" for a in step.acceptance)
            and step in steps
            and step.role != "human"
        ):
            report(
                "human_gate",
                f"{step.key} must isolate manual execution in a human step",
            )
        if step in steps and (step.sessions != 1 or len(set(step.write_scope)) > 5):
            report(
                "granularity", f"{step.key} exceeds one session or five write scopes"
            )

    runnable = {step.key for step in steps if step.role != "human"}
    if plan.tier == "L0" and runnable:
        width = 1
    else:
        width = _width(
            {key: ancestors[key] & runnable for key in ancestors if key in runnable}
        )
    if not scheduler_manages_conflicts:
        if (
            width > plan.parallelism
            or plan.parallelism > recon.max_concurrent
            or width + len(recon.active) > recon.max_concurrent
        ):
            report(
                "parallelism",
                f"planned width {width} and {len(recon.active)} active tasks exceed capacity",
            )
        for step in steps:
            if step.role == "human":
                continue
            for active in recon.active:
                if scopes_overlap(step.write_scope, active.write_scope):
                    report(
                        "parallelism", f"{step.key} overlaps active task {active.task_id}"
                    )
        for left, right in parallel_pairs(ancestors):
            paths = overlapping_paths(children[left].write_scope, children[right].write_scope)
            if paths:
                report("parallelism", f"{left} and {right} may write concurrently: {paths}")

    count = len(plan.children)
    if plan.architecture_decision or count > 5:
        tier = "L2"
    elif count or plan.module_count > 1:
        tier = "L1"
    else:
        tier = "L0"
    if plan.tier != tier or tier != "L0" and count < 2:
        report(
            "granularity",
            "tier does not match task count, module count or architecture decision",
        )
    for key, step in children.items():
        if (
            step.role == "batch"
            and key in ancestors
            and not any(children[dep].role == "sample" for dep in ancestors[key])
        ):
            report("granularity", f"{key} requires a blocking sample step")
        if (
            key in runnable
            and key in ancestors
            and any(children[dep].role == "human" for dep in ancestors[key])
        ):
            report(
                "human_gate", f"{key} depends on a human step for automatic execution"
            )

    for error in mapping_errors(
        plan.parent.acceptance, plan.acceptance_mappings, set(children)
    ):
        report("acceptance_mappings", f"{plan.parent.key}: {error}")
    parent_checks = {check.id: check for check in plan.parent.acceptance}
    for mapping in plan.acceptance_mappings:
        key = mapping.parent_criterion_id
        if mapping.layer != "subtask" or mapping.task not in children or key not in parent_checks:
            continue
        child_check = next((check for check in children[mapping.task].acceptance if check.id == key), None)
        comparison = compare_criteria(parent_checks[key], child_check) if child_check else "unknown"
        edge = f"{plan.parent.key}/{key} → {mapping.task}/{key}"
        if comparison == "weaker":
            report("acceptance_mappings", f"{edge} 子卡验收弱于父断言")
        elif comparison == "unknown":
            warnings.append(Finding(check="acceptance_mappings", detail=f"{edge} 无法判定子卡是否覆盖父断言"))
    return Validation(findings=tuple(findings), human_gates=gates, warnings=tuple(warnings))

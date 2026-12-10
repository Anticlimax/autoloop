"""Pure review decisions. Execution, approvals and merge checks stay with the caller."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum

from ._scope import out_of_scope
from .evidence import MachineEvidencePacket

MAX_MICRO_FIX_LINES = 30
MAX_CONSECUTIVE_REJECTIONS = 2


class Severity(StrEnum):
    P0_BLOCKER = "P0_BLOCKER"
    P1_MICRO_FIX = "P1_MICRO_FIX"
    P2_NIT = "P2_NIT"


class ReviewAction(StrEnum):
    APPROVE = "APPROVE"
    APPROVE_WITH_NITS = "APPROVE_WITH_NITS"
    IN_PLACE_MICRO_FIX = "IN_PLACE_MICRO_FIX"
    FULL_REJECT = "FULL_REJECT"
    REBASE_AND_MICRO_FIX = "REBASE_AND_MICRO_FIX"
    ESCALATE_HUMAN = "ESCALATE_HUMAN"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    """The code identifies an assertion and cause consistently across review rounds."""

    code: str
    severity: Severity
    summary: str
    paths: tuple[str, ...] = ()
    estimated_lines: int | None = None


@dataclass(frozen=True, slots=True)
class BaselineDriftEvidence:
    """Verifier facts from a controlled comparison in which only the base changed.

    The two runs use identical candidate changes, assertions and environment.
    Ancestry is established against full Git commit IDs by the caller.
    """

    dispatch_base: str
    integration_head: str
    dispatch_base_is_ancestor: bool
    same_candidate_and_environment: bool
    passed_on_dispatch_base: bool
    failed_on_integration_head: bool
    failing_codes: tuple[str, ...]


def is_baseline_drift(evidence: BaselineDriftEvidence | None) -> bool:
    """A different integration tip alone cannot establish the cause of a failure."""
    return (
        evidence is not None
        and bool(
            evidence.dispatch_base
            and evidence.integration_head
            and evidence.failing_codes
        )
        and evidence.dispatch_base != evidence.integration_head
        and evidence.dispatch_base_is_ancestor
        and evidence.same_candidate_and_environment
        and evidence.passed_on_dispatch_base
        and evidence.failed_on_integration_head
    )


@dataclass(frozen=True, slots=True)
class BudgetPolicy:
    max_turns: int
    max_tokens: int

    def __post_init__(self) -> None:
        _check_counter(self.max_turns)
        _check_counter(self.max_tokens)

    def stop_reason(self, turns_used: int, tokens_used: int) -> str | None:
        """At the cap the caller has no capacity to begin another action."""
        _check_counter(turns_used)
        _check_counter(tokens_used)
        if turns_used >= self.max_turns or tokens_used >= self.max_tokens:
            return (
                f"Review budget exhausted (turns {turns_used}/{self.max_turns}, "
                f"tokens {tokens_used}/{self.max_tokens})"
            )
        return None


@dataclass(frozen=True, slots=True)
class FailureStreak:
    """Consecutive completed independent rejections for the same causes."""

    codes: tuple[str, ...] = ()
    count: int = 0

    def __post_init__(self) -> None:
        _check_counter(self.count)
        if bool(self.codes) != bool(self.count):
            raise ValueError("a nonempty rejection streak requires cause codes")


@dataclass(frozen=True, slots=True)
class ReviewDecision:
    action: ReviewAction
    reason: str
    failure_streak: FailureStreak
    nits: tuple[ReviewFinding, ...] = ()
    baseline_drift: bool = False

    @property
    def requires_human(self) -> bool:
        """The second same-cause full rejection also stops automated correction."""
        return self.failure_streak.count >= MAX_CONSECUTIVE_REJECTIONS


def _check_counter(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("review counters and limits must be nonnegative integers")


def _can_micro_fix(
    findings: Sequence[ReviewFinding],
    write_scope: tuple[str, ...],
    attempts_used: int,
    max_attempts: int,
) -> bool:
    if attempts_used >= max_attempts:
        return False
    total_lines = 0
    for finding in findings:
        estimate = finding.estimated_lines
        if (
            type(estimate) is not int
            or estimate < 0
            or not finding.paths
            or out_of_scope(finding.paths, write_scope)
        ):
            return False
        total_lines += estimate
    return total_lines <= MAX_MICRO_FIX_LINES


def evaluate_review_action(
    findings: Sequence[ReviewFinding],
    *,
    write_scope: Iterable[str],
    budget: BudgetPolicy,
    turns_used: int,
    tokens_used: int,
    micro_fix_attempts_used: int,
    max_micro_fix_attempts: int,
    failure_streak: FailureStreak = FailureStreak(),
    baseline: BaselineDriftEvidence | None = None,
    candidate_evidence: MachineEvidencePacket | None = None,
) -> ReviewDecision:
    """Evaluate one completed independent review of the candidate.

    The caller applies each distinct review once and accounts for a micro-fix and
    its recheck before asking for another action. After a human authorizes any
    resumption, the orchestration layer enforces the scope of that authorization.
    Approval here only classifies findings. The caller still enforces independent
    verification, merge and human gates.
    """
    nits = tuple(finding for finding in findings if finding.severity == Severity.P2_NIT)
    reason = budget.stop_reason(turns_used, tokens_used)
    if reason is not None:
        return ReviewDecision(
            ReviewAction.BUDGET_EXCEEDED, reason, failure_streak, nits
        )
    if failure_streak.count >= MAX_CONSECUTIVE_REJECTIONS:
        return ReviewDecision(
            ReviewAction.ESCALATE_HUMAN,
            "Two completed independent reviews rejected the candidate for the same causes",
            failure_streak,
            nits,
        )

    _check_counter(micro_fix_attempts_used)
    _check_counter(max_micro_fix_attempts)
    scope = tuple(write_scope)
    observed_outside = candidate_evidence is not None and (
        candidate_evidence.out_of_scope_files
        or out_of_scope(candidate_evidence.changed_files, scope)
    )
    blocking = tuple(
        finding for finding in findings if finding.severity != Severity.P2_NIT
    )
    if not blocking and not observed_outside:
        action = ReviewAction.APPROVE_WITH_NITS if nits else ReviewAction.APPROVE
        return ReviewDecision(action, "No blocking findings", FailureStreak(), nits)

    codes = {finding.code for finding in blocking}
    if observed_outside:
        codes.add("candidate_write_scope_violation")
    causes = tuple(sorted(codes))
    drift = (
        baseline is not None
        and is_baseline_drift(baseline)
        and set(baseline.failing_codes) == codes
        and not observed_outside
        and (
            candidate_evidence is None
            or baseline.dispatch_base == candidate_evidence.base_commit
        )
    )
    if observed_outside:
        rejection = "Candidate changed paths outside the current write scope"
    elif any(finding.severity != Severity.P1_MICRO_FIX for finding in blocking):
        rejection = "Review contains a blocker"
    elif not _can_micro_fix(
        blocking, scope, micro_fix_attempts_used, max_micro_fix_attempts
    ):
        rejection = "Micro-fix exceeds the line, write scope, or attempt limits"
    else:
        action = (
            ReviewAction.REBASE_AND_MICRO_FIX
            if drift
            else ReviewAction.IN_PLACE_MICRO_FIX
        )
        reason = (
            "Verified upstream baseline drift"
            if drift
            else "All blocking findings can be patched in place"
        )
        return ReviewDecision(action, reason, failure_streak, nits, drift)

    if not drift:
        count = failure_streak.count + 1 if failure_streak.codes == causes else 1
        failure_streak = FailureStreak(causes, count)
    return ReviewDecision(
        ReviewAction.FULL_REJECT, rejection, failure_streak, nits, drift
    )

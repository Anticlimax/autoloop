from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from threading import Lock

from ._endpoints import dns_name, official_host


class LiveTestDecision(StrEnum):
    AUTHORIZED = "AUTHORIZED"
    PASS_INACTIVE = "PASS_INACTIVE"
    WRONG_SCOPE = "WRONG_SCOPE"
    ENV_CAPABILITY_MISSING = "ENV_CAPABILITY_MISSING"
    IDENTITY_NOT_ALLOWED = "IDENTITY_NOT_ALLOWED"
    ENDPOINT_NOT_ALLOWED = "ENDPOINT_NOT_ALLOWED"
    STOP_BOUNDARY = "STOP_BOUNDARY"
    TEST_RESOURCE_REQUIRED = "TEST_RESOURCE_REQUIRED"
    IDEMPOTENCY_KEY_REQUIRED = "IDEMPOTENCY_KEY_REQUIRED"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    ALREADY_AUTHORIZED = "ALREADY_AUTHORIZED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    CLEANUP_NOT_AUTHORIZED = "CLEANUP_NOT_AUTHORIZED"

    @property
    def requires_human(self) -> bool:
        return self is LiveTestDecision.BUDGET_EXHAUSTED


@dataclass(frozen=True)
class SideEffectBudget:
    per_issue: int
    per_round: int

    def __post_init__(self) -> None:
        if any(
            type(limit) is not int or limit < 0
            for limit in (self.per_issue, self.per_round)
        ):
            raise ValueError("Side-effect limits must be nonnegative integers")


@dataclass(frozen=True)
class LiveTestPass:
    """An approval snapshot supplied by the host for one issue and one round.

    The ordered action plan names exact host-defined operations. Its stop
    boundary is inclusive. The cleanup operation has its own authorization path.
    """

    approval_record_id: str
    issue_id: str
    round_id: str
    valid_from: datetime
    expires_at: datetime
    target_env: str
    allowed_test_identities: frozenset[str]
    allowed_real_endpoints: frozenset[str]
    action_plan: tuple[str, ...]
    stop_boundary: str
    cleanup_action: str
    side_effect_budget: SideEffectBudget
    required_env_capabilities: frozenset[str] = frozenset()
    requires_submit_gate: bool = False

    def __post_init__(self) -> None:
        if not all(
            value.strip()
            for value in (
                self.approval_record_id,
                self.issue_id,
                self.round_id,
                self.target_env,
                self.stop_boundary,
                self.cleanup_action,
            )
        ):
            raise ValueError(
                "Approval, scope, stop boundary and cleanup must be explicit"
            )
        if (
            self.valid_from.utcoffset() is None
            or self.expires_at.utcoffset() is None
            or self.valid_from >= self.expires_at
        ):
            raise ValueError("The approval requires a valid timezone-aware interval")
        if (
            self.stop_boundary not in self.action_plan
            or self.cleanup_action in self.action_plan
            or len(set(self.action_plan)) != len(self.action_plan)
            or any(not action.strip() for action in self.action_plan)
        ):
            raise ValueError(
                "Use unique actions, one inclusive boundary and a separate cleanup action"
            )
        if not self.allowed_test_identities or any(
            not identity.strip() for identity in self.allowed_test_identities
        ):
            raise ValueError("The pass requires explicit test identities")
        if not self.allowed_real_endpoints or any(
            dns_name(host) != host for host in self.allowed_real_endpoints
        ):
            raise ValueError("The pass requires canonical, exact DNS names")


@dataclass(frozen=True)
class EnvironmentCapabilities:
    target_env: str
    available: frozenset[str] = frozenset()
    submit_gate_enabled: bool = False


def check_environment_capabilities(
    test_pass: LiveTestPass,
    environment: EnvironmentCapabilities,
) -> LiveTestDecision:
    """Preflight the target snapshot before starting a browser or executor."""
    if (
        environment.target_env != test_pass.target_env
        or not test_pass.required_env_capabilities <= environment.available
        or (
            test_pass.requires_submit_gate
            and environment.submit_gate_enabled is not True
        )
    ):
        return LiveTestDecision.ENV_CAPABILITY_MISSING
    return LiveTestDecision.AUTHORIZED


@dataclass(frozen=True)
class LiveTestCall:
    issue_id: str
    round_id: str
    target_env: str
    test_identities: frozenset[str]
    endpoint_url: str
    action: str
    idempotency_key: str
    test_resource_id: str
    cleanup_of: str | None = None


@dataclass
class _Reservation:
    approval_record_id: str
    call: LiveTestCall
    cleanup: LiveTestCall | None = None


@dataclass(frozen=True)
class LiveTestUsage:
    """One in-process ledger per issue, shared by all passes and rounds.

    Each ordinary call counts as a potential side effect. It stays reserved
    if dispatch fails or the result is uncertain. Only AUTHORIZED can dispatch.
    A future host must retain equivalent state across its execution lifetime
    and bind idempotency keys to the exact provider operation and test resource.
    """

    issue_id: str
    _reservations: dict[str, _Reservation] = field(
        default_factory=dict, init=False, repr=False
    )
    _round_counts: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)


def authorize_live_test_call(
    test_pass: LiveTestPass,
    call: LiveTestCall,
    *,
    environment: EnvironmentCapabilities,
    usage: LiveTestUsage,
    now: datetime,
) -> LiveTestDecision:
    """Check a trusted host's exact next operation and atomically reserve it.

    The host supplies the approved pass, authoritative time, complete affected
    identities and semantic action. Any additional request or redirect needs
    its own authorization. The rule performs no I/O.
    """
    if (
        now.utcoffset() is None
        or not test_pass.valid_from <= now < test_pass.expires_at
    ):
        return LiveTestDecision.PASS_INACTIVE
    if (
        call.issue_id != test_pass.issue_id
        or call.round_id != test_pass.round_id
        or call.target_env != test_pass.target_env
        or usage.issue_id != test_pass.issue_id
    ):
        return LiveTestDecision.WRONG_SCOPE
    preflight = check_environment_capabilities(test_pass, environment)
    if preflight is not LiveTestDecision.AUTHORIZED:
        return preflight
    if (
        not call.test_identities
        or not call.test_identities <= test_pass.allowed_test_identities
    ):
        return LiveTestDecision.IDENTITY_NOT_ALLOWED
    if official_host(call.endpoint_url) not in test_pass.allowed_real_endpoints:
        return LiveTestDecision.ENDPOINT_NOT_ALLOWED
    if not call.test_resource_id.strip():
        return LiveTestDecision.TEST_RESOURCE_REQUIRED
    if not call.idempotency_key.strip():
        return LiveTestDecision.IDEMPOTENCY_KEY_REQUIRED

    cleanup = call.action == test_pass.cleanup_action
    boundary_index = test_pass.action_plan.index(test_pass.stop_boundary)
    if not cleanup and call.action not in test_pass.action_plan[: boundary_index + 1]:
        return LiveTestDecision.STOP_BOUNDARY
    if not cleanup and call.cleanup_of is not None:
        return LiveTestDecision.CLEANUP_NOT_AUTHORIZED

    with usage._lock:
        if cleanup:
            return _authorize_cleanup(test_pass, call, usage)

        previous = usage._reservations.get(call.idempotency_key)
        if previous is not None:
            if (
                previous.call == call
                and previous.approval_record_id == test_pass.approval_record_id
            ):
                return LiveTestDecision.ALREADY_AUTHORIZED
            return LiveTestDecision.IDEMPOTENCY_CONFLICT

        round_count = usage._round_counts.get(call.round_id, 0)
        budget = test_pass.side_effect_budget
        if (
            len(usage._reservations) >= budget.per_issue
            or round_count >= budget.per_round
        ):
            return LiveTestDecision.BUDGET_EXHAUSTED
        usage._reservations[call.idempotency_key] = _Reservation(
            test_pass.approval_record_id, call
        )
        usage._round_counts[call.round_id] = round_count + 1
        return LiveTestDecision.AUTHORIZED


def _authorize_cleanup(
    test_pass: LiveTestPass,
    call: LiveTestCall,
    usage: LiveTestUsage,
) -> LiveTestDecision:
    # The originating key also identifies the cleanup, in a separate namespace.
    if call.cleanup_of != call.idempotency_key:
        return LiveTestDecision.CLEANUP_NOT_AUTHORIZED
    previous = usage._reservations.get(call.idempotency_key)
    if (
        previous is None
        or previous.approval_record_id != test_pass.approval_record_id
        or previous.call.round_id != call.round_id
        or previous.call.test_identities != call.test_identities
        or previous.call.test_resource_id != call.test_resource_id
        or previous.call.target_env != call.target_env
        or official_host(previous.call.endpoint_url) != official_host(call.endpoint_url)
    ):
        return LiveTestDecision.CLEANUP_NOT_AUTHORIZED
    if previous.cleanup is not None:
        if previous.cleanup == call:
            return LiveTestDecision.ALREADY_AUTHORIZED
        return LiveTestDecision.IDEMPOTENCY_CONFLICT
    previous.cleanup = call
    return LiveTestDecision.AUTHORIZED

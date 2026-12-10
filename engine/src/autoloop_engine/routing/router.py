"""Keep route authorization, capacity selection and startup evidence independent."""

from dataclasses import dataclass
from enum import StrEnum

from ..models import ObservationStatus, WorkerRole


@dataclass(frozen=True, slots=True)
class RouteTarget:
    provider: str
    model: str
    effort: str
    account: str
    tools: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ModelPin:
    provider: str
    model: str
    effort: str

    def matches(self, target: RouteTarget) -> bool:
        return (self.provider, self.model, self.effort) == (
            target.provider,
            target.model,
            target.effort,
        )


@dataclass(frozen=True, slots=True)
class StepRequest:
    project_id: str
    task_id: str
    spec_version: int
    step_id: str
    client_scope: str
    role: WorkerRole
    budget_remaining: int  # integer microdollars
    complexity: int = 0
    required_capabilities: frozenset[str] = frozenset()
    required_tools: frozenset[str] = frozenset()
    pin_task_model: ModelPin | None = None
    pin_step_model: ModelPin | None = None
    independent_of_provider: str | None = None


@dataclass(frozen=True, slots=True)
class EscalationGrant:
    """Exact target and revision from the trusted approval boundary."""

    project_id: str
    task_id: str
    spec_version: int
    step_id: str
    target: RouteTarget


@dataclass(frozen=True, slots=True)
class AllowedPolicy:
    project_id: str
    project_targets: frozenset[RouteTarget]
    client_targets: dict[str, frozenset[RouteTarget]]
    escalation_targets: frozenset[RouteTarget] = frozenset()

    def authorize(
        self, step: StepRequest, grants: frozenset[EscalationGrant] = frozenset()
    ) -> frozenset[RouteTarget]:
        if self.project_id != step.project_id:
            return frozenset()
        return frozenset(
            target
            for target in self.project_targets
            & self.client_targets.get(step.client_scope, frozenset())
            if (step.pin_task_model is None or step.pin_task_model.matches(target))
            and (step.pin_step_model is None or step.pin_step_model.matches(target))
            and (
                target not in self.escalation_targets
                or EscalationGrant(
                    step.project_id,
                    step.task_id,
                    step.spec_version,
                    step.step_id,
                    target,
                )
                in grants
            )
        )


@dataclass(frozen=True, slots=True)
class ModelOption:
    target: RouteTarget
    roles: frozenset[WorkerRole]
    capabilities: frozenset[str]
    level: str
    max_complexity: int
    estimated_cost: int
    priority: int = 0
    fallback_chain: tuple[RouteTarget, ...] = ()

    def __post_init__(self) -> None:
        if self.estimated_cost < 0 or self.max_complexity < 0 or not self.level:
            raise ValueError(
                "model option requires a nonnegative cost and complexity and a level"
            )


class Health(StrEnum):
    READY = "ready"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"


class RouteStatus(StrEnum):
    SELECTED = "selected"
    UNAUTHORIZED = "unauthorized"
    MISSING_CAPABILITY = "missing_capability"
    BUDGET_EXHAUSTED = "budget_exhausted"
    UNAVAILABLE = "unavailable"
    RATE_LIMITED = "rate_limited"


@dataclass(frozen=True, slots=True)
class RouteDecision:
    status: RouteStatus
    target: RouteTarget | None = None
    # Ordered chain of observed 429s. It also fences a fallback against cycles.
    rate_limited: tuple[RouteTarget, ...] = ()


class ModelSelector:
    def __init__(self, options: tuple[ModelOption, ...]) -> None:
        self._options = {option.target: option for option in options}
        if len(self._options) != len(options):
            raise ValueError("duplicate model option")

    def _eligible(self, step: StepRequest, target: RouteTarget) -> bool:
        option = self._options.get(target)
        return (
            option is not None
            and step.role in option.roles
            and step.required_capabilities <= option.capabilities
            and step.required_tools <= target.tools
            and 0 <= step.complexity <= option.max_complexity
            and target.provider != step.independent_of_provider
        )

    def select(
        self,
        step: StepRequest,
        allowed: frozenset[RouteTarget],
        health: dict[RouteTarget, Health],
    ) -> RouteDecision:
        if not allowed:
            return RouteDecision(RouteStatus.UNAUTHORIZED)
        eligible = [
            self._options[target] for target in allowed if self._eligible(step, target)
        ]
        if not eligible:
            return RouteDecision(RouteStatus.MISSING_CAPABILITY)
        affordable = [
            option
            for option in eligible
            if option.estimated_cost <= step.budget_remaining
        ]
        if not affordable:
            return RouteDecision(RouteStatus.BUDGET_EXHAUSTED)
        selectable = [
            option
            for option in affordable
            if health.get(option.target) != Health.UNAVAILABLE
        ]
        if not selectable:
            return RouteDecision(RouteStatus.UNAVAILABLE)
        winner = min(
            selectable,
            key=lambda option: (
                health.get(option.target) == Health.DEGRADED,
                option.priority,
                option.estimated_cost,
                option.target.provider,
                option.target.model,
                option.target.effort,
                option.target.account,
                tuple(sorted(option.target.tools)),
            ),
        )
        decision = RouteDecision(RouteStatus.SELECTED, winner.target)
        if health.get(winner.target) == Health.RATE_LIMITED:
            return self.after_rate_limit(step, allowed, health, decision)
        return decision

    def after_rate_limit(
        self,
        step: StepRequest,
        allowed: frozenset[RouteTarget],
        health: dict[RouteTarget, Health],
        decision: RouteDecision,
    ) -> RouteDecision:
        if decision.status != RouteStatus.SELECTED or decision.target is None:
            raise ValueError("a 429 must identify the selected route")
        visited = (*decision.rate_limited, decision.target)
        primary = self._options[visited[0]]
        for target in primary.fallback_chain:
            if (
                target in visited
                or target not in allowed
                or not self._eligible(step, target)
            ):
                continue
            option = self._options[target]
            if (
                option.level != primary.level
                or target.effort != primary.target.effort
                or not target.tools <= primary.target.tools
                or option.estimated_cost > step.budget_remaining
            ):
                continue
            if health.get(target) == Health.RATE_LIMITED:
                visited = (*visited, target)
            elif health.get(target) != Health.UNAVAILABLE:
                return RouteDecision(RouteStatus.SELECTED, target, visited)
        return RouteDecision(RouteStatus.RATE_LIMITED, rate_limited=visited)


@dataclass(frozen=True, slots=True)
class StartupObservation:
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    account: str | None = None
    tools: frozenset[str] | None = None
    source: str | None = None
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class StartupReceipt:
    run_id: str
    requested: RouteTarget
    observed: StartupObservation
    observation_status: ObservationStatus
    missing: tuple[str, ...]
    mismatched: tuple[str, ...]
    readonly_waiver: bool = False

    @property
    def may_write(self) -> bool:
        return self.observation_status == ObservationStatus.VERIFIED

    @property
    def may_continue_readonly(self) -> bool:
        return self.may_write or self.readonly_waiver


class StartupVerifier:
    def verify(
        self,
        run_id: str,
        requested: RouteTarget,
        observed: StartupObservation,
        *,
        allow_unobservable_readonly: bool = False,
    ) -> StartupReceipt:
        fields = ("provider", "model", "effort", "account", "tools")
        missing = tuple(
            field for field in fields if getattr(observed, field) in (None, "")
        )
        if not observed.source or not observed.session_id:
            missing = (*missing, "startup_evidence")
        mismatched = tuple(
            field
            for field in fields
            if field not in missing
            and getattr(requested, field) != getattr(observed, field)
        )
        status = ObservationStatus.VERIFIED
        if mismatched:
            status = ObservationStatus.MISMATCH
        elif missing:
            status = ObservationStatus.UNOBSERVABLE
        return StartupReceipt(
            run_id,
            requested,
            observed,
            status,
            missing,
            mismatched,
            allow_unobservable_readonly and status == ObservationStatus.UNOBSERVABLE,
        )

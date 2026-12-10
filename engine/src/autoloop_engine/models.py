"""Domain types shared by the task and authorization ledger."""

from dataclasses import dataclass
from enum import StrEnum

type JSONObject = dict[str, JSONValue]
type JSONValue = None | bool | int | float | str | list[JSONValue] | JSONObject


class TaskState(StrEnum):
    INBOX = "Inbox"
    BACKLOG = "Backlog"
    TODO = "Todo"
    READY = "Ready"
    IN_PROGRESS = "InProgress"
    IN_REVIEW = "InReview"
    BLOCKED = "Blocked"
    WAITING_HUMAN = "WaitingHuman"
    MERGING = "Merging"
    DONE = "Done"
    CANCELLED = "Cancelled"


class VerificationTier(StrEnum):
    T0 = "T0"
    T1 = "T1"
    T2 = "T2"

    @property
    def requires_independent_review(self) -> bool:
        return self != VerificationTier.T0


class DependencyType(StrEnum):
    HARD_BLOCKS = "hard_blocks"
    CONTRACT_THEN_PARALLEL = "contract_then_parallel"
    PARENT_ROLLUP = "parent_rollup"
    RELATED = "related"


class GateType(StrEnum):
    PLAN = "plan"
    DECISION = "decision"
    RELEASE = "release"
    PREVIEW = "preview"
    ACCEPTANCE = "acceptance"
    CREDENTIAL = "credential"


class ActionKind(StrEnum):
    APPROVE_PLAN = "approve_plan"
    APPROVE_DECISION = "approve_decision"
    PROVIDE_CREDENTIAL = "provide_credential"
    APPROVE_PREVIEW = "approve_preview"
    APPROVE_TARGET_RELEASE = "approve_target_release"
    APPROVE_ACCEPTANCE_CLOSE = "approve_acceptance_close"
    APPROVE_MODEL_ESCALATION = "approve_model_escalation"
    APPROVE_EVOLUTION_PATCH = "approve_evolution_patch"


class ObservationStatus(StrEnum):
    VERIFIED = "verified"
    MISMATCH = "mismatch"
    UNOBSERVABLE = "unobservable"


class WorkerRole(StrEnum):
    PLANNER = "planner"
    BUILDER = "builder"
    FIX = "fix"
    BROWSER_QA = "browser_qa"
    VERIFIER = "verifier"
    RELEASE = "release"
    AUDITOR = "auditor"


class DispatchState(StrEnum):
    INTENT_WRITTEN = "intent_written"
    SPAWNED = "spawned"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    FROZEN_UNRECONCILED = "frozen_unreconciled"
    SUPERSEDED = "superseded"


@dataclass(frozen=True, slots=True)
class ProjectBot:
    id: str
    slug: str
    name: str
    client_scope: str
    repo_path: str
    default_branch: str
    integration_branch: str
    max_concurrent: int = 1
    paused: bool = False


@dataclass(frozen=True, slots=True)
class RoleProfile:
    role: WorkerRole
    provider: str
    model: str
    effort: str


@dataclass(frozen=True, slots=True)
class WorkerRun:
    id: str
    task_id: str
    spec_version: int
    fencing_epoch: int
    runner_type: str
    requested: RoleProfile
    dispatch_state: DispatchState = DispatchState.INTENT_WRITTEN
    observed: RoleProfile | None = None
    observation_status: ObservationStatus = ObservationStatus.UNOBSERVABLE
    is_drill: bool = False


@dataclass(frozen=True, slots=True)
class ApprovalScope:
    """Exact intended action from trusted context. Scope JSON holds metadata only."""

    approver_id: str
    project_id: str
    task_id: str
    spec_version: int
    action_kind: ActionKind
    target_env: str
    exact_commit_sha: str | None
    scope_json: JSONObject


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    id: str
    project_id: str
    state: TaskState
    spec_version: int
    version: int
    verification_tier: VerificationTier = VerificationTier.T1
    origin_task_id: str | None = None
    recursion_depth: int = 0


@dataclass(frozen=True, slots=True)
class VerificationReceipt:
    id: str
    git_tree_sha: str
    env_fingerprint: str
    suite_name: str
    elapsed_seconds: float
    evidence_path: str | None = None

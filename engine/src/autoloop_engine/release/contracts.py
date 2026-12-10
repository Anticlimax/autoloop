"""Host-independent contracts for the workspace publisher."""

import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict

from ..db.ledger import Ledger

FULL_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
DEFAULT_HEALTH = "default-target-health"
ReleasePhase = Literal["health", "prepare", "quiescent", "activate", "rollback", "readback"]


class ReleaseTarget(TypedDict):
    environment: str
    entrypoint: str


class ReleaseVersion(TypedDict):
    target: ReleaseTarget
    commit: str


class ReleaseAssertion(TypedDict):
    id: str
    spec_version: int
    candidate: str
    integration: str
    scenarios: list[str]
    project_default: NotRequired[bool]
    thread: NotRequired[str | None]
    run: NotRequired[str | None]


class AssertionProof(TypedDict):
    status: Literal["passed", "failed", "retry", "error", "unverified"]
    evidence: str
    evidence_path: NotRequired[str]


class ReleaseReadback(ReleaseVersion):
    tasks: dict[str, dict[str, AssertionProof]]


class RollbackRequest(ReleaseVersion):
    previous_commit: str


class PackagePending(ValueError):
    """Preparation is still waiting for a registered package."""


class ReleaseHost(Protocol):
    """Run release phases while the publisher owns their ordering and evidence.

    Health reports the live target and full commit. Preparation returns the
    requested commit. Readback binds per-card assertion proofs to the observed
    commit and target. Rollback restores the previous commit in the request.
    """

    def validate(self, plan: dict) -> None: ...

    def call(
        self, plan: dict, phase: ReleasePhase, context: dict, directory: Path, *, timeout: int,
    ) -> dict: ...

    def compatibility(
        self, ledger: Ledger, plan: dict, plans: Sequence[dict], context: dict, directory: Path,
        live_version: Callable[[dict, dict, Path], str],
    ) -> dict: ...

    def default_health_evidence(self, version: ReleaseVersion) -> str: ...

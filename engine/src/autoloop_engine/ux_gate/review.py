"""Independent usability review and advisory routing metadata."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from ..models import WorkerRole
from .contract import (
    ReferenceMapping,
    UxContract,
    UxFinding,
    UxFindingCode,
    validate_contract,
)
from .scanner import RenderedView, ScanConfig, scan_main_views


class UxReviewCheck(StrEnum):
    THREE_SECOND_COMPREHENSION = "three_second_comprehension"
    BUSINESS_VIEW_USABILITY = "business_view_usability"
    BASELINE_AND_REQUIREMENTS = "baseline_and_requirements"


@dataclass(frozen=True, slots=True)
class UxReviewItem:
    check: UxReviewCheck
    instruction: str
    remediation: str


_CHECKS = (
    UxReviewItem(
        UxReviewCheck.THREE_SECOND_COMPREHENSION,
        "Open the target surface as the named role. Can that user identify the entry "
        "and understand the core business data within three seconds?",
        "Make the entry and core data identifiable at first glance.",
    ),
    UxReviewItem(
        UxReviewCheck.BUSINESS_VIEW_USABILITY,
        "Inspect an actual render for internal jargon, empty placeholder columns and "
        "interactions that conflict with the role's normal workflow.",
        "Remove internal details and empty columns, and align interactions with the role's workflow.",
    ),
    UxReviewItem(
        UxReviewCheck.BASELINE_AND_REQUIREMENTS,
        "Compare the displayed entries, groups and fields with applicable reference mappings "
        "and the user's original requirements.",
        "Align the surface with the reference mappings and the original requirements.",
    ),
)


@dataclass(frozen=True, slots=True)
class UxReviewChecklist:
    role: WorkerRole
    target_persona: str
    primary_entries: tuple[str, ...]
    field_whitelist: tuple[str, ...]
    reference_mappings: tuple[ReferenceMapping, ...]
    items: tuple[UxReviewItem, ...]


@dataclass(frozen=True, slots=True)
class UxReviewObservation:
    """An independent reviewer's result and evidence reference for one check."""

    passed: bool
    evidence: str


class UxGateStatus(StrEnum):
    PASSED = "passed"
    BLOCKED = "blocked"


@dataclass(frozen=True, slots=True)
class UxGateVerdict:
    status: UxGateStatus
    findings: tuple[UxFinding, ...]


def build_review_checklist(contract: UxContract) -> UxReviewChecklist | None:
    """Build the verifier checklist for an applicable business surface."""
    if not contract.applies:
        return None
    return UxReviewChecklist(
        WorkerRole.VERIFIER,
        contract.target_persona,
        contract.primary_entries,
        contract.field_whitelist,
        contract.reference_mappings,
        _CHECKS,
    )


def evaluate_ux_gate(
    contract: UxContract,
    views: tuple[RenderedView, ...] = (),
    observations: Mapping[UxReviewCheck, UxReviewObservation] | None = None,
    *,
    config: ScanConfig = ScanConfig(),
) -> UxGateVerdict:
    """Combine declaration, scan and independently supplied review evidence."""
    checklist = build_review_checklist(contract)
    if checklist is None:
        return UxGateVerdict(UxGateStatus.PASSED, ())

    evidence_by_check = observations if observations is not None else {}
    findings = [*validate_contract(contract), *scan_main_views(contract, views, config)]
    for item in checklist.items:
        observation = evidence_by_check.get(item.check)
        if observation is None or not observation.evidence.strip():
            findings.append(
                UxFinding(
                    UxFindingCode.MISSING_REVIEW_EVIDENCE,
                    item.check.value,
                    "The independent review evidence is missing.",
                    "Run the checklist item and attach its render, screenshot or review record.",
                )
            )
        if observation is not None and not observation.passed:
            findings.append(
                UxFinding(
                    UxFindingCode.REVIEW_CHECK_FAILED,
                    item.check.value,
                    "The independent reviewer marked this check as failed.",
                    item.remediation,
                )
            )
    status = UxGateStatus.BLOCKED if findings else UxGateStatus.PASSED
    return UxGateVerdict(status, tuple(findings))


class UxRouteTag(StrEnum):
    ENGINEERING_PREFERRED = "engineering_preferred"
    UI_UX_PREFERRED = "ui_ux_preferred"


def recommend_route(
    contract: UxContract,
    role: WorkerRole,
    *,
    ui_ux_allowed: bool = False,
    engineering_step: bool = False,
) -> UxRouteTag:
    """Return a preference tag for this step. Existing routing provides authorization."""
    if (
        ui_ux_allowed
        and not engineering_step
        and contract.applies
        and role in (WorkerRole.BUILDER, WorkerRole.VERIFIER)
    ):
        return UxRouteTag.UI_UX_PREFERRED
    return UxRouteTag.ENGINEERING_PREFERRED

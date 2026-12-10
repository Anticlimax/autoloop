"""Declare and validate the business surface before implementation."""

from dataclasses import dataclass
from enum import StrEnum


class DeliverableType(StrEnum):
    USER_FACING_UI = "user_facing_ui"
    REPORT = "report"
    CLIENT_VIEW = "client_view"
    INTERNAL_API = "internal_api"


class ReferenceKind(StrEnum):
    ENTRY = "entry"
    GROUP = "group"
    FIELD = "field"


@dataclass(frozen=True, slots=True)
class ReferenceMapping:
    """Map a reference item to its equivalent entry, group or field."""

    kind: ReferenceKind
    reference: str
    destination: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UxContract:
    deliverable_type: DeliverableType
    user_facing: bool = True
    target_persona: str = ""
    field_whitelist: tuple[str, ...] = ()
    primary_entries: tuple[str, ...] = ()
    grouping_logic: str = ""
    multi_page: bool = False
    replaces_existing: bool = False
    has_reference_baseline: bool = False
    reference_mappings: tuple[ReferenceMapping, ...] = ()
    representative_page_aligned: bool = False
    local_preview_auth_required: bool = False

    @property
    def applies(self) -> bool:
        return (
            self.user_facing and self.deliverable_type != DeliverableType.INTERNAL_API
        )


class UxFindingCode(StrEnum):
    MISSING_PERSONA = "missing_persona"
    MISSING_FIELD_WHITELIST = "missing_field_whitelist"
    MISSING_PRIMARY_ENTRIES = "missing_primary_entries"
    MISSING_GROUPING_LOGIC = "missing_grouping_logic"
    MISSING_REFERENCE_MAPPINGS = "missing_reference_mappings"
    INCOMPLETE_REFERENCE_MAPPING = "incomplete_reference_mapping"
    MISSING_REPRESENTATIVE_ALIGNMENT = "missing_representative_alignment"
    INTERNAL_JARGON = "internal_jargon"
    BARE_UUID = "bare_uuid"
    RAW_JSON = "raw_json"
    RAW_STACK_TRACE = "raw_stack_trace"
    PLACEHOLDER_COLUMN = "placeholder_column"
    UNEXPECTED_PREVIEW_AUTH = "unexpected_preview_auth"
    MISSING_REVIEW_EVIDENCE = "missing_review_evidence"
    REVIEW_CHECK_FAILED = "review_check_failed"


@dataclass(frozen=True, slots=True)
class UxFinding:
    code: UxFindingCode
    location: str
    message: str
    remediation: str


def validate_contract(contract: UxContract) -> tuple[UxFinding, ...]:
    """Return all declaration blockers in a stable order."""
    if not contract.applies:
        return ()

    findings: list[UxFinding] = []
    if not contract.target_persona.strip():
        findings.append(
            UxFinding(
                UxFindingCode.MISSING_PERSONA,
                "target_persona",
                "The target business role is missing.",
                "Name the role expected to use this deliverable.",
            )
        )
    if not any(field.strip() for field in contract.field_whitelist):
        findings.append(
            UxFinding(
                UxFindingCode.MISSING_FIELD_WHITELIST,
                "field_whitelist",
                "The core business field whitelist is empty.",
                "List the business fields allowed on the main view.",
            )
        )
    if contract.multi_page or contract.replaces_existing:
        if not any(entry.strip() for entry in contract.primary_entries):
            findings.append(
                UxFinding(
                    UxFindingCode.MISSING_PRIMARY_ENTRIES,
                    "primary_entries",
                    "The top-level entries are missing.",
                    "List the top-level entries the target role uses.",
                )
            )
        if not contract.grouping_logic.strip():
            findings.append(
                UxFinding(
                    UxFindingCode.MISSING_GROUPING_LOGIC,
                    "grouping_logic",
                    "The business grouping is missing.",
                    "Declare how the entries and fields are grouped.",
                )
            )
    if contract.has_reference_baseline and not contract.reference_mappings:
        findings.append(
            UxFinding(
                UxFindingCode.MISSING_REFERENCE_MAPPINGS,
                "reference_mappings",
                "The declared baseline has no mapping.",
                "Map the applicable reference entries, groups and fields to the new surface.",
            )
        )
    for index, mapping in enumerate(contract.reference_mappings):
        if not mapping.reference.strip() or not mapping.destination.strip():
            findings.append(
                UxFinding(
                    UxFindingCode.INCOMPLETE_REFERENCE_MAPPING,
                    f"reference_mappings[{index}]",
                    "A reference mapping has an empty source or destination.",
                    "Name both the reference item and its location on the new surface.",
                )
            )
    if (
        contract.multi_page
        and (contract.has_reference_baseline or contract.reference_mappings)
        and not contract.representative_page_aligned
    ):
        findings.append(
            UxFinding(
                UxFindingCode.MISSING_REPRESENTATIVE_ALIGNMENT,
                "representative_page_aligned",
                "A representative mapping or page has yet to be aligned.",
                "Align one mapping table or representative page before expanding to other pages.",
            )
        )
    return tuple(findings)

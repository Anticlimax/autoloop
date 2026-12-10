"""Validate the product split and decide which parts can start."""

from dataclasses import dataclass
from enum import StrEnum

from ..ux_gate import DeliverableType, UxContract, validate_contract


class DeliveryTier(StrEnum):
    FAST_FLOW = "fast_flow"
    POLISHED_BENCHMARK = "polished_benchmark"


@dataclass(frozen=True, slots=True, kw_only=True)
class ProductFraming:
    target_persona: str = ""
    core_user_actions: tuple[str, ...] = ()
    field_whitelist: tuple[str, ...] = ()
    excluded_non_product_content: tuple[str, ...] = ()
    delivery_tier: DeliveryTier | str | None = None
    benchmark_refs: tuple[str, ...] = ()
    representative_page_aligned: bool = False


@dataclass(frozen=True, slots=True)
class FramingFinding:
    code: str
    location: str
    message: str
    remediation: str


@dataclass(frozen=True, slots=True)
class FramingVerdict:
    framing_findings: tuple[FramingFinding, ...]
    batch_findings: tuple[FramingFinding, ...]

    @property
    def slice_allowed(self) -> bool:
        return not self.framing_findings

    @property
    def batch_allowed(self) -> bool:
        return self.slice_allowed and not self.batch_findings


def _declared_items(value: object) -> tuple[str, ...]:
    if isinstance(value, (tuple, list)) and all(
        isinstance(item, str) and item.strip() for item in value
    ):
        return tuple(value)
    return ()


def validate_product_framing(framing: ProductFraming) -> FramingVerdict:
    """Report product blockers and, for polished delivery, batch-only blockers."""
    persona = framing.target_persona
    contract = UxContract(
        deliverable_type=DeliverableType.USER_FACING_UI,
        target_persona=persona if isinstance(persona, str) else "",
        field_whitelist=_declared_items(framing.field_whitelist),
    )
    framing_findings = [
        FramingFinding(
            finding.code.value, finding.location, finding.message, finding.remediation
        )
        for finding in validate_contract(contract)
    ]
    if not _declared_items(framing.core_user_actions):
        framing_findings.append(
            FramingFinding(
                "missing_core_user_actions",
                "core_user_actions",
                "Core user actions are missing or incomplete.",
                "List the actions the target role needs to complete.",
            )
        )
    if not _declared_items(framing.excluded_non_product_content):
        framing_findings.append(
            FramingFinding(
                "missing_excluded_non_product_content",
                "excluded_non_product_content",
                "The excluded non-product content is missing or incomplete.",
                "List the internal fields or engineering details excluded from the deliverable.",
            )
        )
    if framing.delivery_tier not in (
        DeliveryTier.FAST_FLOW,
        DeliveryTier.POLISHED_BENCHMARK,
    ):
        framing_findings.append(
            FramingFinding(
                "invalid_delivery_tier",
                "delivery_tier",
                "A supported delivery tier is required.",
                "Choose fast_flow or polished_benchmark for the intended delivery.",
            )
        )

    batch_findings: list[FramingFinding] = []
    if framing.delivery_tier == DeliveryTier.POLISHED_BENCHMARK:
        if not _declared_items(framing.benchmark_refs):
            batch_findings.append(
                FramingFinding(
                    "missing_benchmark_refs",
                    "benchmark_refs",
                    "Benchmark references are missing or incomplete.",
                    "Record the references used to compare the representative page or core slice.",
                )
            )
        if framing.representative_page_aligned is not True:
            batch_findings.append(
                FramingFinding(
                    "missing_representative_alignment",
                    "representative_page_aligned",
                    "The representative page or core slice is awaiting confirmation.",
                    "Confirm the representative page or core slice before opening batch work.",
                )
            )
    return FramingVerdict(tuple(framing_findings), tuple(batch_findings))

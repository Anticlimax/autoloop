from dataclasses import dataclass
from enum import StrEnum
from re import compile

from ._endpoints import dns_name, model_host, official_host

_MOCK_MARKER = compile(r"(?<![a-z])mock(?![a-z])")


class EvidenceRealityTier(StrEnum):
    L1_UNIT_MOCK = "L1_unit_mock"
    L2_REAL_MODEL_LOCAL = "L2_real_model_local"
    L3_LIVE_ENV_E2E = "L3_live_env_e2e"


class RealityDecision(StrEnum):
    ACCEPTED = "ACCEPTED"
    REJECT_MOCK_SUBSTITUTION = "REJECT_MOCK_SUBSTITUTION"
    REJECT_REALITY_TIER = "REJECT_REALITY_TIER"
    REJECT_SUBMIT_GATE_DISABLED = "REJECT_SUBMIT_GATE_DISABLED"
    REJECT_ENVIRONMENT_MISMATCH = "REJECT_ENVIRONMENT_MISMATCH"
    REJECT_UNOFFICIAL_TARGET = "REJECT_UNOFFICIAL_TARGET"
    REJECT_EXTERNAL_RECEIPT = "REJECT_EXTERNAL_RECEIPT"


@dataclass(frozen=True)
class RealityRequirement:
    required_reality_tier: EvidenceRealityTier
    forbid_mock_llm: bool = False
    target_env: str = ""
    official_domains: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.required_reality_tier, EvidenceRealityTier):
            raise ValueError("Use a defined evidence reality tier")
        if self.required_reality_tier is EvidenceRealityTier.L3_LIVE_ENV_E2E and (
            not self.target_env.strip() or not self.official_domains
        ):
            raise ValueError(
                "L3 requires a target environment and explicit official domains"
            )
        if any(dns_name(host) != host for host in self.official_domains):
            raise ValueError("Official domains must be canonical, exact DNS names")


@dataclass(frozen=True)
class RealityEvidence:
    """Facts captured by a trusted host for one run.

    Tool and receipt flags come from the host's observation and provider
    verification of this run. A receipt string alone does not verify a receipt.
    """

    reality_tier: EvidenceRealityTier
    submit_gate_enabled: bool
    model_endpoint: str = ""
    model_id: str = ""
    mock_llm: bool = False
    real_business_tools: bool = False
    target_env: str = ""
    target_url: str = ""
    external_receipt_id: str = ""
    external_receipt_verified: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.reality_tier, EvidenceRealityTier):
            raise ValueError("Use a defined evidence reality tier")


def _has_real_model(evidence: RealityEvidence) -> bool:
    return bool(
        evidence.mock_llm is False
        and model_host(evidence.model_endpoint)
        and evidence.model_id.strip()
        and not _MOCK_MARKER.search(evidence.model_endpoint.lower())
        and not _MOCK_MARKER.search(evidence.model_id.lower())
    )


def _live_env_decision(
    requirement: RealityRequirement,
    evidence: RealityEvidence,
) -> RealityDecision:
    if evidence.submit_gate_enabled is not True:
        return RealityDecision.REJECT_SUBMIT_GATE_DISABLED
    if (
        not requirement.target_env.strip()
        or evidence.target_env != requirement.target_env
    ):
        return RealityDecision.REJECT_ENVIRONMENT_MISMATCH
    if official_host(evidence.target_url) not in requirement.official_domains:
        return RealityDecision.REJECT_UNOFFICIAL_TARGET
    if (
        not evidence.external_receipt_id.strip()
        or evidence.external_receipt_verified is not True
    ):
        return RealityDecision.REJECT_EXTERNAL_RECEIPT
    return RealityDecision.ACCEPTED


def verify_evidence_reality(
    requirement: RealityRequirement,
    evidence: RealityEvidence,
) -> RealityDecision:
    """Return ACCEPTED only when evidence meets the requested reality rules."""
    required = requirement.required_reality_tier
    if (
        requirement.forbid_mock_llm or required is not EvidenceRealityTier.L1_UNIT_MOCK
    ) and not _has_real_model(evidence):
        return RealityDecision.REJECT_MOCK_SUBSTITUTION
    if required is EvidenceRealityTier.L1_UNIT_MOCK:
        return RealityDecision.ACCEPTED
    if (
        evidence.reality_tier is EvidenceRealityTier.L1_UNIT_MOCK
        or evidence.real_business_tools is not True
    ):
        return RealityDecision.REJECT_REALITY_TIER
    if required is EvidenceRealityTier.L3_LIVE_ENV_E2E:
        decision = _live_env_decision(requirement, evidence)
        if decision is not RealityDecision.ACCEPTED:
            return decision
        if evidence.reality_tier is not EvidenceRealityTier.L3_LIVE_ENV_E2E:
            return RealityDecision.REJECT_REALITY_TIER
    return RealityDecision.ACCEPTED


def render_reality_banner(
    requirement: RealityRequirement, evidence: RealityEvidence
) -> str:
    """Build the mandatory warning header for simulated or downgraded evidence."""
    warnings = []
    if evidence.reality_tier is EvidenceRealityTier.L1_UNIT_MOCK:
        warnings.append("仅 L1 证据")
    if not _has_real_model(evidence):
        warnings.append("模型为模拟或缺少真实模型证据")
    if evidence.submit_gate_enabled is not True:
        warnings.append("提交闸关闭或未证实开启")
    if verify_evidence_reality(requirement, evidence) is not RealityDecision.ACCEPTED:
        warnings.append(f"未达到 {requirement.required_reality_tier} 验收要求")
    if warnings:
        return f"[⚠️ {'；'.join(warnings)}]"
    return ""


def render_reality_summary(
    requirement: RealityRequirement,
    evidence: RealityEvidence,
    summary: str,
) -> str:
    """Render the required first line before caller-supplied summary text."""
    banner = render_reality_banner(requirement, evidence)
    return f"{banner}\n{summary}" if banner else summary

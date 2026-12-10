from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest

from autoloop_engine.live_test.anti_mock import (
    EvidenceRealityTier,
    RealityDecision,
    RealityEvidence,
    RealityRequirement,
    render_reality_banner,
    render_reality_summary,
    verify_evidence_reality,
)
from autoloop_engine.live_test.pass_policy import (
    EnvironmentCapabilities,
    LiveTestCall,
    LiveTestDecision,
    LiveTestPass,
    LiveTestUsage,
    SideEffectBudget,
    authorize_live_test_call,
    check_environment_capabilities,
)
from autoloop_engine.models import VerificationTier

NOW = datetime(2026, 12, 4, 6, tzinfo=UTC)
STOP = "open_official_sign_url_without_final_seal"
CLEANUP = "void_test_document"
ISSUE = "SYNTHETIC-189"
ENV = "synthetic-signing-env"
OFFICIAL = "sign.fixture.test"
IDENTITIES = frozenset({"test-company", "test-driver"})
CAPABILITIES = frozenset({"hosted_app", "signing_template"})


@pytest.fixture
def approval():
    return LiveTestPass(
        approval_record_id="approval-fixture-1",
        issue_id=ISSUE,
        round_id="round-1",
        valid_from=NOW,
        expires_at=NOW + timedelta(minutes=5),
        target_env=ENV,
        allowed_test_identities=IDENTITIES,
        allowed_real_endpoints=frozenset({OFFICIAL}),
        action_plan=("prepare_test_document", STOP, "final_seal"),
        stop_boundary=STOP,
        cleanup_action=CLEANUP,
        side_effect_budget=SideEffectBudget(per_issue=2, per_round=1),
        required_env_capabilities=CAPABILITIES,
        requires_submit_gate=True,
    )


@pytest.fixture
def authorize():
    usage = LiveTestUsage(ISSUE)
    ready = EnvironmentCapabilities(ENV, CAPABILITIES, submit_gate_enabled=True)

    def decide(test_pass, call, *, environment=ready, now=NOW):
        return authorize_live_test_call(
            test_pass, call, environment=environment, usage=usage, now=now
        )

    return decide


@pytest.fixture
def boundary_call():
    return LiveTestCall(
        ISSUE,
        "round-1",
        ENV,
        IDENTITIES,
        f"https://{OFFICIAL}/open",
        STOP,
        "key-1",
        "resource-1",
    )


@pytest.fixture
def live_requirement():
    return RealityRequirement(
        EvidenceRealityTier.L3_LIVE_ENV_E2E,
        target_env=ENV,
        official_domains=frozenset({OFFICIAL}),
    )


@pytest.fixture
def live_evidence():
    return RealityEvidence(
        reality_tier=EvidenceRealityTier.L3_LIVE_ENV_E2E,
        submit_gate_enabled=True,
        model_endpoint="https://models.fixture.test/v1",
        model_id="example-model",
        real_business_tools=True,
        target_env=ENV,
        target_url=f"https://{OFFICIAL}/document/fixture-1",
        external_receipt_id="fixture-receipt-1",
        external_receipt_verified=True,
    )


def test_approved_boundary_call_and_idempotent_cleanup(
    approval, boundary_call, authorize
):
    ready = EnvironmentCapabilities(ENV, CAPABILITIES, submit_gate_enabled=True)
    assert (
        check_environment_capabilities(approval, ready) is LiveTestDecision.AUTHORIZED
    )
    assert authorize(approval, boundary_call) is LiveTestDecision.AUTHORIZED
    assert authorize(approval, boundary_call) is LiveTestDecision.ALREADY_AUTHORIZED
    assert authorize(
        approval, replace(boundary_call, endpoint_url=f"https://{OFFICIAL}/other")
    ) is (LiveTestDecision.IDEMPOTENCY_CONFLICT)

    cleanup = replace(
        boundary_call,
        action=CLEANUP,
        cleanup_of="key-1",
        endpoint_url=f"https://{OFFICIAL}/void",
    )
    assert (
        authorize(approval, replace(cleanup, cleanup_of="unknown"))
        is LiveTestDecision.CLEANUP_NOT_AUTHORIZED
    )
    assert authorize(
        approval, replace(cleanup, test_identities=frozenset({"test-driver"}))
    ) is (LiveTestDecision.CLEANUP_NOT_AUTHORIZED)
    assert authorize(
        approval, replace(cleanup, test_resource_id="another-resource")
    ) is (LiveTestDecision.CLEANUP_NOT_AUTHORIZED)
    assert authorize(approval, cleanup) is LiveTestDecision.AUTHORIZED
    assert authorize(approval, cleanup) is LiveTestDecision.ALREADY_AUTHORIZED
    assert authorize(
        approval, replace(cleanup, endpoint_url=f"https://{OFFICIAL}/other-void")
    ) is (LiveTestDecision.IDEMPOTENCY_CONFLICT)
    exhausted = authorize(approval, replace(boundary_call, idempotency_key="key-2"))
    assert exhausted is LiveTestDecision.BUDGET_EXHAUSTED
    assert exhausted.requires_human


def test_red_lines_and_atomic_issue_and_round_quotas(
    approval, boundary_call, authorize
):
    rejected = [
        (
            replace(
                boundary_call,
                test_identities=IDENTITIES | {"customer-outside-allowlist"},
            ),
            LiveTestDecision.IDENTITY_NOT_ALLOWED,
        ),
        (
            replace(
                boundary_call, endpoint_url=f"https://{OFFICIAL}.elsewhere.test/open"
            ),
            LiveTestDecision.ENDPOINT_NOT_ALLOWED,
        ),
        (
            replace(
                boundary_call, endpoint_url=f"https://elsewhere.test@{OFFICIAL}/open"
            ),
            LiveTestDecision.ENDPOINT_NOT_ALLOWED,
        ),
        (replace(boundary_call, action="final_seal"), LiveTestDecision.STOP_BOUNDARY),
        (
            replace(boundary_call, action="final_seal", cleanup_of="key-1"),
            LiveTestDecision.STOP_BOUNDARY,
        ),
        (replace(boundary_call, action="unknown"), LiveTestDecision.STOP_BOUNDARY),
        (
            replace(boundary_call, issue_id="another-issue"),
            LiveTestDecision.WRONG_SCOPE,
        ),
        (
            replace(boundary_call, target_env="another-env"),
            LiveTestDecision.WRONG_SCOPE,
        ),
        (
            replace(boundary_call, test_resource_id=" "),
            LiveTestDecision.TEST_RESOURCE_REQUIRED,
        ),
        (
            replace(boundary_call, idempotency_key=" "),
            LiveTestDecision.IDEMPOTENCY_KEY_REQUIRED,
        ),
    ]
    for call, decision in rejected:
        assert authorize(approval, call) is decision
    assert (
        authorize(approval, boundary_call, now=approval.expires_at)
        is LiveTestDecision.PASS_INACTIVE
    )
    assert (
        authorize(approval, boundary_call, now=NOW - timedelta(seconds=1))
        is LiveTestDecision.PASS_INACTIVE
    )

    for unavailable in (
        EnvironmentCapabilities(
            ENV, frozenset({"hosted_app"}), submit_gate_enabled=True
        ),
        EnvironmentCapabilities(ENV, CAPABILITIES, submit_gate_enabled=False),
        EnvironmentCapabilities("another-env", CAPABILITIES, submit_gate_enabled=True),
    ):
        assert (
            check_environment_capabilities(approval, unavailable)
            is LiveTestDecision.ENV_CAPABILITY_MISSING
        )
        assert (
            authorize(approval, boundary_call, environment=unavailable)
            is LiveTestDecision.ENV_CAPABILITY_MISSING
        )

    start = Barrier(2, timeout=2)

    def propose(key):
        start.wait()
        return authorize(approval, replace(boundary_call, idempotency_key=key))

    race_keys = ("race-1", "race-2")
    with ThreadPoolExecutor(max_workers=2) as pool:
        decisions = list(pool.map(propose, race_keys))
    assert set(decisions) == {
        LiveTestDecision.AUTHORIZED,
        LiveTestDecision.BUDGET_EXHAUSTED,
    }
    taken_key = race_keys[decisions.index(LiveTestDecision.AUTHORIZED)]

    next_pass = replace(
        approval, round_id="round-2", approval_record_id="approval-fixture-2"
    )
    next_call = replace(boundary_call, round_id=next_pass.round_id)
    assert authorize(next_pass, replace(next_call, idempotency_key=taken_key)) is (
        LiveTestDecision.IDEMPOTENCY_CONFLICT
    )
    assert authorize(next_pass, next_call) is LiveTestDecision.AUTHORIZED

    other_pass = replace(
        approval, round_id="round-3", approval_record_id="approval-fixture-3"
    )
    other_call = replace(boundary_call, round_id=other_pass.round_id)
    assert authorize(
        other_pass, replace(other_call, idempotency_key="another-new-key")
    ) is (LiveTestDecision.BUDGET_EXHAUSTED)


def test_l2_and_forbid_mock_reject_simulated_model(live_evidence):
    local = replace(live_evidence, reality_tier=EvidenceRealityTier.L2_REAL_MODEL_LOCAL)
    l2 = RealityRequirement(EvidenceRealityTier.L2_REAL_MODEL_LOCAL)
    l1_without_mock = RealityRequirement(
        EvidenceRealityTier.L1_UNIT_MOCK, forbid_mock_llm=True
    )
    assert verify_evidence_reality(l2, local) is RealityDecision.ACCEPTED
    assert verify_evidence_reality(l2, replace(local, real_business_tools=False)) is (
        RealityDecision.REJECT_REALITY_TIER
    )
    for evidence in (
        replace(local, model_endpoint="http://127.0.0.1:18262/v1"),
        replace(local, model_endpoint="http://LOCALHOST.:18262/v1"),
        replace(local, model_endpoint="http://[::ffff:127.0.0.1]:18262/v1"),
        replace(local, model_endpoint="https://mock.fixture.test/v1"),
        replace(local, model_endpoint="https://models.fixture.test/mock/v1"),
        replace(local, mock_llm=True),
        replace(local, model_id="mock-model"),
        replace(local, model_id=" "),
    ):
        assert (
            verify_evidence_reality(l2, evidence)
            is RealityDecision.REJECT_MOCK_SUBSTITUTION
        )
        assert (
            verify_evidence_reality(l1_without_mock, evidence)
            is RealityDecision.REJECT_MOCK_SUBSTITUTION
        )


def test_l3_rejects_closed_gate_wrong_environment_lookalikes_and_unverified_receipts(
    live_requirement, live_evidence
):
    for evidence, expected in (
        (
            replace(live_evidence, submit_gate_enabled=False),
            RealityDecision.REJECT_SUBMIT_GATE_DISABLED,
        ),
        (
            replace(live_evidence, target_env="different-env"),
            RealityDecision.REJECT_ENVIRONMENT_MISMATCH,
        ),
        (
            replace(live_evidence, target_url=f"https://{OFFICIAL}.elsewhere.test/a"),
            RealityDecision.REJECT_UNOFFICIAL_TARGET,
        ),
        (
            replace(live_evidence, target_url=f"https://{OFFICIAL}@elsewhere.test/a"),
            RealityDecision.REJECT_UNOFFICIAL_TARGET,
        ),
        (
            replace(live_evidence, external_receipt_id=""),
            RealityDecision.REJECT_EXTERNAL_RECEIPT,
        ),
        (
            replace(live_evidence, external_receipt_verified=False),
            RealityDecision.REJECT_EXTERNAL_RECEIPT,
        ),
    ):
        assert verify_evidence_reality(live_requirement, evidence) is expected


def test_l3_accepts_complete_observations_independent_of_verification_tier(
    live_requirement, live_evidence
):
    assert VerificationTier.T2.value == "T2"
    assert (
        verify_evidence_reality(live_requirement, live_evidence)
        is RealityDecision.ACCEPTED
    )
    assert (
        render_reality_summary(live_requirement, live_evidence, "验证摘要")
        == "验证摘要"
    )


def test_downgrade_and_closed_gate_force_a_first_line_warning(
    live_requirement, live_evidence
):
    summary = "可体验\n操作地址和说明"
    simulated = RealityEvidence(
        EvidenceRealityTier.L1_UNIT_MOCK, submit_gate_enabled=False, mock_llm=True
    )
    lower_real = replace(
        live_evidence, reality_tier=EvidenceRealityTier.L2_REAL_MODEL_LOCAL
    )
    closed_gate = replace(live_evidence, submit_gate_enabled=False)
    l1 = RealityRequirement(EvidenceRealityTier.L1_UNIT_MOCK)

    assert verify_evidence_reality(l1, simulated) is RealityDecision.ACCEPTED
    for requirement, evidence, warning in (
        (live_requirement, simulated, "仅 L1"),
        (live_requirement, lower_real, "未达到 L3"),
        (l1, closed_gate, "提交闸关闭"),
    ):
        banner = render_reality_banner(requirement, evidence)
        assert banner.startswith("[⚠️ ")
        assert warning in banner
        assert (
            render_reality_summary(requirement, evidence, summary)
            == f"{banner}\n{summary}"
        )

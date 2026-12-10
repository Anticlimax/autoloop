from dataclasses import replace
from pathlib import Path

from autoloop_engine import ux_gate
from autoloop_engine.models import WorkerRole
from autoloop_engine.ux_gate import (
    DeliverableType,
    ReferenceKind,
    ReferenceMapping,
    RenderedColumn,
    RenderedView,
    ScanConfig,
    UxContract,
    UxFindingCode,
    UxGateStatus,
    UxReviewCheck,
    UxReviewObservation,
    UxRouteTag,
    build_review_checklist,
    evaluate_ux_gate,
    recommend_route,
    scan_main_views,
    validate_contract,
)

CONTRACT = UxContract(
    deliverable_type=DeliverableType.USER_FACING_UI,
    target_persona="Inventory clerk",
    field_whitelist=("Product", "Available units"),
    primary_entries=("Inventory",),
    grouping_logic="Group stock by location",
    multi_page=True,
    has_reference_baseline=True,
    reference_mappings=(
        ReferenceMapping(ReferenceKind.ENTRY, "Stock", "Inventory"),
        ReferenceMapping(ReferenceKind.GROUP, "Warehouse", "Location"),
        ReferenceMapping(ReferenceKind.FIELD, "In stock", "Available units"),
    ),
    representative_page_aligned=True,
)


def test_contract_accepts_aligned_business_fields_and_reference_mappings() -> None:
    assert validate_contract(CONTRACT) == ()
    assert (
        validate_contract(
            replace(
                CONTRACT,
                has_reference_baseline=False,
                reference_mappings=(),
                representative_page_aligned=False,
            )
        )
        == ()
    )


def test_contract_blocks_missing_declarations_and_alignment() -> None:
    incomplete = replace(
        CONTRACT,
        target_persona=" ",
        field_whitelist=(" ",),
        primary_entries=(),
        grouping_logic="",
        reference_mappings=(),
        representative_page_aligned=False,
    )
    findings = validate_contract(incomplete)
    assert [finding.code for finding in findings] == [
        UxFindingCode.MISSING_PERSONA,
        UxFindingCode.MISSING_FIELD_WHITELIST,
        UxFindingCode.MISSING_PRIMARY_ENTRIES,
        UxFindingCode.MISSING_GROUPING_LOGIC,
        UxFindingCode.MISSING_REFERENCE_MAPPINGS,
        UxFindingCode.MISSING_REPRESENTATIVE_ALIGNMENT,
    ]
    assert all(finding.location and finding.remediation for finding in findings)
    inferred_baseline = replace(
        CONTRACT,
        has_reference_baseline=False,
        reference_mappings=(ReferenceMapping(ReferenceKind.FIELD, "", "Product"),),
        representative_page_aligned=False,
    )
    assert [finding.code for finding in validate_contract(inferred_baseline)] == [
        UxFindingCode.INCOMPLETE_REFERENCE_MAPPING,
        UxFindingCode.MISSING_REPRESENTATIVE_ALIGNMENT,
    ]


def test_scans_main_view_text_headers_cells_and_placeholder_boundary() -> None:
    view = RenderedView(
        location="inventory",
        texts=(
            "STABLE_KEY",
            "稳定键",
            "来源（文件/表/行）",
            "来源(文件/表/行)",
            "数据库表名 / 行号",
            "本机验收凭证 / 演示密码",
            "Traceback (most recent call last):",
            "Load failed\n    at check (render.js:12:3)",
            '{"items":[{"value":1}]}',
        ),
        columns=(
            RenderedColumn("source_file", ("b739e077-bd1b-4043-8e69-5204101bf57b",)),
            RenderedColumn("Warehouse", (" N/A ", "未关联", "East", "West")),
            RenderedColumn("Region", ("TBD", "placeholder")),
            RenderedColumn("Available units", ("TBD", None, 3)),
            RenderedColumn("Product"),
        ),
    )
    assert [
        (finding.code, finding.location)
        for finding in scan_main_views(CONTRACT, (view,))
    ] == [
        *((UxFindingCode.INTERNAL_JARGON, f"inventory.texts[{i}]") for i in range(5)),
        (UxFindingCode.UNEXPECTED_PREVIEW_AUTH, "inventory.texts[5]"),
        (UxFindingCode.RAW_STACK_TRACE, "inventory.texts[6]"),
        (UxFindingCode.RAW_STACK_TRACE, "inventory.texts[7]"),
        (UxFindingCode.RAW_JSON, "inventory.texts[8]"),
        (UxFindingCode.INTERNAL_JARGON, "inventory.columns[0].label"),
        (UxFindingCode.BARE_UUID, "inventory.columns[0].values[0]"),
        (UxFindingCode.PLACEHOLDER_COLUMN, "inventory.columns[1]"),
        (UxFindingCode.PLACEHOLDER_COLUMN, "inventory.columns[2]"),
    ]

    database_row = RenderedView(
        location="inventory",
        columns=(RenderedColumn("数据库记录行号", (143,)),),
    )
    report = replace(CONTRACT, deliverable_type=DeliverableType.REPORT)
    (finding,) = scan_main_views(report, (database_row,))
    assert finding.code == UxFindingCode.INTERNAL_JARGON
    assert finding.location == "inventory.columns[0].label"
    assert finding.remediation
    business_rows = replace(
        database_row,
        columns=(RenderedColumn("收货记录行号", (143,)), RenderedColumn("行号", (1,))),
    )
    assert scan_main_views(report, (business_rows,)) == ()
    assert (
        scan_main_views(
            report,
            (
                replace(database_row, debug_drawer=True),
                replace(database_row, operations_view=True),
            ),
        )
        == ()
    )
    assert (
        scan_main_views(
            report,
            (database_row,),
            ScanConfig(allowlist=("数据库记录行号",)),
        )
        == ()
    )


def test_explicit_debug_and_operations_exemptions_and_declared_preview_auth() -> None:
    base_view = RenderedView(
        location="entry",
        texts=("stable_key", "Enter demo password"),
        columns=(RenderedColumn("Location", ("TBD",)),),
    )
    debug = replace(base_view, debug_drawer=True)
    operations = replace(base_view, operations_view=True)
    assert scan_main_views(CONTRACT, (debug, operations)) == ()
    assert [
        finding.code
        for finding in scan_main_views(
            replace(CONTRACT, local_preview_auth_required=True),
            (replace(base_view, location="debug_drawer"),),
        )
    ] == [UxFindingCode.INTERNAL_JARGON, UxFindingCode.PLACEHOLDER_COLUMN]


def test_custom_rules_are_configured_without_project_names_in_core_source() -> None:
    view = RenderedView(
        location="entry",
        texts=(
            "connector shard",
            "Stable_key and connector shard",
            "Show rehearsal PIN",
        ),
        columns=(RenderedColumn("Warehouse", ("placeholder", "East")),),
    )
    assert [finding.location for finding in scan_main_views(CONTRACT, (view,))] == [
        "entry.texts[1]",
        "entry.columns[0]",
    ]
    config = ScanConfig(
        extra_blacklist=("CONNECTOR SHARD",),
        allowlist=("Stable_key",),
        extra_preview_auth_terms=("rehearsal PIN",),
        placeholder_threshold=0.75,
    )
    assert [
        (finding.code, finding.location)
        for finding in scan_main_views(
            CONTRACT,
            (view,),
            config,
        )
    ] == [
        (UxFindingCode.INTERNAL_JARGON, "entry.texts[0]"),
        (UxFindingCode.INTERNAL_JARGON, "entry.texts[1]"),
        (UxFindingCode.UNEXPECTED_PREVIEW_AUTH, "entry.texts[2]"),
    ]

    project_names = (
        "autoloop engine",
        "autoloop-engine",
        "sample training client",
        "示例培训客户",
        "示例物流项目",
        "示例设备客户",
    )
    for module in sorted(Path(ux_gate.__file__).parent.rglob("*.py")):
        source = module.read_text(encoding="utf-8").casefold()
        matches = [name for name in project_names if name in source]
        assert not matches, (
            f"{module.name} hardcodes project or client names: {matches}"
        )


def test_three_second_checklist_and_verdict_require_independent_evidence() -> None:
    checklist = build_review_checklist(CONTRACT)
    assert checklist is not None
    assert checklist.role is WorkerRole.VERIFIER
    assert checklist.target_persona == CONTRACT.target_persona
    assert checklist.field_whitelist == CONTRACT.field_whitelist
    assert checklist.reference_mappings == CONTRACT.reference_mappings
    assert [item.check for item in checklist.items] == list(UxReviewCheck)
    assert "within three seconds" in checklist.items[0].instruction

    observations = {
        item.check: UxReviewObservation(True, "review/render.png")
        for item in checklist.items
    }
    clean = RenderedView(location="entry", texts=("Inventory", "Available units"))
    assert (
        evaluate_ux_gate(CONTRACT, (clean,), observations).status is UxGateStatus.PASSED
    )
    observations[UxReviewCheck.THREE_SECOND_COMPREHENSION] = UxReviewObservation(
        False, "review/render.png"
    )
    observations[UxReviewCheck.BASELINE_AND_REQUIREMENTS] = UxReviewObservation(
        True, " "
    )
    dirty = replace(clean, texts=("source_file",))
    verdict = evaluate_ux_gate(CONTRACT, (dirty,), observations)
    assert verdict.status is UxGateStatus.BLOCKED
    assert [finding.code for finding in verdict.findings] == [
        UxFindingCode.INTERNAL_JARGON,
        UxFindingCode.REVIEW_CHECK_FAILED,
        UxFindingCode.MISSING_REVIEW_EVIDENCE,
    ]
    assert len(evaluate_ux_gate(CONTRACT, (clean,)).findings) == 3


def test_non_user_facing_and_internal_api_are_exempt_throughout() -> None:
    dirty = RenderedView(location="entry", texts=("stable_key", "演示密码"))
    for contract in (
        UxContract(deliverable_type=DeliverableType.INTERNAL_API),
        UxContract(deliverable_type=DeliverableType.REPORT, user_facing=False),
    ):
        assert validate_contract(contract) == ()
        assert scan_main_views(contract, (dirty,)) == ()
        assert build_review_checklist(contract) is None
        verdict = evaluate_ux_gate(contract, (dirty,))
        assert verdict.status is UxGateStatus.PASSED and verdict.findings == ()


def test_route_preference_respects_role_and_allowed_policy() -> None:
    assert (
        recommend_route(CONTRACT, WorkerRole.BUILDER)
        is UxRouteTag.ENGINEERING_PREFERRED
    )
    for role in (WorkerRole.BUILDER, WorkerRole.VERIFIER):
        assert recommend_route(CONTRACT, role, ui_ux_allowed=True) == "ui_ux_preferred"
    for role in (WorkerRole.FIX, WorkerRole.BROWSER_QA, WorkerRole.AUDITOR):
        assert (
            recommend_route(CONTRACT, role, ui_ux_allowed=True)
            == "engineering_preferred"
        )
    api = replace(CONTRACT, deliverable_type=DeliverableType.INTERNAL_API)
    assert (
        recommend_route(api, WorkerRole.BUILDER, ui_ux_allowed=True)
        == "engineering_preferred"
    )
    assert (
        recommend_route(
            CONTRACT,
            WorkerRole.BUILDER,
            ui_ux_allowed=True,
            engineering_step=True,
        )
        == "engineering_preferred"
    )

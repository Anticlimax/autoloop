from collections.abc import Mapping
from dataclasses import replace

import pytest

from autoloop_engine.context_compiler import (
    ContextRole,
    ContextRules,
    DeliveryTier,
    ProductFraming,
    compile_context,
    validate_product_framing,
)

REQUIREMENTS = "requirements/user-notes.md"
BENCHMARK = "benchmark/baseline.md"
SCREENSHOT = "screenshots/main.png"
UI_SOURCE = "src/components/Page.tsx"
SERVICE_SOURCE = "src/service.py"
SQL = "migrations/023.sql"
ETL = "etl/load.py"
DEBUG_LOG = "reports/runtime-debug.log"
PRIVATE_FILE = "src/.env.local"


class TrackedInventory(Mapping):
    def __init__(self, files):
        self.files = files
        self.reads = []

    def __iter__(self):
        return iter(self.files)

    def __len__(self):
        return len(self.files)

    def __getitem__(self, key):
        self.reads.append(key)
        return self.files[key]


@pytest.mark.parametrize(
    ("role", "allowed"),
    [
        (ContextRole.PRODUCT_SPEC, [REQUIREMENTS, BENCHMARK, SCREENSHOT]),
        (
            ContextRole.BACKEND_BUILDER,
            [REQUIREMENTS, UI_SOURCE, SERVICE_SOURCE, SQL, ETL],
        ),
        (ContextRole.UI_BUILDER, [REQUIREMENTS, BENCHMARK, SCREENSHOT, UI_SOURCE]),
        (
            ContextRole.ENG_VERIFIER,
            [
                REQUIREMENTS,
                BENCHMARK,
                UI_SOURCE,
                SERVICE_SOURCE,
                SQL,
                ETL,
                DEBUG_LOG,
            ],
        ),
        (ContextRole.UX_REVIEWER, [REQUIREMENTS, BENCHMARK, SCREENSHOT]),
    ],
)
def test_role_manifest_reads_and_exposes_only_allowed_files(role, allowed):
    files = {
        PRIVATE_FILE: "private",
        ETL: "etl implementation",
        SQL: "migration contents",
        BENCHMARK: "business baseline",
        UI_SOURCE: "source fixture",
        SERVICE_SOURCE: "service fixture",
        DEBUG_LOG: "internal trace",
        SCREENSHOT: b"image fixture",
        REQUIREMENTS: "原话",
        "misc/unclassified.txt": "unclassified",
    }
    inventory = TrackedInventory(files)
    packet = compile_context(role.value, inventory)
    assert packet.role is role
    assert packet.included_files == tuple(sorted(allowed))
    assert inventory.reads == list(packet.included_files)
    assert packet.role_input == {path: files[path] for path in allowed}
    assert packet.excluded_files == tuple(sorted(files.keys() - set(allowed)))
    assert tuple(packet.exclusion_reasons) == packet.excluded_files
    assert packet.exclusion_reasons[PRIVATE_FILE].startswith("denied_by:")
    assert packet.exclusion_reasons["misc/unclassified.txt"] == "no_allow_match"
    assert packet.token_estimate > 0
    assert packet == compile_context(role, dict(reversed(list(files.items()))))


@pytest.mark.parametrize("role", [ContextRole.PRODUCT_SPEC, ContextRole.UI_BUILDER])
def test_project_allow_cannot_override_nested_data_denies(role):
    paths = (
        "archive/MIGRATIONS/encoded.txt",
        "etl/load.py",
        "docs/product/nested/raw_import/payload.csv",
        "out/export_scripts/export.py",
        "app/scripts/import_customers.py",
        "app/scripts/export.py",
        "app/scripts/export_raw_rows.py",
        "ui/schemas/source.yaml",
        "app.raw_schema.json",
        "root.SQL",
        "reports/debug_logs/payload.txt",
        "nested/x/last-Debug.log",
    )
    inventory = TrackedInventory(dict.fromkeys(paths, "blocked input"))
    packet = compile_context(role, inventory, project_rules=ContextRules(("**",)))
    assert not inventory.reads
    assert packet.role_input == {}
    assert packet.token_estimate == 0
    assert set(packet.exclusion_reasons) == set(paths)
    assert all(
        reason.startswith("denied_by:") for reason in packet.exclusion_reasons.values()
    )


@pytest.mark.parametrize(
    ("role", "directory", "allowed_path"),
    [
        (ContextRole.PRODUCT_SPEC, "product", "product/workflow.md"),
        (ContextRole.UI_BUILDER, "ui", "ui/components/Page.tsx"),
    ],
)
def test_default_rules_exclude_data_export_scripts_without_reading_them(
    role, directory, allowed_path
):
    export_path = f"{directory}/scripts/export.py"
    prefixed_export_path = f"{directory}/scripts/export_raw_rows.py"
    export_script = "writer.writerows(staging_rows)"
    files = {
        export_path: export_script,
        prefixed_export_path: export_script,
        allowed_path: "workflow fixture",
    }
    inventory = TrackedInventory(files)

    packet = compile_context(role, inventory)

    assert packet.included_files == (allowed_path,)
    assert inventory.reads == [allowed_path]
    assert packet.role_input == {allowed_path: files[allowed_path]}
    assert packet.excluded_files == (export_path, prefixed_export_path)
    assert packet.exclusion_reasons == {
        export_path: "denied_by:**/scripts/export.py",
        prefixed_export_path: "denied_by:**/scripts/export_*",
    }


def test_ux_review_denies_source_even_inside_approved_artifact_paths():
    paths = (
        "benchmark/src/renamed.txt",
        "screenshots/fixture/apps/artifact.png",
        "benchmark/script.py",
        "snapshots/web/app.ts",
        "screenshots/view.TSX",
        "src/backend.txt",
        "apps/ui.txt",
    )
    files = dict.fromkeys(paths, "blocked input") | {
        BENCHMARK: "business baseline",
        "snapshots/summary.snap": "render snapshot",
        SCREENSHOT: b"render fixture",
    }
    inventory = TrackedInventory(files)
    packet = compile_context(
        "ux_reviewer", inventory, project_rules=ContextRules(("**",))
    )
    assert set(inventory.reads) == {BENCHMARK, "snapshots/summary.snap", SCREENSHOT}
    assert set(packet.role_input) == set(inventory.reads)
    assert all(
        packet.exclusion_reasons[path].startswith("denied_by:") for path in paths
    )


def test_additive_project_rules_explain_denials_and_reject_ambiguous_paths():
    allowed = "briefs/workflow.md"
    denied = "briefs/internal.md"
    invalid = (
        "/briefs/workflow.md",
        "briefs/../etl/load.py",
        "briefs//workflow.md",
        "./briefs/workflow.md",
        "briefs\\workflow.md",
    )
    inventory = TrackedInventory(
        dict.fromkeys(
            (*invalid, allowed, denied, "briefs/archive/workflow.md", REQUIREMENTS),
            "fixture",
        )
    )
    packet = compile_context(
        ContextRole.PRODUCT_SPEC,
        inventory,
        project_rules=ContextRules(
            allow_patterns=("briefs/*.md",),
            deny_patterns=(denied,),
        ),
    )
    assert inventory.reads == [allowed, REQUIREMENTS]
    assert tuple(packet.role_input) == (allowed, REQUIREMENTS)
    assert packet.exclusion_reasons[denied] == f"denied_by:{denied}"
    assert packet.exclusion_reasons["briefs/archive/workflow.md"] == "no_allow_match"
    assert all(packet.exclusion_reasons[path] == "invalid_path" for path in invalid)


FRAMING = ProductFraming(
    target_persona="Store manager",
    core_user_actions=("Review pending requests", "Approve a request"),
    field_whitelist=("Request date", "Approval state"),
    excluded_non_product_content=("ETL timestamps", "Database row IDs"),
    delivery_tier=DeliveryTier.FAST_FLOW,
)


@pytest.mark.parametrize(
    ("tier", "refs", "aligned", "batch_allowed", "blocked_fields"),
    [
        (DeliveryTier.FAST_FLOW, (), False, True, set()),
        ("fast_flow", (), False, True, set()),
        (
            DeliveryTier.POLISHED_BENCHMARK,
            (),
            False,
            False,
            {"benchmark_refs", "representative_page_aligned"},
        ),
        (DeliveryTier.POLISHED_BENCHMARK, (), True, False, {"benchmark_refs"}),
        (
            DeliveryTier.POLISHED_BENCHMARK,
            (BENCHMARK,),
            False,
            False,
            {"representative_page_aligned"},
        ),
        (DeliveryTier.POLISHED_BENCHMARK, (" ",), True, False, {"benchmark_refs"}),
        (
            DeliveryTier.POLISHED_BENCHMARK,
            (BENCHMARK,),
            "true",
            False,
            {"representative_page_aligned"},
        ),
        (DeliveryTier.POLISHED_BENCHMARK, (BENCHMARK,), True, True, set()),
    ],
)
def test_product_framing_delivery_tiers(
    tier, refs, aligned, batch_allowed, blocked_fields
):
    verdict = validate_product_framing(
        replace(
            FRAMING,
            delivery_tier=tier,
            benchmark_refs=refs,
            representative_page_aligned=aligned,
        )
    )
    assert verdict.slice_allowed
    assert verdict.batch_allowed is batch_allowed
    assert verdict.framing_findings == ()
    assert {finding.location for finding in verdict.batch_findings} == blocked_fields
    assert all(
        finding.code and finding.remediation for finding in verdict.batch_findings
    )


def test_incomplete_product_dimensions_block_all_work_with_structured_repairs():
    verdict = validate_product_framing(
        replace(
            FRAMING,
            target_persona=" ",
            core_user_actions=(),
            field_whitelist=("",),
            excluded_non_product_content="Internal ID",
            delivery_tier="unexpected",
        )
    )
    assert not verdict.slice_allowed
    assert not verdict.batch_allowed
    assert verdict.batch_findings == ()
    assert {finding.location: finding.code for finding in verdict.framing_findings} == {
        "target_persona": "missing_persona",
        "field_whitelist": "missing_field_whitelist",
        "core_user_actions": "missing_core_user_actions",
        "excluded_non_product_content": "missing_excluded_non_product_content",
        "delivery_tier": "invalid_delivery_tier",
    }
    assert all(
        finding.message and finding.remediation for finding in verdict.framing_findings
    )


def test_confirmed_polished_batch_still_requires_valid_product_dimensions():
    verdict = validate_product_framing(
        replace(
            FRAMING,
            core_user_actions=(),
            delivery_tier=DeliveryTier.POLISHED_BENCHMARK,
            benchmark_refs=(BENCHMARK,),
            representative_page_aligned=True,
        )
    )
    assert not verdict.slice_allowed
    assert not verdict.batch_allowed
    assert [finding.location for finding in verdict.framing_findings] == [
        "core_user_actions"
    ]
    assert verdict.batch_findings == ()

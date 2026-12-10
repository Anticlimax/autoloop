"""Scan caller-supplied rendered text and table samples without an I/O dependency."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from unicodedata import normalize

from .contract import UxContract, UxFinding, UxFindingCode

type CellValue = str | bool | int | float | None

_INTERNAL_PATTERNS = (
    r"\b(?:stable_key|source_file|table_name|row_number|db_table|db_row|raw_json)\b",
    r"稳定键|来源\s*\(\s*文件\s*/\s*表\s*/\s*行\s*\)|数据库[表行]|数据表名|原始\s*json|内部\s*uuid",
    r"数据库\s*记录\s*行号",
    r"\b(?:database\s+(?:table|row)|db\s+table|row\s+(?:number|id))\b",
)
_JSON_PATTERNS = (r'(?s)^(?:\[\s*)?\{\s*"[^"]+"\s*:.*\}\s*\]?\Z',)
_STACK_PATTERNS = (
    r"\btraceback\s*\(most recent call last\)|\bstack[\s_-]+trace(?:back)?\b|堆栈|调用栈",
    r"""(?m)^[ \t]*file ["'][^"'\n]+["'], line \d+, in \S+""",
    r"(?m)^[ \t]*at[ \t]+[^\s(]+[ \t]+\([^()\n]+:\d+(?::\d+)?\)",
)
_UUID_PATTERN = (
    r"(?<![0-9a-f])"
    r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    r"(?![0-9a-f])"
)
_AUTH_PATTERNS = (
    r"本机\s*验收\s*凭证|演示\s*密码|演示\s*登录|验收\s*密码",
    r"\b(?:demo|(?:local\s+)?preview)\s+(?:password|passcode|login|credentials?)\b",
)


@dataclass(frozen=True, slots=True, kw_only=True)
class ScanConfig:
    """Extend default rules with literal terms.

    The allowlist exempts exact normalized text or matches from text rules.
    Placeholder detection is configured separately via exact cell values.
    """

    extra_blacklist: tuple[str, ...] = ()
    allowlist: tuple[str, ...] = ()
    extra_preview_auth_terms: tuple[str, ...] = ()
    placeholder_values: tuple[str, ...] = ("未关联", "N/A", "TBD", "placeholder")
    placeholder_threshold: float = 0.5

    def __post_init__(self) -> None:
        if not 0 < self.placeholder_threshold <= 1:
            raise ValueError("placeholder_threshold must be in (0, 1]")


@dataclass(frozen=True, slots=True)
class RenderedColumn:
    label: str
    values: tuple[CellValue, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class RenderedView:
    """One visible region, including entry copy, filters, cards or table content."""

    location: str
    texts: tuple[str, ...] = ()
    columns: tuple[RenderedColumn, ...] = ()
    debug_drawer: bool = False
    operations_view: bool = False


def _normalize(value: str) -> str:
    return normalize("NFKC", value).casefold().strip()


def _literal_patterns(terms: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(re.escape(term) for term in map(_normalize, terms) if term)


def _text_items(view: RenderedView) -> Iterator[tuple[str, str]]:
    for index, value in enumerate(view.texts):
        yield f"{view.location}.texts[{index}]", value
    for index, column in enumerate(view.columns):
        location = f"{view.location}.columns[{index}]"
        yield f"{location}.label", column.label
        for row, value in enumerate(column.values):
            if isinstance(value, str):
                yield f"{location}.values[{row}]", value


def scan_main_views(
    contract: UxContract,
    views: tuple[RenderedView, ...],
    config: ScanConfig = ScanConfig(),
) -> tuple[UxFinding, ...]:
    """Report one finding per text item and rule, and one per placeholder column."""
    if not contract.applies:
        return ()

    rules = [
        (
            UxFindingCode.INTERNAL_JARGON,
            (*_INTERNAL_PATTERNS, *_literal_patterns(config.extra_blacklist)),
            "The business surface contains internal terminology.",
            "Use a business label or move the item to a separate debug or operations view.",
        ),
        (
            UxFindingCode.BARE_UUID,
            (_UUID_PATTERN,),
            "The business surface exposes a UUID.",
            "Show a business identifier and keep the internal UUID in the debug view.",
        ),
        (
            UxFindingCode.RAW_JSON,
            _JSON_PATTERNS,
            "The business surface shows raw JSON object data.",
            "Render the relevant business fields and keep the JSON in the debug view.",
        ),
        (
            UxFindingCode.RAW_STACK_TRACE,
            _STACK_PATTERNS,
            "The business surface exposes stack trace details.",
            "Show an actionable business message and keep the trace in the debug view.",
        ),
    ]
    if not contract.local_preview_auth_required:
        rules.append(
            (
                UxFindingCode.UNEXPECTED_PREVIEW_AUTH,
                (*_AUTH_PATTERNS, *_literal_patterns(config.extra_preview_auth_terms)),
                "The preview presents an undeclared authentication prompt.",
                "Remove the local preview barrier or align it with an explicit requirement.",
            )
        )
    compiled = [
        (code, tuple(map(re.compile, patterns)), message, remediation)
        for code, patterns, message, remediation in rules
    ]
    allowed = frozenset(map(_normalize, config.allowlist))
    placeholders = frozenset(map(_normalize, config.placeholder_values))
    findings: list[UxFinding] = []

    for view in views:
        if view.debug_drawer or view.operations_view:
            continue
        for location, text in _text_items(view):
            normalized = _normalize(text)
            if normalized in allowed:
                continue
            for code, patterns, message, remediation in compiled:
                if any(
                    match.group() not in allowed
                    for pattern in patterns
                    for match in pattern.finditer(normalized)
                ):
                    findings.append(UxFinding(code, location, message, remediation))
        for index, column in enumerate(view.columns):
            if not column.values:
                continue
            count = sum(
                isinstance(value, str) and _normalize(value) in placeholders
                for value in column.values
            )
            if count / len(column.values) >= config.placeholder_threshold:
                findings.append(
                    UxFinding(
                        UxFindingCode.PLACEHOLDER_COLUMN,
                        f"{view.location}.columns[{index}]",
                        f"{count}/{len(column.values)} sampled rows show placeholder values.",
                        "Hide the column until its data is available or remove it from the contract.",
                    )
                )
    return tuple(findings)

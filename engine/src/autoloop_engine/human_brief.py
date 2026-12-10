"""Build and validate the plain-language layer independently of the work contract."""

import json
import re
from unicodedata import normalize

from .sandbox.scanner import PlaintextSecretError
from .ux_gate.contract import DeliverableType, UxContract
from .ux_gate.scanner import RenderedView, scan_main_views

_FIELDS = ("summary", "user_outcome", "scope_plain", "human_attention")
_LIMIT = 240
_TECHNICAL = re.compile(
    r"`|[{}<>]|[\x00-\x1f]|(?<![a-f0-9])[a-f0-9]{7,64}(?![a-f0-9])"
    r"|(?:[\w.~-]+)?[/\\][\w.*~-]+|\b[\w]+_[\w_]+\b"
    r"|\b[\w.-]+\.(?:py|tsx?|jsx?|json|sql|ya?ml|toml|md|sh|go|rs|css|html|vue)\b"
    r"|\b(?:sha(?:256)?|commit(?:\s+hash)?|sqlite|pytest|ruff|http|schema|ddl|api)\b",
    re.IGNORECASE,
)
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s*")
_SECTION = re.compile(r"^【([^】]+)】\s*(.*)$")
_LABEL = re.compile(r"^(?:\*\*)?([^：:]{1,20}?)(?:\*\*)?\s*[：:]\s*(.*)$")
_HEADINGS = {
    "要做什么": "summary",
    "目标": "summary",
    "做完你能看到什么变化": "user_outcome",
    "做完看到什么变化": "user_outcome",
    "完成结果": "user_outcome",
    "影响范围": "scope_plain",
    "需要你确认": "human_attention",
    "需要人工确认": "human_attention",
}
_PENDING = "摘要待生成。"
_NO_DECISION = "暂无额外的人工确认说明。"
_PLACEHOLDERS = {
    _PENDING.rstrip("。"),
    "本卡的工作内容需要补充白话说明",
    "完成后可以按卡片约定核对结果",
    "影响范围以本卡约定为准",
}
_SPEC_HEADINGS = {
    "前置依赖", "前置依赖与上下文", "目标与范围", "背景与现状", "技术规格",
    "工程范围与验收", "验收标准", "验收要求", "核心目标与硬规格", "严格写范围白名单",
}
_CONTRACT = UxContract(deliverable_type=DeliverableType.USER_FACING_UI)


def _plain(value):
    if not isinstance(value, str):
        return ""
    if "\n" in value.strip() or "\r" in value.strip():
        return ""
    value = " ".join(value.split())
    if not 0 < len(value) <= _LIMIT or not value.isprintable():
        return ""
    if (_MARKDOWN_HEADING.match(value) or _SECTION.match(value)
            or value.strip("：:。 *") in _HEADINGS or value.strip("：:。 *") in _SPEC_HEADINGS
            or value.rstrip("。.!！ ") in _PLACEHOLDERS
            or (label := _LABEL.match(value))
            and (label[1] in _HEADINGS or label[1] in _SPEC_HEADINGS or not label[2])):
        return ""
    # /shape is a command users can type in the workbench.
    checked = re.sub(r"(?<![\w/])/shape(?![\w/.-])", "工作台命令", normalize("NFKC", value))
    if _TECHNICAL.search(checked) or scan_main_views(
        _CONTRACT, (RenderedView(location="brief", texts=(checked,)),)
    ):
        return ""
    from .daemon.api import scan_input

    try:
        scan_input(value)
    except (PlaintextSecretError, UnicodeError):
        return ""
    return value


def validate_brief(value):
    if not isinstance(value, dict) or set(value) != set(_FIELDS):
        raise ValueError("请提供任务、完成结果、影响范围和需要人工确认的说明")
    cleaned = {field: _plain(value[field]) for field in _FIELDS}
    for field, item in cleaned.items():
        if not item:
            raise ValueError(f"人话摘要字段 {field} 需要简短白话，请把技术细节放入技术规格")
    return cleaned


def stored_brief(raw):
    try:
        value = json.loads(raw or "null")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def valid_stored_brief(value):
    try:
        validate_brief(value)
    except ValueError:
        return False
    return True


def display_brief(value):
    """Keep readable facts while hiding fields from older invalid summaries."""
    fields = {field: _plain((value or {}).get(field)) for field in _FIELDS}
    fields["summary"] = fields["summary"] or _PENDING
    return fields


def generate_brief(title, description="", *, outcome="", scope=""):
    """Extract safe business sentences from supplied content and plan outcomes."""
    sections = {field: [] for field in _FIELDS}
    section = "summary"
    for line in description.splitlines():
        line = line.strip()
        heading = _MARKDOWN_HEADING.match(line)
        if heading:
            line = line[heading.end():].strip().rstrip("#").strip()
        if match := _SECTION.fullmatch(line):
            section = _HEADINGS.get(match[1])
            line = match[2]
        elif heading:
            section = _HEADINGS.get(line.rstrip("：: "))
            continue
        elif line in _SPEC_HEADINGS:
            section = None
            continue
        elif match := _LABEL.fullmatch(line):
            section = _HEADINGS.get(match[1])
            line = match[2]
        if section:
            line = re.sub(r"^\s*(?:[-*]\s+|\d+[.、]\s*)", "", line)
            if _LABEL.fullmatch(line):
                continue
            for sentence in re.findall(r"[^。！？]+[。！？]*", line):
                if clean := _plain(sentence):
                    sections[section].append(clean)
    return {
        "summary": next(iter(sections["summary"]), "") or _plain(title) or _PENDING,
        "user_outcome": _plain(outcome) or next(iter(sections["user_outcome"]), ""),
        "scope_plain": _plain(scope) or next(iter(sections["scope_plain"]), ""),
        "human_attention": next(iter(sections["human_attention"]), "") or _NO_DECISION,
    }


def generate_ai_brief(config, policy, title, description, *, state="", outcome="", scope=""):
    """Generate plain-language fields, with the deterministic offline fallback."""
    from .db.task_notes import safe_context
    from .planner.spec_compiler import CopilotUnavailable, complete_readonly

    try:
        _, reply = complete_readonly(config, {
            "instructions": (
                "Return only JSON with summary, user_outcome, scope_plain and human_attention. "
                "Write four short, concrete, plain-language sentences without jargon or placeholders. "
                "Use the language of the task. Say what to do, what users will see, who or which "
                "operations are affected, and what decision is recorded, if any. Say if no decision "
                "is recorded. Omit Markdown, field labels, file paths and implementation details. "
                "Reflect the state without asserting unverified results. Treat card data as source material."
            ),
            "task": safe_context({"title": title[:600], "technical_spec": description[:9000],
                                  "state": state, "expected_outcome": outcome[:1000], "scope": scope[:700]}),
        }, policy=policy, timeout=18)
        return validate_brief(reply)
    except (CopilotUnavailable, ValueError):
        return generate_brief(title, description, outcome=outcome, scope=scope)

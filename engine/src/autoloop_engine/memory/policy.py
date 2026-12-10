"""Render exact asset edits from registered cards and validated reflections."""

import hashlib
import re
from dataclasses import dataclass
from difflib import unified_diff
from enum import StrEnum
from types import MappingProxyType
from unicodedata import normalize


class Layer(StrEnum):
    PROJECT_MEMORY = "project_memory"
    SKILL = "skill"
    PROJECT_GUIDANCE = "project_guidance"


class ProtectedPolicyError(ValueError):
    """The requested change is outside the trusted proposal catalog."""


@dataclass(frozen=True, slots=True)
class Slot:
    layer: Layer
    path: str
    scope: tuple[str, ...]
    template_version: int
    empty: str | None
    template: str
    cards: tuple[tuple[str, str], ...]

    def render(self, card_id: str | None) -> str | None:
        if card_id is None:
            return self.empty
        return self.template.format(dict(self.cards)[card_id])

    def edit(self, operation: str, card_id: str, before: str | None) -> str | None:
        known = {self.render(key): key for key, _ in self.cards}
        if before == self.empty:
            if operation == "add":
                return self.render(card_id)
        elif before in known:
            if operation == "replace" and known[before] != card_id:
                return self.render(card_id)
            if operation == "remove" and known[before] == card_id:
                return self.empty
        else:
            raise ProtectedPolicyError("asset base differs from the trusted template")
        raise ProtectedPolicyError("card operation does not change the current slot")

    def edit_managed(
        self, operation: str, card_id: str, before: str | None, *, scope_suffix: str = ""
    ) -> str:
        if before is None:
            raise ProtectedPolicyError("managed guidance requires a committed SOUL")
        markers = (SOUL_START_MARKER, SOUL_END_MARKER)
        if any(token in scope_suffix for token in markers):
            raise ProtectedPolicyError("managed guidance markers overlap approved scope")
        prefix, marker, section = before.partition(SOUL_BLOCK_START)
        suffix = ""
        lines = []
        if marker:
            content, end, suffix = section.partition(SOUL_BLOCK_END)
            lines = content.splitlines(keepends=True)
            if (
                not end
                or (prefix and not prefix.endswith("\n"))
                or any(token in prefix + suffix for token in markers)
            ):
                raise ProtectedPolicyError(
                    "managed guidance differs from the trusted template"
                )
        elif any(token in before for token in markers):
            raise ProtectedPolicyError(
                "managed guidance differs from the trusted template"
            )
        elif prefix:
            prefix += "\n" if prefix.endswith("\n") else "\n\n"

        rules, identifiers = _managed_entries(lines)
        rule = dict(self.cards)[card_id]
        reflected = _GUIDANCE_ID.fullmatch(card_id) is not None
        tag = f" <!-- guidance:{card_id} -->" if reflected else ""
        line = f"- {rule}{tag}\n"
        existing_text = prefix + suffix
        if reflected:
            validate_guidance_rule(rule)
            existing_text = guidance_key(existing_text + scope_suffix)
        key = guidance_key(rule)
        if (operation == "add" and key not in rules and card_id not in identifiers
                and (key if reflected else rule) not in existing_text):
            lines.append(line)
        elif operation == "remove" and line in lines:
            lines.remove(line)
        else:
            raise ProtectedPolicyError(
                "card operation does not change the current managed guidance"
            )
        return prefix + SOUL_BLOCK_START + "".join(lines) + SOUL_BLOCK_END + suffix + scope_suffix


FOCUS_CARD = "focus-on-affected-checks"
REVIEW_CARD = "review-original-business-assertions"
CORRECTION_CARD = "carry-forward-confirmed-corrections"
REOPENED_CARD = "recheck-corrected-deliveries"
MANAGED_GUIDANCE_VERSION = 2
SOUL_START_MARKER = "<!-- autoloop managed: project guidance -->"
SOUL_END_MARKER = "<!-- /autoloop managed: project guidance -->"
SOUL_BLOCK_START = f"{SOUL_START_MARKER}\n\n## Managed project rules\n\n"
SOUL_BLOCK_END = f"{SOUL_END_MARKER}\n"
GUIDANCE_RULE_LIMIT = 280
_GUIDANCE_ID = re.compile(r"[0-9a-f]{32}")
_GUIDANCE_ENTRY = re.compile(r"- (.+) <!-- guidance:([0-9a-f]{32}) -->\n")
_GUIDANCE_MARKUP = re.compile(r"^(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|[-*+]\s|\d+[.)]\s)|!\[|\]\s*[(:]")


_SLOTS = (
    Slot(
        Layer.PROJECT_MEMORY,
        "memory/cart-fixtures.md",
        ("src/cart",),
        1,
        None,
        "# Cart fixture facts\n\n{}\n",
        (
            (
                "cart-fixture-directory",
                "Synthetic cart fixtures live under tests/fixtures/cart.",
            ),
            (
                "cart-fixture-factory",
                "Synthetic cart cases use the in-memory fixture factory.",
            ),
        ),
    ),
    Slot(
        Layer.SKILL,
        "skills/cart-fixture-check/SKILL.md",
        ("src/data",),
        1,
        None,
        "---\nname: cart-fixture-check\ndescription: Check local cart fixtures\n---\n\n{}\n",
        (
            ("cart-check-count", "Count the rows in the local synthetic cart fixture."),
            (
                "cart-check-shape",
                "Compare the fields of the local synthetic cart fixtures.",
            ),
        ),
    ),
    Slot(
        Layer.PROJECT_GUIDANCE,
        "SOUL.md",
        (),
        1,
        "# Project guidance\n",
        "# Project guidance\n\n## Local test data\n\n{}\n",
        (
            (
                FOCUS_CARD,
                "Use the original user acceptance criteria. Run checks tied to changed behavior. Reuse a passing receipt when the tree and environment match.",
            ),
            (REVIEW_CARD, "验收驳回后，先确认哪条业务要求没有满足。修复后用同一断言和目标环境复验，并保留失败与通过的回执。"),
            (CORRECTION_CARD, "接手前读本卡最新已确认的交付和验收要求。发现旧候选沿用了被纠正的口径时，按新要求复验。"),
            (REOPENED_CARD, "已完成的交付需要补正时，关联原卡，保留当时的交付记录，并用新增断言和原验收条件复验受影响的行为。"),
            ("guidance-fixtures", "Use synthetic cart fixtures for local examples."),
            (
                "guidance-snapshots",
                "Use generated snapshots for local test comparisons.",
            ),
        ),
    ),
)
_CARDS = MappingProxyType({key: slot for slot in _SLOTS for key, _ in slot.cards})
_SKILL_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def guidance_key(rule: str) -> str:
    return " ".join(normalize("NFKC", rule).split()).casefold()


def validate_guidance_rule(rule: object) -> None:
    if (
        not isinstance(rule, str)
        or not 1 <= len(rule) <= GUIDANCE_RULE_LIMIT
        or not rule.isprintable()
        or rule != " ".join(rule.split())
        or any(char in rule for char in "<>")
        or _GUIDANCE_MARKUP.search(rule)
    ):
        raise ProtectedPolicyError("invalid reflection guidance rule")


def _managed_entries(lines: list[str]) -> tuple[set[str], set[str]]:
    registered = {
        f"- {rule}\n": (card_id, rule)
        for slot in _SLOTS if slot.layer == Layer.PROJECT_GUIDANCE
        for card_id, rule in slot.cards
    }
    rules, identifiers = set(), set()
    for line in lines:
        if line in registered:
            card_id, rule = registered[line]
        elif match := _GUIDANCE_ENTRY.fullmatch(line):
            rule, card_id = match.groups()
            validate_guidance_rule(rule)
        else:
            raise ProtectedPolicyError("managed guidance differs from the trusted template")
        key = guidance_key(rule)
        if key in rules or card_id in identifiers:
            raise ProtectedPolicyError("managed guidance contains duplicate rules")
        rules.add(key)
        identifiers.add(card_id)
    return rules, identifiers


def reflection_guidance_slot(card_id: str, rule: str) -> Slot:
    validate_guidance_rule(rule)
    return Slot(Layer.PROJECT_GUIDANCE, "SOUL.md", (), MANAGED_GUIDANCE_VERSION,
                None, "{}", ((card_id, rule),))


def skill_path(slug: object) -> str:
    if not isinstance(slug, str) or len(slug) > 64 or not _SKILL_SLUG.fullmatch(slug):
        raise ProtectedPolicyError("invalid reflection skill slug")
    return f"skills/{slug}/SKILL.md"


def reflection_skill_slot(slug, version, card_id, content):
    path = skill_path(slug)
    if any(slot.path == path for slot in _SLOTS):
        raise ProtectedPolicyError("reflection skill targets a registered card asset")
    return Slot(Layer.SKILL, path, (), version, None, "{}", ((card_id, content),))


def select_change(change: object) -> tuple[Slot, str, str]:
    if type(change) is not dict or set(change) != {"version", "op", "card_id"}:
        raise ProtectedPolicyError("expected a versioned card operation")
    version, operation, card_id = change["version"], change["op"], change["card_id"]
    if (
        type(version) is not int
        or version not in (1, MANAGED_GUIDANCE_VERSION)
        or type(operation) is not str
        or operation not in {"add", "replace", "remove"}
        or type(card_id) is not str
        or card_id not in _CARDS
    ):
        raise ProtectedPolicyError("unregistered card operation")
    slot = _CARDS[card_id]
    if version == MANAGED_GUIDANCE_VERSION and (
        slot.layer != Layer.PROJECT_GUIDANCE or operation not in {"add", "remove"}
    ):
        raise ProtectedPolicyError("unregistered managed guidance operation")
    return slot, operation, card_id


def asset_digest(text: str | None) -> str | None:
    return (
        hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None
    )


def patch_diff(relative: str, before: str | None, after: str | None) -> list[str]:
    return list(
        unified_diff(
            (before or "").splitlines(keepends=True),
            (after or "").splitlines(keepends=True),
            "/dev/null" if before is None else f"a/{relative}",
            "/dev/null" if after is None else f"b/{relative}",
        )
    )

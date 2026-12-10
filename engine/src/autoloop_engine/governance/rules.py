"""Project-bound directives and matching shared by planning and memory."""

import hashlib
import json
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..bots.storage import relative_path
from ..db.ledger import _json

Line = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)
]
Tokens = Annotated[tuple[Line, ...], Field(max_length=32)]
REPORT_KIND = "scope_broadcast"
AUTHORITY_SOURCE = "scope_governance"


class Checkpoint(BaseModel):
    """A read-only assertion supported by the existing verification runtime."""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    target: Line
    contains: Line

    @model_validator(mode="after")
    def canonical_target(self):
        relative_path(self.target)
        from ..planner.validator import Criterion, criterion_executable

        check = Criterion(
            id="scope-check",
            method="inspect",
            target=self.target,
            operator="contains",
            expected=self.contains,
        )
        if not criterion_executable(check):
            raise ValueError("checkpoint requires a concrete expected result")
        return self


class ScopeDirective(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid")
    kind: Literal["deprecate", "defer", "invariant"]
    project_id: Line
    approver_id: Line
    keywords: Tokens = ()
    scope_tags: Tokens = ()
    effective_reason: Line
    nonblocking_task_ids: Tokens = ()
    checkpoint: Checkpoint | None = None
    cleanup_title: Line | None = None

    @model_validator(mode="after")
    def validate_operation(self):
        for value in self.model_dump(mode="json").values():
            if isinstance(value, dict):
                values = value.values()
            elif isinstance(value, (tuple, list)):
                values = value
            else:
                values = (value,)
            if any(
                isinstance(item, str)
                and any(
                    not c.isprintable() and unicodedata.category(c) != "Zs"
                    for c in item
                )
                for item in values
            ):
                raise ValueError("scope text must be printable and single-line")
        if not self.keywords and not self.scope_tags:
            raise ValueError("a directive requires a keyword or scope tag")
        if any(
            len({normalized(value) for value in values}) != len(values)
            for values in (self.keywords, self.scope_tags)
        ):
            raise ValueError("scope selectors must be unique")
        if (self.kind == "defer") != bool(self.nonblocking_task_ids):
            raise ValueError(
                "defer requires the explicit IDs of nonblocking detail tasks"
            )
        if len(set(self.nonblocking_task_ids)) != len(self.nonblocking_task_ids):
            raise ValueError("nonblocking task IDs must be unique")
        if (self.kind == "invariant") != (self.checkpoint is not None):
            raise ValueError("invariant requires a read-only checkpoint")
        if self.cleanup_title and self.kind != "deprecate":
            raise ValueError("only deprecation can request a cleanup task")
        return self

    @property
    def directive_id(self) -> str:
        return "scope-" + digest(self.model_dump(mode="json"))

    @property
    def selector_id(self) -> str:
        return digest(
            [
                self.project_id,
                sorted(normalized(value) for value in self.keywords),
                sorted(normalized(value) for value in self.scope_tags),
            ]
        )

    def matches(self, text=(), tags=(), *, write_scope=()) -> bool:
        if any(
            normalized(keyword) in normalized(value)
            for keyword in self.keywords
            for value in text
        ):
            return True
        if self.kind == "deprecate" and write_scope:
            paths = tuple(map(normalized, write_scope))
            for keyword in self.keywords:
                # Slashes and file extensions delimit names; hyphens and underscores
                # can distinguish a different route, such as standard-api-v2.
                route = re.compile(
                    r"(?<![\w-])" + re.escape(normalized(keyword)) + r"(?![\w-])"
                )
                if any(route.search(path) for path in paths):
                    return True
        return any(
            normalized(value) == normalized(tag)
            or normalized(value).startswith(normalized(tag) + "/")
            for tag in self.scope_tags
            for value in (*tags, *write_scope)
        )

    def criterion(self) -> dict:
        checkpoint = self.checkpoint
        if checkpoint is None:
            raise ValueError("scope directive has no checkpoint")
        return {
            "id": "scope-" + digest([self.selector_id, checkpoint.model_dump()])[:24],
            "method": "inspect",
            "target": checkpoint.target,
            "argv": [],
            "operator": "contains",
            "expected": checkpoint.contains,
        }


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def digest(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def records(db, project_id: str) -> list[dict]:
    return [
        json.loads(row["report_json"])
        for row in db.execute(
            "SELECT report_json FROM audit_reports WHERE project_id = ? "
            "AND json_extract(report_json, '$.kind') = ? ORDER BY rowid",
            (project_id, REPORT_KIND),
        )
    ]


def effective(records_: list[dict]) -> tuple[ScopeDirective, ...]:
    return tuple(
        ScopeDirective.model_validate_json(_json(record["directive"]))
        for record in records_
    )


def matches_step(directive: ScopeDirective, step) -> bool:
    return directive.matches(
        (
            step.title,
            *step.actions,
            *acceptance_text(item.model_dump(mode="json") for item in step.acceptance),
        ),
        (step.key,),
        write_scope=step.write_scope,
    )


def acceptance_text(criteria) -> tuple[str, ...]:
    """Include positive assertions in matching without retiring absence checks."""
    text = []
    for item in criteria:
        if (
            not isinstance(item, dict)
            or item.get("expected") is False
            or (item.get("operator") == "exit_code" and item.get("expected") != 0)
        ):
            continue
        argv = item.get("argv")
        values = (item.get("id"), item.get("target"), item.get("expected"))
        text.extend(value for value in values if isinstance(value, str))
        if isinstance(argv, (list, tuple)):
            text.extend(value for value in argv if isinstance(value, str))
    return tuple(text)

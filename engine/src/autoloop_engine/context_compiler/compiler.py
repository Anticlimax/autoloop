"""Compile role input from a trusted inventory of repository-relative files."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from functools import cache
from types import MappingProxyType


class ContextRole(StrEnum):
    PRODUCT_SPEC = "product_spec"
    BACKEND_BUILDER = "backend_builder"
    UI_BUILDER = "ui_builder"
    ENG_VERIFIER = "eng_verifier"
    UX_REVIEWER = "ux_reviewer"


@dataclass(frozen=True, slots=True)
class ContextRules:
    """POSIX globs. A standalone ** matches zero or more path components."""

    allow_patterns: tuple[str, ...] = ()
    deny_patterns: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CompiledContextPacket:
    """Keep the audit manifest here. Pass only role_input to a role session."""

    role: ContextRole
    included_files: tuple[str, ...]
    excluded_files: tuple[str, ...]
    exclusion_reasons: Mapping[str, str]
    token_estimate: int
    role_input: Mapping[str, str | bytes]


_REQUIREMENTS = ("requirements/**", "docs/requirements/**", "requirements.md")
_REFERENCES = ("benchmark/**", "references/**")
_RENDERS = ("screenshots/**", "snapshots/**", "renders/**")
_PRODUCT = (
    _REQUIREMENTS
    + _REFERENCES
    + (
        "product/**",
        "docs/product/**",
        "specs/**",
        "docs/specs/**",
    )
)
_ENGINEERING = (
    "src/**",
    "apps/**",
    "packages/**",
    "backend/**",
    "tests/**",
    "contracts/**",
    "docs/engineering/**",
    "scripts/**",
    "migrations/**",
    "etl/**",
    "raw_import/**",
    "schema/**",
    "schemas/**",
    "**/*.sql",
    "pyproject.toml",
)
_PRIVATE = ("**/.git/**", "**/.env", "**/.env.*")
_DATA_INTERNALS = (
    "**/migrations/**",
    "**/etl/**",
    "**/raw_import/**",
    "**/schema/**",
    "**/schemas/**",
    "**/raw_schema/**",
    "**/debug_logs/**",
    "**/import_scripts/**",
    "**/export_scripts/**",
    "**/scripts/import_*",
    "**/scripts/export.py",
    "**/scripts/export_*",
    "**/*.sql",
    "**/*schema*.json",
    "**/*schema*.yaml",
    "**/*schema*.yml",
    "**/*debug*.log",
)
_SOURCE = (
    "**/src/**",
    "**/apps/**",
    "**/packages/**",
    "**/backend/**",
    "**/frontend/**",
    "**/ui/**",
    "**/lib/**",
    "**/scripts/**",
    "**/tests/**",
) + tuple(
    f"**/*.{suffix}"
    for suffix in (
        "py",
        "pyi",
        "js",
        "jsx",
        "mjs",
        "cjs",
        "ts",
        "tsx",
        "mts",
        "cts",
        "vue",
        "svelte",
        "css",
        "scss",
        "html",
        "sql",
        "sh",
        "rb",
        "php",
        "java",
        "kt",
        "go",
        "rs",
        "cs",
        "c",
        "cpp",
        "h",
        "swift",
    )
)

DEFAULT_RULES = MappingProxyType(
    {
        ContextRole.PRODUCT_SPEC: ContextRules(
            _PRODUCT + _RENDERS, _PRIVATE + _DATA_INTERNALS
        ),
        ContextRole.BACKEND_BUILDER: ContextRules(
            _REQUIREMENTS + _ENGINEERING, _PRIVATE
        ),
        ContextRole.UI_BUILDER: ContextRules(
            _PRODUCT
            + _RENDERS
            + (
                "contracts/**",
                "design/**",
                "frontend/**",
                "ui/**",
                "src/ui/**",
                "src/components/**",
                "src/pages/**",
                "src/**/*.tsx",
                "src/**/*.jsx",
                "src/**/*.css",
            ),
            _PRIVATE + _DATA_INTERNALS,
        ),
        ContextRole.ENG_VERIFIER: ContextRules(
            _PRODUCT + _ENGINEERING + ("**/*debug*.log", "verification/**"),
            _PRIVATE,
        ),
        ContextRole.UX_REVIEWER: ContextRules(
            _REQUIREMENTS + _REFERENCES + _RENDERS,
            _PRIVATE + _SOURCE + _DATA_INTERNALS,
        ),
    }
)


def _path_parts(path: str) -> tuple[str, ...] | None:
    parts = tuple(path.casefold().split("/"))
    if (
        any(part in ("", ".", "..") for part in parts)
        or ":" in path
        or "\\" in path
        or any(ord(char) < 32 or ord(char) == 127 for char in path)
    ):
        return None
    return parts


def _matches(path: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    @cache
    def match(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern):
            return path_index == len(path)
        segment = pattern[pattern_index]
        if segment == "**":
            return match(path_index, pattern_index + 1) or (
                path_index < len(path) and match(path_index + 1, pattern_index)
            )
        return (
            path_index < len(path)
            and fnmatchcase(path[path_index], segment)
            and match(path_index + 1, pattern_index + 1)
        )

    return match(0, 0)


def _prepare_patterns(
    patterns: tuple[str, ...],
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    result = []
    for pattern in sorted(set(patterns)):
        parts = _path_parts(pattern)
        if parts is None:
            raise ValueError(f"Invalid repository-relative pattern: {pattern!r}")
        result.append((pattern, parts))
    return tuple(result)


def compile_context(
    role: ContextRole | str,
    files: Mapping[str, str | bytes],
    *,
    project_rules: ContextRules = ContextRules(),
) -> CompiledContextPacket:
    """Select paths before reading values, using additive project rules.

    The caller owns inventory provenance. Keys are canonical POSIX paths and
    values are file contents. This function never opens paths or follows links.
    Matching ignores case. The token estimate uses four UTF-8 or raw bytes
    per token across admitted paths and contents, rounded up.
    """
    role = ContextRole(role)
    rules = DEFAULT_RULES[role]
    allow = _prepare_patterns(rules.allow_patterns + project_rules.allow_patterns)
    deny = _prepare_patterns(rules.deny_patterns + project_rules.deny_patterns)
    selected: dict[str, str | bytes] = {}
    exclusions: dict[str, str] = {}
    size = 0
    for path in sorted(files):
        parts = _path_parts(path)
        if parts is None:
            exclusions[path] = "invalid_path"
            continue
        denied_by = next((rule for rule, glob in deny if _matches(parts, glob)), None)
        if denied_by is not None:
            exclusions[path] = f"denied_by:{denied_by}"
            continue
        if not any(_matches(parts, glob) for _, glob in allow):
            exclusions[path] = "no_allow_match"
            continue

        content = files[path]
        selected[path] = content
        size += len(path.encode("utf-8"))
        size += len(content.encode("utf-8") if isinstance(content, str) else content)

    return CompiledContextPacket(
        role=role,
        included_files=tuple(selected),
        excluded_files=tuple(exclusions),
        exclusion_reasons=MappingProxyType(exclusions),
        token_estimate=(size + 3) // 4,
        role_input=MappingProxyType(selected),
    )

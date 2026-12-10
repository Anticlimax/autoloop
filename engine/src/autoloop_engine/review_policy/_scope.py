"""Literal, repository-relative write scopes shared by evidence and policy."""

from collections.abc import Iterable


def _relative_path(path: str) -> bool:
    parts = path.split("/")
    return "\x00" not in path and all(
        part and part.casefold() not in {".", "..", ".git"} for part in parts
    )


def out_of_scope(paths: Iterable[str], write_scope: Iterable[str]) -> tuple[str, ...]:
    """Use exact or directory-boundary matches, with the planner's literal scope syntax."""
    scopes = tuple(write_scope)
    if any(
        not _relative_path(scope)
        or any(char in "\\*?[]" or ord(char) < 32 for char in scope)
        for scope in scopes
    ):
        raise ValueError("write scope must contain canonical, literal repository paths")

    return tuple(
        sorted(
            {
                path
                for path in paths
                if not _relative_path(path)
                or not any(
                    path == scope or path.startswith(scope + "/") for scope in scopes
                )
            }
        )
    )

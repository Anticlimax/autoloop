"""Task-local notes shared by the workbench and execution context."""

import json

from ..sandbox.scanner import PlaintextSecretError


def safe_context(value):
    # Legacy task and execution records may predate the input scan. Keep the
    # surrounding context available while withholding the offending text.
    from ..daemon.api import scan_input

    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            try:
                scan_input({key: None})
            except PlaintextSecretError:
                continue
            clean[key] = safe_context(item)
        return clean
    if isinstance(value, list):
        return [safe_context(item) for item in value]
    try:
        scan_input(value)
    except (PlaintextSecretError, UnicodeError):
        return "【疑似凭据已隐藏】"
    return value


def note_view(row):
    return safe_context(
        {
            "id": row["id"],
            "author_type": row["author_type"],
            "kind": row["kind"],
            "content": row["content"],
            "proposed_patch": json.loads(row["proposed_patch_json"] or "null"),
            "patch_status": row["patch_status"],
            "pinned": bool(row["pinned"]),
            "model_used": row["model_used"],
            "created_at": row["created_at"],
        }
    )


def pinned_notes(db, task_id):
    rows = db.execute(
        """SELECT author_type, content FROM task_notes
           WHERE task_id=? AND pinned=1 ORDER BY rowid""",
        (task_id,),
    )
    return [safe_context(dict(row)) for row in rows]

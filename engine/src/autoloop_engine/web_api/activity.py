"""Keyset paging for the read-only console activity stream."""

import base64
import hmac
import re
import struct

EVENT_ROWS = """
    SELECT e.sequence, e.public_id, e.kind, e.occurred_at, e.priority, e.source,
           e.source_id, t.id AS task_id, t.title AS task_title,
           p.id AS project_id, p.slug AS project_slug, p.name AS project_name
    FROM activity_events e
    JOIN tasks t ON t.id = e.task_id
    JOIN projects p ON p.id = t.project_id
    WHERE json_extract(t.policy_override_json, '$.inbox.tracking_only') IS NOT 1
      AND e.source <> 'dispatch_wait'
      AND NOT (e.source='task' AND e.kind='completed'
               AND json_extract(t.policy_override_json,'$.workspace_release_managed') IS 1
               AND e.spec_version=t.spec_version)
"""

_POSITION = struct.Struct("!QQ")
_TOKEN_SIZE = 43
_TOKEN = re.compile(rf"[A-Za-z0-9_-]{{{_TOKEN_SIZE}}}\Z")


class CursorExpired(ValueError):
    """The client must open a fresh snapshot."""


def _encode(key, scope, direction, ceiling, sequence):
    data = _POSITION.pack(ceiling, sequence)
    context = f"activity-v1\0{scope or ''}\0{direction}\0".encode()
    signature = hmac.digest(key, context + data, "sha256")[:16]
    return base64.urlsafe_b64encode(data + signature).decode().rstrip("=")


def _decode(token, key, scope, direction):
    if not _TOKEN.fullmatch(token):
        raise CursorExpired
    data = base64.urlsafe_b64decode(token + "=")
    ceiling, sequence = _POSITION.unpack_from(data)
    expected = _encode(key, scope, direction, ceiling, sequence)
    if not hmac.compare_digest(token, expected):
        raise CursorExpired
    return ceiling, sequence


def read_page(db, *, scope, project_id, limit, before, after):
    watermark = db.execute(
        "SELECT coalesce(max(sequence), 0) FROM activity_events"
    ).fetchone()[0]
    key = db.execute("SELECT cursor_key FROM activity_stream").fetchone()[0]
    where = ["e.sequence <= ?"]
    params = [watermark]
    if project_id is not None:
        where.append("p.id = ?")
        params.append(project_id)
    ceiling = watermark
    if before is not None:
        ceiling, sequence = _decode(before, key, scope, "before")
        anchor = db.execute(
            "SELECT occurred_at FROM activity_events WHERE sequence = ?", (sequence,)
        ).fetchone()
        if ceiling > watermark or anchor is None:
            raise CursorExpired
        params[0] = ceiling
        where.append("(e.occurred_at, e.sequence) < (?, ?)")
        params.extend((anchor["occurred_at"], sequence))
    elif after is not None:
        _, sequence = _decode(after, key, scope, "after")
        if sequence > watermark:
            raise CursorExpired
        where.append("e.sequence > ?")
        params.append(sequence)

    order = "e.sequence" if after is not None else "e.occurred_at DESC, e.sequence DESC"
    rows = db.execute(
        EVENT_ROWS + " AND " + " AND ".join(where) + f" ORDER BY {order} LIMIT ?",
        (*params, limit + 1),
    ).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    next_before = next_after = None
    if after is None and more:
        next_before = _encode(key, scope, "before", ceiling, rows[-1]["sequence"])
    if before is None:
        position = rows[-1]["sequence"] if after is not None and more else watermark
        next_after = _encode(key, scope, "after", 0, position)
    return rows, {
        "has_more": more,
        "next_before": next_before,
        "next_after": next_after,
    }

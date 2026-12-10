"""Published dependency and active worktree protection for the T3 host."""

import json
from contextlib import closing
from pathlib import Path

from ...gc_support import _append_reason, _has_table, _open_readonly, _safe_resolve
from .t3_dependencies import read_reference

_ACTIVE_T3_RUN_STATUSES = ("queued", "preparing", "starting", "running", "waiting")
_INACTIVE_SESSION_STATUSES = ("stopped", "closed", "exited")
_INACTIVE_RUNTIME_STATUSES = ("stopped", "closed", "exited", "idle")


def state_databases(state, settings):
    default = state.parent / "t3-fork-live" / "userdata" / "statev2.sqlite"
    return tuple(Path(path) for path in settings.get("gc_t3_state_dbs", (default,))
                 if isinstance(path, (str, Path)))


def retained_dependencies(releases_root, entries):
    references = {}
    for entry in entries:
        reference = read_reference(entry)
        if reference is not None:
            _append_reason(references, releases_root / reference["commit"], entry.name)
    return {
        path: {"reason": "registered_t3_dependency", "detail": "正式 T3 发布包仍引用此依赖",
               "referenced_by": names}
        for path, names in references.items()
    }


def collect_worktree_references(
    t3_state_dbs, active_sessions, referenced_worktrees,
    done_threads, non_done_threads, cancelled_threads, cancelled_worktrees,
):
    for raw_db in t3_state_dbs:
        db_path = _safe_resolve(raw_db)
        if not db_path.is_file():
            continue
        with closing(_open_readonly(db_path)) as db:
            has_v2_threads = _has_table(db, "orchestration_v2_projection_threads")
            if has_v2_threads and _has_table(db, "orchestration_v2_projection_runs"):
                placeholders = ",".join("?" for _ in _ACTIVE_T3_RUN_STATUSES)
                for row in db.execute(
                    f"""
                    SELECT r.thread_id, r.status,
                           json_extract(t.payload_json, '$.worktreePath') AS wt
                    FROM orchestration_v2_projection_runs r
                    JOIN orchestration_v2_projection_threads t ON t.thread_id = r.thread_id
                    WHERE r.status IN ({placeholders})
                      AND json_valid(t.payload_json)
                      AND json_extract(t.payload_json, '$.worktreePath') IS NOT NULL
                    """,
                    _ACTIVE_T3_RUN_STATUSES,
                ):
                    _append_reason(
                        active_sessions,
                        _safe_resolve(row["wt"]),
                        f"T3 活跃运行（thread={row['thread_id'][:12]}, status={row['status']}）",
                    )

            if has_v2_threads and _has_table(db, "orchestration_v2_projection_provider_sessions"):
                placeholders = ",".join("?" for _ in _INACTIVE_SESSION_STATUSES)
                for row in db.execute(
                    f"""
                    SELECT s.thread_id, s.provider, s.status,
                           json_extract(t.payload_json, '$.worktreePath') AS wt
                    FROM orchestration_v2_projection_provider_sessions s
                    JOIN orchestration_v2_projection_threads t ON t.thread_id = s.thread_id
                    WHERE s.status NOT IN ({placeholders})
                      AND json_valid(t.payload_json)
                      AND json_extract(t.payload_json, '$.worktreePath') IS NOT NULL
                    """,
                    _INACTIVE_SESSION_STATUSES,
                ):
                    _append_reason(
                        active_sessions,
                        _safe_resolve(row["wt"]),
                        f"T3 活跃会话（provider={row['provider']}, status={row['status']}）",
                    )

            if _has_table(db, "provider_session_runtime"):
                placeholders = ",".join("?" for _ in _INACTIVE_RUNTIME_STATUSES)
                if has_v2_threads:
                    for row in db.execute(
                        f"""
                        SELECT s.thread_id, s.provider_name, s.status,
                               json_extract(t.payload_json, '$.worktreePath') AS wt
                        FROM provider_session_runtime s
                        JOIN orchestration_v2_projection_threads t ON t.thread_id = s.thread_id
                        WHERE s.status NOT IN ({placeholders})
                          AND json_valid(t.payload_json)
                          AND json_extract(t.payload_json, '$.worktreePath') IS NOT NULL
                        """,
                        _INACTIVE_RUNTIME_STATUSES,
                    ):
                        _append_reason(
                            active_sessions,
                            _safe_resolve(row["wt"]),
                            f"T3 运行时会话（provider={row['provider_name']}, status={row['status']}）",
                        )
                if _has_table(db, "projection_threads"):
                    for row in db.execute(
                        f"""
                        SELECT s.thread_id, s.provider_name, s.status, t.worktree_path AS wt
                        FROM provider_session_runtime s
                        JOIN projection_threads t ON t.thread_id = s.thread_id
                        WHERE s.status NOT IN ({placeholders})
                          AND t.worktree_path IS NOT NULL
                        """,
                        _INACTIVE_RUNTIME_STATUSES,
                    ):
                        _append_reason(
                            active_sessions,
                            _safe_resolve(row["wt"]),
                            f"T3 运行时会话（provider={row['provider_name']}, status={row['status']}）",
                        )

            if has_v2_threads:
                for row in db.execute(
                    """
                    SELECT thread_id, payload_json, deleted_at, archived_at
                    FROM orchestration_v2_projection_threads
                    WHERE json_valid(payload_json)
                      AND json_extract(payload_json, '$.worktreePath') IS NOT NULL
                    """
                ):
                    try:
                        payload = json.loads(row["payload_json"])
                    except ValueError:
                        continue
                    raw_wt = payload.get("worktreePath")
                    if not isinstance(raw_wt, str) or not raw_wt:
                        continue
                    wt = _safe_resolve(raw_wt)
                    tid = str(row["thread_id"])
                    lineage = payload.get("lineage")
                    root_tid = (
                        lineage.get("rootThreadId")
                        if isinstance(lineage, dict) and isinstance(lineage.get("rootThreadId"), str)
                        else tid
                    )
                    for thread in {tid, root_tid}:
                        if thread in cancelled_threads:
                            cancelled_worktrees.setdefault(wt, set()).update(cancelled_threads[thread])
                    if row["deleted_at"] or row["archived_at"]:
                        continue
                    if tid in non_done_threads or root_tid in non_done_threads:
                        task_info = non_done_threads.get(tid) or non_done_threads[root_tid]
                        _append_reason(
                            referenced_worktrees,
                            wt,
                            f"T3 会话对应未完成任务（{task_info}）",
                        )
                    elif tid not in done_threads and root_tid not in done_threads:
                        if payload.get("settledAt") is None:
                            _append_reason(
                                active_sessions,
                                wt,
                                f"T3 未完结会话占用（thread={tid[:12]}）",
                            )
                        elif not tid.startswith(("thread:deleg", "thread:subag")):
                            _append_reason(
                                referenced_worktrees,
                                wt,
                                f"T3 独立会话仍引用该工作树（thread={tid[:12]}）",
                            )

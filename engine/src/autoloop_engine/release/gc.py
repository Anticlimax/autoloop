"""Garbage collection for published releases and merged Git worktrees."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import plistlib
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Mapping, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

from ..merge.worktree import WorktreeManager, _git, _git_argv, _git_env
from .gc_support import (
    _append_reason,
    _has_table,
    _open_readonly,
    _safe_resolve,
    release_lock,
)
from .hosts import retention_host

_RELEASE_NAME_RE = re.compile(r"[0-9a-f]{7,64}")
_ACTIVE_TASK_WS_STATUSES = ("queued", "starting", "running", "waiting", "stopping", "checking")
_ACTIVE_RUN_DISPATCH_STATES = ("intent_written", "spawned", "running", "frozen_unreconciled")
_PS_PATH_PREFIXES = ("/Users/", "/private/", "/tmp/", "/var/")
_IGNORED_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}
_REBUILDABLE_CACHES = {"__pycache__", ".pytest_cache", ".ruff_cache", ".turbo"}
_IGNORED_CACHE_DIRS = _REBUILDABLE_CACHES | {"node_modules"}
WORKTREE_ARCHIVE_DIR = "autoloop-worktree-archive"
DEFAULT_ARCHIVE_TTL_DAYS = 14
_RECOVERY_MANIFEST = "恢复清单.json"
_ARCHIVE_REF_PREFIX = "refs/autoloop/worktree-archive"
_IN_USE_REASONS = {"active_pid", "active_session", "running_launch_agent"}


@dataclass(frozen=True)
class WorktreeReferences:
    active_sessions: dict[Path, tuple[str, ...]]
    referenced_worktrees: dict[Path, tuple[str, ...]]
    launch_agent_paths: dict[Path, tuple[str, ...]]
    protected_prefixes: tuple[Path, ...] = ()
    ledger_path: Path | None = None
    t3_state_dbs: tuple[Path, ...] = ()
    cancelled_worktrees: dict[Path, tuple[tuple[str, str], ...]] = field(default_factory=dict)


def _append_pid(mapping: dict[Path, set[int]], path: Path, pid: int) -> None:
    mapping.setdefault(path, set()).add(pid)


def _pids_under(target: Path, active: Mapping[Path, tuple[int, ...]]) -> tuple[int, ...]:
    # Compare cached components without constructing a relative path for every process entry.
    parts = _safe_resolve(target).parts
    pids = {
        pid
        for path, path_pids in active.items()
        if path.parts[:len(parts)] == parts
        for pid in path_pids
    }
    return tuple(sorted(pids))


def discover_active_processes(
    *, state_dirs: Sequence[Path | str] = ()
) -> dict[Path, tuple[int, ...]]:
    """Collect active OS PIDs and worker locks mapped to resolved filesystem paths."""
    found: dict[Path, set[int]] = {}
    self_pid = os.getpid()
    # lsof repeats the same executable and shared libraries for many processes.
    # Scope path resolution to this inventory so the apply-time scan is always fresh.
    resolve_process_path = cache(_safe_resolve)

    try:
        lsof = subprocess.run(
            ["lsof", "-nP", "-a", "-d", "cwd,txt", "-u", str(os.getuid()), "-Fpn"],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=15,
            check=False,
        )
        current_pid: int | None = None
        for line in lsof.stdout.splitlines():
            if line.startswith("p"):
                try:
                    current_pid = int(line[1:])
                except ValueError:
                    current_pid = None
            elif line.startswith("n/") and current_pid is not None and current_pid != self_pid:
                _append_pid(found, resolve_process_path(line[1:]), current_pid)
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        ps = subprocess.run(
            ["ps", "-axo", "pid=,command="],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=10,
            check=False,
        )
        for line in ps.stdout.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            pid_str, _, cmd = stripped.partition(" ")
            try:
                pid = int(pid_str)
            except ValueError:
                continue
            if pid == self_pid or not cmd:
                continue
            try:
                tokens = shlex.split(cmd)
            except ValueError:
                tokens = cmd.split()
            for token in tokens:
                candidates = [token]
                if "=" in token:
                    candidates.append(token.partition("=")[2])
                for candidate in candidates:
                    if candidate.startswith(_PS_PATH_PREFIXES) and "\0" not in candidate:
                        _append_pid(found, resolve_process_path(candidate), pid)
    except (OSError, subprocess.SubprocessError):
        pass

    for state_dir in state_dirs:
        state_root = _safe_resolve(state_dir)
        runs_dir = state_root / "runs"
        if not runs_dir.is_dir():
            continue
        try:
            entries = list(runs_dir.iterdir())
        except OSError:
            continue
        for run_dir in entries:
            owner_file = run_dir / "owner"
            request_file = run_dir / "request.json"
            if not owner_file.is_file() or not request_file.is_file():
                continue
            try:
                with owner_file.open("rb") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        data = json.loads(request_file.read_text(encoding="utf-8"))
                        label = data.get("launch", {}).get("worktree_label")
                        if isinstance(label, str) and label:
                            _append_pid(found, _safe_resolve(state_root / "worktrees" / label), 0)
                    else:
                        fcntl.flock(handle, fcntl.LOCK_UN)
            except (OSError, ValueError, KeyError, TypeError):
                continue

    return {path: tuple(sorted(pids)) for path, pids in found.items()}


def _extract_plist_paths(config: Mapping[str, object]) -> list[Path]:
    paths: list[Path] = []

    def add(value: object) -> None:
        if isinstance(value, str) and value.startswith("/") and "\0" not in value:
            paths.append(_safe_resolve(value))

    add(config.get("WorkingDirectory"))
    add(config.get("Program"))
    argv = config.get("ProgramArguments")
    if isinstance(argv, (list, tuple)):
        for item in argv:
            if not isinstance(item, str):
                continue
            add(item)
            if "=" in item:
                add(item.partition("=")[2])
    env = config.get("EnvironmentVariables")
    if isinstance(env, Mapping):
        for val in env.values():
            if isinstance(val, str):
                for part in val.split(os.pathsep):
                    add(part)
    return paths


def read_launch_agent_paths(
    plists: Sequence[Path | str],
    *,
    scan_sibling_autoloop_plists: bool = True,
) -> dict[Path, tuple[str, ...]]:
    """Read active directory/executable paths from LaunchAgent plists (fail-closed)."""
    if not plists:
        raise ValueError("at least one LaunchAgent plist is required")

    explicit: list[Path] = []
    seen_files: set[Path] = set()
    parsed: list[tuple[Path, dict]] = []

    for raw in plists:
        plist_path = Path(raw)
        if not plist_path.is_file():
            raise ValueError(f"LaunchAgent plist not found: {plist_path}")
        try:
            data = plistlib.loads(plist_path.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError) as exc:
            raise ValueError(f"invalid LaunchAgent plist: {plist_path}") from exc
        if not isinstance(data, dict):
            raise ValueError(f"LaunchAgent plist must decode to a mapping: {plist_path}")
        resolved = _safe_resolve(plist_path)
        explicit.append(resolved)
        seen_files.add(resolved)
        parsed.append((resolved, data))

    if scan_sibling_autoloop_plists:
        for parent in {p.parent for p in explicit}:
            if not parent.is_dir():
                continue
            for sibling in sorted(parent.glob("com.autoloop.*.plist")):
                resolved = _safe_resolve(sibling)
                if resolved in seen_files or not sibling.is_file():
                    continue
                seen_files.add(resolved)
                try:
                    data = plistlib.loads(sibling.read_bytes())
                except (OSError, plistlib.InvalidFileException, ValueError):
                    continue
                if isinstance(data, dict):
                    parsed.append((resolved, data))

    result: dict[Path, list[str]] = {}
    for plist_path, config in parsed:
        label = str(config.get("Label") or plist_path.name)
        for path in _extract_plist_paths(config):
            _append_reason(result, path, label)
    return {path: tuple(labels) for path, labels in result.items()}


def _match_launch_agents(
    target: Path, agent_paths: Mapping[Path, tuple[str, ...]]
) -> tuple[str, ...]:
    resolved = _safe_resolve(target)
    labels: list[str] = []
    for path, path_labels in agent_paths.items():
        if path == resolved or path.is_relative_to(resolved):
            for label in path_labels:
                if label not in labels:
                    labels.append(label)
    return tuple(labels)


def _commit_timestamp(repo: Path | None, ref: str) -> int:
    if repo is None or not _RELEASE_NAME_RE.fullmatch(ref):
        return 0
    try:
        res = _git(repo, "show", "-s", "--format=%ct", ref, check=False, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return 0
    if res.returncode == 0 and res.stdout.strip().isdigit():
        return int(res.stdout.strip())
    return 0


def gc_releases(
    releases_dir: Path | str,
    *,
    launch_agents: Sequence[Path | str],
    keep: int = 3,
    dry_run: bool = True,
    repo: Path | str | None = None,
    pinned_releases: Sequence[Path | str] = (),
    active_processes: Mapping[Path, tuple[int, ...]] | None = None,
    scan_sibling_plists: bool = True,
) -> dict:
    """Prune expired release directories while keeping running + recent rollback versions."""
    releases_root = Path(releases_dir).resolve(strict=True)
    with (nullcontext() if dry_run else release_lock(releases_root)):
        return _gc_releases(releases_root, launch_agents, keep, dry_run, repo,
                            pinned_releases, active_processes, scan_sibling_plists)


def _gc_releases(releases_root, launch_agents, keep, dry_run, repo, pinned_releases,
                 active_processes, scan_sibling_plists):
    if type(keep) is not int or keep < 1:
        raise ValueError("keep must be at least 1")
    if not releases_root.is_dir():
        raise ValueError(f"releases_dir is not a directory: {releases_root}")

    agent_paths = read_launch_agent_paths(
        launch_agents, scan_sibling_autoloop_plists=scan_sibling_plists
    )
    procs = discover_active_processes() if active_processes is None else active_processes
    repo_path = _safe_resolve(repo) if repo is not None else None
    pinned_set = {_safe_resolve(p) for p in pinned_releases}

    retained: list[dict] = []
    valid_entries: list[tuple[tuple[float, int, float, str], Path, Path]] = []

    for entry in sorted(releases_root.iterdir(), key=lambda p: p.name):
        if (
            entry.is_symlink()
            or not entry.is_dir()
            or entry.name.startswith(".")
            or not _RELEASE_NAME_RE.fullmatch(entry.name)
        ):
            retained.append(
                {
                    "path": str(entry),
                    "name": entry.name,
                    "action": "retain",
                    "reason": "unrecognized_entry",
                    "detail": "非标准发布目录或符号链接，安全跳过",
                }
            )
            continue

        resolved = _safe_resolve(entry)
        dir_mtime = entry.stat().st_mtime
        marker = entry / "AUTOOLOOP_RELEASE"
        if marker.is_file() and not marker.is_symlink():
            pub_mtime = marker.stat().st_mtime
            try:
                marker_ref = marker.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                marker_ref = ""
            commit_ref = marker_ref or entry.name
        else:
            pub_mtime = dir_mtime
            commit_ref = entry.name
        commit_ts = _commit_timestamp(repo_path, commit_ref)
        sort_key = (pub_mtime, commit_ts, dir_mtime, entry.name)
        valid_entries.append((sort_key, entry, resolved))

    valid_entries.sort(key=lambda item: item[0], reverse=True)

    running_map: dict[Path, tuple[str, ...]] = {}
    for _, _, resolved in valid_entries:
        labels = _match_launch_agents(resolved, agent_paths)
        if labels:
            running_map[resolved] = labels

    if not running_map:
        raise ValueError(
            f"no running release inside {releases_root} resolved from LaunchAgent plist(s)"
        )

    dependency_refs = retention_host.retained_dependencies(
        releases_root, [entry for _, entry, _ in valid_entries],
    )

    must_keep: list[tuple[Path, Path, dict]] = []
    remaining: list[tuple[Path, Path, dict]] = []
    dependency_only = 0
    for sort_key, entry, resolved in valid_entries:
        labels = running_map.get(resolved, ())
        pids = _pids_under(resolved, procs)
        is_pinned = resolved in pinned_set
        record_meta = {
            "path": str(entry),
            "name": entry.name,
            "pub_mtime": sort_key[0],
            "commit_ts": sort_key[1],
        }
        if labels:
            must_keep.append(
                (
                    entry,
                    resolved,
                    {
                        **record_meta,
                        "action": "retain",
                        "reason": "running_launch_agent",
                        "detail": f"LaunchAgent 正在运行（{', '.join(labels)}）",
                        "launch_agents": list(labels),
                        **({"pids": list(pids)} if pids else {}),
                    },
                )
            )
        elif pids:
            must_keep.append(
                (
                    entry,
                    resolved,
                    {
                        **record_meta,
                        "action": "retain",
                        "reason": "active_pid",
                        "detail": f"存在活跃进程占用（PID {', '.join(map(str, pids))}）",
                        "pids": list(pids),
                    },
                )
            )
        elif is_pinned:
            must_keep.append(
                (
                    entry,
                    resolved,
                    {
                        **record_meta,
                        "action": "retain",
                        "reason": "pinned_release",
                        "detail": "本次发布新生成或显式锁定的候选版本",
                    },
                )
            )
        elif resolved in dependency_refs:
            dependency_only += 1
            must_keep.append((entry, resolved, {
                **record_meta, "action": "retain", **dependency_refs[resolved],
            }))
        else:
            remaining.append((entry, resolved, record_meta))

    for _, _, item in must_keep:
        retained.append(item)

    rollback_slots = max(0, keep - len(must_keep) + dependency_only)
    candidates: list[dict] = []
    removed: list[dict] = []

    for index, (entry, resolved, record_meta) in enumerate(remaining, start=1):
        if index <= rollback_slots:
            retained.append(
                {
                    **record_meta,
                    "action": "retain",
                    "reason": "recent_rollback",
                    "detail": f"最近第 {index} 个历史回滚版本（保留上限 {keep}）",
                }
            )
            continue

        item_base = {
            **record_meta,
            "reason": "expired_release",
            "detail": f"超出保留上限（{keep} 个）的历史发布包",
        }
        if dry_run:
            candidates.append({**item_base, "action": "would_remove"})
            continue

        # Re-verify LaunchAgent and active OS processes right before deletion (TOCTOU guard).
        fresh_agents = read_launch_agent_paths(
            launch_agents, scan_sibling_autoloop_plists=scan_sibling_plists
        )
        fresh_labels = _match_launch_agents(resolved, fresh_agents)
        if fresh_labels:
            retained.append(
                {
                    **record_meta,
                    "action": "retain",
                    "reason": "running_launch_agent",
                    "detail": f"LaunchAgent 正在运行（{', '.join(fresh_labels)}）",
                    "launch_agents": list(fresh_labels),
                }
            )
            continue
        fresh_procs = discover_active_processes()
        fresh_pids = _pids_under(resolved, fresh_procs)
        if fresh_pids:
            retained.append(
                {
                    **record_meta,
                    "action": "retain",
                    "reason": "active_pid",
                    "detail": f"存在活跃进程占用（PID {', '.join(map(str, fresh_pids))}）",
                    "pids": list(fresh_pids),
                }
            )
            continue
        if resolved in pinned_set:
            retained.append(
                {
                    **record_meta,
                    "action": "retain",
                    "reason": "pinned_release",
                    "detail": "本次发布新生成或显式锁定的候选版本",
                }
            )
            continue

        shutil.rmtree(entry)
        removed.append({**item_base, "action": "removed"})

    return {
        "releases_dir": str(releases_root),
        "dry_run": dry_run,
        "keep": keep,
        "running_releases": [str(entry) for entry, resolved, item in must_keep if item["reason"] == "running_launch_agent"],
        "total_count": len(retained) + len(candidates) + len(removed),
        "retained_count": len(retained),
        "candidate_count": len(candidates),
        "removed_count": len(removed),
        "retained": retained,
        "candidates": candidates,
        "removed": removed,
    }


def _pending_merge_dirs(db: sqlite3.Connection, merge_root: Path) -> tuple[Path, ...]:
    if not _has_table(db, "evidences"):
        return ()
    directories = []
    for row in db.execute(
        """
        SELECT id FROM evidences
        WHERE kind = 'refinery'
          AND CASE WHEN json_valid(summary) THEN json_extract(summary, '$.status') END = 'pending'
        """
    ):
        attempt = merge_root / row["id"]
        if attempt.parent == merge_root and attempt.name not in ("", ".."):
            directories.append(attempt)
    return tuple(directories)


def discover_worktree_references(
    *,
    ledger_path: Path | str | None = None,
    t3_state_dbs: Sequence[Path | str] = (),
    launch_agent_paths: Mapping[Path, tuple[str, ...]] | None = None,
) -> WorktreeReferences:
    """Find active and referenced worktrees from the ledger and local host."""
    active_sessions: dict[Path, list[str]] = {}
    referenced_worktrees: dict[Path, list[str]] = {}
    protected_prefixes = ()
    ledger_file = None
    done_threads: set[str] = set()
    non_done_threads: dict[str, str] = {}
    cancelled_threads: dict[str, set[tuple[str, str]]] = {}
    cancelled_worktrees: dict[Path, set[tuple[str, str]]] = {}

    if ledger_path is not None:
        candidate = _safe_resolve(ledger_path)
        if candidate.is_file():
            ledger_file = candidate
            with closing(_open_readonly(ledger_file)) as db:
                protected_prefixes = _pending_merge_dirs(db, _safe_resolve(ledger_file.parent / "merge"))
                if _has_table(db, "tasks"):
                    for row in db.execute(
                        "SELECT id, project_id, state, policy_override_json FROM tasks"
                    ):
                        try:
                            policy = json.loads(row["policy_override_json"] or "{}")
                        except ValueError:
                            policy = {}
                        if not isinstance(policy, dict):
                            policy = {}
                        task_label = str(policy.get("task_number") or row["id"][:12])
                        ws = policy.get("workspace_run")
                        if not isinstance(ws, dict):
                            ws = {}
                        owner = (row["project_id"], task_label)
                        terminal = row["state"] in ("Done", "Cancelled")
                        history = policy.get("execution_history")
                        executions = [ws, *(history if isinstance(history, list) else [])]
                        for index, execution in enumerate(executions):
                            if not isinstance(execution, dict):
                                continue
                            tid = execution.get("thread")
                            if isinstance(tid, str) and tid:
                                if terminal:
                                    done_threads.add(tid)
                                else:
                                    non_done_threads[tid] = f"{task_label} ({row['state']})"
                                if row["state"] == "Cancelled":
                                    cancelled_threads.setdefault(tid, set()).add(owner)
                            ws_status = execution.get("status")
                            for key in ("worktree", "check_worktree", "resume_worktree"):
                                raw_wt = execution.get(key)
                                if not isinstance(raw_wt, str) or not Path(raw_wt).is_absolute():
                                    continue
                                wt = _safe_resolve(raw_wt)
                                if row["state"] == "Cancelled":
                                    cancelled_worktrees.setdefault(wt, set()).add(owner)
                                if index == 0 and ws_status in _ACTIVE_TASK_WS_STATUSES:
                                    _append_reason(
                                        active_sessions, wt,
                                        f"AutoLoop 活跃运行（{task_label}, status={ws_status}）",
                                    )
                                elif not terminal:
                                    _append_reason(
                                        referenced_worktrees, wt,
                                        f"仍被未完成任务引用（{task_label}, state={row['state']}）",
                                    )
                                elif (row["state"] == "Done" and policy.get("deliverable") == "file"
                                      and key == "worktree"
                                      and not _has_saved_artifacts(ledger_file.parent, execution)):
                                    _append_reason(
                                        referenced_worktrees, wt,
                                        f"文件交付任务的持久化产物目录（{task_label}）",
                                    )

                if _has_table(db, "runs") and _has_table(db, "tasks"):
                    for row in db.execute(
                        """
                        SELECT r.id, r.dispatch_state, r.worktree_path,
                               t.id AS task_id, t.project_id, t.state AS task_state, t.policy_override_json
                        FROM runs r JOIN tasks t ON t.id = r.task_id
                        WHERE r.worktree_path IS NOT NULL
                        """
                    ):
                        wt = _safe_resolve(row["worktree_path"])
                        try:
                            policy = json.loads(row["policy_override_json"] or "{}")
                        except ValueError:
                            policy = {}
                        task_label = str(
                            policy.get("task_number")
                            if isinstance(policy, dict) and policy.get("task_number")
                            else row["task_id"][:12]
                        )
                        if row["dispatch_state"] in _ACTIVE_RUN_DISPATCH_STATES:
                            _append_reason(
                                active_sessions,
                                wt,
                                f"AutoLoop 活跃运行（{task_label}, run={row['id'][:12]}, dispatch={row['dispatch_state']}）",
                            )
                        elif row["task_state"] == "Cancelled":
                            cancelled_worktrees.setdefault(wt, set()).add((row["project_id"], task_label))
                        elif row["task_state"] != "Done":
                            _append_reason(
                                referenced_worktrees,
                                wt,
                                f"仍被未完成任务运行引用（{task_label}, state={row['task_state']}）",
                            )

    retention_host.collect_worktree_references(
        t3_state_dbs, active_sessions, referenced_worktrees,
        done_threads, non_done_threads, cancelled_threads, cancelled_worktrees,
    )

    return WorktreeReferences(
        active_sessions={k: tuple(v) for k, v in active_sessions.items()},
        referenced_worktrees={k: tuple(v) for k, v in referenced_worktrees.items()},
        launch_agent_paths=dict(launch_agent_paths or {}),
        protected_prefixes=protected_prefixes,
        ledger_path=ledger_file,
        t3_state_dbs=tuple(_safe_resolve(path) for path in t3_state_dbs),
        cancelled_worktrees={path: tuple(sorted(owners)) for path, owners in cancelled_worktrees.items()},
    )


def _has_saved_artifacts(state: Path, run: dict) -> bool:
    directory = run.get("artifact_dir")
    files = run.get("artifacts")
    if not isinstance(directory, str) or not isinstance(files, list) or not files:
        return False
    root = Path(directory)
    return (
        root.parent == state / "artifacts" and not root.is_symlink() and root.is_dir()
        and all(isinstance(file, str) and (root / file).exists()
                and _safe_resolve(root / file).is_relative_to(root) for file in files)
    )


def _branch_tips(repo: Path, refs: Sequence[str]) -> list[str]:
    tips: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        res = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}", check=False, timeout=15)
        if res.returncode == 0:
            tip = res.stdout.strip()
            if tip and tip not in seen:
                seen.add(tip)
                tips.append(tip)
    return tips


def _worktree_dirty_detail(worktree: Path) -> str | None:
    try:
        if any(item.name not in _IGNORED_ENV_EXAMPLES for item in worktree.glob(".env*")):
            return "工作树包含本地 .env 文件，禁止自动删除"
        git = ("--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.fileMode=true")
        index = _git(worktree, "ls-files", "-v", "--stage", "-z", timeout=15).stdout
        if any(
            row.startswith(("S ", "H 160000 ", "S 160000 ")) or row[:1].islower()
            for row in index.split("\0")
        ):
            return "工作树存在无法完整检查的索引或子模块"
        status = _git(
            worktree, *git, "status", "--porcelain", "-z", "--no-renames",
            "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none",
            timeout=15,
        )
        if status.stderr:
            return "无法确认工作树状态，安全保留"
        ignored_dirs = []
        for row in status.stdout.split("\0"):
            if not row:
                continue
            if not row.startswith(("?? ", "!! ")):
                return "工作树存在未提交变更"
            relative = Path(row[3:].rstrip("/"))
            if relative.name.startswith(".env") and relative.name not in _IGNORED_ENV_EXAMPLES:
                return "工作树包含本地 .env 文件，禁止自动删除"
            allowed = _IGNORED_CACHE_DIRS if row.startswith("!! ") else _REBUILDABLE_CACHES
            if not any(part.name in allowed and (worktree / part).is_dir()
                       and not (worktree / part).is_symlink() for part in (relative, *relative.parents)):
                return "工作树存在未提交变更、未跟踪文件或非白名单忽略文件"
            if row.endswith("/"):
                ignored_dirs.append(worktree / relative)

        # Git collapses ignored directories in this mode. Check for local
        # environment files there without asking Git to report every cache file.
        deadline = time.monotonic() + 5

        def walk_error(error):
            raise error

        for root in ignored_dirs:
            for _, directories, files in os.walk(root, onerror=walk_error):
                if time.monotonic() >= deadline:
                    return "缓存目录检查超时，安全保留"
                if any(name.startswith(".env") and name not in _IGNORED_ENV_EXAMPLES
                       for name in (*directories, *files)):
                    return "工作树包含本地 .env 文件，禁止自动删除"
    except (OSError, subprocess.SubprocessError):
        return "无法确认工作树状态，安全保留"
    return None


def _is_integrated(manager: WorktreeManager, head: str, tips: Sequence[str]) -> bool:
    if any(manager.is_ancestor(head, tip) for tip in tips):
        return True
    for tip in tips:
        base = _git(manager.repo, "merge-base", head, tip, check=False, timeout=10)
        if base.returncode:
            continue
        common = base.stdout.strip()
        paths = _git(manager.repo, "diff", "--no-renames", "--name-only", "-z",
                     common, head, timeout=10).stdout.rstrip("\0").split("\0")
        # Compare exact tracked contents and modes on every changed path. Unrelated
        # target changes are fine, but a partial or whitespace-only match is not.
        if paths == [""]:
            return True
        git = ("--literal-pathspecs",)

        def matches(revision: str) -> bool:
            return _git(manager.repo, *git, "diff", "--quiet", "--no-ext-diff",
                        "--ignore-submodules=none", head, revision, "--", *paths,
                        check=False, timeout=10).returncode == 0

        if matches(tip):
            return True
        # A squash or cherry-pick may have been followed by changes to the same file.
        history = _git(manager.repo, *git, "rev-list", "--first-parent", "--max-count=32",
                       f"{common}..{tip}", "--", *paths, timeout=10).stdout.splitlines()
        if any(revision != tip and matches(revision) for revision in history):
            return True
    return False


def _evacuate_worktree(manager: WorktreeManager, path: Path) -> Path:
    """Move out on the same volume and drop registration while holding the repo lock."""
    if path.is_symlink() or (path / ".git").is_symlink() or not (path / ".git").is_file():
        raise ValueError("工作树缺少有效的独立 Git 登记")
    quarantine = Path(mkdtemp(prefix=".autoloop-gc-", dir=path.parent))
    displaced = quarantine / path.name
    try:
        path.rename(displaced)
    except OSError:
        quarantine.rmdir()
        raise
    prune_error = None
    try:
        _git(manager.repo, "worktree", "prune", "--expire=now", timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        prune_error = exc
    try:
        registered = any(entry.get("worktree") == str(path) for entry in manager._worktrees())
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"无法确认 Git 工作树登记，原目录已移至 {displaced}") from exc
    if registered:
        if path.exists() or path.is_symlink():
            raise ValueError(f"原路径已被占用，移出的工作树保存在 {displaced}")
        displaced.rename(path)
        quarantine.rmdir()
        if prune_error:
            raise prune_error
        raise ValueError("Git 未能清除工作树登记，已恢复原目录")
    return quarantine


def _prune_is_safe(entries, refs, protected_refs, protected_paths, procs) -> bool:
    # Git prunes all stale registrations in one command. Keep registrations
    # for referenced, protected or currently inaccessible worktrees intact.
    for entry in entries:
        if "prunable" not in entry or "locked" in entry:
            continue
        raw = Path(entry["worktree"])
        path = _safe_resolve(raw)
        if (raw.exists() or raw.is_symlink() or entry.get("branch") in protected_refs
                or path in protected_paths or "/.orca/bots/" in f"{path}/"
                or path in refs.active_sessions or path in refs.referenced_worktrees
                or any(path.is_relative_to(prefix) for prefix in refs.protected_prefixes)
                or _match_launch_agents(path, refs.launch_agent_paths) or _pids_under(path, procs)):
            return False
    return True


def _archive_location(manager: WorktreeManager, path: Path) -> Path:
    """Identify the registration by its back-pointer, even when .git is damaged."""
    marker = path / ".git"
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise ValueError("工作树的 .git 类型不安全")
    registrations = manager.common_dir / "worktrees"
    if registrations.is_symlink():
        raise ValueError("工作树登记目录经过符号链接")
    matches = []
    for admin in registrations.iterdir():
        back_pointer = admin / "gitdir"
        if admin.is_symlink() or back_pointer.is_symlink() or not back_pointer.is_file():
            continue
        target = Path(os.fsdecode(back_pointer.read_bytes().rstrip(b"\r\n")))
        if _safe_resolve(admin / target) == marker:
            matches.append(admin)
    if len(matches) != 1:
        raise ValueError("无法唯一确认 Git 工作树登记")
    if marker.is_file():
        pointer = marker.read_bytes().strip()
        if pointer.startswith(b"gitdir: "):
            target = path / os.fsdecode(pointer.removeprefix(b"gitdir: "))
            if target.exists() and target.resolve() != matches[0]:
                raise ValueError("工作树指向另一处 Git 登记")
    common_pointer = matches[0] / "commondir"
    if (common_pointer.is_symlink() or
            _safe_resolve(matches[0] / os.fsdecode(common_pointer.read_bytes().rstrip(b"\r\n")))
            != manager.common_dir):
        raise ValueError("Git 工作树登记属于另一仓库")
    return matches[0]


def _archive_git(manager, files, admin, *args, input_text=None, stdout=subprocess.PIPE):
    result = subprocess.run(
        _git_argv(files, f"--git-dir={admin}", f"--work-tree={files}",
                  "-c", "core.fsmonitor=false", "-c", "core.fileMode=true", *args),
        env={**_git_env(), "GIT_COMMON_DIR": str(manager.common_dir),
             "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1"},
        input=input_text, stdout=stdout, stderr=subprocess.PIPE,
        encoding="utf-8", errors="surrogateescape", timeout=120, check=True,
    )
    if result.stderr:
        raise ValueError("Git 报告警告，无法确认归档完整")
    return result.stdout


def _archive_status(manager, files, admin):
    return _archive_git(
        manager, files, admin, "status", "--porcelain", "-z", "--no-renames",
        "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none",
    )


def _walk_error(error):
    raise error


def _file_versions(root):
    """Detect writes during the copy, including edits that leave porcelain unchanged."""
    device = root.stat(follow_symlinks=False).st_dev
    versions = {}
    for directory, directories, files in os.walk(root, onerror=_walk_error):
        for name in (*directories, *files):
            path = Path(directory) / name
            info = path.lstat()
            if info.st_dev != device:
                raise ValueError("工作树或 Git 登记中存在挂载点")
            versions[path.relative_to(root)] = (
                info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns,
            )
    return versions


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_archive(root):
    for directory, _, files in os.walk(root, topdown=False, onerror=_walk_error):
        for name in files:
            file = Path(directory) / name
            if not file.is_symlink():
                with file.open("rb") as handle:
                    os.fsync(handle.fileno())
        _sync_directory(directory)


def _pack_staged_objects(manager, files, admin, head):
    # A copied index may reference staged blobs that no Git ref can keep alive.
    head_objects = {
        row.split("\t", 1)[0].split()[2]
        for row in _archive_git(manager, files, admin, "ls-tree", "-r", "-z", head).split("\0")
        if row
    }
    staged_objects = set()
    for row in _archive_git(manager, files, admin, "ls-files", "--stage", "-z").split("\0"):
        if row:
            mode, oid, _ = row.split("\t", 1)[0].split()
            if mode != "160000" and oid not in head_objects:
                staged_objects.add(oid)
    if staged_objects:
        with (admin / "staged-objects.pack").open("xb") as pack:
            _archive_git(manager, files, admin, "pack-objects", "--stdout",
                         input_text="".join(f"{oid}\n" for oid in sorted(staged_objects)), stdout=pack)


def _archive_worktree(manager, path, entry, owners, eligible):
    admin = _archive_location(manager, path)
    head = _archive_git(manager, path, admin, "rev-parse", "--verify", "HEAD^{commit}").strip()
    manager.resolve_commit(head)
    if entry.get("HEAD") and head != entry["HEAD"]:
        raise ValueError("归档前工作树提交已变化")
    before = _archive_status(manager, path, admin)
    source = path.stat(follow_symlinks=False)
    files_before, admin_before = _file_versions(path), _file_versions(admin)
    if any(file.name.endswith(".lock") for file in admin_before):
        raise ValueError("Git 工作树正在修改登记")
    created = datetime.now(UTC)
    day = created.date().isoformat()
    archive_id = uuid4().hex
    ref = f"{_ARCHIVE_REF_PREFIX}/{day}/{archive_id}"
    archive_root = manager.common_dir / WORKTREE_ARCHIVE_DIR
    day_dir = archive_root / day
    for directory in (archive_root, day_dir):
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_mode & 0o077:
            raise ValueError("归档目录必须是私有目录")
    archive = day_dir / archive_id
    stage = Path(mkdtemp(prefix=".copy-", dir=day_dir))
    quarantine = None
    published = False
    pinned = False
    withdrawn = False
    try:
        snapshot = stage / "archive"
        snapshot.mkdir(mode=0o700)
        files, saved_admin = snapshot / "files", snapshot / "git-admin"
        shutil.copytree(path, files, symlinks=True)
        shutil.copytree(admin, saved_admin, symlinks=True)
        # Git resolves branch refs differently outside a registered worktree. Verify
        # against the pinned commit while keeping the original HEAD in the backup.
        saved_head = saved_admin / "HEAD"
        if saved_head.is_symlink() or not saved_head.is_file():
            raise ValueError("Git 工作树 HEAD 类型不安全")
        original_head = saved_head.read_bytes()
        saved_head.write_text(f"{head}\n", encoding="ascii")
        if _archive_status(manager, files, saved_admin) != before:
            raise ValueError("复制后的 Git 状态与原工作树不一致")
        _pack_staged_objects(manager, files, saved_admin, head)
        saved_head.write_bytes(original_head)
        manifest = {
            "version": 1, "id": archive_id, "created_at": created.isoformat(),
            "project_id": owners[0][0], "tasks": [label for _, label in owners],
            "source_path": str(path), "head": head, "branch": entry.get("branch"),
            "archive_ref": ref, "git_status": before.split("\0")[:-1],
            "original_git_dir": str(admin), "git_common_dir": str(manager.common_dir),
        }
        (snapshot / _RECOVERY_MANIFEST).write_text(
            json.dumps(manifest, ensure_ascii=True, indent=2) + "\n", encoding="utf-8",
        )
        _sync_archive(snapshot)
        _sync_directory(manager.common_dir)
        _sync_directory(archive_root)
        quarantine = Path(mkdtemp(prefix=".autoloop-gc-", dir=path.parent))
        displaced = quarantine / path.name
        if not eligible() or _archive_location(manager, path) != admin:
            raise ValueError("归档前复检发现工作树登记或任务占用已变化")
        if (_archive_status(manager, path, admin) != before or
                _archive_git(manager, path, admin, "rev-parse", "--verify", "HEAD").strip() != head):
            raise ValueError("归档期间 Git 状态或提交已变化")
        _git(manager.repo, "-c", "core.fsync=reference", "update-ref", "--no-deref",
             ref, head, "0" * len(head))
        pinned = True
        snapshot.rename(archive)
        published = True
        registration = stage / "registration"
        try:
            _sync_directory(day_dir)
            path.rename(displaced)
            if (displaced.is_symlink() or not os.path.samestat(source, displaced.stat()) or
                    _file_versions(displaced) != files_before or _file_versions(admin) != admin_before or
                    _archive_git(manager, displaced, admin, "rev-parse", "--verify", "HEAD").strip() != head):
                raise ValueError("归档期间工作树文件或 Git 登记已变化")
            # Withdraw just this admin directory, leaving unrelated stale entries alone.
            admin.rename(registration)
            if any(tree.get("worktree") == str(path) for tree in manager._worktrees()):
                raise ValueError("Git 未确认撤销工作树登记")
            withdrawn = True
        finally:
            if not withdrawn:
                if registration.exists():
                    if admin.exists() or admin.is_symlink():
                        raise ValueError(f"Git 登记路径已被占用，原登记保存在 {registration}")
                    registration.rename(admin)
                if displaced.exists() or displaced.is_symlink():
                    if path.exists() or path.is_symlink():
                        raise ValueError(f"原路径已被占用，移出的工作树保存在 {displaced}")
                    displaced.rename(path)
                if path.is_dir() and admin.is_dir():
                    archive.rename(snapshot)
                    published = False
    finally:
        if pinned and not published:
            _git(manager.repo, "update-ref", "--no-deref", "-d", ref, head, check=False)
        # Leave both originals available if rollback could not restore them.
        if not withdrawn and not (stage / "registration").exists():
            shutil.rmtree(stage, ignore_errors=True)
        if quarantine is not None and not any(quarantine.iterdir()):
            quarantine.rmdir()
    return _archive_summary(archive, manifest, None), (quarantine, stage)


def _archive_summary(archive, manifest, expires):
    return {
        **{key: manifest[key] for key in ("id", "created_at", "tasks", "source_path", "head",
                                         "branch", "archive_ref")},
        "manifest_path": str(archive / _RECOVERY_MANIFEST),
        **({"expires_at": expires.isoformat()} if expires is not None else {}),
    }


def _worktree_archives(manager, project_id, ttl_days, dry_run):
    root = manager.common_dir / WORKTREE_ARCHIVE_DIR
    now = datetime.now(UTC)
    retained, candidates, expired, errors = [], [], [], []
    if root.is_symlink() or not root.is_dir():
        return retained, candidates, expired, errors
    for day in sorted(root.iterdir(), reverse=True):
        if day.is_symlink() or not day.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day.name):
            continue
        for archive in sorted(day.iterdir()):
            archive_id = archive.name.removeprefix(".expired-")
            if not re.fullmatch(r"[0-9a-f]{32}", archive_id) or archive.is_symlink() or not archive.is_dir():
                continue
            manifest_path = archive / _RECOVERY_MANIFEST
            if manifest_path.is_symlink() or not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if (manifest["version"] != 1 or manifest["id"] != archive_id or
                        (project_id is not None and manifest["project_id"] != project_id) or
                        manifest["archive_ref"] != f"{_ARCHIVE_REF_PREFIX}/{day.name}/{archive_id}" or
                        not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", manifest["head"])):
                    continue
                created = datetime.fromisoformat(manifest["created_at"])
                if created.utcoffset() != timedelta(0) or created.date().isoformat() != day.name:
                    continue
                expires = created + timedelta(days=ttl_days)
                summary = _archive_summary(archive, manifest, expires)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            expiring = archive.name.startswith(".expired-") or now >= expires
            if not expiring or dry_run:
                retained.append(summary)
                if expiring:
                    candidates.append(summary)
                continue
            tombstone = day / f".expired-{archive_id}"
            try:
                ref, head = manifest["archive_ref"], manifest["head"]
                current = _git(manager.repo, "rev-parse", "--verify", ref, check=False).stdout.strip()
                if current and current != head:
                    raise ValueError("归档 Git 引用已变化")
                if archive != tombstone:
                    archive.rename(tombstone)
                # Keep the manifest until cleanup is complete so retries retain the ref identity.
                for name in ("files", "git-admin"):
                    payload = tombstone / name
                    if payload.exists() or payload.is_symlink():
                        shutil.rmtree(payload)
                if current:
                    _git(manager.repo, "update-ref", "--no-deref", "-d", ref, head)
                shutil.rmtree(tombstone)
                expired.append(summary)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append({**summary, "detail": str(exc)})
                retained.append(summary)
    return retained, candidates, expired, errors


def gc_worktrees(
    repo: Path | str,
    *,
    default_branch: str = "main",
    integration_branch: str = "autoloop/integration",
    dry_run: bool = True,
    references: WorktreeReferences | None = None,
    active_processes: Mapping[Path, tuple[int, ...]] | None = None,
    protected_paths: Sequence[Path | str] = (),
    min_age_seconds: float = 0,
    project_id: str | None = None,
    archive_ttl_days: int = DEFAULT_ARCHIVE_TTL_DAYS,
) -> dict:
    """Reclaim clean integrated worktrees and archive recoverable cancelled-task work."""
    if type(archive_ttl_days) is not int or not 1 <= archive_ttl_days <= 36500:
        raise ValueError("worktree archive TTL must be between 1 and 36500 days")
    manager = WorktreeManager(
        repo,
        default_branch=default_branch,
        protected_paths=tuple(Path(p) for p in protected_paths),
    )
    clean_default = default_branch.removeprefix("refs/heads/")
    clean_integration = integration_branch.removeprefix("refs/heads/")
    protected_refs = set(manager.protected_refs) | {
        f"refs/heads/{clean_integration}",
        "refs/heads/autoloop/main",
    }
    target_refs = (
        f"refs/heads/{clean_integration}",
        f"refs/heads/{clean_default}",
        "refs/heads/main",
        "refs/heads/master",
    )
    target_tips = _branch_tips(manager.repo, target_refs)
    refs = references or WorktreeReferences({}, {}, {})
    ledger_file = refs.ledger_path
    procs = discover_active_processes() if active_processes is None else active_processes

    retained: list[dict] = []
    candidates: list[dict] = []
    removed: list[dict] = []
    archived_now: list[dict] = []
    pruned_metadata: list[dict] = []
    missing: list[dict] = []
    entries = manager._worktrees()

    def overlapping(path, others):
        return any(other != path and other.is_relative_to(path) for other in others)

    def archive_owners(path, discovered):
        owners = discovered.cancelled_worktrees.get(path, ())
        projects = {owner for owner, _ in owners}
        return owners if len(projects) == 1 and (project_id is None or project_id in projects) else ()

    for index, entry in enumerate(entries):
        if not entry or "worktree" not in entry:
            continue
        raw_path = Path(entry["worktree"])
        worktree_path = _safe_resolve(raw_path)
        branch = entry.get("branch")
        meta = {
            "path": str(worktree_path),
            **({"branch": branch} if branch else {}),
        }

        if index == 0 or worktree_path == manager.repo:
            retained.append(
                {**meta, "action": "retain", "reason": "primary_checkout", "detail": "主仓库检出目录"}
            )
            continue

        protection_detail = None
        if branch in protected_refs:
            protection_detail = f"受保护分支工作树（{branch}）"
        elif "locked" in entry:
            protection_detail = "已锁定的 Git worktree（locked）"
        elif worktree_path in manager.protected_paths:
            protection_detail = "显式受保护路径"
        elif "/.orca/bots/" in f"{worktree_path}/":
            protection_detail = "Project Bot 受管工作树"
        elif raw_path.is_symlink() or raw_path != worktree_path:
            protection_detail = "工作树路径经过符号链接"
        if protection_detail is not None:
            retained.append(
                {**meta, "action": "retain", "reason": "protected_worktree", "detail": protection_detail}
            )
            continue

        la_labels = _match_launch_agents(worktree_path, refs.launch_agent_paths)
        if la_labels:
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "running_launch_agent",
                    "detail": f"LaunchAgent 正在运行（{', '.join(la_labels)}）",
                    "launch_agents": list(la_labels),
                }
            )
            continue

        pids = _pids_under(worktree_path, procs)
        if pids:
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "active_pid",
                    "detail": f"存在活跃进程占用（PID {', '.join(map(str, pids))}）",
                    "pids": list(pids),
                }
            )
            continue

        if session_reasons := refs.active_sessions.get(worktree_path):
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "active_session",
                    "detail": "；".join(session_reasons),
                }
            )
            continue

        if ref_reasons := refs.referenced_worktrees.get(worktree_path):
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "referenced_worktree",
                    "detail": "；".join(ref_reasons),
                }
            )
            continue

        if any(worktree_path == p or worktree_path.is_relative_to(p) for p in refs.protected_prefixes):
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "referenced_worktree",
                    "detail": "位于 AutoLoop 合并暂存目录",
                }
            )
            continue

        if not raw_path.exists():
            item = {
                **meta,
                "reason": "prunable_missing_dir",
                "detail": "目录已不存在的残留 Git worktree 元数据",
            }
            if dry_run:
                candidates.append({**item, "action": "would_prune_metadata"})
            else:
                missing.append(item)
            continue

        marker = worktree_path / ".git"
        broken = marker.is_symlink() or not marker.is_file() or "prunable" in entry
        owners = archive_owners(worktree_path, refs)
        if broken and not owners:
            retained.append({**meta, "action": "retain", "reason": "protected_worktree",
                             "detail": "工作树缺少有效的独立 Git 登记"})
            continue
        if min_age_seconds and time.time() - (worktree_path if broken else marker).stat().st_mtime < min_age_seconds:
            retained.append({**meta, "action": "retain", "reason": "worktree_cooldown",
                             "detail": "工作树仍在回收冷却期"})
            continue

        dirty_detail = None if broken else _worktree_dirty_detail(worktree_path)
        if owners and (broken or dirty_detail is not None or not any(
            manager.is_ancestor(entry["HEAD"], tip) for tip in target_tips if entry.get("HEAD")
        )):
            archive_item = {**meta, "reason": "cancelled_task_worktree",
                            "detail": "已取消任务的工作树包含须保留的文件或提交",
                            "tasks": [label for _, label in owners]}

            def safe_location(inventory, discovered):
                return not (
                    overlapping(worktree_path, (Path(tree["worktree"]) for tree in inventory)) or
                    overlapping(worktree_path, discovered.active_sessions) or
                    overlapping(worktree_path, discovered.referenced_worktrees) or
                    overlapping(worktree_path, discovered.protected_prefixes) or
                    overlapping(worktree_path, manager.protected_paths) or
                    manager.common_dir.is_relative_to(worktree_path)
                )

            try:
                if not safe_location(entries, refs):
                    raise ValueError("工作树内含其它受保护的路径")
                _archive_location(manager, worktree_path)
                if dry_run:
                    candidates.append({**archive_item, "action": "would_archive"})
                    continue
                with manager.lock(blocking=False) as acquired:
                    if not acquired:
                        retained.append({**meta, "action": "retain", "reason": "refinery_locked",
                                         "detail": "Refinery 正在使用仓库，下轮重试"})
                        continue

                    def eligible():
                        inventory = manager._worktrees()
                        current = next((tree for tree in inventory if tree.get("worktree") == str(raw_path)), None)
                        fresh = discover_worktree_references(
                            ledger_path=ledger_file, t3_state_dbs=refs.t3_state_dbs,
                            launch_agent_paths=refs.launch_agent_paths,
                        )
                        return (
                            current == entry and _safe_resolve(raw_path) == raw_path and
                            archive_owners(worktree_path, fresh) == owners and
                            worktree_path not in fresh.active_sessions and
                            worktree_path not in fresh.referenced_worktrees and
                            not any(worktree_path.is_relative_to(prefix) for prefix in fresh.protected_prefixes) and
                            not _pids_under(worktree_path, discover_active_processes(
                                state_dirs=[ledger_file.parent] if ledger_file else (),
                            )) and safe_location(inventory, fresh)
                        )

                    if not eligible():
                        raise ValueError("归档前复检发现工作树登记或任务占用已变化")
                    summary, displaced = _archive_worktree(manager, worktree_path, entry, owners, eligible)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                retained.append({**archive_item, "action": "retain", "reason": "archive_refused",
                                 "detail": str(exc)})
                continue

            outcome = {**archive_item, **summary, "action": "archived"}
            for directory in displaced:
                try:
                    shutil.rmtree(directory)
                except OSError:
                    outcome.setdefault("cleanup_pending", []).append(str(directory))
            archived_now.append(outcome)
            continue

        if dirty_detail is not None:
            retained.append(
                {**meta, "action": "retain", "reason": "dirty_worktree", "detail": dirty_detail}
            )
            continue

        head_res = _git(worktree_path, "rev-parse", "--verify", "HEAD", check=False, timeout=15)
        if head_res.returncode != 0:
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "unmerged_worktree",
                    "detail": "无法解析工作树 HEAD 提交",
                }
            )
            continue
        head = head_res.stdout.strip()
        meta["head"] = head

        try:
            merged = _is_integrated(manager, head, target_tips)
        except (OSError, subprocess.SubprocessError):
            merged = False
        if not merged:
            retained.append(
                {
                    **meta,
                    "action": "retain",
                    "reason": "unmerged_worktree",
                    "detail": "HEAD 提交尚未合入集成分支或默认分支",
                }
            )
            continue

        eligible_item = {
            **meta,
            "reason": "merged_clean_worktree",
            "detail": "已合入分支且工作区干净、无引用、无活跃进程与会话",
        }
        if dry_run:
            candidates.append({**eligible_item, "action": "would_remove"})
            continue

        with manager.lock(blocking=False) as acquired:
            if not acquired:
                retained.append({**meta, "action": "retain", "reason": "refinery_locked",
                                 "detail": "Refinery 正在使用仓库，下轮重试"})
                continue
            entries = manager._worktrees()
            current = next((item for item in entries
                            if item.get("worktree") == str(worktree_path)), {})
            if (not current or current.get("branch") in protected_refs
                    or "locked" in current or "prunable" in current):
                retained.append(
                    {**meta, "action": "retain", "reason": "protected_worktree", "detail": "删除前复检命中保护规则"}
                )
                continue
            fresh_refs = discover_worktree_references(
                ledger_path=ledger_file, t3_state_dbs=refs.t3_state_dbs, launch_agent_paths=refs.launch_agent_paths,
            )
            if (worktree_path in fresh_refs.active_sessions
                    or worktree_path in fresh_refs.referenced_worktrees
                    or any(worktree_path.is_relative_to(path) for path in fresh_refs.protected_prefixes)):
                retained.append({**meta, "action": "retain", "reason": "referenced_worktree",
                                 "detail": "删除前复检发现有效的任务或会话引用"})
                continue
            fresh_processes = discover_active_processes(state_dirs=[ledger_file.parent] if ledger_file else ())
            fresh_pids = _pids_under(worktree_path, fresh_processes)
            if fresh_pids:
                retained.append(
                    {
                        **meta,
                        "action": "retain",
                        "reason": "active_pid",
                        "detail": f"存在活跃进程占用（PID {', '.join(map(str, fresh_pids))}）",
                        "pids": list(fresh_pids),
                    }
                )
                continue
            if (not _prune_is_safe(entries, refs, protected_refs, manager.protected_paths, procs)
                    or not _prune_is_safe(entries, fresh_refs, protected_refs, manager.protected_paths, fresh_processes)):
                retained.append({**meta, "action": "retain", "reason": "protected_worktree",
                                 "detail": "仓库有受保护的残留登记，本轮跳过 Git 清理"})
                continue
            fresh_dirty = _worktree_dirty_detail(worktree_path)
            if fresh_dirty is not None:
                retained.append(
                    {**meta, "action": "retain", "reason": "dirty_worktree", "detail": fresh_dirty}
                )
                continue
            fresh_head_res = _git(worktree_path, "rev-parse", "--verify", "HEAD", check=False, timeout=15)
            fresh_tips = _branch_tips(manager.repo, target_refs)
            if (
                fresh_head_res.returncode != 0
                or fresh_head_res.stdout.strip() != head
                or fresh_tips != target_tips
            ):
                retained.append(
                    {
                        **meta,
                        "action": "retain",
                        "reason": "unmerged_worktree",
                        "detail": "删除前复检发现提交已变化或尚未合入",
                    }
                )
                continue
            try:
                quarantine = _evacuate_worktree(manager, worktree_path)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                retained.append(
                    {
                        **meta,
                        "action": "retain",
                        "reason": "git_remove_refused",
                        "detail": str(exc),
                    }
                )
                continue

        # Recursive removal may take a long time. Refinery can proceed independently.
        outcome = {**eligible_item, "action": "removed"}
        try:
            shutil.rmtree(quarantine)
        except OSError as exc:
            outcome.update(cleanup_pending=str(quarantine), detail=f"已移出工作树，清理失败：{exc}")
        removed.append(outcome)

    if missing:
        with manager.lock(blocking=False) as acquired:
            if acquired:
                entries = manager._worktrees()
                fresh_refs = discover_worktree_references(
                    ledger_path=ledger_file, t3_state_dbs=refs.t3_state_dbs, launch_agent_paths=refs.launch_agent_paths,
                )
                if (_prune_is_safe(entries, refs, protected_refs, manager.protected_paths, procs)
                        and _prune_is_safe(entries, fresh_refs, protected_refs, manager.protected_paths, procs)):
                    _git(manager.repo, "worktree", "prune", "--expire=now", check=False, timeout=15)
            registered = {item.get("worktree") for item in manager._worktrees()}
            for item in missing:
                if item["path"] not in registered:
                    pruned_metadata.append({**item, "action": "pruned_metadata"})
                else:
                    retained.append({**item, "action": "retain",
                                     "reason": "git_remove_refused" if acquired else "refinery_locked"})

    archive_root = manager.common_dir / WORKTREE_ARCHIVE_DIR
    with (manager.lock(blocking=False) if not dry_run and archive_root.is_dir() else nullcontext(False)) as locked:
        archives, expiry_candidates, expired_archives, archive_errors = _worktree_archives(
            manager, project_id, archive_ttl_days, not locked,
        )

    return {
        "repo": str(manager.repo),
        "default_branch": clean_default,
        "integration_branch": clean_integration,
        "dry_run": dry_run,
        "total_count": len(retained) + len(candidates) + len(removed) + len(pruned_metadata) + len(archived_now),
        "active_count": sum(item["reason"] in _IN_USE_REASONS for item in retained),
        "retained_count": len(retained),
        "candidate_count": len(candidates),
        "removed_count": len(removed),
        "pruned_metadata_count": len(pruned_metadata),
        "archived_count": len(archives),
        "archive_ttl_days": archive_ttl_days,
        "retained": retained,
        "candidates": candidates,
        "removed": removed,
        "pruned_metadata": pruned_metadata,
        "archived": archives,
        "archived_now": archived_now,
        "archive_expiry_candidates": expiry_candidates,
        "expired_archives": expired_archives,
        "archive_cleanup_errors": archive_errors,
    }


def _registered_projects(ledger_path: Path) -> list[dict]:
    if not ledger_path.is_file():
        return []
    with closing(_open_readonly(ledger_path)) as db:
        if not _has_table(db, "projects"):
            return []
        return [
            {
                "id": row["id"],
                "slug": row["slug"],
                "repo_path": row["repo_path"],
                "default_branch": row["default_branch"],
                "integration_branch": row["integration_branch"],
            }
            for row in db.execute(
                "SELECT id, slug, repo_path, default_branch, integration_branch FROM projects ORDER BY slug"
            )
        ]


def worktree_gc_options(state: Path, settings: Mapping) -> dict:
    min_age = settings.get("gc_worktree_min_age_seconds", 300)
    ttl = settings.get("gc_worktree_archive_ttl_days", DEFAULT_ARCHIVE_TTL_DAYS)
    return {
        "t3_state_dbs": retention_host.state_databases(state, settings),
        "worktree_launch_agents": tuple(Path(p) for p in settings.get("gc_launch_agents", ())
                                        if isinstance(p, (str, Path))),
        "worktree_min_age_seconds": min_age if type(min_age) in (int, float) and
        math.isfinite(min_age) and min_age >= 0 else 300,
        "archive_ttl_days": ttl,
    }


def run_gc(
    *,
    release_targets: Sequence[tuple[str, Path | str, Sequence[Path | str], Path | str | None]] = (),
    repos: Sequence[dict] = (),
    ledger_path: Path | str | None = None,
    t3_state_dbs: Sequence[Path | str] = (),
    keep: int = 3,
    dry_run: bool = True,
    all_projects: bool = False,
    pinned_releases: Sequence[Path | str] = (),
    scan_sibling_plists: bool = True,
    release_dry_run: bool | None = None,
    worktree_min_age_seconds: float = 0,
    archive_ttl_days: int = DEFAULT_ARCHIVE_TTL_DAYS,
    worktree_launch_agents: Sequence[Path | str] = (),
) -> dict:
    """Coordinate release and Git worktree garbage collection with shared discovery."""
    ledger_resolved = _safe_resolve(ledger_path) if ledger_path is not None else None
    state_dirs = [ledger_resolved.parent] if ledger_resolved is not None else []
    active_processes = discover_active_processes(state_dirs=state_dirs)

    merged_agent_paths: dict[Path, list[str]] = {}
    release_plists = [target[2] for target in release_targets]
    for plists in (*release_plists, worktree_launch_agents):
        if not plists:
            continue
        for path, labels in read_launch_agent_paths(
            plists, scan_sibling_autoloop_plists=scan_sibling_plists
        ).items():
            for label in labels:
                _append_reason(merged_agent_paths, path, label)
    launch_agent_map = {path: tuple(labels) for path, labels in merged_agent_paths.items()}

    references = discover_worktree_references(
        ledger_path=ledger_resolved,
        t3_state_dbs=t3_state_dbs,
        launch_agent_paths=launch_agent_map,
    )

    release_reports: list[dict] = []
    for label, releases_dir, plists, repo in release_targets:
        report = gc_releases(
            releases_dir,
            launch_agents=plists,
            keep=keep,
            dry_run=dry_run if release_dry_run is None else release_dry_run,
            repo=repo,
            pinned_releases=pinned_releases,
            active_processes=active_processes,
            scan_sibling_plists=scan_sibling_plists,
        )
        release_reports.append({"label": label, **report})

    repo_specs: list[dict] = []
    seen_repos: set[Path] = set()
    for spec in repos:
        rp = _safe_resolve(spec["repo_path"])
        if rp not in seen_repos:
            seen_repos.add(rp)
            repo_specs.append({**spec, "repo_path": rp})

    if all_projects and ledger_resolved is not None:
        for spec in _registered_projects(ledger_resolved):
            rp = _safe_resolve(spec["repo_path"])
            if rp not in seen_repos:
                seen_repos.add(rp)
                repo_specs.append({**spec, "repo_path": rp})

    worktree_reports: list[dict] = []
    for spec in repo_specs:
        report = gc_worktrees(
            spec["repo_path"],
            default_branch=spec.get("default_branch", "main"),
            integration_branch=spec.get("integration_branch", "autoloop/integration"),
            dry_run=dry_run,
            references=references,
            active_processes=active_processes,
            protected_paths=spec.get("protected_paths", ()),
            min_age_seconds=worktree_min_age_seconds,
            project_id=spec.get("id"),
            archive_ttl_days=archive_ttl_days,
        )
        if spec.get("slug"):
            report["project_slug"] = spec["slug"]
        worktree_reports.append(report)

    return {
        "dry_run": dry_run,
        "keep": keep,
        "releases": release_reports,
        "worktrees": worktree_reports,
        "summary": {
            "release_retained": sum(r["retained_count"] for r in release_reports),
            "release_candidates": sum(r["candidate_count"] for r in release_reports),
            "release_removed": sum(r["removed_count"] for r in release_reports),
            "worktree_retained": sum(w["retained_count"] for w in worktree_reports),
            "worktree_candidates": sum(w["candidate_count"] for w in worktree_reports),
            "worktree_removed": sum(w["removed_count"] for w in worktree_reports),
            "worktree_pruned_metadata": sum(w["pruned_metadata_count"] for w in worktree_reports),
            "worktree_archived": sum(len(w["archived_now"]) for w in worktree_reports),
            "worktree_expired_archives": sum(len(w["expired_archives"]) for w in worktree_reports),
        },
    }


def _parse_release_target(spec: str) -> tuple[str, Path, list[Path], Path | None]:
    # Format: label=RELEASES_DIR|PLIST1,PLIST2[|REPO]
    if "=" in spec:
        label, rest = spec.split("=", 1)
    else:
        label, rest = "releases", spec
    parts = rest.split("|")
    if len(parts) not in (2, 3) or not parts[0] or not parts[1]:
        raise ValueError(
            "release-target format must be [label=]RELEASES_DIR|PLIST1[,PLIST2][|REPO]"
        )
    releases_dir = Path(parts[0])
    plists = [Path(item) for item in parts[1].split(",") if item]
    repo = Path(parts[2]) if len(parts) == 3 and parts[2] else None
    return label, releases_dir, plists, repo


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="预览拟清理与保留清单，不删除任何目录（默认）",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="实际执行过期发布包与已合入干净工作树的清理",
    )
    parser.add_argument("--keep", type=int, default=3, help="每个发布目录保留的最小版本数（默认 3）")
    parser.add_argument(
        "--release-target",
        action="append",
        default=[],
        help="发布回收目标：[label=]RELEASES_DIR|PLIST1[,PLIST2][|REPO]",
    )
    parser.add_argument("--releases-dir", type=Path, help="单个发布根目录")
    parser.add_argument(
        "--launch-agent",
        action="append",
        type=Path,
        default=[],
        help="对应的 LaunchAgent plist（配合 --releases-dir 使用）",
    )
    parser.add_argument("--release-repo", type=Path, help="单个发布目标关联的 Git 仓库")
    parser.add_argument("--ledger", type=Path, help="AutoLoop Engine 账本 ledger.sqlite3")
    parser.add_argument(
        "--t3-state-db",
        action="append",
        type=Path,
        default=[],
        help="T3 statev2.sqlite 路径（可多次传入）",
    )
    parser.add_argument(
        "--repo",
        action="append",
        type=Path,
        default=[],
        help="要清理工作树的 Git 仓库路径（可多次传入）",
    )
    parser.add_argument("--default-branch", default="main")
    parser.add_argument("--integration-branch", default="autoloop/integration")
    parser.add_argument(
        "--all-projects",
        action="store_true",
        help="从 --ledger 读取全部已注册项目仓库并检查工作树",
    )
    parser.add_argument("--report-out", type=Path, help="将 JSON 报告写入指定路径")
    args = parser.parse_args(list(argv) if argv is not None else None)

    dry_run = not args.apply
    targets: list[tuple[str, Path | str, Sequence[Path | str], Path | str | None]] = []
    if args.releases_dir is not None:
        if not args.launch_agent:
            parser.error("--releases-dir requires at least one --launch-agent")
        targets.append(("releases", args.releases_dir, args.launch_agent, args.release_repo))
    for spec in args.release_target:
        targets.append(_parse_release_target(spec))

    repos = [
        {
            "repo_path": repo,
            "default_branch": args.default_branch,
            "integration_branch": args.integration_branch,
        }
        for repo in args.repo
    ]

    try:
        report = run_gc(
            release_targets=targets,
            repos=repos,
            ledger_path=args.ledger,
            t3_state_dbs=args.t3_state_db,
            keep=args.keep,
            dry_run=dry_run,
            all_projects=args.all_projects,
        )
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "error", "reason": str(exc)}, ensure_ascii=False))
        return 2

    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

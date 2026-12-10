import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from autoloop_engine.daemon.entry import MultiProjectDaemon
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.merge.worktree import WorktreeManager
from autoloop_engine.models import ProjectBot
from autoloop_engine.release import gc
from autoloop_engine.release.gc import (
    discover_worktree_references,
    gc_releases,
    gc_worktrees,
)


def _git_cmd(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        text=True,
    ).strip()


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git_cmd(path, "init", "-b", "main")
    _git_cmd(path, "config", "user.name", "GC Test")
    _git_cmd(path, "config", "user.email", "gc@example.invalid")
    (path / ".gitignore").write_text(".pytest_cache/\nnode_modules/\n.env\n", encoding="utf-8")
    (path / "README.md").write_text("base\n", encoding="utf-8")
    _git_cmd(path, "add", "-A")
    _git_cmd(path, "commit", "-qm", "initial commit")
    _git_cmd(path, "branch", "autoloop/integration")
    return path


def _write_plist(
    path: Path,
    *,
    label: str,
    working_dir: Path,
    program_args: list[str],
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "WorkingDirectory": str(working_dir),
                "ProgramArguments": program_args,
            }
        )
    )
    return path


def _make_release(
    releases_dir: Path,
    name: str,
    *,
    marker_mtime: float,
    dir_mtime: float | None = None,
) -> Path:
    rel = releases_dir / name
    rel.mkdir(parents=True, exist_ok=True)
    marker = rel / "AUTOOLOOP_RELEASE"
    marker.write_text(f"{name}\n", encoding="utf-8")
    (rel / "payload.txt").write_text(f"release {name}\n", encoding="utf-8")
    os.utime(marker, (marker_mtime, marker_mtime))
    d_mtime = marker_mtime if dir_mtime is None else dir_mtime
    os.utime(rel, (d_mtime, d_mtime))
    return rel


def _create_t3_state_db(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                title TEXT NOT NULL,
                default_provider TEXT NOT NULL,
                runtime_mode TEXT NOT NULL,
                interaction_mode TEXT NOT NULL,
                active_provider_thread_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived_at TEXT,
                deleted_at TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                provider TEXT NOT NULL,
                provider_thread_id TEXT,
                status TEXT NOT NULL,
                requested_at TEXT NOT NULL,
                completed_at TEXT,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE orchestration_v2_projection_provider_sessions (
                provider_session_id TEXT PRIMARY KEY,
                thread_id TEXT,
                provider TEXT NOT NULL,
                status TEXT NOT NULL,
                model TEXT,
                updated_at TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE TABLE provider_session_runtime (
                thread_id TEXT PRIMARY KEY,
                provider_name TEXT NOT NULL,
                adapter_key TEXT NOT NULL,
                runtime_mode TEXT NOT NULL DEFAULT 'full-access',
                status TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );
            """
        )
    return path


def _make_ledger(state_dir: Path, repo: Path, *, project_id: str = "proj-1", slug: str = "sample") -> Ledger:
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(state_dir, 0o700)
    ledger = Ledger(state_dir / "ledger.sqlite3")
    ledger.create_project(
        ProjectBot(
            id=project_id,
            slug=slug,
            name=slug,
            client_scope="local",
            repo_path=str(repo),
            default_branch="main",
            integration_branch="autoloop/integration",
        )
    )
    return ledger


def _cancelled_execution(ledger, task_id, execution, *, project_id="proj-1"):
    with ledger._write() as db:
        db.execute(
            """INSERT INTO tasks (id, project_id, title, description, state,
                                  spec_version, client_scope, policy_override_json, updated_at)
               VALUES (?, ?, 'archived task', '', 'Cancelled', 1, 'local', ?, ?)""",
            (task_id, project_id, json.dumps({"task_number": task_id,
                                             "execution_history": [execution]}),
             "2026-12-06T09:00:00+00:00"),
        )


def test_tier2_preserves_files_index_and_unique_commit_until_periodic_expiry(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "discover_active_processes", lambda **_: {})
    repo = _init_repo(tmp_path / "repo")
    manager = WorktreeManager(repo)
    ledger = _make_ledger(tmp_path / "state", repo)
    wt = manager.create(tmp_path / "work", branch="cancelled")
    (wt / "committed.txt").write_text("unique commit")
    _git_cmd(wt, "add", "committed.txt")
    _git_cmd(wt, "commit", "-qm", "unique commit")
    head = _git_cmd(wt, "rev-parse", "HEAD")
    (wt / "README.md").write_text("staged version")
    _git_cmd(wt, "add", "README.md")
    staged = _git_cmd(wt, "rev-parse", ":README.md")
    (wt / "README.md").write_text("unstaged version")
    (wt / "new.txt").write_text("untracked")
    (wt / ".env").write_text("PORT=5555")
    (wt / "external").symlink_to(repo)
    expected = _git_cmd(wt, "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
    _cancelled_execution(ledger, "archived-task", {"worktree": str(wt)})
    refs = discover_worktree_references(ledger_path=ledger.path)
    preview = gc_worktrees(repo, references=refs, project_id="proj-1")
    assert preview["archive_ttl_days"] == 14
    assert [item["action"] for item in preview["candidates"]] == ["would_archive"]
    assert not (manager.common_dir / gc.WORKTREE_ARCHIVE_DIR).exists()
    assert wt.is_dir()

    applied = gc_worktrees(repo, references=refs, project_id="proj-1", dry_run=False)
    assert applied["archived_count"] == 1
    assert applied["archived_now"][0]["action"] == "archived"
    assert not wt.exists()
    assert len(manager._worktrees()) == 1
    summary = applied["archived"][0]
    manifest_path = Path(summary["manifest_path"])
    manifest = json.loads(manifest_path.read_text())
    archive = manifest_path.parent
    assert summary["tasks"] == ["archived-task"]
    assert manifest["source_path"] == str(wt)
    assert manifest["git_status"] == expected.splitlines()
    assert _git_cmd(repo, "rev-parse", manifest["archive_ref"]) == head
    assert (archive / "files" / "README.md").read_text() == "unstaged version"
    assert (archive / "files" / "new.txt").read_text() == "untracked"
    assert (archive / "files" / ".env").read_text() == "PORT=5555"
    assert (archive / "files" / "external").is_symlink()
    assert (archive / "git-admin" / "index").is_file()
    assert (repo / "README.md").read_text() == "base\n"

    isolated_repo = _init_repo(tmp_path / "isolated")
    with (archive / "git-admin" / "staged-objects.pack").open("rb") as pack:
        subprocess.run(["git", "-C", str(isolated_repo), "unpack-objects"], stdin=pack, check=True)
    assert _git_cmd(isolated_repo, "cat-file", "-p", staged) == "staged version"
    _git_cmd(repo, "branch", "-D", "cancelled")
    assert _git_cmd(repo, "rev-parse", manifest["archive_ref"]) == head
    assert gc_worktrees(repo, project_id="another-project")["archived_count"] == 0

    class AfterTTL(datetime):
        @classmethod
        def now(cls, tz):
            return datetime.fromisoformat(manifest["created_at"]) + timedelta(days=15)

    monkeypatch.setattr(gc, "datetime", AfterTTL)
    preview = gc_worktrees(repo, references=refs, project_id="proj-1")
    assert [item["id"] for item in preview["archive_expiry_candidates"]] == [summary["id"]]
    assert manifest_path.exists()
    daemon = MultiProjectDaemon(
        ledger, ledger.path.parent, {"gc_run_on_start": True},
        "proj-1", all_projects=False, owner="local-owner",
    )
    daemon.daemons["proj-1"] = (None, SimpleNamespace(worktrees=manager))
    daemon._periodic_gc()
    assert not archive.exists()
    assert not _git_cmd(repo, "for-each-ref", manifest["archive_ref"])
    report = json.loads((ledger.path.parent / "gc-report.json").read_text())
    assert report["summary"]["worktree_expired_archives"] == 1
    assert report["worktrees"][0]["archived_count"] == 0


def test_tier2_recovers_broken_git_pointer_without_pruning_unrelated_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(gc, "discover_active_processes", lambda **_: {})
    repo = _init_repo(tmp_path / "repo")
    manager = WorktreeManager(repo)
    ledger = _make_ledger(tmp_path / "state", repo)
    wt = manager.create(tmp_path / "damaged", branch="damaged")
    unrelated = manager.create(tmp_path / "unrelated", branch="unrelated")
    for path in (wt, unrelated):
        (path / "README.md").write_text("local edit")
        (path / ".git").unlink()
    assert {entry["worktree"] for entry in manager._worktrees() if "prunable" in entry} == {
        str(wt), str(unrelated),
    }
    _cancelled_execution(ledger, "cancelled-history", {"thread": "archived-thread"})
    t3 = _create_t3_state_db(tmp_path / "t3" / "statev2.sqlite")
    with closing(sqlite3.connect(t3)) as db, db:
        now = "2026-12-06T09:00:00Z"
        db.execute(
            """INSERT INTO orchestration_v2_projection_threads (
               thread_id, project_id, title, default_provider, runtime_mode, interaction_mode,
               created_at, updated_at, archived_at, payload_json
               ) VALUES ('archived-thread', 'proj-1', 'task', 'codex', 'full-access', 'default', ?, ?, ?, ?)""",
            (now, now, now, json.dumps({"worktreePath": str(wt)})),
        )
    refs = discover_worktree_references(ledger_path=ledger.path, t3_state_dbs=[t3])
    result = gc_worktrees(repo, dry_run=False, references=refs)
    assert result["archived_count"] == 1
    manifest = Path(result["archived"][0]["manifest_path"])
    assert json.loads(manifest.read_text())["git_status"] == [" M README.md"]
    assert (manifest.parent / "files" / "README.md").read_text() == "local edit"
    assert not wt.exists()
    assert any(entry["worktree"] == str(unrelated) for entry in manager._worktrees())
    assert unrelated.is_dir()


@pytest.mark.parametrize("change", ["same_git_status", "new_task_reference"])
def test_tier2_keeps_live_worktree_when_copy_or_eligibility_changes(tmp_path, monkeypatch, change):
    monkeypatch.setattr(gc, "discover_active_processes", lambda **_: {})
    repo = _init_repo(tmp_path / "repo")
    manager = WorktreeManager(repo)
    ledger = _make_ledger(tmp_path / "state", repo)
    wt = manager.create(tmp_path / "work", branch="cancelled")
    (wt / "README.md").write_text("first edit")
    _cancelled_execution(ledger, "cancelled-task", {"resume_worktree": str(wt)})
    copytree = shutil.copytree

    def copy_then_change(source, dest, *args, **kwargs):
        result = copytree(source, dest, *args, **kwargs)
        if source == wt:
            if change == "same_git_status":
                (wt / "README.md").write_text("other edit")
            else:
                ledger.create_task("live-task", "proj-1", "new reference")
                with ledger._write() as db:
                    db.execute("UPDATE tasks SET policy_override_json=? WHERE id='live-task'",
                               (json.dumps({"workspace_run": {"worktree": str(wt)}}),))
        return result

    monkeypatch.setattr(shutil, "copytree", copy_then_change)
    report = gc_worktrees(repo, dry_run=False, references=discover_worktree_references(ledger_path=ledger.path))
    assert report["archived_count"] == 0
    assert report["retained"][-1]["reason"] == "archive_refused"
    assert len(manager._worktrees()) == 2
    assert not _git_cmd(repo, "for-each-ref", "refs/autoloop/worktree-archive")
    assert (wt / "README.md").read_text() == ("other edit" if change == "same_git_status" else "first edit")


def test_gc_releases_fail_closed_on_missing_invalid_or_unmatched_plist(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    r1 = _make_release(releases, "aaaaaaa1", marker_mtime=1000)
    r2 = _make_release(releases, "aaaaaaa2", marker_mtime=900)
    r3 = _make_release(releases, "aaaaaaa3", marker_mtime=800)
    r4 = _make_release(releases, "aaaaaaa4", marker_mtime=700)

    missing = tmp_path / "missing.plist"
    with pytest.raises(ValueError, match="not found"):
        gc_releases(releases, launch_agents=[missing], dry_run=False, active_processes={})

    corrupt = tmp_path / "corrupt.plist"
    corrupt.write_text("not a plist", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        gc_releases(releases, launch_agents=[corrupt], dry_run=False, active_processes={})

    outside = _write_plist(
        tmp_path / "outside.plist",
        label="com.autoloop.outside",
        working_dir=tmp_path / "elsewhere",
        program_args=["python"],
    )
    with pytest.raises(ValueError, match="no running release"):
        gc_releases(releases, launch_agents=[outside], dry_run=False, active_processes={})

    for rel in (r1, r2, r3, r4):
        assert rel.is_dir()


def test_gc_releases_keeps_running_and_two_rollback_versions(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    shas = [f"{i:012x}" for i in range(6, 0, -1)]
    # shas[0] is newest (mtime 6000), shas[5] is oldest (mtime 1000)
    rels = [
        _make_release(releases, sha, marker_mtime=float((6 - idx) * 1000))
        for idx, sha in enumerate(shas)
    ]
    plist = _write_plist(
        tmp_path / "com.autoloop.engine.v1-daemon.plist",
        label="com.autoloop.engine.v1-daemon",
        working_dir=rels[0],
        program_args=["/usr/bin/python3", "--with-editable", str(rels[0])],
    )

    preview = gc_releases(
        releases,
        launch_agents=[plist],
        keep=3,
        dry_run=True,
        active_processes={},
        scan_sibling_plists=False,
    )
    assert preview["dry_run"] is True
    assert preview["retained_count"] == 3
    assert preview["candidate_count"] == 3
    assert preview["removed_count"] == 0
    assert {item["name"] for item in preview["retained"]} == {shas[0], shas[1], shas[2]}
    assert {item["name"] for item in preview["candidates"]} == {shas[3], shas[4], shas[5]}
    assert all(rel.is_dir() for rel in rels)

    applied = gc_releases(
        releases,
        launch_agents=[plist],
        keep=3,
        dry_run=False,
        active_processes={},
        scan_sibling_plists=False,
    )
    assert applied["removed_count"] == 3
    assert applied["retained_count"] == 3
    assert {p.name for p in releases.iterdir()} == {shas[0], shas[1], shas[2]}


def test_gc_releases_protects_rollback_running_multi_plist_active_pid_and_unrecognized(tmp_path):
    releases = tmp_path / "releases"
    releases.mkdir()
    # Clone-like scenario: all directories share dir_mtime=5000, while AUTOOLOOP_RELEASE distinguishes order!
    shas = [f"aa000000000{i}" for i in range(1, 7)]
    # shas[0] newest (6000) -> shas[5] oldest (1000)
    rels = [
        _make_release(releases, sha, marker_mtime=float((6 - idx) * 1000), dir_mtime=5000.0)
        for idx, sha in enumerate(shas)
    ]
    # Unrecognized entries must never be removed
    (releases / "manual-backup").mkdir()
    (releases / "notes.txt").write_text("keep\n", encoding="utf-8")
    (releases / "current-link").symlink_to(rels[4])

    # Rolled-back daemon points to older shas[4], while console points to shas[1]
    la_dir = tmp_path / "LaunchAgents"
    daemon_plist = _write_plist(
        la_dir / "com.autoloop.engine.v1-daemon.plist",
        label="com.autoloop.engine.v1-daemon",
        working_dir=rels[4],
        program_args=["/usr/bin/python3", str(rels[4])],
    )
    _write_plist(
        la_dir / "com.autoloop.engine.v1-console.plist",
        label="com.autoloop.engine.v1-console",
        working_dir=rels[1],
        program_args=["/usr/bin/python3", str(rels[1])],
    )

    # Spawn a real sleeping process with cwd inside the oldest release rels[5]
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=rels[5],
    )
    try:
        # With shas[4] (daemon), shas[1] (console), and shas[5] (active_pid) all in must_keep,
        # keep=3 leaves 0 rollback slots, so only shas[0], shas[2], shas[3] are pruned.
        applied = gc_releases(
            releases,
            launch_agents=[daemon_plist],
            keep=3,
            dry_run=False,
            scan_sibling_plists=True,
        )
        kept_reasons = {item["name"]: item["reason"] for item in applied["retained"]}
        assert kept_reasons[shas[4]] == "running_launch_agent"
        assert kept_reasons[shas[1]] == "running_launch_agent"
        assert kept_reasons[shas[5]] == "active_pid"
        assert kept_reasons["manual-backup"] == "unrecognized_entry"
        assert kept_reasons["notes.txt"] == "unrecognized_entry"
        assert kept_reasons["current-link"] == "unrecognized_entry"
        assert {item["name"] for item in applied["removed"]} == {shas[0], shas[2], shas[3]}
        assert rels[4].is_dir()
        assert rels[1].is_dir()
        assert rels[5].is_dir()
        assert (releases / "manual-backup").is_dir()
        assert (releases / "notes.txt").is_file()
        assert (releases / "current-link").is_symlink()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_gc_protects_only_pending_merge_attempts(tmp_path):
    root = tmp_path.resolve()
    repo = _init_repo(root / "repo")
    manager = WorktreeManager(repo)
    ledger = _make_ledger(root / "v1", repo)
    ledger.create_task("cleanup", "proj-1", "Cleanup")
    merge_root = ledger.path.parent / "merge"
    baseline = manager.verified_base()
    statuses = ("pending", "promoted", "conflict", "assertion_failed", "baseline_rewound")
    # Simulate GC taking its reference snapshot before a new merge starts.
    stale_refs = discover_worktree_references(ledger_path=ledger.path)
    with ledger._write() as db:
        db.executemany(
            """INSERT INTO evidences (id, task_id, spec_version, kind, commit_sha, passed, summary)
               VALUES (?, 'cleanup', 1, 'refinery', ?, ?, ?)""",
            [(status, baseline, status == "promoted", json.dumps({"status": status})) for status in statuses],
        )
    candidates = {status: manager.create_review(merge_root / status / "candidate", baseline)
                  for status in statuses}
    refs = discover_worktree_references(ledger_path=ledger.path)
    assert refs.protected_prefixes == (merge_root / "pending",)
    preview = gc_worktrees(repo, references=refs, active_processes={})
    terminal = {str(candidates[status]) for status in statuses if status != "pending"}
    assert {item["path"] for item in preview["candidates"]} == terminal

    applied = gc_worktrees(repo, references=stale_refs, dry_run=False, active_processes={})
    assert {item["path"] for item in applied["removed"]} == terminal
    assert candidates["pending"].is_dir()
    assert f"worktree {candidates['pending']}" in _git_cmd(repo, "worktree", "list", "--porcelain")


def test_gc_worktrees_enforces_all_safety_redlines(tmp_path):
    root = tmp_path.resolve()
    repo = _init_repo(root / "repo")
    manager = WorktreeManager(repo, default_branch="main")
    state_dir = root / "state"
    ledger = _make_ledger(state_dir, repo)
    t3_db = _create_t3_state_db(root / "t3" / "statev2.sqlite")

    # 1. Eligible merged clean worktree (with gitignored .pytest_cache & node_modules)
    wt_clean = manager.create(root / "wts" / "clean-merged", branch="t3/clean-merged")
    (wt_clean / "merged.txt").write_text("done\n", encoding="utf-8")
    _git_cmd(wt_clean, "add", "merged.txt")
    _git_cmd(wt_clean, "commit", "-qm", "merged change")
    merged_sha = _git_cmd(wt_clean, "rev-parse", "HEAD")
    _git_cmd(repo, "merge", "--ff-only", merged_sha)
    _git_cmd(repo, "branch", "-f", "autoloop/integration", "main")
    (wt_clean / ".pytest_cache").mkdir()
    (wt_clean / ".pytest_cache" / "CACHEDIR.TAG").write_text("cache\n", encoding="utf-8")
    (wt_clean / "node_modules").mkdir()
    (wt_clean / "node_modules" / "pkg.js").write_text("module\n", encoding="utf-8")

    # 2. Dirty (untracked + modified) worktree
    wt_dirty = manager.create(root / "wts" / "dirty", branch="t3/dirty")
    (wt_dirty / "untracked.txt").write_text("wip\n", encoding="utf-8")

    # 3. Dirty due to local .env (even though .gitignore ignores .env!)
    wt_env = manager.create(root / "wts" / "env-file", branch="t3/env-file")
    (wt_env / ".env").write_text("PORT=9000\n", encoding="utf-8")

    # 4. Unmerged clean worktree
    wt_unmerged = manager.create(root / "wts" / "unmerged", branch="t3/unmerged")
    (wt_unmerged / "ahead.txt").write_text("ahead\n", encoding="utf-8")
    _git_cmd(wt_unmerged, "add", "ahead.txt")
    _git_cmd(wt_unmerged, "commit", "-qm", "unmerged commit")

    # 5. Active OS PID inside merged clean worktree
    wt_pid = manager.create(root / "wts" / "active-pid", branch="t3/active-pid")

    # 6. Active session in ledger.sqlite3
    wt_ledger_active = manager.create(root / "wts" / "ledger-active", branch="t3/ledger-active")

    # 7. Referenced by Blocked task & Done file-deliverable task in ledger.sqlite3
    wt_blocked = manager.create(root / "wts" / "ledger-blocked", branch="t3/ledger-blocked")
    wt_file_deliv = manager.create(root / "wts" / "file-deliverable", branch="t3/file-deliverable")

    # 8. Active T3 run, active provider session, and unsettled standalone thread
    wt_t3_run = manager.create(root / "wts" / "t3-run", branch="t3/t3-run")
    wt_t3_sess = manager.create(root / "wts" / "t3-sess", branch="t3/t3-sess")
    wt_t3_unsettled = manager.create(root / "wts" / "t3-unsettled", branch="t3/t3-unsettled")

    # 9. Locked worktree and protected branch worktree
    wt_locked = manager.create(root / "wts" / "locked", branch="t3/locked")
    _git_cmd(repo, "worktree", "lock", str(wt_locked))
    wt_protected_br = manager.create(root / "wts" / "autoloop-main", branch="autoloop/main")

    # 10. Prunable missing-directory worktree
    wt_missing = manager.create(root / "wts" / "missing", branch="t3/missing")
    shutil.rmtree(wt_missing)

    with ledger._write() as db:
        now = "2026-12-06T09:00:00.000000+00:00"
        db.executemany(
            """
            INSERT INTO tasks (
                id, project_id, title, description, state, spec_version,
                client_scope, policy_override_json, updated_at
            ) VALUES (?, 'proj-1', ?, '', ?, 1, 'local', ?, ?)
            """,
            [
                (
                    "task-active",
                    "active",
                    "InProgress",
                    json.dumps({"task_number": "T-1", "workspace_run": {"status": "running", "check_worktree": str(wt_ledger_active)}}),
                    now,
                ),
                (
                    "task-blocked",
                    "blocked",
                    "Blocked",
                    json.dumps({"task_number": "T-2", "workspace_run": {"status": "failed", "check_worktree": str(wt_blocked)}}),
                    now,
                ),
                (
                    "task-file",
                    "file",
                    "Done",
                    json.dumps({"task_number": "T-3", "deliverable": "file", "workspace_run": {"status": "done", "worktree": str(wt_file_deliv)}}),
                    now,
                ),
            ],
        )

    with closing(sqlite3.connect(t3_db)) as db, db:
        now = "2026-12-06T09:00:00.000Z"
        db.executemany(
            """
            INSERT INTO orchestration_v2_projection_threads (
                thread_id, project_id, title, default_provider, runtime_mode, interaction_mode,
                created_at, updated_at, payload_json
            ) VALUES (?, 'proj-1', 't', 'codex', 'full-access', 'default', ?, ?, ?)
            """,
            [
                ("thread-run", now, now, json.dumps({"worktreePath": str(wt_t3_run), "settledAt": now})),
                ("thread-sess", now, now, json.dumps({"worktreePath": str(wt_t3_sess), "settledAt": now})),
                ("thread-unsettled", now, now, json.dumps({"worktreePath": str(wt_t3_unsettled)})),
            ],
        )
        db.execute(
            """
            INSERT INTO orchestration_v2_projection_runs (
                run_id, thread_id, ordinal, provider, status, requested_at, payload_json
            ) VALUES ('run-1', 'thread-run', 1, 'codex', 'running', ?, '{}')
            """,
            (now,),
        )
        db.execute(
            """
            INSERT INTO orchestration_v2_projection_provider_sessions (
                provider_session_id, thread_id, provider, status, updated_at, payload_json
            ) VALUES ('ps-1', 'thread-sess', 'codex', 'ready', ?, '{}')
            """,
            (now,),
        )

    process_dir = wt_pid / "nested"
    process_dir.mkdir()
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=process_dir,
    )
    try:
        refs = discover_worktree_references(
            ledger_path=ledger.path,
            t3_state_dbs=[t3_db],
        )
        preview = gc_worktrees(
            repo,
            default_branch="main",
            integration_branch="autoloop/integration",
            dry_run=True,
            references=refs,
        )
        assert [c["path"] for c in preview["candidates"] if c["action"] == "would_remove"] == [str(wt_clean)]
        assert [c["path"] for c in preview["candidates"] if c["action"] == "would_prune_metadata"] == [str(wt_missing)]
        assert wt_clean.is_dir()

        applied = gc_worktrees(
            repo,
            default_branch="main",
            integration_branch="autoloop/integration",
            dry_run=False,
            references=refs,
        )
        assert [r["path"] for r in applied["removed"]] == [str(wt_clean)]
        assert [r["path"] for r in applied["pruned_metadata"]] == [str(wt_missing)]
        assert not wt_clean.exists()

        retained_reasons = {Path(item["path"]): item["reason"] for item in applied["retained"]}
        assert retained_reasons[repo] == "primary_checkout"
        assert retained_reasons[wt_dirty] == "dirty_worktree"
        assert retained_reasons[wt_env] == "dirty_worktree"
        assert retained_reasons[wt_unmerged] == "unmerged_worktree"
        assert retained_reasons[wt_pid] == "active_pid"
        assert retained_reasons[wt_ledger_active] == "active_session"
        assert retained_reasons[wt_blocked] == "referenced_worktree"
        assert retained_reasons[wt_file_deliv] == "referenced_worktree"
        assert retained_reasons[wt_t3_run] == "active_session"
        assert retained_reasons[wt_t3_sess] == "active_session"
        assert retained_reasons[wt_t3_unsettled] == "active_session"
        assert retained_reasons[wt_locked] == "protected_worktree"
        assert retained_reasons[wt_protected_br] == "protected_worktree"
        for kept in (
            wt_dirty,
            wt_env,
            wt_unmerged,
            wt_pid,
            wt_ledger_active,
            wt_blocked,
            wt_file_deliv,
            wt_t3_run,
            wt_t3_sess,
            wt_t3_unsettled,
            wt_locked,
            wt_protected_br,
        ):
            assert kept.is_dir()
    finally:
        proc.terminate()
        proc.wait(timeout=5)


def test_gc_allows_generated_caches_but_protects_real_changes(tmp_path):
    repo = _init_repo(tmp_path.resolve() / "repo")
    (repo / ".gitignore").write_text(".pytest_cache/\nnode_modules/\n.env*\nlocal.py\n")
    tracked = repo / "node_modules" / "forked.js"
    tracked.parent.mkdir()
    tracked.write_text("original\n")
    _git_cmd(repo, "add", "-f", ".gitignore", "node_modules/forked.js")
    _git_cmd(repo, "commit", "-qm", "tracked dependency")
    manager = WorktreeManager(repo)
    clean = manager.create_review(repo.parent / "cache-only", _git_cmd(repo, "rev-parse", "HEAD"))
    for relative in ("pkg/__pycache__/x.pyc", ".pytest_cache/v/cache/nodeids",
                     ".ruff_cache/output", "pkg/.turbo/log", "node_modules/cache/generated.js"):
        cache = clean / relative
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text("generated")

    results = gc_worktrees(repo, active_processes={})
    assert [item["path"] for item in results["candidates"]] == [str(clean)]
    for relative in ("extra.py", "pkg/.env.local", "pkg/local.py", "node_modules/forked.js",
                     "node_modules/cache/.env.local"):
        path = clean / relative
        original = path.read_bytes() if path.exists() else None
        path.write_text("user change")
        results = gc_worktrees(repo, active_processes={})
        assert any(item["path"] == str(clean) and item["reason"] == "dirty_worktree"
                   for item in results["retained"])
        if original is None:
            path.unlink()
        else:
            path.write_bytes(original)


@pytest.mark.parametrize("merge_mode", ["squash", "cherry-pick"])
def test_gc_recognizes_exact_integrated_changes(tmp_path, merge_mode):
    repo = _init_repo(tmp_path.resolve() / "repo")
    manager = WorktreeManager(repo)
    equivalent = manager.create(repo.parent / "equivalent", branch="t3/equivalent")
    target = equivalent / "feature.txt"
    target.write_text("first\n")
    _git_cmd(equivalent, "add", "feature.txt")
    _git_cmd(equivalent, "commit", "-qm", "first")
    if merge_mode == "squash":
        target.write_text("first\nsecond\n")
        _git_cmd(equivalent, "commit", "-qam", "second")
    head = _git_cmd(equivalent, "rev-parse", "HEAD")
    (repo / "unrelated.txt").write_text("unrelated\n")
    _git_cmd(repo, "add", "unrelated.txt")
    _git_cmd(repo, "commit", "-qm", "unrelated")
    if merge_mode == "squash":
        _git_cmd(repo, "merge", "--squash", "t3/equivalent")
        _git_cmd(repo, "commit", "-qm", "squash")
    else:
        _git_cmd(repo, "cherry-pick", head)
    (repo / "feature.txt").write_text("later change\n")
    _git_cmd(repo, "commit", "-qam", "later change")
    assert subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", head, "main"]).returncode == 1

    different = manager.create(repo.parent / "different", branch="t3/different")
    (different / "feature.txt").write_text(target.read_text().replace("first", "first "))
    _git_cmd(different, "add", "feature.txt")
    _git_cmd(different, "commit", "-qm", "whitespace difference")
    report = gc_worktrees(repo, dry_run=False, active_processes={})
    assert [item["path"] for item in report["removed"]] == [str(equivalent)]
    assert different.is_dir()
    assert not equivalent.exists()
    assert _git_cmd(repo, "rev-parse", "t3/equivalent") == head


def test_gc_skips_busy_refinery_and_cleans_outside_lock(tmp_path, monkeypatch):
    repo = _init_repo(tmp_path.resolve() / "repo")
    manager = WorktreeManager(repo)
    tree = manager.create(repo.parent / "old", branch="t3/old")
    generated = tree / ".turbo"
    generated.mkdir()
    (generated / "cache").touch()
    with manager.lock():
        results = gc_worktrees(repo, dry_run=False, active_processes={})
        assert any(item["reason"] == "refinery_locked" for item in results["retained"])
        assert tree.is_dir()

    rmtree = shutil.rmtree
    cleaned = []

    def confirm_evacuated(path, *args, **kwargs):
        with manager.lock(blocking=False) as acquired:
            assert acquired
        assert path.parent == tree.parent
        assert not tree.exists()
        assert (path / tree.name / ".turbo" / "cache").is_file()
        assert all(item["worktree"] != str(tree) for item in manager._worktrees())
        cleaned.append(path)
        rmtree(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", confirm_evacuated)
        results = gc_worktrees(repo, dry_run=False, active_processes={})
    assert results["removed_count"] == 1
    assert len(cleaned) == 1 and not cleaned[0].exists()


def test_cli_t3_release_and_daemon_periodic_gc(tmp_path):
    root = tmp_path.resolve()
    repo = _init_repo(root / "t3-repo")
    releases = root / "t3-releases"
    releases.mkdir()
    shas = [f"bb000000000{i}" for i in range(5, 0, -1)]
    rels = [
        _make_release(releases, sha, marker_mtime=float((5 - idx) * 1000))
        for idx, sha in enumerate(shas)
    ]
    plist = _write_plist(
        root / "com.autoloop.t3-fork.plist",
        label="com.autoloop.t3-fork",
        working_dir=rels[0],
        program_args=["node", str(rels[0] / "apps/server/dist/bin.mjs")],
    )

    state_dir = root / "state"
    ledger = _make_ledger(state_dir, repo)
    manager = WorktreeManager(repo, default_branch="main")
    wt_old = manager.create(root / "wts" / "old", branch="t3/old")

    # 1. autoloop-t3-release gc defaults to --dry-run
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    preview_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "autoloop_engine.release.t3_server",
            "--repo",
            str(repo),
            "--launch-agent",
            str(plist),
            "--releases-dir",
            str(releases),
            "gc",
            "--include-worktrees",
            "--ledger",
            str(ledger.path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    preview_data = json.loads(preview_proc.stdout)
    assert preview_data["dry_run"] is True
    assert preview_data["summary"]["release_candidates"] == 2
    assert preview_data["summary"]["worktree_candidates"] == 1
    assert len(list(releases.iterdir())) == 5
    assert wt_old.is_dir()

    # 2. autoloop-t3-release gc --apply prunes to <= 3 releases and removes merged clean worktree
    apply_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "autoloop_engine.release.t3_server",
            "--repo",
            str(repo),
            "--launch-agent",
            str(plist),
            "--releases-dir",
            str(releases),
            "gc",
            "--apply",
            "--include-worktrees",
            "--ledger",
            str(ledger.path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    apply_data = json.loads(apply_proc.stdout)
    assert apply_data["dry_run"] is False
    assert apply_data["summary"]["release_removed"] == 2
    assert apply_data["summary"]["worktree_removed"] == 1
    assert len(list(releases.iterdir())) == 3
    assert not wt_old.exists()

    # 3. python -m autoloop_engine.release.gc standalone CLI with --report-out
    report_path = root / "report.json"
    cli_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "autoloop_engine.release.gc",
            "--releases-dir",
            str(releases),
            "--launch-agent",
            str(plist),
            "--repo",
            str(repo),
            "--ledger",
            str(ledger.path),
            "--report-out",
            str(report_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(cli_proc.stdout)["dry_run"] is True
    assert json.loads(report_path.read_text(encoding="utf-8"))["summary"]["release_retained"] == 3

    # 4. autoloop --state ... --project ... gc CLI subcommand
    autoloop_cli = Path(__file__).resolve().parents[1] / "src/autoloop_engine/cli/autoloop"
    engine_cli = subprocess.run(
        [
            str(autoloop_cli),
            "--state",
            str(state_dir),
            "--project",
            "proj-1",
            "--json",
            "gc",
            "--releases-dir",
            str(releases),
            "--launch-agent",
            str(plist),
        ],
        env={**env, "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(engine_cli.stdout)["dry_run"] is True

    # 5. Periodic GC honors the startup interval and defaults to worktree removal.
    wt_daemon = manager.create(root / "wts" / "daemon-old", branch="t3/daemon-old")
    old = time.time() - 600
    os.utime(wt_daemon / ".git", (old, old))
    deferred_settings = {
        "builder": {"provider": "codex", "model": "fixture", "effort": "high"},
        "verifier": {"provider": "codex", "model": "fixture", "effort": "high"},
        "gc_interval_seconds": 3600,
        "gc_releases_dir": str(releases),
        "gc_launch_agents": [str(plist)],
    }
    deferred_daemon = MultiProjectDaemon(
        ledger,
        state_dir,
        deferred_settings,
        "proj-1",
        all_projects=False,
        owner="local-owner",
    )
    deferred_daemon.tick()
    gc_report = state_dir / "gc-report.json"
    assert not gc_report.exists()

    settings = {**deferred_settings, "gc_run_on_start": True, "gc_apply": False}
    daemon = MultiProjectDaemon(
        ledger,
        state_dir,
        settings,
        "proj-1",
        all_projects=False,
        owner="local-owner",
    )
    daemon.tick()
    assert gc_report.is_file()
    report_json = json.loads(gc_report.read_text(encoding="utf-8"))
    assert report_json["dry_run"] is True
    assert report_json["summary"]["worktree_candidates"] == 1
    assert wt_daemon.is_dir()

    # Removing the explicit override applies Tier 1 after the cooldown.
    del daemon.settings["gc_apply"]
    daemon.tick()
    assert wt_daemon.is_dir()
    daemon._last_gc_monotonic = time.monotonic() - 7200
    daemon.tick()
    report_applied = json.loads(gc_report.read_text(encoding="utf-8"))
    assert report_applied["dry_run"] is False
    assert report_applied["summary"]["worktree_removed"] == 1
    assert not wt_daemon.exists()
    assert report_applied["releases"][0]["dry_run"] is True


def test_t3_server_finalize_gc_preview_preserves_new_release(tmp_path):
    root = tmp_path.resolve()
    repo = _init_repo(root / "repo")
    (repo / "package.json").write_text('{"engines": {"node": "26.13.1"}}\n', encoding="utf-8")
    (repo / "apps/server/src").mkdir(parents=True)
    (repo / "apps/server/src/bin.ts").write_text("base\n", encoding="utf-8")
    _git_cmd(repo, "add", "-A")
    _git_cmd(repo, "commit", "-qm", "server base")
    base = _git_cmd(repo, "rev-parse", "HEAD")
    _git_cmd(repo, "update-ref", "refs/heads/autoloop/integration", base)

    releases = root / "releases"
    base_dir = releases / base
    base_dir.mkdir(parents=True)
    (base_dir / "AUTOOLOOP_RELEASE").write_text(base + "\n", encoding="utf-8")
    (base_dir / "apps/server/src").mkdir(parents=True)
    (base_dir / "apps/server/src/bin.ts").write_text("base\n", encoding="utf-8")
    (base_dir / "apps/web/dist").mkdir(parents=True)
    (base_dir / "apps/web/dist/index.html").write_text("ok\n", encoding="utf-8")
    (base_dir / "node_modules").mkdir()
    (base_dir / "apps/server/node_modules").mkdir(parents=True)

    # Seed 3 older releases so finalize produces a 5th release
    for idx in range(1, 4):
        _make_release(releases, f"cc0000000000000000000000000000000000000{idx}", marker_mtime=float(idx * 100))

    plist = _write_plist(
        root / "formal.plist",
        label="com.autoloop.t3-fork",
        working_dir=base_dir,
        program_args=["node", str(base_dir / "apps/server/src/bin.ts")],
    )
    stage = root / "stage"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    base_cli = [
        sys.executable,
        "-m",
        "autoloop_engine.release.t3_server",
        "--repo",
        str(repo),
        "--launch-agent",
        str(plist),
        "--releases-dir",
        str(releases),
    ]

    (repo / "apps/server/src/bin.ts").write_text("next\n", encoding="utf-8")
    _git_cmd(repo, "add", "-A")
    _git_cmd(repo, "commit", "-qm", "candidate")
    cand = _git_cmd(repo, "rev-parse", "HEAD")

    prep = json.loads(
        subprocess.check_output(
            [*base_cli, "prepare", "--candidate", cand, "--staging-dir", str(stage)],
            env=env,
            text=True,
        )
    )
    _git_cmd(repo, "update-ref", "refs/heads/autoloop/integration", cand)
    fin = json.loads(
        subprocess.check_output(
            [
                *base_cli,
                "finalize",
                "--package",
                prep["package"],
                "--integrated-tip",
                cand,
                "--gc-preview",
            ],
            env=env,
            text=True,
        )
    )
    assert fin["status"] == "finalized"
    assert fin["gc"]["dry_run"] is True
    kept_reasons = {item["name"]: item["reason"] for item in fin["gc"]["retained"]}
    assert kept_reasons[base] == "running_launch_agent"
    assert kept_reasons[cand] == "pinned_release"
    assert fin["gc"]["candidate_count"] == 2
    assert len(list(releases.iterdir())) == 5

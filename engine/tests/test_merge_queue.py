"""Refinery regression checks against disposable Git repositories and SQLite."""

import fcntl
import json
import shlex
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest

from autoloop_engine.db.ledger import Ledger
from autoloop_engine.merge import refinery as refinery_module
from autoloop_engine.merge import worktree as worktree_module
from autoloop_engine.merge.refinery import Refinery
from autoloop_engine.merge.worktree import (
    INTEGRATION_BRANCH,
    INTEGRATION_REF,
    WorktreeManager,
)
from autoloop_engine.models import ProjectBot, TaskState


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def commit(path, message):
    git(path, "add", ".")
    git(path, "commit", "-m", message)
    return git(path, "rev-parse", "HEAD")


def edit(manager, path, branch, filename, content):
    manager.create(path, branch=branch)
    (path / filename).write_text(content)
    return commit(path, branch)


@pytest.fixture
def setup(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Synthetic Test")
    git(repo, "config", "user.email", "test@example.invalid")
    (repo / "provider.txt").write_text("old")
    (repo / "consumer.txt").write_text("compat")
    (repo / ".gitignore").write_text("ignored.log\n")
    base = commit(repo, "verified baseline")
    git(repo, "branch", INTEGRATION_BRANCH, base)
    manager = WorktreeManager(repo, protected_paths=(tmp_path / "protected-runtime",))
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_project(
        ProjectBot(
            "project",
            "project",
            "Project",
            "synthetic",
            str(repo),
            "main",
            INTEGRATION_BRANCH,
        )
    )
    return manager, ledger, Refinery(ledger, manager, tmp_path / "evidence"), base


def create_task(ledger, task_id, state):
    task = ledger.create_task(task_id, "project", task_id)
    for target in (
        TaskState.TODO,
        TaskState.READY,
        TaskState.IN_PROGRESS,
        TaskState.IN_REVIEW,
    ):
        task = ledger.transition_task(task_id, target, expected_version=task.version)
        if target == state:
            return task
    raise ValueError(state)


def add_review(ledger, task_id, sha):
    task = create_task(ledger, task_id, TaskState.IN_REVIEW)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.execute(
            """
            INSERT INTO evidences (id, task_id, spec_version, kind, commit_sha, passed, summary)
            VALUES (?, ?, ?, 'independent_review', ?, 1, 'synthetic independent review')
            """,
            (f"review-{task_id}", task_id, task.spec_version, sha),
        )
    return task


def add_dependency(ledger, downstream, *blockers):
    create_task(ledger, downstream, TaskState.TODO)
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.executemany(
            "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
            [(downstream, blocker) for blocker in blockers],
        )


def evidence(ledger, result):
    with closing(sqlite3.connect(ledger.path)) as db:
        sha, path, passed, summary = db.execute(
            "SELECT commit_sha, artifact_path, passed, summary FROM evidences WHERE id = ?",
            (result.evidence_id,),
        ).fetchone()
    assert Path(path) == result.log_path and Path(path).is_file()
    return sha, passed, json.loads(summary)


def merge(refinery, task, sha, assertion):
    return refinery.merge(
        task.id,
        expected_version=task.version,
        head_commit=sha,
        review_evidence_id=f"review-{task.id}",
        assertions=[assertion],
    )


def python(code):
    return [sys.executable, "-I", "-B", "-c", code]


def assert_worktree_removed(manager, path):
    assert not path.exists()
    assert f"worktree {path}" not in git(manager.repo, "worktree", "list", "--porcelain")


def test_disjoint_changes_pass_alone_but_combined_contract_rejects_b(setup, tmp_path):
    manager, ledger, refinery, base = setup
    a_path, b_path = tmp_path / "branch-a", tmp_path / "branch-b"
    a_sha = edit(manager, a_path, "a", "provider.txt", "new")
    b_sha = edit(manager, b_path, "b", "consumer.txt", "legacy-only")
    assert git(manager.repo, "diff", "--name-only", base, a_sha) == "provider.txt"
    assert git(manager.repo, "diff", "--name-only", base, b_sha) == "consumer.txt"
    contract = python(
        "from pathlib import Path\n"
        "provider = Path('provider.txt').read_text()\n"
        "consumer = Path('consumer.txt').read_text()\n"
        "print(f'{provider=}, {consumer=}', flush=True)\n"
        "assert provider == 'old' or consumer == 'compat', "
        "'new provider requires a compatible consumer'\n"
    )
    for path, sha, values in (
        (a_path, a_sha, "provider='new', consumer='compat'"),
        (b_path, b_sha, "provider='old', consumer='legacy-only'"),
    ):
        assert git(path, "rev-parse", "HEAD") == sha
        single = subprocess.run(
            contract, cwd=path, check=True, capture_output=True, text=True
        )
        (tmp_path / f"{path.name}-standalone.log").write_text(single.stdout)
        assert single.stdout.strip() == values

    a, b = add_review(ledger, "a", a_sha), add_review(ledger, "b", b_sha)
    add_dependency(ledger, "after-a", "a")
    add_dependency(ledger, "after-both", "a", "b")
    promoted = merge(refinery, a, a_sha, contract)
    assert promoted.status == "promoted" and promoted.verified_base == base
    assert git(
        manager.repo, "rev-list", "--parents", "-n", "1", promoted.candidate_sha
    ) == (f"{promoted.candidate_sha} {base} {a_sha}")
    assert evidence(ledger, promoted)[:2] == (promoted.candidate_sha, 1)
    assert_worktree_removed(manager, promoted.worktree)
    assert ledger.get_task("a").state == TaskState.DONE
    assert ledger.get_task("after-a").state == TaskState.READY
    assert ledger.get_task("after-both").state == TaskState.TODO

    rejected = merge(refinery, b, b_sha, contract)
    assert rejected.status == "assertion_failed"
    assert rejected.verified_base == manager.verified_base() == promoted.candidate_sha
    assert_worktree_removed(manager, rejected.worktree)
    assert git(manager.repo, "rev-list", "--parents", "-n", "1", rejected.candidate_sha) == (
        f"{rejected.candidate_sha} {promoted.candidate_sha} {b_sha}"
    )
    assert not manager.is_ancestor(b_sha, manager.verified_base())
    log = rejected.log_path.read_text()
    assert "provider='new', consumer='legacy-only'" in log
    assert "AssertionError: new provider requires a compatible consumer" in log
    assert "assertion_returncode 1" in log
    sha, passed, details = evidence(ledger, rejected)
    assert (sha, passed) == (rejected.candidate_sha, 0)
    assert details["verified_base"] == promoted.candidate_sha
    assert details["head_commit"] == b_sha
    assert details["status"] == "assertion_failed"
    assert ledger.get_task("b").state == TaskState.IN_PROGRESS
    assert ledger.get_task("after-both").state == TaskState.TODO


def test_compare_and_swap_preserves_external_winner(setup, tmp_path, monkeypatch):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    winner = edit(
        manager, tmp_path / "winner", "winner", "winner.txt", "outside writer"
    )
    task = add_review(ledger, "task", head)
    add_dependency(ledger, "downstream", task.id)
    original_git = refinery_module._git

    def git_with_race(path, *args, **kwargs):
        if args[0] == "update-ref":
            assert manager.verified_base() == base
            git(manager.repo, "update-ref", INTEGRATION_REF, winner, base)
        return original_git(path, *args, **kwargs)

    monkeypatch.setattr(refinery_module, "_git", git_with_race)
    result = merge(refinery, task, head, python("print('assertion passed')"))
    assert result.status == "cas_failed"
    assert result.verified_base == base
    assert manager.verified_base() == winner
    assert_worktree_removed(manager, result.worktree)
    assert evidence(ledger, result)[:2] == (result.candidate_sha, 0)
    assert ledger.get_task(task.id).state == TaskState.IN_PROGRESS
    assert ledger.get_task("downstream").state == TaskState.TODO
    log = result.log_path.read_text()
    assert "assertion passed" in log
    assert winner in log and f"expected {base}" in log


@pytest.mark.parametrize("keeps_candidate", [False, True], ids=["fork", "fast-forward"])
def test_after_cas_ledger_uses_actual_integration(
    setup, tmp_path, monkeypatch, keeps_candidate
):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    task = add_review(ledger, "task", head)
    add_dependency(ledger, "downstream", task.id)
    advance = refinery._advance
    finish = refinery._finish
    remove = manager._remove_temporary
    outside_tip = None
    expected = "promoted" if keeps_candidate else "baseline_diverged"

    def move_ref_after_cas(attempt, details, log):
        nonlocal outside_tip
        assert advance(attempt, details, log) == "promoted"
        candidate = details["candidate_sha"]
        assert (
            git(manager.repo, "rev-parse", refinery._receipt_ref(attempt)) == candidate
        )
        parent = candidate if keeps_candidate else base
        outside_tip = git(
            manager.repo,
            "commit-tree",
            f"{parent}^{{tree}}",
            "-p",
            parent,
            "-m",
            "outside",
        )
        git(manager.repo, "update-ref", INTEGRATION_REF, outside_tip, candidate)
        return "promoted"

    def try_moving_ref_at_end_of_ledger_write(*args):
        finish(*args)
        writer = subprocess.run(
            [
                "git",
                "-C",
                str(manager.repo),
                "update-ref",
                INTEGRATION_REF,
                base,
                outside_tip,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert writer.returncode != 0
        assert "cannot lock ref" in writer.stderr
        assert ledger.get_task(task.id).state == TaskState.MERGING
        assert ledger.get_task("downstream").state == TaskState.TODO

    def remove_after_ledger_commit(path):
        with closing(ledger._connect()) as db:
            [row] = db.execute("SELECT summary FROM evidences WHERE id = ?", (path.parent.name,))
        assert json.loads(row["summary"])["status"] == expected
        with (manager.common_dir / "autoloop-refinery.lock").open("ab") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        remove(path)

    monkeypatch.setattr(refinery, "_advance", move_ref_after_cas)
    monkeypatch.setattr(refinery, "_finish", try_moving_ref_at_end_of_ledger_write)
    monkeypatch.setattr(manager, "_remove_temporary", remove_after_ledger_commit)
    result = merge(refinery, task, head, python("assert True"))
    assert result.status == expected
    assert_worktree_removed(manager, result.worktree)
    assert manager.verified_base() == outside_tip
    assert manager.is_ancestor(result.candidate_sha, outside_tip) == keeps_candidate
    assert f'integration_at_finalize "{outside_tip}"' in result.log_path.read_text()

    reopened = Ledger(ledger.path)
    Refinery(reopened, manager, tmp_path / "reopened").recover()
    sha, passed, summary = evidence(reopened, result)
    assert (sha, passed, summary["status"]) == (
        result.candidate_sha,
        keeps_candidate,
        expected,
    )
    assert reopened.get_task(task.id).state == (
        TaskState.DONE if keeps_candidate else TaskState.IN_PROGRESS
    )
    assert reopened.get_task("downstream").state == (
        TaskState.READY if keeps_candidate else TaskState.TODO
    )
    git(manager.repo, "update-ref", INTEGRATION_REF, outside_tip, outside_tip)


def test_same_repo_serializes_from_sibling_worktrees(setup, tmp_path, monkeypatch):
    manager, ledger, refinery, base = setup
    a_path = tmp_path / "a"
    a_sha = edit(manager, a_path, "a", "provider.txt", "new")
    b_sha = edit(manager, tmp_path / "b", "b", "consumer.txt", "new")
    sibling = Refinery(ledger, WorktreeManager(a_path), tmp_path / "sibling-evidence")
    first, second = add_review(ledger, "a", a_sha), add_review(ledger, "b", b_sha)
    first_checking, second_submitted, release_first = Event(), Event(), Event()
    original = refinery._validate

    def hold_first(*args):
        first_checking.set()
        assert release_first.wait(10)
        return original(*args)

    def submit_second():
        second_submitted.set()
        return merge(sibling, second, b_sha, python("assert True"))

    monkeypatch.setattr(refinery, "_validate", hold_first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(merge, refinery, first, a_sha, python("assert True"))
        try:
            assert first_checking.wait(10)
            b = pool.submit(submit_second)
            assert second_submitted.wait(10)
            assert ledger.get_task("b").state == TaskState.IN_REVIEW
        finally:
            release_first.set()
        a_result, b_result = a.result(timeout=10), b.result(timeout=10)
    assert a_result.status == b_result.status == "promoted"
    assert a_result.verified_base == base
    assert b_result.verified_base == a_result.candidate_sha
    assert manager.verified_base() == b_result.candidate_sha


def test_interrupted_git_checkout_retries_exact_head_without_holding_refinery_lock(
    setup, tmp_path, monkeypatch
):
    manager, _, _, base = setup
    source = tmp_path / "task"
    manager.create(source, branch="candidate")
    (source / ".gitattributes").write_text("provider.txt filter=stall\n")
    (source / "provider.txt").write_text("original candidate")
    head = commit(source, "candidate to recover")

    started = tmp_path / "filter-started"
    filter_script = tmp_path / "smudge.py"
    filter_script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        "data = sys.stdin.buffer.read()\n"
        f"marker = Path({str(started)!r})\n"
        "if not marker.exists():\n"
        "    Path('partial.txt').touch()\n"
        "    marker.touch()\n"
        "    time.sleep(60)\n"
        "sys.stdout.buffer.write(data)\n"
    )
    git(manager.repo, "config", "filter.stall.smudge", shlex.join([sys.executable, str(filter_script)]))
    git(manager.repo, "config", "filter.stall.clean", "cat")
    git(manager.repo, "config", "filter.stall.required", "true")
    monkeypatch.setattr(worktree_module, "DETACHED_CHECKOUT_TIMEOUT", 2)

    destination = tmp_path / "review"
    with ThreadPoolExecutor(max_workers=1) as pool:
        review = pool.submit(manager.create_review, destination, head)
        deadline = monotonic() + 2
        while not started.exists() and not review.done() and monotonic() < deadline:
            sleep(0.01)
        assert started.exists() and not destination.exists()
        with (manager.common_dir / "autoloop-refinery.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (manager.common_dir / "autoloop-checkout.lock").open("ab") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert review.result(timeout=10) == destination

    (record,) = tmp_path.glob(".checkout-*/checkout.json")
    failure = json.loads(record.read_text())
    partial = Path(failure["checkout"])
    assert failure["phase"] == "materialize"
    assert failure["commit"] == git(partial, "rev-parse", "HEAD") == head
    assert "Git timed out" in failure["error"]
    assert (partial / "partial.txt").is_file()
    assert not Path(git(partial, "rev-parse", "--path-format=absolute", "--git-path", "index")).exists()
    assert manager.cleanup(partial, is_active=lambda _: False) == "protected"
    assert git(destination, "rev-parse", "HEAD") == head
    assert git(destination, "status", "--porcelain") == ""
    assert (destination / "provider.txt").read_text() == "original candidate"
    assert not (destination / "partial.txt").exists()
    assert manager.verified_base() == base
    assert git(source, "rev-parse", "HEAD") == head


def test_git_conflict_records_unmerged_files_and_removes_candidate(
    setup, tmp_path
):
    manager, ledger, refinery, base = setup
    a = edit(manager, tmp_path / "a", "a", "provider.txt", "first")
    b = edit(manager, tmp_path / "b", "b", "provider.txt", "second")
    accepted = merge(refinery, add_review(ledger, "a", a), a, python("assert True"))
    result = merge(
        refinery, add_review(ledger, "b", b), b, python("raise AssertionError")
    )
    assert accepted.verified_base == base
    assert result.status == "conflict" and result.candidate_sha is None
    assert manager.verified_base() == accepted.candidate_sha
    assert_worktree_removed(manager, result.worktree)
    log = result.log_path.read_text()
    assert "CONFLICT (content): Merge conflict in provider.txt" in log
    assert "assertion_returncode" not in log
    assert evidence(ledger, result)[:2] == (b, 0)
    assert ledger.get_task("b").state == TaskState.IN_PROGRESS


def test_rewound_baseline_finalizes_without_leaving_candidate(setup, tmp_path):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    task = add_review(ledger, "task", head)
    result = refinery.merge(
        task.id, expected_version=task.version, head_commit=head,
        review_evidence_id=f"review-{task.id}", assertions=[python("raise AssertionError")],
        required_base_ancestor=head,
    )
    assert result.status == "baseline_rewound"
    assert evidence(ledger, result)[2]["status"] == "baseline_rewound"
    assert 'result "baseline_rewound"' in result.log_path.read_text()
    assert_worktree_removed(manager, result.worktree)
    assert manager.verified_base() == base


@pytest.mark.parametrize("after_cas", [False, True], ids=["before-cas", "after-cas"])
def test_recovery_reconciles_interrupted_git_and_sqlite(
    setup, tmp_path, monkeypatch, after_cas
):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    task = add_review(ledger, "task", head)
    add_dependency(ledger, "downstream", task.id)
    original = refinery._advance

    def interrupted(*args):
        if after_cas:
            assert original(*args) == "promoted"
        raise RuntimeError("synthetic loss before ledger write")

    monkeypatch.setattr(refinery, "_advance", interrupted)
    with pytest.raises(RuntimeError, match="synthetic loss"):
        merge(refinery, task, head, python("assert True"))
    assert ledger.get_task(task.id).state == TaskState.MERGING
    assert ledger.get_task("downstream").state == TaskState.TODO
    assert (manager.verified_base() != base) == after_cas
    [path] = refinery.evidence_dir.glob("*/candidate")
    assert f"worktree {path}" in git(manager.repo, "worktree", "list", "--porcelain")
    refinery.recover()
    assert_worktree_removed(manager, path)
    expected_state = TaskState.DONE if after_cas else TaskState.IN_PROGRESS
    assert ledger.get_task(task.id).state == expected_state
    assert ledger.get_task("downstream").state == (
        TaskState.READY if after_cas else TaskState.TODO
    )
    refinery.recover()
    assert ledger.get_task(task.id).state == expected_state


def test_refuses_review_for_a_different_commit_and_stale_task_version(setup, tmp_path):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    task = add_review(ledger, "task", base)
    with pytest.raises(ValueError, match="exact head and spec"):
        merge(refinery, task, head, python("assert True"))
    with pytest.raises(RuntimeError, match="expected version"):
        merge(refinery, replace(task, version=1), base, python("assert True"))
    assert ledger.get_task(task.id) == task
    assert manager.verified_base() == base


def test_changed_candidate_is_not_promoted(setup, tmp_path):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    result = merge(
        refinery,
        add_review(ledger, "task", head),
        head,
        python("from pathlib import Path; Path('provider.txt').write_text('untested')"),
    )
    assert result.status == "candidate_changed"
    assert_worktree_removed(manager, result.worktree)
    assert "candidate_changed" in result.log_path.read_text()
    assert manager.verified_base() == base
    assert evidence(ledger, result)[:2] == (result.candidate_sha, 0)


def test_spec_revision_during_assertions_fences_old_candidate(
    setup, tmp_path, monkeypatch
):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    task = add_review(ledger, "task", head)
    add_dependency(ledger, "downstream", task.id)
    validate = refinery._validate

    def revise_after_validation(*args):
        assert validate(*args) == "verified"
        merging = ledger.get_task(task.id)
        ledger.revise_task(
            task.id,
            expected_version=merging.version,
            changed_by="test",
            change_reason="new spec",
            diff={"contract": "revised"},
        )
        return "verified"

    monkeypatch.setattr(refinery, "_validate", revise_after_validation)
    result = merge(refinery, task, head, python("assert True"))
    assert result.status == "stale_task"
    assert manager.verified_base() == base
    assert evidence(ledger, result)[:2] == (result.candidate_sha, 0)
    current = ledger.get_task(task.id)
    assert current.state == TaskState.IN_PROGRESS and current.spec_version == 2
    assert ledger.get_task("downstream").state == TaskState.TODO


def test_preserves_checked_out_integration_worktree(setup, tmp_path):
    manager, ledger, refinery, base = setup
    head = edit(manager, tmp_path / "task", "task", "provider.txt", "new")
    integration = tmp_path / "integration"
    git(manager.repo, "worktree", "add", str(integration), INTEGRATION_BRANCH)
    result = merge(
        refinery, add_review(ledger, "task", head), head, python("assert True")
    )
    assert result.status == "integration_checked_out"
    assert manager.verified_base() == git(integration, "rev-parse", "HEAD") == base
    assert git(integration, "status", "--porcelain") == ""
    assert manager.cleanup(integration, is_active=lambda _: False) == "protected"
    assert evidence(ledger, result)[:2] == (result.candidate_sha, 0)


def test_four_cleanup_checks_preserve_work_and_delete_only_clean_integrated(
    setup, tmp_path
):
    manager, _, _, base = setup
    paths = {
        name: tmp_path / name
        for name in (
            "safe",
            "tracked",
            "untracked",
            "ignored",
            "active",
            "unknown",
            "unmerged",
            "production-only",
            "protected-runtime",
            "protected-branch",
            "locked",
        )
    }
    for name in (
        "safe",
        "tracked",
        "untracked",
        "ignored",
        "active",
        "unknown",
        "protected-runtime",
        "locked",
    ):
        manager.create(paths[name], branch=name)
    (paths["tracked"] / "consumer.txt").write_text("local edits")
    (paths["untracked"] / "new.txt").write_text("new work")
    (paths["ignored"] / "ignored.log").write_text("retained evidence")
    unmerged = edit(manager, paths["unmerged"], "unmerged", "provider.txt", "unmerged")
    git(manager.repo, "branch", "master", base)
    git(manager.repo, "worktree", "add", str(paths["protected-branch"]), "master")
    git(manager.repo, "worktree", "lock", str(paths["locked"]))

    (manager.repo / "provider.txt").write_text("production only")
    production = commit(manager.repo, "commit on main outside integration")
    manager.create(
        paths["production-only"], branch="production", production_commit=production
    )
    review = manager.create_review(tmp_path / "standalone-review", unmerged)
    assert git(review, "rev-parse", "HEAD") == unmerged
    assert git(review, "branch", "--show-current") == ""
    assert git(paths["production-only"], "rev-parse", "HEAD") == production
    assert git(paths["safe"], "rev-parse", "HEAD") == base

    def is_active(path):
        if path == paths["unknown"]:
            return None
        return path == paths["active"]

    expected = {
        "tracked": "dirty",
        "untracked": "dirty",
        "ignored": "dirty",
        "active": "active_or_unknown",
        "unknown": "active_or_unknown",
        "unmerged": "unmerged",
        "production-only": "unmerged",
        "protected-runtime": "protected",
        "protected-branch": "protected",
        "locked": "protected",
    }
    for key, reason in expected.items():
        assert manager.cleanup(paths[key], is_active=is_active) == reason
        assert paths[key].is_dir()
    assert manager.cleanup(manager.repo, is_active=is_active) == "protected"
    assert manager.cleanup(paths["safe"], is_active=is_active) == "removed"
    assert not paths["safe"].exists()
    assert git(manager.repo, "rev-parse", "refs/heads/safe") == base


@pytest.mark.parametrize("change", ["head", "integration", "protection"])
def test_cleanup_rechecks_git_after_worker_finishes(setup, tmp_path, change):
    manager, _, _, base = setup
    integrated = edit(
        manager, tmp_path / "source", "source", "provider.txt", "integrated"
    )
    git(manager.repo, "update-ref", INTEGRATION_REF, integrated, base)
    review = manager.create_review(tmp_path / "review", integrated)
    actual_head = integrated

    def finish_work(path):
        nonlocal actual_head
        assert path == review
        if change == "head":
            (path / "provider.txt").write_text("final local result")
            actual_head = commit(path, "last worker commit")
        elif change == "integration":
            git(manager.repo, "update-ref", INTEGRATION_REF, base, integrated)
        else:
            git(manager.repo, "worktree", "lock", str(path))
        assert git(path, "status", "--porcelain") == ""
        return False

    assert manager.cleanup(review, is_active=finish_work) == (
        "protected" if change == "protection" else "unmerged"
    )
    assert git(review, "rev-parse", "HEAD") == actual_head
    assert str(review) in git(manager.repo, "worktree", "list", "--porcelain")
    if change != "protection":
        assert not manager.is_ancestor(actual_head, manager.verified_base())

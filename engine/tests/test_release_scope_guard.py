import os
import subprocess
from pathlib import Path

import pytest

from autoloop_engine.release import PendingRelease, ReleaseApproval, check_release_scope
from autoloop_engine.release import scope_guard as guard

ENV = "fixture-staging"
BASE = "a" * 40
FIRST = "b" * 40
SECOND = "c" * 40


def _pending(candidate, base=BASE):
    return PendingRelease(ENV, base, candidate)


def _approval(candidate, scopes):
    return ReleaseApproval(ENV, candidate, scopes)


def _check(repo, base, candidate, pending, approvals):
    return check_release_scope(
        repo,
        target_environment=ENV,
        deployed_base_sha=base,
        candidate_sha=candidate,
        pending_candidates=pending,
        approvals=approvals,
    )


@pytest.fixture
def memory_history(monkeypatch):
    changes = {
        FIRST: {FIRST: frozenset({"fix.py"})},
        SECOND: {SECOND: frozenset({"other.py"})},
    }

    class History:
        def __init__(self, repo):
            assert repo == "memory"

        def changes(self, base, candidate):
            assert base == BASE
            return changes[candidate]

    monkeypatch.setattr(guard, "_GitHistory", History)
    return changes


@pytest.mark.parametrize(
    ("candidate", "pending", "approvals"),
    [
        ("HEAD", [_pending(FIRST)], []),
        (FIRST, None, []),
        (FIRST, [], []),
        (FIRST, [_pending(SECOND)], []),
        (FIRST, [_pending(FIRST), _pending(FIRST)], []),
        (FIRST, [PendingRelease("another-env", BASE, FIRST)], []),
        (FIRST, [_pending(FIRST)], None),
        (FIRST, [_pending(FIRST)], [ReleaseApproval("another-env", FIRST, {})]),
        (FIRST, [_pending(FIRST)], [_approval(FIRST, {}), _approval(FIRST, {})]),
    ],
)
def test_rejects_incomplete_or_mismatched_snapshot(
    monkeypatch, candidate, pending, approvals
):
    def unexpected_git(_repo):
        pytest.fail("invalid snapshot should be rejected before reading Git")

    monkeypatch.setattr(guard, "_GitHistory", unexpected_git)
    decision = _check("memory", BASE, candidate, pending, approvals)
    assert not decision.allowed
    assert decision.problems


@pytest.mark.parametrize(
    "paths", [None, [], "fix.py", ["/fix.py"], ["src/../fix.py"], ["*.py"]]
)
def test_missing_invalid_and_nonliteral_scopes_block(memory_history, paths):
    decision = _check(
        "memory", BASE, FIRST, [_pending(FIRST)], [_approval(FIRST, {FIRST: paths})]
    )
    assert not decision.allowed
    (audit,) = decision.audits
    assert audit.unapproved_paths_by_commit == ((FIRST, ("fix.py",)),)


def test_candidate_approval_cannot_borrow_another_candidates_scope(memory_history):
    pending = [_pending(FIRST)]
    unrelated = _approval(SECOND, {FIRST: {"fix.py"}})
    decision = _check("memory", BASE, FIRST, pending, [unrelated])
    assert not decision.allowed
    assert decision.audits[0].unapproved_commits == (FIRST,)

    extra_commit = _approval(FIRST, {FIRST: {"fix.py"}, SECOND: {"other.py"}})
    decision = _check("memory", BASE, FIRST, pending, [extra_commit])
    assert not decision.allowed
    assert "absent from Git range" in decision.audits[0].problems[0]


def test_stale_pending_base_blocks_even_when_selected_candidate_is_valid(
    memory_history,
):
    approval = _approval(FIRST, {FIRST: {"fix.py"}})
    decision = _check(
        "memory", BASE, FIRST, [_pending(FIRST), _pending(SECOND, FIRST)], [approval]
    )
    assert not decision.allowed
    assert decision.audits[0].candidate_sha == FIRST
    assert decision.problems == (
        f"pending candidate {SECOND} uses base {FIRST}, expected deployed base {BASE}; "
        "recombine on the deployed base",
    )


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
            env=env,
            text=True,
        ).strip()

    def commit(message, files):
        for name, contents in files.items():
            path = repo / name
            if contents is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents)
        git("add", "--all")
        git("commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "--initial-branch=main", "--template=")
    git("config", "user.name", "Local Release Scope Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("config", "commit.gpgsign", "false")
    return repo, git, commit


@pytest.mark.slow
def test_real_git_exact_approval_and_precise_smuggled_commits_and_paths(git_repo):
    repo, git, commit = git_repo
    original_name = "fix/old name.py"
    renamed = "fix/new\r\nname.py"
    base = commit("deployed", {original_name: "old", "base.py": "baseline"})
    approved = commit("approved rename", {original_name: None, renamed: "old"})
    good_scope = _approval(approved, {approved: {original_name, renamed}})
    good = _check(repo, base, approved, [_pending(approved, base)], [good_scope])
    assert good.allowed
    (audit,) = good.audits
    assert audit.commits == (approved,)
    assert audit.changed_paths == (renamed, original_name)

    login = "login/new.py"
    chat = "wecom/unapproved.py"
    smuggled = commit("unapproved login", {login: "login"})
    candidate = commit(
        "approved fix and unapproved chat", {renamed: "fixed", chat: "chat"}
    )
    scope = _approval(candidate, {approved: {renamed}, candidate: {renamed}})
    before = git("show-ref")
    rejected = _check(repo, base, candidate, [_pending(candidate, base)], [scope])
    assert not rejected.allowed
    (audit,) = rejected.audits
    assert audit.unapproved_commits == (smuggled,)
    assert dict(audit.unapproved_paths_by_commit) == {
        approved: (original_name,),
        smuggled: (login,),
        candidate: (chat,),
    }
    assert git("show-ref") == before
    assert not git("status", "--porcelain")


@pytest.mark.slow
def test_real_git_coverage_conflict_and_exact_recombined_approval(git_repo):
    repo, git, commit = git_repo
    base = commit("deployed", {"base.py": "baseline"})
    first = commit("first approved fix", {"left.py": "left fix"})
    git("checkout", "-qb", "second", base)
    second = commit("second approved fix", {"right.py": "right fix"})
    first_approval = _approval(first, {first: {"left.py"}})
    second_approval = _approval(second, {second: {"right.py"}})
    pending = [_pending(first, base), _pending(second, base)]
    approvals = [first_approval, second_approval]

    rejected = _check(repo, base, first, pending, approvals)
    assert not rejected.allowed
    assert rejected.coverage_conflicts == (
        guard.CoverageConflict(first, second, (second,), (first,)),
    )
    assert all(
        not audit.problems and not audit.unapproved_commits for audit in rejected.audits
    )
    assert "recombine on the deployed base" in rejected.problems[0]

    git("merge", "-q", "--no-ff", "-m", "recombined release", first)
    combined = git("rev-parse", "HEAD")
    combined_pending = [_pending(combined, base)]
    before = git("show-ref")
    unapproved = _check(repo, base, combined, combined_pending, approvals)
    assert not unapproved.allowed
    assert "exact candidate" in unapproved.audits[0].problems[0]
    # The first-parent diff only contains left.py. The other parent must be checked too.
    partial_scope = _approval(
        combined, {first: {"left.py"}, second: {"right.py"}, combined: {"left.py"}}
    )
    partial = _check(repo, base, combined, combined_pending, [partial_scope])
    assert not partial.allowed
    assert partial.audits[0].unapproved_paths_by_commit == ((combined, ("right.py",)),)
    combined_approval = _approval(
        combined,
        {first: {"left.py"}, second: {"right.py"}, combined: {"left.py", "right.py"}},
    )
    still_pending = _check(
        repo,
        base,
        combined,
        [*pending, *combined_pending],
        [*approvals, combined_approval],
    )
    assert not still_pending.allowed
    assert still_pending.coverage_conflicts

    # The caller's updated inventory now reflects formal replacement of both old candidates.
    allowed = _check(repo, base, combined, combined_pending, [combined_approval])
    assert allowed.allowed
    (audit,) = allowed.audits
    assert set(audit.commits) == {first, second, combined}
    assert audit.changed_paths == ("left.py", "right.py")
    assert git("show-ref") == before
    assert not git("status", "--porcelain")
    assert Path(repo, "left.py").read_text() == "left fix"
    assert Path(repo, "right.py").read_text() == "right fix"

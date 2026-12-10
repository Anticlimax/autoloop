import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from autoloop_engine.review_policy.evidence import (
    FAILURE_SUMMARY_BYTES,
    CommandEvidence,
    MachineEvidencePacket,
    collect_command_evidence,
    collect_git_evidence,
)
from autoloop_engine.review_policy.policy import (
    BaselineDriftEvidence,
    BudgetPolicy,
    FailureStreak,
    ReviewAction,
    ReviewFinding,
    Severity,
    evaluate_review_action,
    is_baseline_drift,
)

SCOPE = ("src/review", "tests/test_review_policy.py")
BASE = "a" * 40
UPSTREAM = "b" * 40
MICRO = ReviewFinding(
    "assertion", Severity.P1_MICRO_FIX, "Off by one", ("src/review/a.py",), 30
)
NIT = ReviewFinding(
    "style", Severity.P2_NIT, "Prefer a different name", ("outside.py",), 200
)
BLOCKER = ReviewFinding("core", Severity.P0_BLOCKER, "Core assertion failed")
DRIFT = BaselineDriftEvidence(BASE, UPSTREAM, True, True, True, True, ("assertion",))


def review(findings=(), **overrides):
    options = {
        "write_scope": SCOPE,
        "budget": BudgetPolicy(max_turns=5, max_tokens=1000),
        "turns_used": 1,
        "tokens_used": 200,
        "micro_fix_attempts_used": 0,
        "max_micro_fix_attempts": 2,
    }
    return evaluate_review_action(findings, **(options | overrides))


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.mark.slow
def test_collect_git_evidence(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Review fixture")
    git(tmp_path, "config", "user.email", "review@example.test")
    git(tmp_path, "config", "diff.renames", "true")
    # Git pathnames may contain tabs and newlines even with core.quotePath enabled.
    src = tmp_path / "src" / "review"
    src.mkdir(parents=True)
    unusual = src / "a\tb\nc.txt"
    unusual.write_text("one\ntwo\n")
    original = tmp_path / "outside.txt"
    original.write_text("moved\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "dispatch")
    base = git(tmp_path, "rev-parse", "HEAD")

    unusual.write_text("one\nthree\nfour\n")
    original.rename(src / "renamed.txt")
    sibling = tmp_path / "src" / "review_other.py"
    sibling.write_text("sibling\n")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "candidate")
    head = git(tmp_path, "rev-parse", "HEAD")
    tree = git(tmp_path, "rev-parse", "HEAD^{tree}")
    unusual.write_text("uncommitted edit\n")
    (tmp_path / "untracked").touch()
    # Scope and receipt are anchored to the requested repo and committed HEAD.
    with monkeypatch.context() as env:
        env.setenv("GIT_DIR", str(tmp_path / "unrelated.git"))
        packet = collect_git_evidence(tmp_path, base, SCOPE)
    assert packet == collect_git_evidence(tmp_path, base, SCOPE)
    assert json.loads(json.dumps(packet.to_dict())) == {
        "base_commit": base,
        "head_commit": head,
        "tree_sha": tree,
        "changed_files": [
            "outside.txt",
            "src/review/a\tb\nc.txt",
            "src/review/renamed.txt",
            "src/review_other.py",
        ],
        "out_of_scope_files": ["outside.txt", "src/review_other.py"],
        "diff_line_count": 6,
        "binary_files": [],
        "commands": [],
    }
    empty = collect_git_evidence(tmp_path, "HEAD", ())
    assert empty.changed_files == empty.out_of_scope_files == ()
    assert empty.diff_line_count == 0
    with pytest.raises(subprocess.CalledProcessError):
        collect_git_evidence(tmp_path, "--not-a-ref", SCOPE)

    (src / "binary").write_bytes(b"a\0b")
    git(tmp_path, "add", "src/review/binary")
    git(tmp_path, "commit", "-qm", "binary candidate")
    binary = collect_git_evidence(tmp_path, head, SCOPE)
    assert binary.changed_files == binary.binary_files == ("src/review/binary",)
    assert binary.out_of_scope_files == ()
    assert binary.diff_line_count is None


@pytest.mark.slow
def test_collect_command_evidence(tmp_path):
    success = collect_command_evidence(
        (sys.executable, "-c", "print('successful output')"), tmp_path, 5
    )
    assert success == CommandEvidence(exit_code=0)
    failure = collect_command_evidence(
        (
            sys.executable,
            "-c",
            "import pathlib, sys; "
            "assert pathlib.Path.cwd() == pathlib.Path(sys.argv[1]); "
            "sys.stdout.write('x'*200_000); sys.stdout.flush(); "
            "sys.stderr.write('known failure'); sys.exit(5)",
            str(tmp_path.resolve()),
        ),
        tmp_path,
        5,
    )
    assert failure.exit_code == 5
    assert failure.failure_summary.endswith("known failure")
    assert len(failure.failure_summary) == FAILURE_SUMMARY_BYTES
    assert failure.truncated and not failure.timed_out
    packet = MachineEvidencePacket(
        BASE, UPSTREAM, BASE, (), (), 0, commands=(success, failure)
    )
    assert json.loads(json.dumps(packet.to_dict()))["commands"] == [
        success.to_dict(),
        failure.to_dict(),
    ]

    timeout = collect_command_evidence(
        (sys.executable, "-c", "import time; time.sleep(30)"), tmp_path, 0.2
    )
    assert timeout.timed_out
    assert timeout.exit_code is not None and timeout.exit_code != 0
    missing = collect_command_evidence((str(tmp_path / "missing"),), tmp_path, 5)
    assert missing.exit_code is None and "could not start" in missing.failure_summary


def test_nits_are_recorded_and_do_not_block():
    prior = FailureStreak(("previous",), 1)
    assert review((), failure_streak=prior).action == ReviewAction.APPROVE
    decision = review((NIT,), failure_streak=prior, max_micro_fix_attempts=0)
    assert decision.action == ReviewAction.APPROVE_WITH_NITS
    assert decision.nits == (NIT,)
    assert decision.failure_streak == FailureStreak()


@pytest.mark.parametrize(
    ("findings", "options", "action"),
    [
        ((MICRO, NIT), {}, ReviewAction.IN_PLACE_MICRO_FIX),
        (
            (replace(MICRO, paths=("tests/test_review_policy.py",)),),
            {},
            ReviewAction.IN_PLACE_MICRO_FIX,
        ),
        ((replace(MICRO, estimated_lines=31),), {}, ReviewAction.FULL_REJECT),
        (
            (MICRO, replace(MICRO, code="other", estimated_lines=1)),
            {},
            ReviewAction.FULL_REJECT,
        ),
        (
            (replace(MICRO, paths=("src/review/a.py", "src/review_other.py")),),
            {},
            ReviewAction.FULL_REJECT,
        ),
        (
            (replace(MICRO, paths=("src/review/../other.py",)),),
            {},
            ReviewAction.FULL_REJECT,
        ),
        (
            (replace(MICRO, paths=("src/review/a.py",)),),
            {"write_scope": ()},
            ReviewAction.FULL_REJECT,
        ),
        ((replace(MICRO, estimated_lines=None),), {}, ReviewAction.FULL_REJECT),
        ((replace(MICRO, paths=()),), {}, ReviewAction.FULL_REJECT),
        ((MICRO,), {"micro_fix_attempts_used": 1}, ReviewAction.IN_PLACE_MICRO_FIX),
        ((MICRO,), {"micro_fix_attempts_used": 2}, ReviewAction.FULL_REJECT),
        ((MICRO, BLOCKER), {}, ReviewAction.FULL_REJECT),
    ],
)
def test_micro_fix_limits_and_blocker_precedence(findings, options, action):
    assert review(findings, **options).action == action


def test_committed_scope_violation_blocks_even_with_only_nits():
    packet = MachineEvidencePacket(
        BASE, UPSTREAM, BASE, ("src/review_other.py",), (), 1
    )
    assert review((NIT,), candidate_evidence=packet).action == ReviewAction.FULL_REJECT


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        replace(DRIFT, integration_head=BASE),
        replace(DRIFT, dispatch_base_is_ancestor=False),
        replace(DRIFT, same_candidate_and_environment=False),
        replace(DRIFT, passed_on_dispatch_base=False),
        replace(DRIFT, failed_on_integration_head=False),
    ],
)
def test_head_movement_without_causal_comparison_is_not_drift(evidence):
    assert not is_baseline_drift(evidence)


def test_verified_drift_routes_to_rebase_and_does_not_spend_rejection_streak():
    prior = FailureStreak(("assertion",), 1)
    packet = MachineEvidencePacket(BASE, "c" * 40, BASE, ("src/review/a.py",), (), 1)
    assert is_baseline_drift(DRIFT)
    decision = review(
        (MICRO, NIT), baseline=DRIFT, failure_streak=prior, candidate_evidence=packet
    )
    assert decision.action == ReviewAction.REBASE_AND_MICRO_FIX
    assert decision.baseline_drift
    assert decision.failure_streak == prior
    assert not decision.requires_human

    over_limit = replace(MICRO, estimated_lines=31)
    for rejected in (over_limit, replace(MICRO, severity=Severity.P0_BLOCKER)):
        decision = review((rejected,), baseline=DRIFT, failure_streak=prior)
        assert decision.action == ReviewAction.FULL_REJECT
        assert decision.baseline_drift and decision.failure_streak == prior

    for wrong_base in (
        replace(DRIFT, failing_codes=("other",)),
        replace(DRIFT, dispatch_base="d" * 40),
    ):
        decision = review(
            (over_limit,),
            baseline=wrong_base,
            failure_streak=prior,
            candidate_evidence=packet,
        )
        assert not decision.baseline_drift
        assert decision.failure_streak.count == 2
        assert decision.requires_human


def test_completed_same_cause_rejections_stop_follow_up():
    first = review((BLOCKER,))
    second = review((BLOCKER,), failure_streak=first.failure_streak)
    assert first.action == second.action == ReviewAction.FULL_REJECT
    assert first.failure_streak == FailureStreak(("core",), 1)
    assert not first.requires_human and second.requires_human
    assert review(
        (MICRO,), baseline=DRIFT, failure_streak=second.failure_streak
    ).action == (ReviewAction.ESCALATE_HUMAN)
    separate = review(
        (replace(BLOCKER, code="other"),), failure_streak=first.failure_streak
    )
    assert separate.failure_streak == FailureStreak(("other",), 1)


@pytest.mark.parametrize(
    ("turns", "tokens"), [(5, 200), (6, 200), (1, 1000), (1, 1001)]
)
def test_each_budget_hard_stops_before_drift_or_human_routing(turns, tokens):
    decision = review((MICRO,), turns_used=turns, tokens_used=tokens, baseline=DRIFT)
    assert decision.action == ReviewAction.BUDGET_EXCEEDED
    assert (
        f"turns {turns}/5" in decision.reason
        and f"tokens {tokens}/1000" in decision.reason
    )
    assert decision.failure_streak == FailureStreak()

import json
import subprocess

from autoloop_engine.daemon.worker import _review_git_evidence


def test_review_receives_baseline_candidate_and_only_the_authorized_diff(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(tmp_path), *args], text=True, stderr=subprocess.STDOUT
        ).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Test")
    git("config", "user.email", "test@example.com")
    readme = tmp_path / "README.md"
    other = tmp_path / "other.md"
    readme.write_text("Original paragraph\n")
    other.write_text("Unrelated text\n")
    git("add", ".")
    git("commit", "--no-gpg-sign", "-m", "baseline")
    baseline = git("rev-parse", "HEAD")
    readme.write_text("Original paragraph\nExpected change\n")
    other.write_text("Outside authorized write scope\n")
    git("add", ".")
    git("commit", "--no-gpg-sign", "-m", "candidate")
    candidate = git("rev-parse", "HEAD")

    evidence = _review_git_evidence(
        tmp_path,
        {"write_scope_json": json.dumps(["README.md"])},
        {"base_commit": candidate},
        {"builder_base": baseline},
    )
    assert evidence["baseline_commit"] == baseline
    assert evidence["candidate_commit"] == candidate
    assert evidence["integration_pending_review"] is True
    assert " Original paragraph\n+Expected change\n" in evidence["scoped_diff"]
    assert "other.md" not in evidence["scoped_diff"]
    assert "Outside authorized write scope" not in evidence["scoped_diff"]

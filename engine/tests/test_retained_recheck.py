from types import SimpleNamespace

import pytest

from autoloop_engine.workspace_runs.retained_recheck import stopped_environment_candidate


@pytest.mark.parametrize("extra", ["", "FAILED tests/test_business.py::test_amount"])
def test_stopped_candidate_reopens_only_when_business_cases_never_ran(tmp_path, extra):
    reports = tmp_path / "workspace-reviews"
    reports.mkdir()
    evidence = reports / "checks.log"
    evidence.write_text(
        "\n".join((
            "E   subprocess.CalledProcessError: Command '['/opt/homebrew/bin/pg_ctl', 'start']'",
            "======= short test summary info =======",
            "ERROR tests/test_pricing.py::test_quote",
            extra,
        ))
    )
    ledger = SimpleNamespace(path=tmp_path / "ledger.sqlite3")
    row = {"state": "Blocked", "spec_version": 3, "archive": None}
    head = "a" * 40
    prior = {"head": head, "status": "failed", "failure_kind": "business",
             "candidate_spec_version": 3, "key": "start", "run": "run", "thread": "thread",
             "base": "b" * 40, "evidence": str(evidence)}
    policy = {
        "start_request": {"key": "start"},
        "workspace_run": {"status": "stopped", "repair_head": head, "thread": "thread", "key": "repair-start"},
        "first_delivery": {"head": head, "run": "run"},
        "execution_history": [prior],
    }
    if extra:
        with pytest.raises(ValueError, match="PostgreSQL"):
            stopped_environment_candidate(ledger, row, policy, head)
    else:
        result = stopped_environment_candidate(ledger, row, policy, head)
        assert result["head"] == head and result["failure_kind"] == "environment"
        assert prior["failure_kind"] == "business" and policy["workspace_run"]["status"] == "stopped"
        with pytest.raises(ValueError, match="同规格"):
            stopped_environment_candidate(ledger, {**row, "spec_version": 4}, policy, head)

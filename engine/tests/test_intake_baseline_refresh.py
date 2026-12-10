import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from test_panel_intake import FORM, KEY, RAW, _git
from test_panel_intake import loopback as loopback
from test_panel_intake import service as service

ENDPOINT = f"/api/intake/{KEY}"
CONFIRM = {"key": "2" * 32, "version": 1}
ACTIVATION = {
    "enabled": True,
    "key": "confirmed-start",
    "agent": "workspace:codex/explicitly-authorized",
    "profile": {"provider": "codex", "model": "explicitly-authorized", "effort": "medium"},
}


def _integrate(tmp_path, path):
    checkout = tmp_path / "integration"
    if not checkout.exists():
        _git(tmp_path / "repo", "worktree", "add", str(checkout), "autoloop/integration")
    (checkout / path).write_text("更新项目内容\n")
    _git(checkout, "add", "--", path)
    _git(checkout, "commit", "--no-gpg-sign", "-m", "Advance integration")
    return subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()


def _draft(loopback, form=FORM):
    body = {"key": KEY, "project": "engine", "original_request": RAW, "form": form}
    status, draft = loopback("/api/intake", body)
    assert status == 200, draft
    assert draft["plan"]["can_confirm"], draft["plan"]["issues"]
    return draft


def _policy(service, **policy):
    with service.ledger._write() as db:
        db.execute("UPDATE projects SET policy_json=?", (json.dumps(policy),))


def test_unrelated_integration_advance_reuses_confirmed_http_intent(service, loopback, tmp_path):
    _policy(service, auto_pickup=ACTIVATION, color="rose")
    draft = _draft(loopback, {
        **FORM, "clarification": "工作项：更新提示 (web/overview.ts)\n工作项：刷新项目 (srv/feed.py)",
    })
    baseline = _integrate(tmp_path, "srv/report.py")
    _policy(service, auto_pickup=ACTIVATION, color="blue", panel_checks=[
        {"paths": ["srv/report.py"], "argv": ["/usr/bin/true"]},
    ])
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(loopback, ENDPOINT + "/confirm", CONFIRM)
        second = workers.submit(loopback, ENDPOINT + "/confirm", CONFIRM)
        status, result = first.result()
        assert second.result() == (status, result)
    assert status == 200, result
    assert result["version"] == draft["version"]
    receipt = result["receipt"]
    assert receipt["confirmed_baseline"] == baseline != receipt["preview_baseline"]
    assert loopback(ENDPOINT) == (200, result)
    _integrate(tmp_path, "web/overview.ts")
    assert loopback(ENDPOINT + "/confirm", CONFIRM) == (200, result)

    with closing(service.ledger._connect()) as db:
        [snapshot] = db.execute("SELECT diff_json FROM task_revisions").fetchall()
        assert json.loads(snapshot[0])["baseline"] == receipt["preview_baseline"]
        [approval] = db.execute("SELECT exact_commit_sha FROM approvals").fetchall()
        assert approval[0] == baseline
        tasks = db.execute("SELECT policy_override_json FROM tasks WHERE source_type='panel_intake'").fetchall()
        assert len(tasks) == 3
        assert all(json.loads(task[0])["confirmed_execution"] == ACTIVATION for task in tasks)


@pytest.mark.parametrize("change", ["write path", "input file", "acceptance file", "model", "branch", "legacy draft"])
def test_scope_change_requires_repreview(service, loopback, tmp_path, change):
    _policy(service, auto_pickup=ACTIVATION)
    form = {
        **FORM, "clarification": "前置文件：srv/contract.json",
        "checks": [{"id": "acceptance", "method": "inspect", "target": "srv/report.py",
                    "operator": "contains", "expected": "报表刷新结果"}],
    }
    _draft(loopback, form)
    path = {"write path": "web/overview.ts", "input file": "srv/contract.json",
            "acceptance file": "srv/report.py"}.get(change, "unrelated.md")
    _integrate(tmp_path, path)
    if change == "model":
        _policy(service, auto_pickup={**ACTIVATION, "profile": {**ACTIVATION["profile"], "effort": "high"}})
    elif change == "branch":
        with service.ledger._write() as db:
            db.execute("UPDATE projects SET default_branch='alternative'")
    elif change == "legacy draft":
        with service.ledger._write() as db:
            db.execute("UPDATE task_revisions SET diff_json=json_remove(diff_json, '$.proposal.project_contract')")
    with pytest.raises(ValueError, match="re-preview"):
        service.confirm(KEY, CONFIRM)
    status, pending = loopback(ENDPOINT + "/confirm", CONFIRM)
    assert status == 400
    assert pending["code"] == "repreview_required"
    assert "re-preview" in pending["error"]
    assert loopback(ENDPOINT)[1]["receipt"] is None
    with closing(service.ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM approvals").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1
    if change == "write path":
        status, revised = loopback(ENDPOINT + "/revise", {
            "key": "3" * 32, "version": 1, "reason": "核对集成改动", "form": form,
        })
        assert status == 200 and revised["plan"]["can_confirm"], revised
        status, confirmed = loopback(ENDPOINT + "/confirm", {"key": "4" * 32, "version": 2})
        assert status == 200 and confirmed["receipt"], confirmed


def test_legacy_draft_confirms_on_original_baseline(service, loopback):
    _draft(loopback)
    with service.ledger._write() as db:
        db.execute("UPDATE task_revisions SET diff_json=json_remove(diff_json, '$.proposal.project_contract')")
    status, result = loopback(ENDPOINT + "/confirm", CONFIRM)
    assert status == 200 and result["receipt"], result
    assert result["receipt"]["confirmed_baseline"] == result["receipt"]["preview_baseline"]

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daemon_mcp import ASSERT, CLI, PROJECT, cli, direct_plan
from test_merge_queue import (
    add_review,
    commit,
    create_task,
    edit,
    evidence,
    merge,
    python,
)

from autoloop_engine.bots.context import role_template
from autoloop_engine.daemon.entry import endpoint
from autoloop_engine.daemon.inbox import DecisionInbox
from autoloop_engine.daemon.local import wake
from autoloop_engine.daemon.service import Daemon, Schedule
from autoloop_engine.daemon.worker import _execute_verification
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.db.schema import SCHEMA_SQL
from autoloop_engine.dispatch.dispatcher import Dispatcher
from autoloop_engine.merge import worktree as worktree_module
from autoloop_engine.merge.refinery import (
    pytest_coverage_gaps,
    pytest_partition,
    pytest_suites,
    suite_identity,
    tree_sha,
)
from autoloop_engine.merge.worktree import DetachedCheckoutError, _git
from autoloop_engine.models import RoleProfile, TaskState, VerificationTier, WorkerRole
from autoloop_engine.planner.validator import Criterion
from autoloop_engine.web_api.starts import StartUnavailable, request_start
from autoloop_engine.web_api.viewmodels import ViewModels, public_key
from autoloop_engine.web_api.workspace_runs import poll

pytest_plugins = ("test_bots_memory_drill", "test_daemon_mcp", "test_merge_queue")


@pytest.mark.parametrize(
    ("tier", "markers", "message"),
    [
        (VerificationTier.T0, (), "zero new unit tests"),
        (VerificationTier.T1, ("not slow",), "3–8 core new tests"),
        (VerificationTier.T2, ("not slow", "slow"), "core invariants"),
    ],
)
def test_tier_routes_suites_and_prompt(tier, markers, message, monkeypatch):
    from autoloop_engine.merge import refinery

    monkeypatch.setattr(
        refinery,
        "_git",
        lambda *args: subprocess.CompletedProcess(
            args, 0, "tests/test_x.py\0tests/test_y.py\0"
        ),
    )
    suites = pytest_suites(("pytest",), Path("."), frozenset({Path("src/x.py")}), tier)
    assert tuple(argv[2] for argv in suites) == markers
    assert all(argv[3:] == ("tests/test_x.py",) for argv in suites)
    assert tier.requires_independent_review == bool(markers)
    assert message in role_template(WorkerRole.BUILDER, tier).instructions
    assert (
        "acceptance_mappings" in role_template(WorkerRole.VERIFIER, tier).instructions
    )


def test_version_one_ledger_migrates_existing_tasks(tmp_path):
    path = tmp_path / "v1.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA_SQL)
        db.execute("DROP TABLE verification_receipts")
        db.execute("ALTER TABLE tasks DROP COLUMN verification_tier")
        db.execute(
            """
            INSERT INTO projects (id, slug, name, client_scope, repo_path, default_branch,
                                  integration_branch, max_concurrent)
            VALUES ('project', 'project', 'Project', 'synthetic', ?, 'main', 'autoloop/integration', 1)
            """,
            (str(tmp_path),),
        )
        db.execute(
            """
            INSERT INTO tasks (id, project_id, title, client_scope)
            VALUES ('old', 'project', 'Existing task', 'synthetic')
            """
        )
        db.execute("PRAGMA user_version = 1")
    ledger = Ledger(path)
    task = ledger.get_task("old")
    assert task.verification_tier == VerificationTier.T1
    assert (
        ledger.set_verification_tier(
            task.id,
            VerificationTier.T2,
            expected_version=task.version,
        ).verification_tier
        == VerificationTier.T2
    )
    assert Ledger(path).get_task("old").verification_tier == VerificationTier.T2


def test_empty_pytest_selection_requires_coverage_from_the_matching_phase():
    fast = pytest_partition(("pytest", "-m", "not slow", "tests/test_x.py"))
    slow = pytest_partition(("pytest", "-m", "slow", "tests/test_x.py"))
    unrelated = pytest_partition(("pytest", "-m", "slow", "tests/test_y.py"))
    assert pytest_coverage_gaps((fast, slow), {0}) == []
    assert pytest_coverage_gaps((fast, slow), {1}) == []
    assert pytest_coverage_gaps((fast, slow), {0, 1}) == [0, 1]
    assert pytest_coverage_gaps((fast,), {0}) == [0]
    assert pytest_coverage_gaps((fast, unrelated), {0}) == [0]


def test_worker_distinguishes_pytest_failure_fault_and_empty_selection(tmp_path):
    check = Criterion(
        id="verification-fast-integration-0",
        method="command",
        operator="exit_code",
        expected=0,
        argv=("pytest", "-m", "not slow", "tests/test_x.py"),
        target="autoloop:pytest-fast",
    )
    result = SimpleNamespace(returncode=5, stdout=b"", stderr=b"")
    tool = tmp_path / ".venv/bin/pytest"
    tool.parent.mkdir(parents=True)
    tool.touch(mode=0o755)
    sandbox = SimpleNamespace(worktree=tmp_path, run=lambda *args, **kwargs: result)
    assert _execute_verification(check, sandbox) is None
    result.returncode = 1
    assert _execute_verification(check, sandbox) is False
    result.returncode = 2
    with pytest.raises(RuntimeError, match="did not finish normally"):
        _execute_verification(check, sandbox)


def test_refinery_keeps_base_candidate_and_review_when_checkout_is_incomplete(
    setup, tmp_path, monkeypatch
):
    manager, ledger, refinery, base = setup
    source = tmp_path / "source"
    head = edit(manager, source, "candidate", "provider.txt", "new")
    task = add_review(ledger, "checkout", head)
    assertion = python(
        "from pathlib import Path; "
        "assert Path('provider.txt').read_text() == 'new'; print('verified original')"
    )
    # Git has registered the exact detached HEAD but has not populated a checkout.
    with monkeypatch.context() as interrupted:
        interrupted.setattr(worktree_module, "_materialize", lambda *args: None)
        with pytest.raises(DetachedCheckoutError, match="did not produce an index") as failure:
            merge(refinery, task, head, assertion)

    (attempt,) = refinery.evidence_dir.iterdir()
    records = [json.loads(path.read_text()) for path in attempt.glob(".checkout-*/checkout.json")]
    assert len(records) == 2
    assert {record["commit"] for record in records} == {base}
    assert {record["phase"] for record in records} == {"validate"}
    assert len({record["checkout"] for record in records}) == 2
    assert not (attempt / "candidate").exists()
    log = (attempt / "assertions.log").read_text()
    assert "checkout_failed" in log and "assertion_returncode" not in log
    with closing(ledger._connect()) as db:
        rows = {row["kind"]: dict(row) for row in db.execute(
            "SELECT kind, commit_sha, passed, summary FROM evidences WHERE task_id=?", (task.id,)
        )}
    assert rows["independent_review"]["commit_sha"] == head
    assert rows["independent_review"]["passed"] == 1
    retained = json.loads(rows["refinery"]["summary"])
    assert retained["head_commit"] == head and retained["verified_base"] == base
    assert retained["checkout_failure"]["evidence"] == str(failure.value.evidence)
    assert manager.verified_base() == base

    current = ledger.get_task(task.id)
    current = ledger.transition_task(task.id, TaskState.IN_REVIEW, expected_version=current.version)
    result = merge(refinery, current, head, assertion)
    assert result.status == "promoted" and result.verified_base == base
    assert result.head_commit == head and result.evidence_id != attempt.name
    assert "verified original" in result.log_path.read_text()


@pytest.mark.slow
def test_refinery_validates_new_tree_using_only_affected_fast_tests(setup, tmp_path):
    manager, ledger, refinery, base = setup
    tests = manager.repo / "tests"
    tests.mkdir()
    (manager.repo / "pytest.ini").write_text("[pytest]\nmarkers = slow: slow fixture\n")
    (tests / "test_consumer.py").write_text(
        "import pytest\n"
        "def test_fast(): print('consumer fast executed')\n"
        "@pytest.mark.slow\n"
        "def test_unneeded_slow(): assert False\n"
    )
    (tests / "test_unrelated.py").write_text("def test_unrelated(): assert False\n")
    new_base = commit(manager.repo, "pytest selection fixture")
    _git(manager.repo, "update-ref", "refs/heads/autoloop/integration", new_base, base)
    head = edit(manager, tmp_path / "head", "work", "consumer.txt", "changed")
    (manager.repo / "release.md").write_text("Concurrent change\n")
    current_base = commit(manager.repo, "concurrent docs update")
    _git(
        manager.repo,
        "update-ref",
        "refs/heads/autoloop/integration",
        current_base,
        new_base,
    )
    pytest_command = (sys.executable, "-m", "pytest")
    commands = ((*pytest_command, "-m", "not slow", "tests/test_consumer.py"),)
    reviewed_tree = tree_sha(manager.repo, head)
    first = ledger.record_verification_pass(
        reviewed_tree, "fixture-env-1", suite_identity("refinery", commands), 0.2
    )

    assert (
        ledger.verification_receipt(reviewed_tree, "fixture-env-2", first.suite_name)
        is None
    )
    assert (
        ledger.verification_receipt(reviewed_tree, "fixture-env-1", "another-suite")
        is None
    )

    task = add_review(ledger, "new-tree", head)
    import subprocess
    executed = []

    def run_bound_check(argv, checkout, log, timeout):
        executed.append(argv)
        return subprocess.run(argv, cwd=checkout, stdin=subprocess.DEVNULL, stdout=log,
                              stderr=subprocess.STDOUT, timeout=timeout).returncode

    refinery.run_assertion = run_bound_check
    changed = refinery.merge(
        task.id,
        expected_version=task.version,
        head_commit=head,
        review_evidence_id=f"review-{task.id}",
        assertions=(pytest_command,),
        env_fingerprint="fixture-env-1",
    )
    assert executed == list(commands)
    assert changed.status == "promoted"
    details = evidence(ledger, changed)[2]
    assert details["git_tree_sha"] != reviewed_tree
    assert (
        details["suite_name"] == first.suite_name
        and details["reused_receipt_id"] is None
    )
    log = changed.log_path.read_text()
    assert '"not slow", "tests/test_consumer.py"' in log
    assert "1 passed, 1 deselected" in log


def test_execution_fault_does_not_reach_rejection_counter(monkeypatch):
    daemon = object.__new__(Daemon)
    blocked = []
    monkeypatch.setattr(daemon, "_attest", lambda run: {"session_id": "verified"})
    monkeypatch.setattr(daemon, "_block", blocked.append)
    task = {"id": "task"}
    daemon._review(
        task,
        {
            "dispatch_state": "failed",
            "summary_json": '{"error_type": "TimeoutExpired"}',
        },
    )
    assert blocked == [task]


@pytest.mark.parametrize("micro_fix", [True, False], ids=["P1-in-place", "P2-nit"])
def test_daemon_applies_review_policy_on_exact_candidate(setup, tmp_path, monkeypatch, micro_fix):
    manager, ledger, _, base = setup
    task = create_task(ledger, "review-policy", TaskState.IN_REVIEW)
    builder_tree = tmp_path / "builder"
    head = edit(manager, builder_tree, "candidate", "consumer.txt",
                "typo" if micro_fix else "ready")
    original_assertion = ("/usr/bin/grep", "-qx", "ready", "consumer.txt")
    builder = RoleProfile(WorkerRole.BUILDER, "codex", "builder-model", "high")
    verifier = RoleProfile(WorkerRole.VERIFIER, "codex", "verifier-model", "high")
    daemon = Daemon(ledger, task.project_id, object(), Schedule(builder, verifier, (original_assertion,)), tmp_path)
    started_reviews = []
    monkeypatch.setattr(daemon, "_launch_review", started_reviews.append)
    criterion = dict(id="content", method="command", argv=original_assertion,
                     operator="exit_code", expected=0)

    def startup(run_id, epoch, profile):
        return dict(run_id=run_id, epoch=epoch, startup=dict(
            session_id=profile.model, status="verified", provider=profile.provider,
            model=profile.model, effort=profile.effort,
        ))

    def complete_review(run_id, worktree, candidate, epoch, *, correction):
        findings = [dict(code="content" if correction else "naming",
                         severity="P1_MICRO_FIX" if correction else "P2_NIT",
                         summary="Review finding", paths=["consumer.txt"],
                         estimated_lines=2 if correction else 0)]
        result = dict(**startup(run_id, epoch, verifier), review_findings=findings)
        if correction:
            result.update(review_rejection="assertion_failed", failed_assertions=["content"],
                          review_edits=[dict(path="consumer.txt", before="typo", after="ready")])
        else:
            result["verdict"] = "pass"
        with ledger._write() as db:
            db.execute(
                """UPDATE runs SET dispatch_state=?, head_commit=?, worktree_path=?, summary_json=?
                   WHERE id=?""",
                ("failed" if correction else "completed", candidate, str(worktree),
                 json.dumps(result), run_id),
            )

    with ledger._write() as db:
        db.execute("UPDATE tasks SET write_scope_json=?, acceptance_criteria_json=? WHERE id=?",
                   (json.dumps(["consumer.txt"]), json.dumps([criterion]), task.id))
        db.execute(
            """INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                   dispatch_state, base_commit, head_commit, worktree_path,
                   requested_provider, requested_model, requested_effort, summary_json)
               VALUES ('builder',?,1,1,'builder','local','completed',?,?,?,'codex','builder-model','high',?)""",
            (task.id, base, head, str(builder_tree), json.dumps(startup("builder", 1, builder))),
        )
        first_review = daemon._reserve_review(db, task, 2, head, {"builder": "builder", "builder_base": base})

    def advance():
        with closing(ledger._connect()) as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task.id,)).fetchone()
        daemon._advance(row, "{}")

    review_tree = manager.create_review(tmp_path / "review", head)
    complete_review(first_review, review_tree, head, 2, correction=micro_fix)
    advance()
    if micro_fix:
        assert ledger.get_task(task.id).state == TaskState.IN_REVIEW
        assert (builder_tree / "consumer.txt").read_text() == "typo"
        advance()
        (recheck,) = started_reviews
        fixed = _git(builder_tree, "rev-parse", "HEAD").stdout.strip()
        assert fixed != head
        assert _git(builder_tree, "rev-parse", "HEAD^").stdout.strip() == head
        assert (builder_tree / "consumer.txt").read_text() == "ready"
        recheck_tree = manager.create_review(tmp_path / "recheck", fixed)
        complete_review(recheck, recheck_tree, fixed, 4, correction=False)
        advance()

    assert ledger.get_task(task.id).state == TaskState.DONE
    assert _git(manager.repo, "show", "autoloop/integration:consumer.txt").stdout == "ready"
    with closing(ledger._connect()) as db:
        roles = [row[0] for row in db.execute(
            "SELECT role FROM runs WHERE task_id=? ORDER BY fencing_epoch", (task.id,),
        )]
        dispositions = dict(db.execute("SELECT kind,summary FROM evidences WHERE task_id=?", (task.id,)))
    assert roles == (["builder", "verifier", "fix", "verifier"] if micro_fix else ["builder", "verifier"])
    assert "independent_review_rejection" not in dispositions
    assert ("review_micro_fix" in dispositions) is micro_fix
    assert json.loads(dispositions["independent_review"])["nits"][0]["severity"] == "P2_NIT"


def test_pytest_junit_emits_one_friction_signal(memory, tmp_path):
    _, ledger, _, service = memory
    report = tmp_path / "report.xml"
    report.write_text(
        '<testsuites><testsuite name="pytest">'
        '<testcase classname="tests.test_x" name="test_slow" time="12.5" />'
        '<testcase classname="tests.test_x" name="test_new_1" time="9.9" />'
        '<testcase classname="tests.test_x" name="test_new_2" time="9.8" />'
        "</testsuite></testsuites>"
    )
    assert (
        service.check_pytest_junit(
            report, task_id="first-task", new_tests=frozenset(), case_limit=12.5
        )
        is None
    )
    signal_id = service.check_pytest_junit(
        report,
        task_id="first-task",
        new_tests=frozenset(
            ("tests.test_x", name)
            for name in (
                "test_slow",
                "test_new_1",
                "test_new_2",
            )
        ),
    )
    with closing(ledger._connect()) as db:
        (row,) = db.execute("SELECT * FROM friction_signals").fetchall()
    assert row["id"] == signal_id and row["kind"] == "slow_test"
    details = json.loads(row["details_json"])
    assert details["new_test_seconds"] == pytest.approx(32.2)
    assert [case["name"] for case in details["slow_cases"]] == ["test_slow"]


@pytest.mark.slow
def test_real_local_daemon_routes_and_fuses_review(isolated, offline_runner):
    state, repo = isolated
    binaries, settings = offline_runner
    fixture = binaries / "fixture.c"
    content = fixture.read_text()
    first = r"{\\\"files\\\":{\\\"follow.txt\\\":\\\"done\\\\n\\\"}}"
    assert f'"{first}"' in content
    repaired = first.replace("done", r"done\\\\nrepaired")
    content = content.replace(
        f'"{first}"',
        f'(strstr(line, "assertion_failed") ? "{repaired}" : "{first}")',
    )
    fixture.write_text(content)
    subprocess.run(
        ["clang", str(fixture), "-o", str(binaries / "codex")],
        check=True,
        capture_output=True,
        timeout=5,
    )
    assertion = ["/usr/bin/grep", "-Fx", "release-ready", "follow.txt"]
    settings["assertions"] = [ASSERT]
    settings["optional_assertions"] = [assertion]
    settings_path = state / "verification-runner.json"
    settings_path.write_text(json.dumps(settings))
    settings_path.chmod(0o600)
    ledger = Ledger(state / "ledger.sqlite3")
    with ledger._write() as db:
        db.execute(
            "UPDATE projects SET policy_json = ?",
            (
                json.dumps(
                    {
                        "verification_environment": "offline fixture, system grep",
                        "verification_approver_id": "local-fixture",
                        "verification_rejection_limit": 3,
                    }
                ),
            ),
        )

    def wait_for(condition):
        deadline = time.monotonic() + 20
        while not condition():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(0.03)

    submitted_at = (datetime.now(UTC) - timedelta(minutes=12)).isoformat()

    def submit(filename, title, tier, *, goal="", assertions=ASSERT):
        task = ledger.create_task(filename, PROJECT, title, verification_tier=tier)
        accepted = direct_plan(filename, title)["parent"]["acceptance"]
        accepted[0]["argv"] = assertions
        policy = {"first_submitted_at": submitted_at}
        if goal:
            policy["start_request"] = {
                "key": "original-start",
                "status": "prepared",
                "scope": "task",
                "agent": "default",
                "authorized_at": submitted_at,
                "profile": {
                    key: settings["builder"][key]
                    for key in ("provider", "model", "effort")
                },
            }
        with ledger._write() as db:
            # Start from an installed single-task plan. The existing daemon
            # regression suite exercises the CLI planner and aggregate plans.
            db.execute(
                """
                UPDATE tasks SET archetype = 'implementation', write_scope_json = ?,
                    acceptance_criteria_json = ?, raw_request = ?, policy_override_json = ?
                WHERE id = ?
                """,
                (
                    json.dumps([filename]),
                    json.dumps(accepted),
                    goal,
                    json.dumps(policy),
                    task.id,
                ),
            )
        ledger.transition_task(task.id, TaskState.READY, expected_version=task.version)
        wake(state)
        return task.id

    proc = subprocess.Popen(
        [
            sys.executable,
            str(CLI),
            "--state",
            str(state),
            "--project",
            PROJECT,
            "--json",
            "start",
            "--config",
            str(settings_path),
        ],
        env={**os.environ, "PATH": f"{binaries}:{os.environ['PATH']}"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for(lambda: endpoint(state).exists())
        accepted = submit("source.txt", "same tree pass", VerificationTier.T1)
        wait_for(lambda: ledger.get_task(accepted).state == TaskState.DONE)
        (log,) = (state / "merge").glob("*/assertions.log")
        assert "\nreused_receipt_id " in log.read_text()
        assert "\nassertion " not in log.read_text()
        goal = "Write release-ready in follow.txt and verify it with the original grep assertion."
        rejected = submit(
            "follow.txt",
            "reject me",
            VerificationTier.T2,
            goal=goal,
            assertions=assertion,
        )
        wait_for(lambda: ledger.get_task(rejected).state == TaskState.BLOCKED)
        blocked = ledger.get_task(rejected)
        assert not [
            card
            for card in DecisionInbox(ledger).cards(PROJECT)
            if card["task_id"] == rejected
        ]

        with closing(ledger._connect()) as db:
            assert (
                db.execute(
                    "SELECT count(*) FROM runs WHERE task_id = ?", (accepted,)
                ).fetchone()[0]
                == 2
            )
            runs = db.execute(
                "SELECT * FROM runs WHERE task_id = ? ORDER BY fencing_epoch",
                (rejected,),
            ).fetchall()
            rejections = db.execute(
                "SELECT * FROM evidences WHERE task_id = ? AND kind = 'independent_review_rejection' ORDER BY rowid",
                (rejected,),
            ).fetchall()
            (diagnosis,) = db.execute(
                "SELECT * FROM tasks WHERE source_ref = ?", (rejected,)
            ).fetchall()
        assert [(run["role"], run["dispatch_state"]) for run in runs] == [
            ("builder", "completed"),
            ("verifier", "failed"),
            ("builder", "completed"),
            ("verifier", "failed"),
        ]
        repair = json.loads(runs[2]["allowed_policy_json"])
        assert repair["repair_head"] == runs[0]["head_commit"]
        assert repair["repair_feedback"]["failed_assertions"] == ["check"]
        assert len(rejections) == 2
        payload = json.loads(diagnosis["raw_request"].splitlines()[-1])
        assert (
            payload["task_id"] == rejected
            and payload["spec_version"] == blocked.spec_version
        )
        assert payload["goal"] == goal and payload["acceptance"][0]["argv"] == assertion
        assert (
            payload["repair_used"] is True
            and diagnosis["source_type"] == "graph_analysis"
        )
        assert payload["candidate"] == runs[3]["base_commit"]
        for build, review, failure, contents, conflict in zip(
            runs[::2],
            runs[1::2],
            rejections,
            ("done\n", "done\nrepaired\n"),
            payload["review_conflicts"],
            strict=True,
        ):
            head = build["head_commit"]
            assert (
                head
                == review["base_commit"]
                == failure["commit_sha"]
                == conflict["candidate"]
            )
            assert (
                failure["spec_version"] == blocked.spec_version
                and failure["run_id"] == review["id"]
            )
            assert failure["passed"] == 0 and Path(failure["artifact_path"]).is_file()
            assert _git(repo, "show", f"{head}:follow.txt").stdout == contents
            assert json.loads(failure["summary"]) == {
                "reason": "assertion_failed",
                "failed_assertions": ["check"],
            }
            assert (
                conflict["failed_assertions"] == ["check"]
                and conflict["evidence_id"] == failure["id"]
            )
            assert conflict["artifact_path"] == failure["artifact_path"]

        dispatcher = Dispatcher(ledger, object())
        assert (
            dispatcher.apply_review_rejection(
                rejected, runs[3]["id"], expected_version=blocked.version - 1
            )
            == blocked
        )
        views = ViewModels(ledger)
        task_key = public_key(rejected)
        before = views.task_detail(task_key)
        assert before["recovery_analysis"]["key"] == public_key(diagnosis["id"])
        assert (
            before["recovery_analysis"]["state"] == "queued"
            and not before["pending_decisions"]
        )
        assert before["delivery"]["over_budget"]
        original = {"agent": "default", "key": "original-start", "task": task_key}
        assert (
            request_start(views, PROJECT, original, "local-fixture", settings_path)[
                "cards"
            ][0]["status"]
            == "prepared"
        )
        with pytest.raises(StartUnavailable, match="转入恢复诊断"):
            request_start(
                views,
                PROJECT,
                {"agent": "default", "key": "retry", "task": task_key},
                "local-fixture",
                settings_path,
            )
        (job,) = poll(ledger)["jobs"]
        assert job["analysis"] and job["task"] == diagnosis["id"]
        assert poll(ledger)["jobs"] == [job]
        assert _git(repo, "show", "main:source.txt").stdout == "original\n"
        assert _git(repo, "show", "autoloop/integration:follow.txt").stdout == "todo\n"
        proc.send_signal(signal.SIGINT)
        _, stderr = proc.communicate(timeout=5)
        assert proc.returncode == 0, stderr
        cli(state, "start", "--once", "--config", str(settings_path))
        assert ledger.get_task(rejected) == blocked
        assert (
            views.task_detail(task_key)["delivery"]["elapsed_seconds"]
            >= before["delivery"]["elapsed_seconds"]
        )
        with closing(ledger._connect()) as db:
            parent = db.execute(
                "SELECT * FROM tasks WHERE id = ?", (rejected,)
            ).fetchone()
            policy = json.loads(parent["policy_override_json"])
            assert (
                policy["first_submitted_at"]
                == policy["start_request"]["authorized_at"]
                == submitted_at
            )
            assert (
                policy["recovery_analysis"] == diagnosis["id"]
                and parent["completed_at"] is None
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM runs WHERE task_id = ?", (rejected,)
                ).fetchone()[0]
                == 4
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM decision_gates WHERE task_id = ?", (rejected,)
                ).fetchone()[0]
                == 0
            )
            assert (
                db.execute(
                    "SELECT count(*) FROM tasks WHERE source_ref = ?", (rejected,)
                ).fetchone()[0]
                == 1
            )
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=5)

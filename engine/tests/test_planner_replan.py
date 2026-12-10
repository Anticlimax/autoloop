import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from jsonschema import Draft202012Validator

from autoloop_engine.db import InvalidTransition, Ledger, VersionConflict
from autoloop_engine.models import ActionKind, ApprovalScope, ProjectBot, TaskState
from autoloop_engine.planner import replan
from autoloop_engine.planner.recon import Reservation, git, inspect_repository
from autoloop_engine.planner.replan import Planner
from autoloop_engine.planner.validator import (
    PLAN_SCHEMA,
    Criterion,
    InvalidPlan,
    Mapping,
    Plan,
    Prerequisite,
    Step,
    validate_plan,
)


@dataclass
class Sandbox:
    root: Path
    ledger: Ledger
    planner: Planner

    def write(self, sql, args=()):
        with closing(sqlite3.connect(self.ledger.path, autocommit=True)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute(sql, args)

    def rows(self, sql, args=()):
        with closing(sqlite3.connect(self.ledger.path)) as db:
            return db.execute(sql, args).fetchall()

    def commit(self, content):
        (self.root / "state.txt").write_text(content)
        command(self.root, "add", "state.txt")
        command(self.root, "commit", "-m", content)
        return git(self.root, "rev-parse", "HEAD").decode().strip()


def command(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def sandbox(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    command(repo, "init", "-b", "integration")
    command(repo, "config", "user.name", "Synthetic Test")
    command(repo, "config", "user.email", "synthetic@example.invalid")
    command(repo, "config", "commit.gpgsign", "false")
    for filename in (
        "src/a.py",
        "src/b.py",
        "web/view.py",
        "tests/test_api.py",
        "SOUL.md",
        "MEMORY.md",
    ):
        path = repo / filename
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"Fixture {filename}\n")
    (repo / "outside").symlink_to(tmp_path)
    (tmp_path / "private.md").write_text("Separate project data")
    command(repo, "add", ".")
    command(repo, "commit", "-m", "fixture")
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_project(
        ProjectBot(
            "project",
            "project",
            "Project",
            "synthetic",
            str(repo),
            "integration",
            "integration",
            max_concurrent=3,
        ),
        policy={
            "humanGateActions": [
                "production-deploy",
                "external-send",
                "scheduler-switch",
            ]
        },
    )
    return Sandbox(repo, ledger, Planner(ledger, repo))


def criterion(key="schema", expected="schema=v1"):
    return Criterion(
        id=key,
        method="inspect",
        target="API schema",
        operator="contains",
        expected=expected,
    )


def plan(tier="L1"):
    main = Step(
        key="main",
        title="Implement API",
        write_scope=("src",),
        acceptance=(criterion(), criterion("roundtrip", "HTTP 201")),
    )
    if tier == "L0":
        return Plan(
            tier=tier,
            module_count=1,
            parent=main,
            acceptance_mappings=tuple(
                Mapping(parent_criterion_id=a.id, layer="parent_integration")
                for a in main.acceptance
            ),
        )
    dependency = (Prerequisite(task="T0", relation="contract_then_parallel"),)
    return Plan(
        tier=tier,
        module_count=2,
        architecture_decision=tier == "L2",
        parallelism=2,
        parent=main,
        children=(
            Step(
                key="T0",
                title="API contract",
                role="contract",
                write_scope=("src/a.py",),
                acceptance=(criterion(),),
            ),
            Step(
                key="T1",
                title="API implementation",
                write_scope=("src/b.py",),
                prerequisites=dependency,
                acceptance=(criterion("roundtrip", "HTTP 201"),),
            ),
            Step(
                key="T2",
                title="Consumer",
                write_scope=("web/new.py",),
                prerequisites=dependency,
                acceptance=(criterion("render", "renders schema"),),
            ),
        ),
        acceptance_mappings=(
            Mapping(parent_criterion_id="schema", layer="subtask", task="T0"),
            Mapping(parent_criterion_id="roundtrip", layer="parent_integration"),
        ),
    )


def updated(planned, index, **updates):
    children = list(planned.children)
    children[index] = children[index].model_copy(update=updates)
    return planned.model_copy(update={"children": tuple(children)})


def test_read_only_recon_preserves_head_and_project_boundary(sandbox, tmp_path):
    for task_id, state in (
        ("active", "Merging"),
        ("history", "Done"),
        ("self", "InProgress"),
    ):
        sandbox.ledger.create_task(task_id, "project", "  Implement   API ")
        sandbox.write(
            "UPDATE tasks SET state = ?, write_scope_json = ? WHERE id = ?",
            (state, '["src"]', task_id),
        )
    sandbox.ledger.create_project(
        ProjectBot(
            "other",
            "other",
            "Other",
            "other",
            str(tmp_path),
            "integration",
            "integration",
        )
    )
    sandbox.ledger.create_task("foreign", "other", "Implement API")
    sandbox.write("UPDATE tasks SET state = 'InProgress' WHERE id = 'foreign'")
    (sandbox.root / "SOUL.md").write_text("Uncommitted text")
    (sandbox.root / "untracked").write_text("ignore")
    before = git(sandbox.root, "status", "--porcelain")
    recon = inspect_repository(
        sandbox.ledger,
        "project",
        sandbox.root,
        request="implement api",
        exclude_task_id="self",
    )
    assert {"src", "tests", "web"} <= recon.directories
    assert recon.context["SOUL.md"] == "Fixture SOUL.md\n"
    assert recon.context["MEMORY.md"] == "Fixture MEMORY.md\n"
    assert recon.active == (Reservation("active", ("src",)),)
    assert recon.duplicates == ("active", "history")
    assert "untracked" not in recon.files
    assert "outside" not in recon.files
    assert "outside" in recon.special_paths
    assert git(sandbox.root, "status", "--porcelain") == before
    assert git(sandbox.root, "rev-parse", "HEAD").decode().strip() == recon.commit
    with pytest.raises(ValueError, match="Git root"):
        inspect_repository(sandbox.ledger, "project", sandbox.root / "src")
    another = tmp_path / "different"
    another.mkdir()
    command(another, "init")
    with pytest.raises(ValueError, match="does not belong"):
        inspect_repository(sandbox.ledger, "project", another)


@pytest.mark.parametrize("tier", ["L0", "L1", "L2"])
def test_protocol_schema_and_positive_checks(sandbox, tier):
    proposed = plan(tier)
    Draft202012Validator.check_schema(PLAN_SCHEMA)
    Draft202012Validator(PLAN_SCHEMA).validate(proposed.model_dump(mode="json"))
    assert Plan.model_validate_json(proposed.model_dump_json()) == proposed
    recon = inspect_repository(sandbox.ledger, "project", sandbox.root)
    assert validate_plan(proposed, recon).findings == ()


@pytest.mark.parametrize(
    ("check", "modify"),
    [
        ("dag", lambda p: updated(p, 0, prerequisites=(Prerequisite(task="T2"),))),
        ("dag", lambda p: updated(p, 1, prerequisites=(Prerequisite(task="missing"),))),
        ("dag", lambda p: updated(p, 1, key="T0")),
        ("path", lambda p: updated(p, 2, write_scope=("missing/consumer.py",))),
        ("path", lambda p: updated(p, 2, write_scope=("../private.md",))),
        ("path", lambda p: updated(p, 2, write_scope=("outside",))),
        ("path", lambda p: updated(p, 2, write_scope=("outside/private.md",))),
        ("path", lambda p: updated(p, 2, write_scope=(".git/config",))),
        ("parallelism", lambda p: updated(p, 2, write_scope=("src",))),
        ("parallelism", lambda p: p.model_copy(update={"parallelism": 1})),
        (
            "assertion",
            lambda p: updated(p, 1, acceptance=(criterion(expected="works"),)),
        ),
        ("assertion", lambda p: updated(p, 1, acceptance=())),
        ("human_gate", lambda p: updated(p, 1, actions=("production-deploy",))),
        ("human_gate", lambda p: updated(p, 0, title="Scheduler switch")),
        ("granularity", lambda p: updated(p, 1, sessions=2)),
        ("granularity", lambda p: updated(p, 1, role="batch")),
        (
            "granularity",
            lambda p: updated(p, 1, write_scope=tuple(f"src/{i}.py" for i in range(6))),
        ),
        ("granularity", lambda p: p.model_copy(update={"tier": "L0"})),
        (
            "acceptance_mappings",
            lambda p: p.model_copy(update={"acceptance_mappings": ()}),
        ),
        (
            "acceptance_mappings",
            lambda p: p.model_copy(
                update={
                    "acceptance_mappings": (
                        Mapping(
                            parent_criterion_id="schema",
                            layer="subtask",
                            task="missing",
                        ),
                        Mapping(
                            parent_criterion_id="roundtrip",
                            layer="parent_integration",
                            task="T1",
                        ),
                        Mapping(
                            parent_criterion_id="invented", layer="parent_integration"
                        ),
                    )
                }
            ),
        ),
    ],
)
def test_negative_static_checks(sandbox, check, modify):
    recon = inspect_repository(sandbox.ledger, "project", sandbox.root)
    result = validate_plan(modify(plan()), recon)
    assert check in {finding.check for finding in result.findings}


def test_gate_tags_batch_sampling_and_conflict_simulation(sandbox):
    recon = inspect_repository(sandbox.ledger, "project", sandbox.root)
    proposed = updated(plan(), 1, role="sample", write_scope=("src/a.py",))
    proposed = updated(
        proposed, 2, role="batch", prerequisites=(Prerequisite(task="T1"),)
    )
    human = Step(
        key="external",
        title="External send",
        role="human",
        acceptance=(
            Criterion(
                id="confirm",
                method="manual",
                target="Recipient and file",
                operator="equals",
                expected="Manifest approved",
            ),
        ),
    )
    proposed = proposed.model_copy(update={"children": (*proposed.children, human)})
    result = validate_plan(proposed, recon)
    assert result.findings == ()
    assert result.human_gates == {"external": ("external-send",)}
    result = validate_plan(
        proposed,
        replace(recon, active=(Reservation("other-job", ("SRC",)),), max_concurrent=1),
    )
    assert any("other-job" in issue.detail for issue in result.findings)
    assert any("capacity" in issue.detail for issue in result.findings)
    alias = updated(proposed, 3, title="请部署到生产环境")
    assert validate_plan(alias, recon).human_gates == {
        "external": ("production-deploy",)
    }
    sandbox.ledger.create_task("gated", "project", "Gated delivery")
    ids = sandbox.planner.apply_plan("gated", proposed, expected_version=1)
    assert sandbox.ledger.get_task(ids["external"]).state == TaskState.BLOCKED
    with pytest.raises(InvalidTransition, match="not eligible"):
        claim(sandbox, ids["external"])
    locked = updated(proposed, 1, prerequisites=(Prerequisite(task="external"),))
    assert any(
        issue.check == "human_gate" for issue in validate_plan(locked, recon).findings
    )


def test_batch_and_other_automatic_roles_cannot_wait_on_human_gate(sandbox):
    recon = inspect_repository(sandbox.ledger, "project", sandbox.root)
    sample = updated(plan(), 0, role="sample")
    sample_and_send = updated(
        sample,
        1,
        role="human",
        write_scope=(),
        actions=("external-send",),
        prerequisites=(Prerequisite(task="T0"),),
    )
    sample_dep = Prerequisite(task="T0")
    related_send = Prerequisite(task="T1", relation="related")
    valid = updated(
        sample_and_send, 2, role="batch", prerequisites=(sample_dep, related_send)
    )
    assert validate_plan(valid, recon).findings == ()
    checked = validate_plan(
        updated(valid, 2, prerequisites=(sample_dep, Prerequisite(task="T1"))), recon
    )
    assert checked.human_gates == {"T1": ("external-send",)}
    assert [finding.check for finding in checked.findings] == ["human_gate"]

    # Exercise both edge types through a contract intermediary and every
    # automatic role. The manual branch can depend on automatic work.
    intermediate = Step(
        key="bridge",
        title="Stage the contract",
        role="contract",
        acceptance=(criterion(),),
        prerequisites=(Prerequisite(task="T1"),),
    )
    indirect = valid.model_copy(update={"children": (*valid.children, intermediate)})
    for role in ("implementation", "contract", "sample", "batch"):
        blocked = updated(
            indirect,
            2,
            role=role,
            prerequisites=(
                sample_dep,
                Prerequisite(task="bridge", relation="contract_then_parallel"),
            ),
        )
        assert {
            finding.detail.split()[0]
            for finding in validate_plan(blocked, recon).findings
            if finding.check == "human_gate"
        } == {"bridge", "T2"}


def test_static_validation_does_not_run_argv(sandbox, tmp_path):
    marker = tmp_path / "must-not-exist"
    proposed = updated(
        plan(),
        1,
        acceptance=(
            Criterion(
                id="exit",
                method="command",
                argv=("touch", str(marker)),
                operator="exit_code",
                expected=0,
            ),
        ),
    )
    recon = inspect_repository(sandbox.ledger, "project", sandbox.root)
    assert validate_plan(proposed, recon).findings == ()
    assert not marker.exists()


def test_apply_l0_ready_and_preserves_recorded_parent_assertions(sandbox):
    sandbox.ledger.create_task("parent", "project", "Root")
    planned = plan("L0")
    sandbox.write(
        "UPDATE tasks SET acceptance_criteria_json = ? WHERE id = 'parent'",
        (json.dumps([criterion("original").model_dump()]),),
    )
    with pytest.raises(InvalidPlan, match="preserve"):
        sandbox.planner.apply_plan("parent", planned, expected_version=1)
    assert sandbox.ledger.get_task("parent").state == TaskState.INBOX
    sandbox.write(
        "UPDATE tasks SET acceptance_criteria_json = '[]' WHERE id = 'parent'"
    )
    assert sandbox.planner.apply_plan("parent", planned, expected_version=1) == {}
    assert sandbox.ledger.get_task("parent").state == TaskState.READY
    assert sandbox.rows(
        "SELECT parent_criterion_id, covered_by_task_id FROM acceptance_mappings ORDER BY 1"
    ) == [("roundtrip", "parent"), ("schema", "parent")]


def test_l2_requires_exact_consumed_plan_approval(sandbox):
    ledger = sandbox.ledger
    planner = sandbox.planner
    ledger.create_task("parent", "project", "Aggregate")
    parent = ledger.transition_task("parent", TaskState.READY, expected_version=1)
    parent = ledger.transition_task(
        "parent", TaskState.IN_PROGRESS, expected_version=parent.version
    )
    proposed = plan("L2")
    with pytest.raises(InvalidTransition, match="L2 needs approval"):
        planner.apply_plan("parent", proposed, expected_version=parent.version)
    waiting = planner.open_plan_gate(
        "parent",
        proposed,
        gate_id="plan",
        approver_id="owner",
        expected_version=parent.version,
    )
    assert waiting.state == TaskState.WAITING_HUMAN
    assert (
        sandbox.rows(
            "SELECT parent_task_id FROM tasks WHERE parent_task_id IS NOT NULL"
        )
        == []
    )
    [(scope_json,)] = sandbox.rows(
        "SELECT scope_json FROM decision_gates WHERE id = 'plan'"
    )
    scope = ApprovalScope(
        "owner",
        "project",
        "parent",
        1,
        ActionKind.APPROVE_PLAN,
        "local",
        None,
        json.loads(scope_json),
    )
    ledger.record_approval(
        "plan",
        scope,
        idempotency_key="accept",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    with pytest.raises(InvalidTransition):
        planner.apply_plan("parent", proposed, expected_version=waiting.version)
    resumed = ledger.consume_approval(
        "plan", scope, idempotency_key="accept", expected_version=waiting.version
    )
    other = updated(proposed, 2, title="Different consumer")
    with pytest.raises(InvalidTransition, match="exact plan"):
        planner.apply_plan("parent", other, expected_version=resumed.version)
    ids = planner.apply_plan("parent", proposed, expected_version=resumed.version)
    assert set(ids) == {"T0", "T1", "T2"}
    assert (
        planner.apply_plan("parent", proposed, expected_version=resumed.version) == ids
    )


def add_run(sandbox, task_id, run_id, epoch, *, role="builder", head=None):
    current = sandbox.ledger.get_task(task_id)
    sandbox.write(
        """INSERT INTO runs (
            id, task_id, spec_version, fencing_epoch, role, runner_type,
            dispatch_state, requested_provider, requested_model, requested_effort,
            observation_status, head_commit
        ) VALUES (?, ?, ?, ?, ?, 'synthetic', 'running', 'fixture', 'fixture', 'high', 'verified', ?)""",
        (run_id, task_id, current.spec_version, epoch, role, head),
    )


def claim(sandbox, task_id):
    version = sandbox.ledger.get_task(task_id).version
    return sandbox.planner.claim_task(task_id, expected_version=version)


def complete(sandbox, task_id, run_id, epoch, commit, *, start=True, head=None):
    if start:
        claim(sandbox, task_id)
        add_run(sandbox, task_id, run_id, epoch)
    assert sandbox.planner.receive_result(task_id, run_id, epoch, head or commit)
    review = sandbox.ledger.get_task(task_id)
    merging = sandbox.planner.authorize_merge(
        task_id, run_id, epoch, expected_version=review.version
    )
    return sandbox.planner.record_merge(
        task_id, run_id, epoch, commit, expected_version=merging.version
    )


def change_request(ids, **overrides):
    params = dict(
        key="signed-change",
        actor="owner",
        reason="Replace the API schema and response codes",
        contracts={ids["T0"]: "API schema=v2"},
        acceptance=(
            criterion(expected="schema=v2"),
            criterion("roundtrip", "HTTP 202"),
        ),
        mappings=(
            Mapping(parent_criterion_id="schema", layer="subtask", task="T0-amend"),
            Mapping(parent_criterion_id="roundtrip", layer="parent_integration"),
        ),
        child_acceptance={
            ids["T0"]: (criterion(expected="schema=v2"),),
            ids["T1"]: (criterion("roundtrip", "HTTP 202"),),
            ids["T2"]: (criterion("render", "renders schema v2"),),
        },
    )
    return {**params, **overrides}


@pytest.fixture
def running_plan(sandbox):
    sandbox.ledger.create_task("parent", "project", "Aggregate")
    ids = sandbox.planner.apply_plan("parent", plan(), expected_version=1)
    baseline = sandbox.commit("T0 schema v1")
    original = complete(sandbox, ids["T0"], "t0-run", 1, baseline)
    claim(sandbox, ids["T1"])
    add_run(sandbox, ids["T1"], "t1-old", 1)
    add_run(sandbox, "parent", "v1-verifier", 1, role="verifier", head=baseline)
    return ids, original, baseline


@pytest.mark.parametrize(
    "rolled_back", [False, True], ids=["never-merged", "rolled-back"]
)
def test_done_amendment_must_be_in_current_integration(
    sandbox, running_plan, rolled_back
):
    ids, _, base = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    amendment = planner.revise_contract(
        "parent",
        expected_version=ledger.get_task("parent").version,
        **change_request(ids),
    )[ids["T0"]]
    command(sandbox.root, "switch", "-c", "amendment")
    integrated = sandbox.commit("schema v2")
    command(sandbox.root, "switch", "integration")
    if rolled_back:
        command(sandbox.root, "update-ref", "refs/heads/integration", integrated, base)
        assert (
            complete(sandbox, amendment, "amend-run", 1, integrated).state
            == TaskState.DONE
        )
        command(sandbox.root, "update-ref", "refs/heads/integration", base, integrated)
    else:
        claim(sandbox, amendment)
        add_run(sandbox, amendment, "amend-run", 1)
        assert planner.receive_result(amendment, "amend-run", 1, integrated)
        merging = planner.authorize_merge(
            amendment,
            "amend-run",
            1,
            expected_version=ledger.get_task(amendment).version,
        )
        with pytest.raises(InvalidTransition, match="absent from integration"):
            planner.record_merge(
                amendment, "amend-run", 1, integrated, expected_version=merging.version
            )
        ledger.transition_task(
            amendment, TaskState.DONE, expected_version=merging.version
        )

    rows = sandbox.rows("SELECT * FROM tasks ORDER BY id")
    evidence = sandbox.rows("SELECT * FROM evidences ORDER BY id")
    for key in ("T1", "T2"):
        with pytest.raises(
            InvalidTransition, match="no merge evidence on current integration"
        ):
            claim(sandbox, ids[key])
    assert sandbox.rows("SELECT * FROM tasks ORDER BY id") == rows
    assert sandbox.rows("SELECT * FROM evidences ORDER BY id") == evidence
    assert (
        git(sandbox.root, "rev-parse", "refs/heads/integration").decode().strip()
        == base
    )

    if rolled_back:
        command(sandbox.root, "update-ref", "refs/heads/integration", integrated, base)
        for key in ("T1", "T2"):
            claimed = claim(sandbox, ids[key])
            assert (claimed.state, claimed.spec_version) == (TaskState.IN_PROGRESS, 2)


def test_claim_rolls_back_when_git_check_fails_or_integration_moves(
    sandbox, running_plan, monkeypatch
):
    ids, _, base = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    amendment = planner.revise_contract(
        "parent",
        expected_version=ledger.get_task("parent").version,
        **change_request(ids),
    )[ids["T0"]]
    integrated = sandbox.commit("schema v2")
    complete(sandbox, amendment, "amend-run", 1, integrated)
    before = sandbox.rows("SELECT * FROM tasks ORDER BY id")

    ref = "refs/heads/integration"
    alias_target = "refs/heads/amendment"
    command(sandbox.root, "update-ref", alias_target, integrated)
    command(sandbox.root, "symbolic-ref", ref, alias_target)
    with pytest.raises(VersionConflict, match="could not be locked"):
        claim(sandbox, ids["T1"])
    assert sandbox.rows("SELECT * FROM tasks ORDER BY id") == before
    command(sandbox.root, "update-ref", "--no-deref", ref, integrated)

    command(sandbox.root, "update-ref", "-d", "refs/heads/integration", integrated)
    with pytest.raises(InvalidTransition, match="cannot read integration"):
        claim(sandbox, ids["T1"])
    assert sandbox.rows("SELECT * FROM tasks ORDER BY id") == before
    assert git(sandbox.root, "for-each-ref", "refs/heads/integration") == b""
    command(sandbox.root, "update-ref", "refs/heads/integration", integrated)

    set_state = replan._set_state

    def move_ref_after_state_update(*args):
        set_state(*args)
        command(sandbox.root, "update-ref", "refs/heads/integration", base, integrated)

    with monkeypatch.context() as patch:
        patch.setattr(replan, "_set_state", move_ref_after_state_update)
        with pytest.raises(VersionConflict, match="integration changed"):
            claim(sandbox, ids["T1"])
    assert sandbox.rows("SELECT * FROM tasks ORDER BY id") == before
    assert (
        git(sandbox.root, "rev-parse", "refs/heads/integration").decode().strip()
        == base
    )

    command(sandbox.root, "update-ref", "refs/heads/integration", integrated, base)
    expected = ledger.get_task(ids["T1"]).version
    barrier = Barrier(2)

    def concurrent_claim():
        barrier.wait(timeout=10)
        return planner.claim_task(ids["T1"], expected_version=expected)

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(concurrent_claim) for _ in range(2)]
        failures = [future.exception() for future in attempts]
    assert failures.count(None) == 1
    assert isinstance(next(error for error in failures if error), VersionConflict)
    claimed = Ledger(ledger.path).get_task(ids["T1"])
    assert (claimed.state, claimed.version) == (TaskState.IN_PROGRESS, expected + 1)


@pytest.mark.parametrize("commit_fails", [False, True], ids=["commit", "rollback"])
def test_external_rollback_cannot_cross_claim_commit(
    sandbox, running_plan, monkeypatch, commit_fails
):
    ids, _, base = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    amendment = planner.revise_contract(
        "parent",
        expected_version=ledger.get_task("parent").version,
        **change_request(ids),
    )[ids["T0"]]
    integrated = sandbox.commit("schema v2")
    completed = complete(sandbox, amendment, "amend-run", 1, integrated)
    assert completed.state == TaskState.DONE
    downstream = ids["T1"]
    ref = "refs/heads/integration"
    before = ledger.get_task(downstream)
    evidence_query = "SELECT * FROM evidences ORDER BY id"
    evidence_before = sandbox.rows(evidence_query)
    assert sandbox.rows(
        "SELECT kind, commit_sha, passed FROM evidences WHERE task_id = ?", (amendment,)
    ) == [("planner_merge", integrated, 1)]

    checkpoints = []

    def assert_writer_blocked(checkpoint):
        with pytest.raises(subprocess.CalledProcessError) as error:
            command(sandbox.root, "update-ref", ref, base, integrated)
        assert b"cannot lock ref" in error.value.stderr
        assert git(sandbox.root, "rev-parse", ref).decode().strip() == integrated
        checkpoints.append(checkpoint)
        print(f"{checkpoint}: external Git rollback denied ({error.value.returncode})")

    original_write = ledger._write

    @contextmanager
    def probe_commit():
        with original_write() as db:
            yield db
            assert db.execute(
                "SELECT state, version FROM tasks WHERE id = ?", (downstream,)
            ).fetchone()[:] == ("InProgress", before.version + 1)
            assert ledger.get_task(downstream) == before
            assert_writer_blocked("before commit")
            if commit_fails:
                db.execute("PRAGMA defer_foreign_keys = ON")
                db.execute(
                    "INSERT INTO task_dependencies VALUES (?, ?, 'hard_blocks')",
                    (downstream, "missing-blocker"),
                )
        assert ledger.get_task(downstream).state == TaskState.IN_PROGRESS
        assert_writer_blocked("after commit")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_write", probe_commit)
        if commit_fails:
            with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
                claim(sandbox, downstream)
        else:
            claimed = claim(sandbox, downstream)

    reopened = Ledger(ledger.path)
    assert reopened.get_task(amendment) == completed
    assert sandbox.rows(evidence_query) == evidence_before
    command(sandbox.root, "update-ref", ref, base, integrated)
    assert git(sandbox.root, "rev-parse", ref).decode().strip() == base
    print(f"after claim returned: external Git rollback succeeded, ref={base}")

    if commit_fails:
        assert checkpoints == ["before commit"]
        assert reopened.get_task(downstream) == before
        restarted = Planner(reopened, sandbox.root)
        with pytest.raises(InvalidTransition):
            restarted.claim_task(downstream, expected_version=before.version)
        assert reopened.get_task(downstream) == before
        command(sandbox.root, "update-ref", ref, integrated, base)
        claimed = restarted.claim_task(downstream, expected_version=before.version)
    else:
        assert checkpoints == ["before commit", "after commit"]

    assert reopened.get_task(downstream) == claimed
    assert (claimed.state, claimed.spec_version, claimed.version) == (
        TaskState.IN_PROGRESS,
        before.spec_version,
        before.version + 1,
    )
    assert sandbox.rows(evidence_query) == evidence_before


def test_transitive_amendment_is_checked_but_ordinary_blocker_needs_only_done(sandbox):
    ledger, planner = sandbox.ledger, sandbox.planner
    ledger.create_task("parent", "project", "Aggregate")
    chain = updated(plan(), 2, prerequisites=(Prerequisite(task="T1"),))
    ids = planner.apply_plan("parent", chain, expected_version=1)
    base = sandbox.commit("schema v1")
    complete(sandbox, ids["T0"], "original", 1, base)
    amendment = planner.revise_contract(
        "parent",
        expected_version=ledger.get_task("parent").version,
        **change_request(ids),
    )[ids["T0"]]
    integrated = sandbox.commit("schema v2")
    complete(sandbox, amendment, "amend-run", 1, integrated)
    # The ordinary hard blocker is Done through the Ledger API, with no Git proof.
    ordinary = claim(sandbox, ids["T1"])
    for state in (TaskState.IN_REVIEW, TaskState.MERGING, TaskState.DONE):
        ordinary = ledger.transition_task(
            ordinary.id, state, expected_version=ordinary.version
        )
    command(sandbox.root, "update-ref", "refs/heads/integration", base, integrated)
    before = ledger.get_task(ids["T2"])
    with pytest.raises(
        InvalidTransition, match="no merge evidence on current integration"
    ):
        claim(sandbox, ids["T2"])
    assert ledger.get_task(ids["T2"]) == before
    command(sandbox.root, "update-ref", "refs/heads/integration", integrated, base)
    assert claim(sandbox, ids["T2"]).state == TaskState.IN_PROGRESS


def test_contract_change_full_lifecycle(sandbox, running_plan):
    ids, original, baseline = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    initial = ledger.get_task("parent")
    request = change_request(ids)
    amendments = planner.revise_contract(
        "parent", expected_version=initial.version, **request
    )
    amend = amendments[ids["T0"]]
    assert (
        planner.revise_contract("parent", expected_version=initial.version, **request)
        == amendments
    )
    with pytest.raises(VersionConflict, match="idempotency"):
        planner.revise_contract(
            "parent",
            expected_version=initial.version,
            **{**request, "reason": "Different request"},
        )
    assert ledger.get_task(ids["T0"]) == original
    assert sandbox.rows(
        "SELECT seq_key, state, priority, spec_version FROM tasks WHERE id = ?",
        (amend,),
    ) == [("T0-amend", "Ready", 2, 2)]
    assert ledger.get_task(ids["T1"]).state == TaskState.BLOCKED
    assert ledger.get_task(ids["T2"]).state == TaskState.READY
    assert ledger.get_task(ids["T1"]).spec_version == 2
    assert ledger.get_task(ids["T2"]).spec_version == 2
    [(policy,)] = sandbox.rows(
        "SELECT policy_override_json FROM tasks WHERE id = ?", (ids["T1"],)
    )
    assert json.loads(policy)["spec_drift"] is True
    assert {
        row[0]
        for row in sandbox.rows(
            "SELECT task_id FROM task_dependencies WHERE blocker_task_id = ? AND relation_type = 'hard_blocks'",
            (amend,),
        )
    } == {ids["T1"], ids["T2"]}
    assert sandbox.rows(
        "SELECT spec_version FROM task_revisions WHERE task_id = 'parent' ORDER BY 1"
    ) == [(1,), (2,)]
    [(history,)] = sandbox.rows(
        "SELECT diff_json FROM task_revisions WHERE task_id = 'parent' AND spec_version = 1"
    )
    assert json.loads(history)["snapshot"]["acceptance"][0]["expected"] == "schema=v1"
    assert sandbox.rows("SELECT dispatch_state FROM runs WHERE id = 't1-old'") == [
        ("superseded",)
    ]
    for task in ("T1", "T2"):
        with pytest.raises(InvalidTransition, match="unfinished dependencies"):
            claim(sandbox, ids[task])
    for _ in range(2):
        assert not planner.receive_result(ids["T1"], "t1-old", 1, baseline)
    assert sandbox.rows(
        "SELECT spec_version, kind FROM evidences WHERE run_id = 't1-old'"
    ) == [(1, "stale_receipt")]
    with pytest.raises(VersionConflict, match="stale spec"):
        planner.authorize_merge(
            ids["T1"], "t1-old", 1, expected_version=ledger.get_task(ids["T1"]).version
        )
    with pytest.raises(VersionConflict, match="stale spec"):
        planner.record_merge(
            ids["T1"],
            "t1-old",
            1,
            baseline,
            expected_version=ledger.get_task(ids["T1"]).version,
        )
    with pytest.raises(VersionConflict, match="stale spec"):
        planner.verify_parent(
            "parent",
            "v1-verifier",
            1,
            baseline,
            expected_version=ledger.get_task("parent").version,
            results={"schema": True, "roundtrip": True},
        )

    amend_merge = sandbox.commit("T0-amend schema v2")
    assert complete(sandbox, amend, "amend-run", 1, amend_merge).state == TaskState.DONE
    assert claim(sandbox, ids["T1"]).state == TaskState.IN_PROGRESS
    assert claim(sandbox, ids["T2"]).state == TaskState.IN_PROGRESS
    add_run(sandbox, ids["T1"], "t1-v2", 2)
    add_run(sandbox, ids["T2"], "t2-v2", 1)
    assert not planner.receive_result(ids["T1"], "t1-old", 1, baseline)
    assert ledger.get_task(ids["T1"]).state == TaskState.IN_PROGRESS
    t1_merge = sandbox.commit("T1 responds HTTP 202")
    assert (
        complete(sandbox, ids["T1"], "t1-v2", 2, t1_merge, start=False).state
        == TaskState.DONE
    )
    parent = ledger.get_task("parent")
    add_run(sandbox, "parent", "too-soon", 2, role="verifier", head=t1_merge)
    with pytest.raises(InvalidTransition, match="unfinished children"):
        planner.verify_parent(
            "parent",
            "too-soon",
            2,
            t1_merge,
            expected_version=parent.version,
            results={"schema": True, "roundtrip": True},
        )
    command(sandbox.root, "switch", "-c", "t2-candidate")
    t2_head = sandbox.commit("T2 renders schema v2")
    command(sandbox.root, "switch", "integration")
    command(
        sandbox.root, "merge", "--no-ff", "-m", "Integrate T2 on v2", "t2-candidate"
    )
    final, first_parent, second_parent = (
        git(sandbox.root, "rev-list", "--parents", "-n", "1", "HEAD").decode().split()
    )
    assert (first_parent, second_parent) == (t1_merge, t2_head)
    assert (
        complete(sandbox, ids["T2"], "t2-v2", 1, final, start=False, head=t2_head).state
        == TaskState.DONE
    )

    with pytest.raises(VersionConflict, match="integration advanced"):
        planner.verify_parent(
            "parent",
            "too-soon",
            2,
            t1_merge,
            expected_version=parent.version,
            results={"schema": True, "roundtrip": True},
        )
    add_run(sandbox, "parent", "v2-failed", 3, role="verifier", head=final)
    with pytest.raises(InvalidPlan, match="every mapped"):
        planner.verify_parent(
            "parent",
            "v2-failed",
            3,
            final,
            expected_version=parent.version,
            results={"schema": True},
        )
    assert not planner.verify_parent(
        "parent",
        "v2-failed",
        3,
        final,
        expected_version=parent.version,
        results={"schema": True, "roundtrip": False},
    )
    assert ledger.get_task("parent").state == TaskState.IN_PROGRESS
    add_run(sandbox, "parent", "v2-pass", 4, role="verifier", head=final)
    for _ in range(2):
        assert planner.verify_parent(
            "parent",
            "v2-pass",
            4,
            final,
            expected_version=parent.version,
            results={"schema": True, "roundtrip": True},
        )
    assert ledger.get_task("parent").state == TaskState.IN_REVIEW
    assert sandbox.rows(
        "SELECT spec_version, parent_criterion_id, covered_by_task_id, status "
        "FROM acceptance_mappings WHERE parent_task_id = 'parent' ORDER BY 1, 2"
    ) == [
        (1, "roundtrip", "parent", "pending"),
        (1, "schema", ids["T0"], "pending"),
        (2, "roundtrip", "parent", "passed"),
        (2, "schema", amend, "passed"),
    ]
    assert sandbox.rows(
        "SELECT commit_sha, spec_version, passed FROM evidences WHERE "
        "kind = 'parent_verification' ORDER BY passed"
    ) == [(final, 2, 0), (final, 2, 1)]


def test_invalid_mapping_rolls_back_entire_contract_revision(sandbox, running_plan):
    ids, original, _ = running_plan
    parent = sandbox.ledger.get_task("parent")
    t1 = sandbox.ledger.get_task(ids["T1"])
    request = change_request(ids, mappings=())
    with pytest.raises(InvalidPlan, match="unmapped parent criterion"):
        sandbox.planner.revise_contract(
            "parent", expected_version=parent.version, **request
        )
    assert sandbox.ledger.get_task("parent") == parent
    assert sandbox.ledger.get_task(ids["T0"]) == original
    assert sandbox.ledger.get_task(ids["T1"]) == t1
    assert sandbox.rows("SELECT dispatch_state FROM runs WHERE id = 't1-old'") == [
        ("running",)
    ]
    assert sandbox.rows("SELECT id FROM tasks WHERE seq_key = 'T0-amend'") == []
    assert sandbox.rows("SELECT id FROM task_revisions") == []


def test_identical_concurrent_revision_is_written_once(sandbox, running_plan):
    ids, _, _ = running_plan
    parent = sandbox.ledger.get_task("parent")

    def revise(_):
        return sandbox.planner.revise_contract(
            "parent", expected_version=parent.version, **change_request(ids)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(revise, range(2)))
    assert first == second
    assert sandbox.rows("SELECT COUNT(*) FROM tasks WHERE seq_key = 'T0-amend'") == [
        (1,)
    ]
    assert sandbox.ledger.get_task("parent").spec_version == 2


def test_same_spec_stale_epoch_and_unmerged_head_are_rejected(sandbox):
    sandbox.ledger.create_task("parent", "project", "Aggregate")
    task_id = sandbox.planner.apply_plan("parent", plan(), expected_version=1)["T0"]
    claim(sandbox, task_id)
    add_run(sandbox, task_id, "older", 1)
    add_run(sandbox, task_id, "current", 2)
    merged = sandbox.commit("integration")
    command(sandbox.root, "switch", "-c", "isolated-branch")
    candidate = sandbox.commit("unmerged candidate")
    assert not sandbox.planner.receive_result(task_id, "older", 1, candidate)
    assert sandbox.planner.receive_result(task_id, "current", 2, candidate)
    review = sandbox.ledger.get_task(task_id)
    with pytest.raises(VersionConflict, match="fencing epoch"):
        sandbox.planner.authorize_merge(
            task_id, "older", 1, expected_version=review.version
        )
    merging = sandbox.planner.authorize_merge(
        task_id, "current", 2, expected_version=review.version
    )
    with pytest.raises(InvalidTransition, match="not included"):
        sandbox.planner.record_merge(
            task_id, "current", 2, merged, expected_version=merging.version
        )
    assert sandbox.ledger.get_task(task_id).state == TaskState.MERGING


def test_propose_split_narrows_scope_and_holds_follow_on_work(sandbox):
    proposed = updated(plan(), 0, write_scope=("src",))
    sandbox.ledger.create_task("parent", "project", "Aggregate")
    ids = sandbox.planner.apply_plan("parent", proposed, expected_version=1)
    task_id = ids["T0"]
    before = claim(sandbox, task_id)
    add_run(sandbox, task_id, "before-split", 1)
    split = Plan(
        tier="L1",
        module_count=1,
        parallelism=2,
        parent=Step(
            key="retained",
            title="Retain schema",
            write_scope=("src/a.py",),
            acceptance=(criterion(),),
        ),
        children=(
            Step(
                key="fixture",
                title="Extract fixture",
                write_scope=("src/fixture.py",),
                acceptance=(criterion("fixture", "fixture version 1"),),
            ),
            Step(
                key="example",
                title="Extract example",
                write_scope=("src/example.py",),
                acceptance=(criterion("example", "example version 1"),),
            ),
        ),
        acceptance_mappings=(
            Mapping(parent_criterion_id="schema", layer="parent_integration"),
        ),
    )
    with pytest.raises(InvalidPlan, match="removed scope"):
        sandbox.planner.propose_split(
            task_id,
            updated(split, 0, write_scope=("src/a.py",)),
            expected_version=before.version,
            key="split-key",
            actor="worker",
        )
    children = sandbox.planner.propose_split(
        task_id, split, expected_version=before.version, key="split-key", actor="worker"
    )
    assert (
        sandbox.planner.propose_split(
            task_id,
            split,
            expected_version=before.version,
            key="split-key",
            actor="worker",
        )
        == children
    )
    assert sandbox.rows(
        "SELECT spec_version, write_scope_json FROM tasks WHERE id = ?", (task_id,)
    ) == [(2, '["src/a.py"]')]
    assert sandbox.rows(
        "SELECT dispatch_state FROM runs WHERE id = 'before-split'"
    ) == [("superseded",)]
    assert {
        row[0]
        for row in sandbox.rows(
            "SELECT blocker_task_id FROM task_dependencies WHERE task_id = ?",
            (ids["T1"],),
        )
    } == {task_id, *children.values()}
    with pytest.raises(InvalidTransition, match="unfinished dependencies"):
        claim(sandbox, children["fixture"])
    retained = sandbox.commit("narrowed T0")
    assert (
        complete(sandbox, task_id, "after-split", 2, retained).state == TaskState.DONE
    )
    assert claim(sandbox, children["fixture"]).state == TaskState.IN_PROGRESS
    with pytest.raises(InvalidTransition, match="unfinished dependencies"):
        claim(sandbox, ids["T1"])


def test_contract_revision_fences_already_queued_merge(sandbox, running_plan):
    ids, _, original = running_plan
    planner = sandbox.planner
    command(sandbox.root, "switch", "-c", "candidate")
    queued = sandbox.commit("old candidate")
    assert planner.receive_result(ids["T1"], "t1-old", 1, queued)
    review = sandbox.ledger.get_task(ids["T1"])
    authorized = planner.authorize_merge(
        ids["T1"], "t1-old", 1, expected_version=review.version
    )
    parent = sandbox.ledger.get_task("parent")
    planner.revise_contract(
        "parent", expected_version=parent.version, **change_request(ids)
    )
    attempted = []

    def cas(old_sha, new_sha):
        attempted.append((old_sha, new_sha))
        command(sandbox.root, "update-ref", "refs/heads/integration", new_sha, old_sha)

    with pytest.raises(VersionConflict, match="stale spec"):
        planner.record_merge(
            ids["T1"],
            "t1-old",
            1,
            queued,
            expected_version=authorized.version,
            advance_ref=cas,
        )
    assert attempted == []
    assert git(sandbox.root, "rev-parse", "integration").decode().strip() == original


def test_current_candidate_can_advance_with_git_cas_once(sandbox):
    sandbox.ledger.create_task("parent", "project", "Aggregate")
    planner = sandbox.planner
    task_id = planner.apply_plan("parent", plan(), expected_version=1)["T0"]
    claim(sandbox, task_id)
    add_run(sandbox, task_id, "t0-run", 1)
    original = git(sandbox.root, "rev-parse", "integration").decode().strip()
    command(sandbox.root, "switch", "-c", "candidate")
    candidate = sandbox.commit("verified candidate")
    assert planner.receive_result(task_id, "t0-run", 1, candidate)
    review = sandbox.ledger.get_task(task_id)
    authorized = planner.authorize_merge(
        task_id, "t0-run", 1, expected_version=review.version
    )
    recorded = []

    def cas(old_sha, new_sha):
        recorded.append((old_sha, new_sha))
        command(sandbox.root, "update-ref", "refs/heads/integration", new_sha, old_sha)

    for _ in range(2):
        assert (
            planner.record_merge(
                task_id,
                "t0-run",
                1,
                candidate,
                expected_version=authorized.version,
                advance_ref=cas,
            ).state
            == TaskState.DONE
        )
    assert recorded == [(original, candidate)]
    assert git(sandbox.root, "rev-parse", "integration").decode().strip() == candidate


def test_repeated_contract_change_reuses_pending_amendment(sandbox, running_plan):
    ids, original, base = running_plan
    ledger, planner = sandbox.ledger, sandbox.planner
    v1 = ledger.get_task("parent")
    amendments = planner.revise_contract(
        "parent", expected_version=v1.version, **change_request(ids)
    )
    amend = amendments[ids["T0"]]
    claim(sandbox, amend)
    add_run(sandbox, amend, "amend-v2", 1)
    assert planner.receive_result(amend, "amend-v2", 1, base)
    v2 = ledger.get_task("parent")
    args = change_request(
        ids,
        key="revision-v3",
        contracts={ids["T0"]: "API schema=v3"},
        acceptance=(
            criterion(expected="schema=v3"),
            criterion("roundtrip", "HTTP 203"),
        ),
        child_acceptance={
            amend: (criterion(expected="schema=v3"),),
            ids["T1"]: (criterion("roundtrip", "HTTP 203"),),
            ids["T2"]: (criterion("render", "renders schema v3"),),
        },
    )
    assert planner.revise_contract("parent", expected_version=v2.version, **args) == {}
    assert ledger.get_task(ids["T0"]) == original
    assert ledger.get_task(amend).spec_version == 3
    assert ledger.get_task(ids["T1"]).state == TaskState.BLOCKED
    assert ledger.get_task(ids["T2"]).spec_version == 3
    assert sandbox.rows("SELECT COUNT(*) FROM tasks WHERE seq_key = 'T0-amend'") == [
        (1,)
    ]
    assert sandbox.rows("SELECT description FROM tasks WHERE id = ?", (amend,)) == [
        ("API schema=v3",)
    ]
    integrated = sandbox.commit("schema v3")
    claim(sandbox, amend)
    add_run(sandbox, amend, "amend-v3", 1)
    assert planner.receive_result(amend, "amend-v3", 1, integrated)
    merging = planner.authorize_merge(
        amend, "amend-v3", 1, expected_version=ledger.get_task(amend).version
    )
    # Even proof for an ancestor from the same amendment ID is stale at v3.
    sandbox.write(
        "INSERT INTO evidences (id, task_id, run_id, spec_version, kind, commit_sha, passed, summary) "
        "VALUES ('historical-proof', ?, 'amend-v2', 2, 'planner_merge', ?, 1, 'Synthetic v2 evidence')",
        (amend, base),
    )
    done = ledger.transition_task(
        amend, TaskState.DONE, expected_version=merging.version
    )
    before = ledger.get_task(ids["T2"])
    with pytest.raises(
        InvalidTransition, match="no merge evidence on current integration"
    ):
        claim(sandbox, ids["T2"])
    assert ledger.get_task(ids["T2"]) == before
    assert (
        git(sandbox.root, "rev-parse", "refs/heads/integration").decode().strip()
        == integrated
    )

    # Return the synthetic Done marker to its authorized queue state for the positive control.
    sandbox.write("UPDATE tasks SET state = 'Merging' WHERE id = ?", (amend,))
    assert (
        planner.record_merge(
            amend, "amend-v3", 1, integrated, expected_version=done.version
        ).state
        == TaskState.DONE
    )
    for key in ("T1", "T2"):
        claimed = claim(sandbox, ids[key])
        assert (claimed.state, claimed.spec_version) == (TaskState.IN_PROGRESS, 3)


def test_propose_split_of_root_retains_aggregate_until_follow_ons_finish(sandbox):
    ledger, planner = sandbox.ledger, sandbox.planner
    ledger.create_task("root", "project", "Unsplit job")
    planner.apply_plan("root", plan("L0"), expected_version=1)
    root = claim(sandbox, "root")
    add_run(sandbox, "root", "before-split", 1)
    retained = plan("L0").parent.model_copy(update={"write_scope": ("src/a.py",)})
    split = plan().model_copy(
        update={
            "parent": retained,
            "children": (
                Step(
                    key="left",
                    title="Move left",
                    write_scope=("src/b.py",),
                    acceptance=(criterion(),),
                ),
                Step(
                    key="right",
                    title="Move right",
                    write_scope=("src/right.py",),
                    acceptance=(criterion(),),
                ),
            ),
            "acceptance_mappings": plan("L0").acceptance_mappings,
        }
    )
    children = planner.propose_split(
        "root", split, expected_version=root.version, key="root-split", actor="worker"
    )
    assert set(children) == {"main", "left", "right"}
    assert ledger.get_task("root").state == TaskState.IN_PROGRESS
    retained_commit = sandbox.commit("retain part of root")
    assert (
        complete(sandbox, children["main"], "retained", 1, retained_commit).state
        == TaskState.DONE
    )
    assert ledger.get_task("root").state == TaskState.IN_PROGRESS
    add_run(sandbox, "root", "verifier", 2, role="verifier", head=retained_commit)
    with pytest.raises(InvalidTransition, match="unfinished children"):
        planner.verify_parent(
            "root",
            "verifier",
            2,
            retained_commit,
            expected_version=ledger.get_task("root").version,
            results={"schema": True, "roundtrip": True},
        )

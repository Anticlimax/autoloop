import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from test_bots_memory_drill import AUDITOR, SOUL_CARD, change, signal, task_slice
from test_bots_memory_drill import memory as memory
from test_bots_memory_drill import project as project

from autoloop_engine.bots.storage import local_git
from autoloop_engine.drill import (
    DrillCase,
    DrillKind,
    DrillRunner,
    PromptfooDrillEvaluator,
    PromptfooReplay,
    PromptfooSample,
    ReplayObservation,
)
from autoloop_engine.drill.promptfoo import (
    _assertions,
    _config,
    _encoded_observation,
    _summarize,
)
from autoloop_engine.memory import Layer, Proposal
from autoloop_engine.memory.policy import asset_digest
from autoloop_engine.sandbox.macos import MacSandbox
from autoloop_engine.sandbox.scanner import SecretScanner


def _proposal():
    before, after = "Original instructions", "New instructions"
    return Proposal(
        "draft",
        Layer.PROJECT_GUIDANCE,
        "pending",
        {
            "before": before,
            "after": after,
            "before_sha256": asset_digest(before),
            "after_sha256": asset_digest(after),
        },
    )


def _sample(
    proposal, *, candidate_output="checked rows", candidate_skills=("cart-check",)
):
    return PromptfooSample(
        "first-task",
        1,
        "a" * 40,
        ReplayObservation(
            proposal.patch["before_sha256"], "checked rows", ("cart-check",), 0.01, 40
        ),
        ReplayObservation(
            proposal.patch["after_sha256"], candidate_output, candidate_skills, 0.02, 60
        ),
        ("checked rows",),
        ("cart-check",),
        0.03,
        80,
    )


def _rows(sample, *, candidate_passes=True):
    return [
        {
            "testIdx": 0,
            "promptIdx": index,
            "provider": {"id": "echo"},
            "success": passed,
            "failureReason": 0 if passed else 1,
            "response": {"cost": 0, "output": _encoded_observation(observed)},
            "latencyMs": index + 1,
            "gradingResult": {
                "pass": passed,
                "componentResults": [
                    {"pass": assertion_passed, "assertion": assertion}
                    for assertion_passed, assertion in zip(
                        (True, passed), _assertions(sample), strict=True
                    )
                ],
            },
        }
        for index, (observed, passed) in enumerate(
            ((sample.baseline, True), (sample.candidate, candidate_passes))
        )
    ]


def _json(rows):
    return json.dumps({"results": {"results": rows}}).encode()


def test_yaml_is_a_fixed_declarative_config_with_inert_cells():
    proposal = _proposal()
    text = 'file:///private/example\n{{ lookup("example") }}\n客户'
    sample = _sample(proposal, candidate_output=text)
    sample = replace(sample, required_text=(text,), expected_skills=("file://example",))
    config = json.loads(_config(proposal, (sample,), SecretScanner()))
    assert config.keys() == {"prompts", "providers", "sharing", "tests"}
    assert config["providers"] == ["echo"] and config["sharing"] is False
    assert config["prompts"] == ["{{ baseline }}", "{{ candidate }}"]
    test = config["tests"][0]
    assert test["assert"][0]["value"] in test["vars"]["candidate"]
    assert test["assert"][0]["value"] not in test["vars"]["baseline"]
    assert all(assertion["type"] == "contains" for assertion in test["assert"])
    assert "file://" not in json.dumps(config)


@pytest.mark.parametrize("location", ("proposal", "baseline", "candidate", "assertion"))
def test_secret_blocks_before_configuration_or_cli(monkeypatch, location):
    secret = "synthetic-restricted-marker"
    proposal = _proposal()
    sample = _sample(proposal)
    if location == "proposal":
        proposal.patch["diff"] = [secret]
    elif location == "baseline":
        sample = replace(sample, baseline=replace(sample.baseline, output=secret))
    elif location == "candidate":
        sample = replace(
            sample, candidate=replace(sample.candidate, skill_hits=(secret,))
        )
    else:
        sample = replace(sample, required_text=(secret,))
    monkeypatch.setattr(
        shutil, "which", lambda *_: pytest.fail("CLI lookup after secret")
    )
    result = PromptfooDrillEvaluator(SecretScanner(secret.encode())).evaluate(
        proposal, (sample,), is_drill=True
    )
    assert result["status"] == "blocked" and result["reasons"] == ["secret_detected"]
    assert secret not in str(result)


def test_missing_cli_and_non_drill_are_blocking(monkeypatch):
    proposal = _proposal()
    evaluator = PromptfooDrillEvaluator(SecretScanner())
    monkeypatch.setattr(shutil, "which", lambda _: None)
    unavailable = evaluator.evaluate(proposal, (_sample(proposal),), is_drill=True)
    assert unavailable["status"] == "unavailable" and unavailable["blocked"]
    assert unavailable["reasons"] == ["promptfoo_cli_not_found"]
    assert evaluator.evaluate(proposal, (), is_drill=False)["reasons"] == [
        "drill_required"
    ]
    sample = _sample(proposal)
    mismatch = replace(sample, baseline=sample.candidate)
    assert evaluator.evaluate(proposal, (mismatch,), is_drill=True)["reasons"] == [
        "invalid_replay_input"
    ]


@pytest.mark.parametrize(
    ("changes", "candidate_passes", "reason"),
    (
        ({}, False, "pass_rate_decreased"),
        ({"max_cost_usd": 0.019}, True, "cost_limit_exceeded"),
        ({"max_latency_ms": 59}, True, "latency_limit_exceeded"),
        ({"max_cost_usd": 0.02, "max_latency_ms": 60}, True, None),
    ),
)
def test_simulated_json_regression_and_limit_boundaries(
    changes, candidate_passes, reason
):
    sample = _sample(
        _proposal(), candidate_skills=("cart-check",) if candidate_passes else ()
    )
    sample = replace(sample, **changes)
    rows = _rows(sample, candidate_passes=candidate_passes)
    report = _summarize(_json(rows[::-1]), (sample,), 0 if candidate_passes else 100)
    assert report["status"] == ("regressed" if reason else "passed")
    assert report["blocked"] == bool(reason) and report["reasons"] == (
        [reason] if reason else []
    )
    assert report["baseline"]["pass_rate"] == 1
    assert report["candidate"]["pass_rate"] == int(candidate_passes)
    assert report["delta"]["cost_usd"] == 0.01
    assert report["delta"]["latency_ms"] == 20
    assert report["delta"]["echo_latency_ms"] == 1


@pytest.mark.parametrize(
    "corruption", ("missing", "duplicate", "execution_error", "metrics", "exit")
)
def test_simulated_json_missing_or_invalid_evidence_is_rejected(corruption):
    sample = _sample(_proposal())
    rows = _rows(sample)
    code = 0
    if corruption == "missing":
        rows.pop()
    elif corruption == "duplicate":
        rows[1] = rows[0]
    elif corruption == "execution_error":
        rows[1]["failureReason"] = 2
    elif corruption == "metrics":
        rows[1]["latencyMs"] = float("nan")
    else:
        code = 100
    with pytest.raises(ValueError):
        _summarize(_json(rows), (sample,), code)


@pytest.mark.slow
@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")
def test_real_promptfoo_project_drill_reads_ledger_and_preserves_baseline(
    memory, project, monkeypatch
):
    binary = shutil.which("promptfoo")
    runtime = os.environ.get("AUTOLOOP_TEST_PROMPTFOO_RUNTIME")
    node = shutil.which("node")
    if not (binary and runtime and node):
        pytest.skip("requires installed Promptfoo and AUTOLOOP_TEST_PROMPTFOO_RUNTIME")

    bot, ledger, store, service = memory
    model, repo, historical, _ = project
    proposal = service.propose_change((signal(service),), change(SOUL_CARD))
    sample = replace(_sample(proposal, candidate_skills=()), commit=historical)
    case = DrillCase(task_slice(model), historical, ())
    refs = local_git(repo, "show-ref")
    assets = local_git(bot.root, "rev-parse", "HEAD")
    original_run = MacSandbox.run
    runs = []

    def track_seatbelt(sandbox, argv, **kwargs):
        config = sandbox.worktree / "promptfooconfig.yaml"
        assert config.is_file() and config.stat().st_mode & 0o777 == 0o600
        assert sandbox.worktree.name == "is_drill" and sandbox.gateway is None
        assert "AUTOLOOP_IS_DRILL=true" in argv
        assert not kwargs.get("worktree_write")
        assert "checked rows" not in config.read_text()
        runs.append(sandbox.worktree.parent)
        return original_run(sandbox, argv, **kwargs)

    monkeypatch.setattr(MacSandbox, "run", track_seatbelt)
    runner = DrillRunner(
        store,
        model.slug,
        client_scope=model.client_scope,
        ledger=ledger,
        runtime_read=(Path(runtime),),
        executable_dirs=(Path(node).resolve().parent,),
    )
    result = runner.run(
        DrillKind.EVOLUTION_REPLAY,
        (case,),
        requested=AUDITOR,
        promptfoo=PromptfooReplay(proposal.id, (sample,)),
    )
    text = result.report_path.read_text()
    report = json.loads(text)
    assert result.is_drill and not result.passed
    assert report["is_drill"] and not report["passed"]
    assert report["promptfoo"]["status"] == "regressed", report["promptfoo"]
    assert report["promptfoo"]["reasons"] == ["pass_rate_decreased"]
    assert report["promptfoo"]["baseline"]["pass_rate"] == 1
    assert report["promptfoo"]["candidate"]["pass_rate"] == 0
    cell = report["promptfoo"]["samples"][0]["candidate"]
    assert cell["behavior_assertions_passed"] and not cell["skill_assertions_passed"]
    assert (
        "checked rows" not in text
        and "cart-check" not in text
        and str(repo) not in text
    )
    assert len(runs) == 1 and not runs[0].exists()
    assert local_git(repo, "show-ref") == refs and not local_git(
        repo, "status", "--porcelain"
    )
    assert local_git(bot.root, "rev-parse", "HEAD") == assets
    assert service.get(proposal.id)[0].status == "pending"

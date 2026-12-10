import io
import os
import shutil
import socket
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path, PurePosixPath
from unittest.mock import Mock

import pytest

from autoloop_engine.models import ObservationStatus, WorkerRole
from autoloop_engine.routing.router import (
    AllowedPolicy,
    EscalationGrant,
    Health,
    ModelOption,
    ModelPin,
    ModelSelector,
    RouteDecision,
    RouteStatus,
    RouteTarget,
    StartupObservation,
    StartupVerifier,
    StepRequest,
)
from autoloop_engine.runners.adapters import (
    CapabilityCatalog,
    ClaudeCliAdapter,
    CodexCliAdapter,
    RunResult,
)
from autoloop_engine.runners.runtime import DispatchResult, RunnerRuntime
from autoloop_engine.sandbox.macos import LoopbackGateway, MacSandbox, SandboxError
from autoloop_engine.sandbox.scanner import PlaintextSecretError, SecretScanner
from autoloop_engine.sandbox.secrets import (
    CredentialScope,
    SecretAccessDenied,
    SecretStore,
)

CODEX = RouteTarget("codex", "sol", "high", "dev", frozenset({"shell"}))
CLAUDE = RouteTarget("claude", "sonnet", "high", "review", frozenset({"Read"}))
BROWSER = RouteTarget("codex", "terra", "high", "browser", frozenset({"browser"}))
SAME_LEVEL = RouteTarget("codex", "same-level", "high", "dev", CODEX.tools)
LOW = RouteTarget("codex", "low", "low", "dev", CODEX.tools)
TOP = RouteTarget("codex", "top", "high", "dev", CODEX.tools)
OTHER_ACCOUNT = replace(CODEX, account="other-client")
ALL = frozenset({CODEX, CLAUDE, BROWSER, SAME_LEVEL, LOW, TOP, OTHER_ACCOUNT})
STEP = StepRequest("project-a", "task", 3, "build", "client-a", WorkerRole.BUILDER, 10)
BUILD = frozenset({WorkerRole.BUILDER, WorkerRole.VERIFIER})
CODING = frozenset({"coding"})
MACOS = pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt")


@pytest.fixture
def policy():
    return AllowedPolicy(
        STEP.project_id,
        ALL,
        {STEP.client_scope: ALL - {OTHER_ACCOUNT}, "private": frozenset({CODEX})},
        frozenset({TOP}),
    )


@pytest.fixture
def selector():
    return ModelSelector(
        (
            ModelOption(
                CODEX,
                BUILD,
                CODING,
                "standard",
                2,
                6,
                fallback_chain=(LOW, OTHER_ACCOUNT, SAME_LEVEL),
            ),
            ModelOption(SAME_LEVEL, BUILD, CODING, "standard", 2, 7),
            ModelOption(LOW, BUILD, CODING, "entry", 0, 1, priority=10),
            ModelOption(TOP, BUILD, CODING, "frontier", 5, 9),
            ModelOption(OTHER_ACCOUNT, BUILD, CODING, "standard", 2, 0),
            ModelOption(CLAUDE, BUILD, CODING, "standard", 3, 8),
            ModelOption(
                BROWSER,
                frozenset({WorkerRole.BROWSER_QA}),
                frozenset({"browser"}),
                "standard",
                1,
                5,
            ),
        )
    )


def pin(target):
    return ModelPin(target.provider, target.model, target.effort)


def route(policy, selector, step=STEP, health=None, grants=frozenset()):
    return selector.select(step, policy.authorize(step, grants), health or {})


def test_policy_checks_project_client_provider_account_tools_before_selecting(
    policy, selector
):
    assert route(policy, selector).target == CODEX
    assert OTHER_ACCOUNT not in policy.authorize(STEP)
    assert not policy.authorize(replace(STEP, project_id="other-project"))
    assert not policy.authorize(replace(STEP, client_scope="unknown"))
    assert policy.authorize(replace(STEP, client_scope="private")) == {CODEX}
    narrower = replace(
        policy, project_targets=frozenset({replace(CODEX, tools=frozenset())})
    )
    assert route(narrower, selector).status == RouteStatus.UNAUTHORIZED


def test_task_pin_applies_to_every_step_step_pin_applies_to_one(policy, selector):
    build = replace(STEP, pin_step_model=pin(CODEX))
    browser = replace(
        STEP,
        step_id="browse",
        role=WorkerRole.BROWSER_QA,
        required_capabilities=frozenset({"browser"}),
        required_tools=BROWSER.tools,
    )
    assert route(policy, selector, build).target == CODEX
    assert route(policy, selector, browser).target == BROWSER
    task_pinned = replace(browser, pin_task_model=pin(CODEX))
    assert route(policy, selector, task_pinned).status == RouteStatus.MISSING_CAPABILITY
    assert route(
        policy, selector, replace(task_pinned, pin_step_model=pin(BROWSER))
    ).status == (RouteStatus.UNAUTHORIZED)


@pytest.mark.parametrize("pin_field", ["pin_task_model", "pin_step_model"])
def test_fixed_model_429_stalls_without_crossing_pin(policy, selector, pin_field):
    step = replace(STEP, **{pin_field: pin(CODEX)})
    decision = route(policy, selector, step, {CODEX: Health.RATE_LIMITED})
    assert decision == RouteDecision(RouteStatus.RATE_LIMITED, rate_limited=(CODEX,))


def test_429_uses_explicit_chain_same_level_exact_scope_and_live_budget(
    policy, selector
):
    decision = route(policy, selector, health={CODEX: Health.RATE_LIMITED})
    assert decision == RouteDecision(RouteStatus.SELECTED, SAME_LEVEL, (CODEX,))
    next_decision = selector.after_rate_limit(
        STEP, policy.authorize(STEP), {}, decision
    )
    assert next_decision == RouteDecision(
        RouteStatus.RATE_LIMITED, rate_limited=(CODEX, SAME_LEVEL)
    )
    step = replace(STEP, budget_remaining=6)
    assert (
        route(policy, selector, step, {CODEX: Health.RATE_LIMITED}).status
        == RouteStatus.RATE_LIMITED
    )
    assert (
        route(
            policy,
            selector,
            health={
                CODEX: Health.RATE_LIMITED,
                SAME_LEVEL: Health.UNAVAILABLE,
            },
        ).status
        == RouteStatus.RATE_LIMITED
    )


def test_budget_capabilities_health_and_independent_provider(policy, selector):
    assert route(policy, selector, replace(STEP, budget_remaining=0)).status == (
        RouteStatus.BUDGET_EXHAUSTED
    )
    assert route(
        policy, selector, replace(STEP, required_tools=frozenset({"browser"}))
    ).status == (RouteStatus.MISSING_CAPABILITY)
    assert route(
        policy, selector, health={target: Health.UNAVAILABLE for target in ALL}
    ).status == (RouteStatus.UNAVAILABLE)
    assert route(policy, selector, health={CODEX: Health.DEGRADED}).target == SAME_LEVEL
    cross = replace(STEP, role=WorkerRole.VERIFIER, independent_of_provider="codex")
    assert route(policy, selector, cross).target == CLAUDE
    assert route(policy, selector, replace(cross, client_scope="private")).status == (
        RouteStatus.MISSING_CAPABILITY
    )


def test_only_exact_authorization_can_escalate(policy, selector):
    complex_step = replace(STEP, complexity=5)
    grant = EscalationGrant(
        STEP.project_id, STEP.task_id, STEP.spec_version, STEP.step_id, TOP
    )
    wrong_grants = frozenset(
        {
            replace(grant, spec_version=2),
            replace(grant, step_id="other"),
            replace(grant, target=CODEX),
        }
    )
    assert route(policy, selector, complex_step, grants=wrong_grants).status == (
        RouteStatus.MISSING_CAPABILITY
    )
    assert (
        route(policy, selector, complex_step, grants=frozenset({grant})).target == TOP
    )


def observation(target=CODEX):
    return StartupObservation(
        target.provider,
        target.model,
        target.effort,
        target.account,
        target.tools,
        "test",
        "test-id",
    )


@pytest.mark.parametrize(
    "field", ["provider", "model", "effort", "account", "tools", "session_id"]
)
def test_missing_startup_fields_cannot_write_even_with_waiver(field):
    actual = replace(observation(), **{field: None})
    strict = StartupVerifier().verify("run", CODEX, actual)
    allowed = StartupVerifier().verify(
        "run", CODEX, actual, allow_unobservable_readonly=True
    )
    assert (
        strict.observation_status
        == allowed.observation_status
        == ObservationStatus.UNOBSERVABLE
    )
    assert not strict.may_continue_readonly and allowed.may_continue_readonly
    assert not strict.may_write and not allowed.may_write


@pytest.mark.parametrize(
    "field,value",
    [
        ("provider", "claude"),
        ("model", "wrong"),
        ("effort", "low"),
        ("account", "other"),
        ("tools", frozenset({"extra"})),
    ],
)
def test_startup_mismatch_fuses_even_with_readonly_waiver(field, value):
    receipt = StartupVerifier().verify(
        "run",
        CODEX,
        replace(observation(), **{field: value}),
        allow_unobservable_readonly=True,
    )
    assert receipt.observation_status == ObservationStatus.MISMATCH
    assert receipt.mismatched == (field,)
    assert not receipt.may_continue_readonly and not receipt.may_write


def test_native_startup_contract_does_not_copy_argv_into_observed():
    observed = CodexCliAdapter.observe(
        {
            "thread": {"id": "real-codex-id"},
            "modelProvider": "openai",
            "model": "sol",
            "reasoningEffort": "high",
        },
        {"userId": "dev"},
        {"config": {"features": {"plugins": False, "apps": False, "shell_tool": True}}},
    )
    assert StartupVerifier().verify("run", CODEX, observed).may_write
    unknown_config = CodexCliAdapter.observe({"thread": {"id": "id"}}, {}, {})
    assert unknown_config.effort is None and unknown_config.tools is None
    observed = ClaudeCliAdapter.observe(
        (
            {"type": "assistant", "model": "untrusted-content", "effort": "high"},
            {
                "type": "system",
                "subtype": "init",
                "model": "sonnet",
                "session_id": "real-claude-id",
                "tools": ["Read"],
                "effort": "high",
                "apiKeySource": "env",
            },
        )
    )
    receipt = StartupVerifier().verify("run", CLAUDE, observed)
    assert receipt.missing == ("effort", "account")
    assert receipt.observed.model == "sonnet" and receipt.observed.tools == {"Read"}
    assert not receipt.may_write


@pytest.fixture
def two_projects(tmp_path):
    a, b, cache = (tmp_path / part for part in ("a", "b", "cache"))
    a.mkdir()
    b.mkdir()
    cache.mkdir(mode=0o700)
    return a, b, cache


def test_runtime_authorizes_launch_and_breaks_on_mismatch(
    policy, selector, two_projects
):
    a, b, cache = two_projects
    launches = []

    class FixtureAdapter:
        def run(self, sandbox, target, run_id, prompt, **kwargs):
            launches.append(target)
            observed = replace(observation(target), effort="low")
            return RunResult(
                StartupVerifier().verify(run_id, target, observed), False, True
            )

    runtime = RunnerRuntime(policy, selector, {"codex": FixtureAdapter()})
    args = (STEP, "run", a)
    kwargs = {"health": {}, "scanner": SecretScanner()}
    with pytest.raises(PermissionError, match="worktree"):
        runtime.dispatch(*args, lambda _: MacSandbox(b, cache), "example", **kwargs)
    blocked = runtime.dispatch(
        replace(STEP, client_scope="missing"),
        "run",
        a,
        lambda _: MacSandbox(a, cache),
        "example",
        **kwargs,
    )
    assert blocked.decision.status == RouteStatus.UNAUTHORIZED and not launches
    result = runtime.dispatch(
        *args, lambda _: MacSandbox(a, cache), "example", **kwargs
    )
    assert result.attempts[0].observation_status == ObservationStatus.MISMATCH
    assert launches == [CODEX]


def test_runtime_retains_actual_429_attempt_and_same_level_launch(
    policy, selector, two_projects
):
    a, _, cache = two_projects
    launches = []

    class FixtureAdapter:
        def run(self, sandbox, target, run_id, prompt, **kwargs):
            launches.append(target)
            receipt = StartupVerifier().verify(run_id, target, observation(target))
            return RunResult(receipt, target != CODEX, rate_limited=target == CODEX)

    runtime = RunnerRuntime(policy, selector, {"codex": FixtureAdapter()})
    result = runtime.dispatch(
        STEP,
        "run",
        a,
        lambda _: MacSandbox(a, cache),
        "fixture",
        health={},
        scanner=SecretScanner(),
    )
    assert launches == [CODEX, SAME_LEVEL]
    assert result.decision == RouteDecision(RouteStatus.SELECTED, SAME_LEVEL, (CODEX,))
    assert [receipt.requested for receipt in result.attempts] == launches
    assert result.result is not None and result.result.startup.may_write


def test_scanner_withholds_credential_payload_before_ledger_or_log_encoding():
    scanner = SecretScanner(b"opaque-fixture-value")
    assert scanner.json_bytes({"secret_ref": "9a1b"}) == b'{"secret_ref": "9a1b"}'
    for secret in ("opaque-fixture-value", "ghp_" + "t" * 25, "Bearer " + "t" * 20):
        with pytest.raises(PlaintextSecretError, match="withheld") as blocked:
            scanner.json_bytes({"raw_output": secret})
        assert secret not in str(blocked.value)


def test_verified_publish_path_scope_and_secret_scanning(two_projects):
    a, b, _ = two_projects
    (a / "alias").symlink_to(b, target_is_directory=True)
    target = PurePosixPath("result.txt")
    scanner = SecretScanner(b"synthetic-value")
    options = {"authorized_paths": frozenset({target}), "scanner": scanner}
    decision = RouteDecision(RouteStatus.SELECTED, CODEX)
    unverified = StartupVerifier().verify("run", CODEX, StartupObservation())
    draft = DispatchResult(decision, a, (unverified,), RunResult(unverified, True))
    with pytest.raises(PermissionError, match="verified"):
        draft.publish_file(target, b"hello", **options)
    verified = StartupVerifier().verify("run", CODEX, observation())
    result = DispatchResult(decision, a, (verified,), RunResult(verified, True))
    with pytest.raises(PlaintextSecretError, match="withheld"):
        result.publish_file(target, b"synthetic-value", **options)
    assert not (a / target).exists()
    alias = PurePosixPath("alias/external.txt")
    with pytest.raises(OSError):
        result.publish_file(
            alias, b"hello", authorized_paths=frozenset({alias}), scanner=scanner
        )
    assert list(b.iterdir()) == []
    result.publish_file(target, b"hello", **options)
    assert (a / target).read_bytes() == b"hello"
    assert list(a.glob(".autoloop-*")) == []


@MACOS
def test_real_seatbelt_reads_one_project_and_writes_only_allowed_paths(two_projects):
    a, b, cache = two_projects
    (a / "input").write_bytes(b"project-a-fixture")
    (b / "credential").write_bytes(b"project-b-synthetic")
    (a / "link").symlink_to(b / "credential")
    sandbox = MacSandbox(a, cache)
    assert sandbox.run(("/bin/cat", "input")).stdout == b"project-a-fixture"
    for path in (b / "credential", a / "link"):
        denied = sandbox.run(("/bin/cat", str(path)))
        assert (
            denied.returncode
            and not denied.stdout
            and b"Operation not permitted" in denied.stderr
        )
    command = ("/bin/sh", "-c", 'printf ok > "$1"', "fixture")
    assert sandbox.run((*command, str(cache / "allowed"))).returncode == 0
    assert sandbox.run((*command, str(a / "output"))).returncode != 0
    assert (
        sandbox.run((*command, str(a / "output")), worktree_write=True).returncode == 0
    )
    assert (
        sandbox.run((*command, str(b / "output")), worktree_write=True).returncode != 0
    )
    assert not (b / "output").exists()
    print(
        "Seatbelt verified own read/cache write, denied foreign read/link/write, gated own write"
    )


@MACOS
def test_real_secret_run_scope_expiry_and_zero_plaintext(
    two_projects, tmp_path, caplog, capsys
):
    a, b, cache = two_projects
    now = [100.0]
    scope = CredentialScope(
        "project-a", "task", 3, "build", "run", "codex", "dev", "local", a
    )
    scope_b = replace(scope, project_id="project-b", run_id="run-b", worktree=b)
    startup = StartupVerifier().verify("run", CODEX, observation())
    sandbox = MacSandbox(a, cache)
    approved = lambda scope, ref_id: True  # noqa: E731
    first = b"fixture-A-opaque"
    second = b"fixture-B-opaque"
    with SecretStore(tmp_path / "refs", clock=lambda: now[0]) as store:
        good = store.put_from_local_input(scope, io.BytesIO(first))
        other = store.put_from_local_input(scope_b, io.BytesIO(second), ttl=1)
        assert (store.root / good.id).stat().st_mode & 0o777 == 0o600
        outsider = sandbox.run(("/bin/cat", str(store.root / other.id)))
        assert outsider.returncode != 0 and not outsider.stdout
        with pytest.raises(SecretAccessDenied, match="verified run"):
            store.run_local(
                other.id,
                scope,
                startup,
                sandbox,
                ("/usr/bin/wc", "-c"),
                authorize=approved,
            )
        with pytest.raises(SecretAccessDenied, match="authorization"):
            store.run_local(
                good.id,
                scope,
                startup,
                sandbox,
                ("/usr/bin/wc", "-c"),
                authorize=lambda *_: False,
            )
        result = store.run_local(
            good.id, scope, startup, sandbox, ("/usr/bin/wc", "-c"), authorize=approved
        )
        assert result == 0 and not (store.root / good.id).exists()
        with pytest.raises(SecretAccessDenied, match="verified run"):
            store.run_local(
                good.id,
                scope,
                startup,
                sandbox,
                ("/usr/bin/wc", "-c"),
                authorize=approved,
            )
        echo = store.put_from_local_input(scope, io.BytesIO(first))
        with pytest.raises(PlaintextSecretError, match="withheld") as failure:
            store.run_local(
                echo.id, scope, startup, sandbox, ("/bin/cat",), authorize=approved
            )
        assert not (store.root / echo.id).exists()
        now[0] += 1
        assert store.reap_expired() == 1 and not (store.root / other.id).exists()
        unwritten = store.put_from_local_input(scope, io.BytesIO(first))
        forbidden = (
            "/bin/sh",
            "-c",
            'cat > "$1"',
            "fixture",
            str(cache / "secret-copy"),
        )
        assert (
            store.run_local(
                unwritten.id, scope, startup, sandbox, forbidden, authorize=approved
            )
            != 0
        )
        assert not (cache / "secret-copy").exists()
    captured = capsys.readouterr()
    for output in (
        captured.out,
        captured.err,
        caplog.text,
        str(failure.value),
        repr(good),
        repr(other),
    ):
        assert first.decode() not in output and second.decode() not in output
    print(
        "Seatbelt credential input one-shot; foreign/run mismatch, cache write and output blocked"
    )


@pytest.mark.parametrize("elapsed", [1.0, 2.0], ids=["at-expiry", "after-expiry"])
@pytest.mark.parametrize("phase", ["authorization", "cleanup"])
def test_expiry_prevents_private_action(
    two_projects, tmp_path, monkeypatch, phase, elapsed
):
    a, _, cache = two_projects
    scope = CredentialScope(
        "project-a", "task", 3, "build", "run", "codex", "dev", "local", a
    )
    startup = StartupVerifier().verify("run", CODEX, observation())
    sandbox = MacSandbox(a, cache)
    action = Mock()
    monkeypatch.setattr(MacSandbox, "run", action)
    now = 100.0

    def authorize(candidate, ref_id):
        nonlocal now
        assert (candidate, ref_id) == (scope, ref.id)
        if phase == "authorization":
            now += elapsed
        return True

    with SecretStore(tmp_path / "refs", clock=lambda: now) as store:
        ref = store.put_from_local_input(scope, io.BytesIO(b"expiry-fixture"), ttl=1)
        destroy = store._destroy

        def destroy_after_delay(candidate):
            nonlocal now
            destroy(candidate)
            now += elapsed

        if phase == "cleanup":
            monkeypatch.setattr(store, "_destroy", destroy_after_delay)
        with pytest.raises(SecretAccessDenied, match="expired"):
            store.run_local(
                ref.id,
                scope,
                startup,
                sandbox,
                ("/usr/bin/wc", "-c"),
                authorize=authorize,
            )
        action.assert_not_called()
        assert not (store.root / ref.id).exists()
        with pytest.raises(SecretAccessDenied, match="verified run"):
            store.run_local(
                ref.id,
                scope,
                startup,
                sandbox,
                ("/usr/bin/wc", "-c"),
                authorize=authorize,
            )


@MACOS
@pytest.mark.parametrize(
    "elapsed, can_deliver",
    [(0.5, True), (1.0, False), (2.0, False)],
    ids=["before-expiry", "at-expiry", "after-expiry"],
)
def test_private_write_uses_current_time_after_sandbox_start(
    two_projects, tmp_path, monkeypatch, elapsed, can_deliver
):
    a, _, cache = two_projects
    scope = CredentialScope(
        "project-a", "task", 3, "build", "run", "codex", "dev", "local", a
    )
    startup = StartupVerifier().verify("run", CODEX, observation())
    sandbox = MacSandbox(a, cache)
    now = 100.0
    child_input_fd = None
    open_sandbox = MacSandbox.open

    @contextmanager
    def open_after_delay(driver, *args, **kwargs):
        nonlocal now, child_input_fd
        with open_sandbox(driver, *args, **kwargs) as child:
            assert child.stdin is not None
            child_input_fd = child.stdin.fileno()
            now += elapsed
            yield child

    monkeypatch.setattr(MacSandbox, "open", open_after_delay)
    write = Mock(wraps=os.write)
    monkeypatch.setattr(os, "write", write)
    fixture = b"expiry-fixture"
    with SecretStore(tmp_path / "refs", clock=lambda: now) as store:
        ref = store.put_from_local_input(scope, io.BytesIO(fixture), ttl=1)

        def run_action():
            return store.run_local(
                ref.id,
                scope,
                startup,
                sandbox,
                (
                    "/bin/sh",
                    "-c",
                    'test "$(/usr/bin/wc -c)" -eq "$1"',
                    "fixture",
                    str(len(fixture)),
                ),
                authorize=lambda candidate, ref_id: (
                    (candidate, ref_id) == (scope, ref.id)
                ),
            )

        if can_deliver:
            assert run_action() == 0
        else:
            with pytest.raises(SecretAccessDenied, match="expired"):
                run_action()
        assert child_input_fd is not None
        assert any(call.args[0] == child_input_fd for call in write.call_args_list) == (
            can_deliver
        )
        assert not (store.root / ref.id).exists()


def test_crash_recovery_reaps_refs_and_preserves_live_owner(tmp_path):
    root = tmp_path / "refs"
    ready = tmp_path / "ready"
    child = (
        "import io, os, sys, time\n"
        "from pathlib import Path\n"
        "from autoloop_engine.sandbox.secrets import CredentialScope, SecretStore\n"
        "with SecretStore(Path(sys.argv[1])) as store:\n"
        "    scope = CredentialScope('p', 't', 1, 's', 'r', 'codex', 'dev', 'local', Path.cwd())\n"
        "    ref = store.put_from_local_input(scope, io.BytesIO(b'crash-fixture-only'))\n"
        "    Path(sys.argv[2]).write_text(ref.id)\n"
        "    print('ready', flush=True)\n"
        "    time.sleep(60)\n"
    )
    environment = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
    }
    with subprocess.Popen(
        (sys.executable, "-c", child, str(root), str(ready)),
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            assert process.stdout and process.stdout.readline() == b"ready\n"
            ref = root / ready.read_text()
            assert ref.is_file()
            with pytest.raises(SecretAccessDenied, match="live supervisor"):
                with SecretStore(root):
                    pytest.fail("a live supervisor must retain its file")
            assert ref.is_file()
        finally:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
        assert b"crash-fixture-only" not in stdout + stderr
    assert ref.is_file()
    with SecretStore(root) as recovered:
        assert recovered.recovered == 1 and not ref.exists()
    print(
        "SIGKILL left one local reference; restart reaped it and preserved the live owner case"
    )


@MACOS
@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_real_cli_capability_probes(provider, two_projects):
    adapters = CapabilityCatalog.discover()
    if provider not in adapters:
        pytest.skip(f"{provider} CLI is not installed")
    adapter = adapters[provider]
    exe = adapter.executable
    runtime = (exe.parent.parent,) if exe.name == "codex.js" else (exe,)
    node = shutil.which("node")
    dirs = (Path(node).resolve().parent,) if node and exe.name == "codex.js" else ()
    a, _, cache = two_projects
    sandbox = MacSandbox(a, cache, runtime, dirs)
    capability = adapter.probe(sandbox)
    assert capability.provider == provider
    assert capability.capabilities == {"coding", "structured_events"}
    assert "model" in capability.observable_fields
    print(f"{provider} real sandboxed version probe {capability.version}")
    model = "gpt-6.2-sol" if provider == "codex" else "claude-sonnet-4-6"
    target = RouteTarget(provider, model, "high", "synthetic-account")
    result = adapter.run(
        sandbox,
        target,
        "native-offline-probe",
        None,
        scanner=SecretScanner(),
        allow_unobservable_readonly=True,
    )
    startup = result.startup
    assert startup.observed.provider == provider and startup.observed.model == model
    assert startup.observed.session_id and startup.observed.tools == frozenset()
    assert startup.observed.account is None
    assert startup.observation_status == ObservationStatus.UNOBSERVABLE
    assert not startup.may_write and not result.success
    if provider == "codex":
        assert startup.observed.effort == "high" and startup.missing == ("account",)
    else:
        assert startup.missing == ("effort", "account") and result.exit_code != 0
    print(
        f"{provider} offline startup receipt {startup!r} exit_code={result.exit_code!r}"
    )


@MACOS
def test_real_seatbelt_loopback_access_is_limited_to_bound_listener(two_projects):
    a, _, cache = two_projects
    with socket.socket() as allowed, socket.socket() as denied:
        for listener in (allowed, denied):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
        sandbox = MacSandbox(
            a,
            cache,
            gateway=LoopbackGateway("claude", "fixture", allowed.getsockname()[1]),
        )
        ok = sandbox.run(
            ("/usr/bin/nc", "-z", "-w", "1", "127.0.0.1", str(allowed.getsockname()[1]))
        )
        no = sandbox.run(
            ("/usr/bin/nc", "-z", "-w", "1", "127.0.0.1", str(denied.getsockname()[1]))
        )
        assert ok.returncode == 0 and no.returncode != 0
        print("Seatbelt connected only to the dedicated loopback port")


@MACOS
def test_sandbox_timeout_and_output_bounds(two_projects):
    a, _, cache = two_projects
    sandbox = MacSandbox(a, cache)
    with pytest.raises(SandboxError, match="time limit"):
        sandbox.run(("/bin/sleep", "5"), timeout=0.1)
    with pytest.raises(SandboxError, match="output limit"):
        sandbox.run(("/bin/echo", "too much"), max_output=4)


def test_t3_usage_windows_respect_account_subprovider_freshness_and_http_quota():
    from datetime import UTC, datetime, timedelta

    from autoloop_engine.routing.usage import UsageSnapshot

    now = datetime(2026, 12, 6, 10, tzinfo=UTC)
    reset = (now + timedelta(days=1)).isoformat()
    primary = {"id": "weekly", "kind": "weekly", "usedPercent": 2, "resetsAt": reset}
    pi = {"instanceId": "pi", "driver": "pi", "auth": {"email": "pi@example.test"}, "models": [
        {"slug": "opencode-go/model", "subProvider": "opencode-go"},
        {"slug": "other/model", "subProvider": "other"},
    ], "usageLimits": {"checkedAt": now.isoformat(), "windows": [
        primary,
        {"id": "go", "kind": "session", "usedPercent": 100, "providerIds": ["opencode-go"], "resetsAt": reset},
        {"id": "elapsed", "kind": "session", "usedPercent": 100, "resetsAt": now.isoformat()},
        {"id": "other-only", "kind": "weekly", "usedPercent": 100, "modelIds": ["other/special"]},
    ]}}
    authorized = {"id": "balance", "kind": "http", "checkedAt": now.isoformat(), "quotaAccounts": [
        {"id": "other-account", "windows": [{"id": "empty", "usedPercent": 100}]},
        {"id": "pi-account", "providerInstanceId": "pi", "windows": [
            {"id": "balance", "kind": "monthly", "usedPercent": 60},
        ]},
    ]}
    unrelated = {"id": "other-account", "kind": "cliproxy", "accounts": [
        {"driver": "pi", "email": "someone-else@example.test", "usageLimits": {
            "checkedAt": now.isoformat(), "windows": [{**primary, "usedPercent": 100}],
        }},
    ]}
    snapshot = UsageSnapshot(now, (pi,), (authorized, unrelated))

    go = snapshot.quota("pi", "opencode-go/model", now)
    assert [window["id"] for window in go.exhausted] == ["go"]
    assert go.recovers_at == reset
    other = snapshot.quota("pi", "other/model", now)
    assert not other.exhausted
    assert {window["id"]: window.get("remaining") for window in other.windows} == {
        "weekly": 98, "elapsed": None, "balance": 40,
    }
    assert {window["source"] for window in other.windows} == {
        "providerUsageLimits", "usageLimitSources:balance",
    }
    assert not snapshot.quota("pi", "opencode-go/model", now + timedelta(minutes=16)).exhausted

    private = {**pi, "usageLimits": {**pi["usageLimits"], "needsUsageAccess": True}}
    result = UsageSnapshot(now, (private,)).quota("pi", "opencode-go/model", now)
    assert all(window["unknown"] == "needs_usage_access" for window in result.windows)


def test_t3_hub_quota_uses_the_routed_account_pool():
    from datetime import UTC, datetime, timedelta

    from autoloop_engine.routing.usage import UsageSnapshot

    now = datetime(2026, 12, 6, 10, tzinfo=UTC)
    first_reset = now + timedelta(hours=2)
    second_reset = now + timedelta(hours=5)

    def account(name, used, reset, models):
        return {"id": name, "driver": "codex", "models": models,
                "usageLimits": {"checkedAt": now.isoformat(), "windows": [
                    {"id": "weekly", "usedPercent": used, "resetsAt": reset.isoformat()},
                ]}}

    provider = {"instanceId": "hub-facing", "driver": "codex",
                "auth": {"endpoint": "http://local-hub"}}
    first = account("a", 100, first_reset, ["target"])
    second = account("b", 80, second_reset, ["target"])
    unrelated = account("c", 0, first_reset, ["separate"])

    def quota(*accounts, unread=()):
        source = {"id": "hub", "kind": "cliproxy", "origin": "http://local-hub",
                  "accounts": list(accounts), "unreadProviders": list(unread)}
        return UsageSnapshot(now, (provider,), (source,)).quota("hub-facing", "target", now)

    assert not quota(first, second, unrelated).exhausted
    second = account("b", 100, second_reset, ["target"])
    assert quota(first, second, unrelated).recovers_at == first_reset.isoformat()
    assert not quota(first, second, unrelated, unread=("codex",)).exhausted

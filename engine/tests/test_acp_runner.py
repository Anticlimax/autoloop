import json
import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from queue import SimpleQueue
from threading import Event
from types import SimpleNamespace

import pytest

from autoloop_engine.routing.router import RouteTarget
from autoloop_engine.runners import acp
from autoloop_engine.runners.adapters import (
    CapabilityCatalog,
    ClaudeCliAdapter,
    CodexCliAdapter,
    create_adapter,
)
from autoloop_engine.sandbox.macos import MacSandbox, SandboxError
from autoloop_engine.sandbox.scanner import SecretScanner

TARGET = RouteTarget("mock-acp", "model-1", "high", "test-account")
META = {
    "autoloop": {"provider": TARGET.provider, "account": TARGET.account, "tools": []}
}
SESSION = "mock-session"


def options(model="model-1", effort="high"):
    return [
        {"id": "model", "type": "select", "category": "model", "currentValue": model},
        {
            "id": "effort",
            "type": "select",
            "category": "thought_level",
            "currentValue": effort,
        },
    ]


def update(payload, session_id=SESSION):
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": session_id, "update": payload},
    }


def test_catalog_uses_explicit_acp_argv_and_preserves_native_factories(
    tmp_path, monkeypatch
):
    commands = {name: str(tmp_path / name) for name in ("codex", "claude", "bridge")}
    for executable in commands.values():
        Path(executable).touch()
    monkeypatch.setattr("shutil.which", commands.get)
    adapters = CapabilityCatalog.discover(
        acp_commands={"mock-acp": ("bridge", "--stdio"), "absent": ("missing",)}
    )
    assert set(adapters) == {"codex", "claude", "mock-acp"}
    assert isinstance(adapters["codex"], CodexCliAdapter)
    assert isinstance(adapters["claude"], ClaudeCliAdapter)
    assert adapters["mock-acp"] == acp.AcpRunnerAdapter(
        Path(commands["bridge"]), ("--stdio",), "mock-acp"
    )
    assert isinstance(
        create_adapter("acp", Path(commands["bridge"])), acp.AcpRunnerAdapter
    )
    with pytest.raises(ValueError, match="distinct provider"):
        CapabilityCatalog.discover(acp_commands={"codex": ("bridge",)})


class MemoryRpc:
    def __init__(self, session, messages=(), *, initialized=None, setter=None):
        self.session = session
        self.messages = iter(messages)
        self.initialized = initialized or {}
        self.setter = setter
        self.calls = []
        self.rate_limited = False
        self.cancelled = False

    def initialize(self):
        return self.initialized

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "session/set_config_option":
            assert self.setter is not None
            return self.setter(params)
        assert method == "session/new"
        return self.session

    def start_request(self, method, params):
        self.calls.append((method, params))
        return len(self.calls)

    def next_message(self, tick):
        tick()
        return next(self.messages)

    def cancel(self, session_id):
        assert session_id == SESSION
        self.cancelled = True

    def limit_cancellation_wait(self):
        pass

    def drain_cancel(self, session_id, prompt_id, *, already_sent):
        assert prompt_id == 2
        if not already_sent:
            self.cancel(session_id)

    @staticmethod
    def is_response(message, request_id):
        return message.get("id") == request_id

    @staticmethod
    def outcome(message, **_):
        return message.get("result")


def run_in_memory(monkeypatch, rpc, **kwargs):
    @contextmanager
    def sandbox_open(argv):
        assert argv[1:3] == ("AUTOLOOP_RUN_ID=mock-run", "AUTOLOOP_EPOCH=7")
        yield object()

    monkeypatch.setattr(acp, "_AcpRpc", lambda *_: rpc)
    sandbox = SimpleNamespace(open=sandbox_open, worktree=Path("/mock"), gateway=None)
    adapter = acp.AcpRunnerAdapter(Path("/mock/bridge"), provider=TARGET.provider)
    return adapter.run(
        sandbox, TARGET, "mock-run", "work", scanner=SecretScanner(), epoch=7, **kwargs
    )


@pytest.mark.parametrize(
    ("config", "extension", "waiver", "status", "success"),
    [
        (options(), META, False, "verified", True),
        (options(effort="low"), META, True, "mismatch", False),
        (options(model="model-2", effort=None), META, True, "mismatch", False),
        (options(effort=None), META, False, "unobservable", False),
        (options(effort=None), META, True, "unobservable", True),
        (options(), {}, False, "unobservable", False),
        (
            options(),
            {"autoloop": {**META["autoloop"], "account": "other"}},
            True,
            "mismatch",
            False,
        ),
    ],
)
def test_startup_receipt_gates_prompt(
    monkeypatch, config, extension, waiver, status, success
):
    rpc = MemoryRpc(
        {"sessionId": SESSION, "configOptions": config, "_meta": extension},
        [{"id": 2, "result": {"stopReason": "end_turn"}}],
    )
    result = run_in_memory(monkeypatch, rpc, allow_unobservable_readonly=waiver)
    assert result.startup.requested == TARGET
    assert result.startup.observed.model == config[0]["currentValue"]
    assert result.startup.observed.effort == config[1]["currentValue"]
    assert result.startup.observation_status == status
    assert result.startup.may_write is (status == "verified")
    assert result.success is success
    assert ("session/prompt" in [method for method, _ in rpc.calls]) is success


@pytest.mark.parametrize(
    ("effective", "status"), [(None, "unobservable"), ("low", "mismatch")]
)
def test_setter_acknowledgement_does_not_verify_the_request(
    monkeypatch, effective, status
):
    config = options(effort="low")
    config[1]["options"] = [{"value": "high"}]
    rpc = MemoryRpc(
        {"sessionId": SESSION, "configOptions": config, "_meta": META},
        setter=lambda _: {"configOptions": options(effort=effective)},
    )
    result = run_in_memory(monkeypatch, rpc)
    assert result.startup.observed.effort == effective
    assert result.startup.observation_status == status
    assert [method for method, _ in rpc.calls] == [
        "session/new",
        "session/set_config_option",
    ]


def test_midturn_model_drift_fuses_and_ignores_other_sessions(monkeypatch):
    drift = {
        "sessionUpdate": "config_option_update",
        "configOptions": options(model="other"),
    }
    rpc = MemoryRpc(
        {"sessionId": SESSION, "configOptions": options(), "_meta": META},
        [update(drift, "unrelated"), update(drift)],
    )
    result = run_in_memory(monkeypatch, rpc)
    assert rpc.cancelled and not result.success and not result.rate_limited
    assert result.startup.observation_status == "mismatch"
    assert result.startup.mismatched == ("model",)
    assert not result.events


def test_operator_cancellation_and_unsupported_steering(monkeypatch):
    cancellation = Event()
    steering = SimpleQueue()
    stream_event = update(
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "progress"},
        }
    )
    rpc = MemoryRpc(
        {"sessionId": SESSION, "configOptions": options(), "_meta": META},
        [stream_event, {"id": 2, "result": {"stopReason": "cancelled"}}],
    )

    def on_event(event):
        assert event == stream_event
        steering.put("reserved for caller")
        cancellation.set()

    result = run_in_memory(
        monkeypatch, rpc, cancel=cancellation, steering=steering, on_event=on_event
    )
    assert rpc.cancelled and not result.success and not result.rate_limited
    assert result.events == (stream_event,)
    assert steering.get_nowait() == "reserved for caller"


MOCK = """
import json, os, pathlib, sys, time

cache = pathlib.Path(os.environ["HOME"])
transcript = cache / "requests.jsonl"
mode = sys.argv[1]

def emit(**data):
    print(json.dumps(dict(jsonrpc="2.0", **data)), flush=True)

def reply(request, **data):
    emit(id=request["id"], result=data)

def update(kind, **data):
    emit(method="session/update", params=dict(sessionId="mock-session",
         update=dict(sessionUpdate=kind, **data)))

def config(effort):
    return [
        dict(id="model", type="select", category="model", currentValue="model-1"),
        dict(id="effort", type="select", category="thought_level", currentValue=effort,
             options=[dict(group="Levels", options=[dict(value="high")])]),
    ]

for line in sys.stdin:
    request = json.loads(line)
    with transcript.open("a") as stream:
        stream.write(line)
    params = request.get("params", {})
    match request.get("method"):
        case "initialize":
            assert params["protocolVersion"] == 1 and params["clientCapabilities"] == {}
            reply(request, protocolVersion=1, agentInfo=dict(name="mock", version="1.2.3"),
                  agentCapabilities=dict(loadSession=True),
                  _meta=dict(steering=dict(supported=True)))
        case "session/new":
            assert params == dict(cwd=os.getcwd(), mcpServers=[])
            assert os.environ["AUTOLOOP_RUN_ID"] == "stdio-run"
            assert os.environ["AUTOLOOP_EPOCH"] == "12"
            (cache / "pid").write_text(str(os.getpid()))
            reply(request, sessionId="mock-session", configOptions=config("low"),
                  _meta=dict(autoloop=dict(provider="mock-acp", account="test-account", tools=[])))
        case "session/set_config_option":
            assert params == dict(sessionId="mock-session", configId="effort", value="high")
            reply(request, configOptions=config("high"))
        case "session/prompt":
            prompt = request
            if mode == "success":
                emit(id=81, method="session/request_permission", params=dict(sessionId="mock-session"))
            else:
                update("agent_thought_chunk", content=dict(type="text", text="waiting"))
        case "_session/steering":
            assert params["prompt"] == [dict(type="text", text="adjust")]
            assert params["_meta"]["steering"]["idleBehavior"] == "promptRequired"
            reply(request, outcome="injected")
            update("agent_message_chunk", content=dict(type="text", text="complete"))
            reply(prompt, stopReason="end_turn")
        case "session/cancel":
            assert request.get("id") is None and params == dict(sessionId="mock-session")
            # Refuse to finish to exercise process-group cleanup after grace.
            time.sleep(60)
        case None:
            assert request["id"] == 81
            assert request["result"] == dict(outcome=dict(outcome="cancelled"))
            update("agent_message_chunk", content=dict(type="text", text="initial"))
        case unexpected:
            raise AssertionError(unexpected)
"""


@pytest.fixture
def stdio_runner(tmp_path):
    executable = Path(sys.executable).resolve()
    worktree, cache = tmp_path / "worktree", tmp_path / "cache"
    worktree.mkdir()
    cache.mkdir(mode=0o700)
    sandbox = MacSandbox(worktree, cache, runtime_read=(executable.parent.parent,))
    adapter = acp.AcpRunnerAdapter(
        executable, ("-u", "-c", MOCK, "success"), TARGET.provider
    )
    return sandbox, adapter


def requests(cache):
    return [
        json.loads(line) for line in (cache / "requests.jsonl").read_text().splitlines()
    ]


@pytest.mark.slow
@pytest.mark.skipif(sys.platform != "darwin", reason="uses the real MacSandbox")
def test_acp_stdio_session_negotiation_stream_and_steering(stdio_runner, monkeypatch):
    sandbox, adapter = stdio_runner
    capability = adapter.probe(sandbox)
    assert capability.version == "1.2.3"
    assert {
        "load_session",
        "live_steering",
        "cancel",
        "structured_events",
    } <= capability.capabilities
    assert not capability.observable_fields
    (sandbox.cache / "requests.jsonl").unlink()
    monkeypatch.setenv("AUTOLOOP_RUN_ID", "stdio-run")
    monkeypatch.setenv("AUTOLOOP_EPOCH", "12")
    steering = SimpleQueue()

    def on_event(event):
        if (
            event.get("params", {}).get("update", {}).get("content", {}).get("text")
            == "initial"
        ):
            steering.put("adjust")

    result = adapter.run(
        sandbox,
        TARGET,
        "stdio-run",
        "do work",
        scanner=SecretScanner(),
        timeout=5,
        steering=steering,
        on_event=on_event,
    )
    assert result.success and result.startup.observation_status == "verified"
    assert result.startup.observed.session_id == SESSION
    assert result.startup.observed.effort == "high"
    initial, steering_outcome, final = result.events
    assert initial["params"]["update"]["content"]["text"] == "initial"
    assert steering_outcome["result"] == {"outcome": "injected"}
    assert final["params"]["update"]["content"]["text"] == "complete"
    assert [request.get("method") for request in requests(sandbox.cache)] == [
        "initialize",
        "session/new",
        "session/set_config_option",
        "session/prompt",
        None,
        "_session/steering",
    ]
    with pytest.raises(ProcessLookupError):
        os.kill(int((sandbox.cache / "pid").read_text()), 0)


@pytest.mark.slow
@pytest.mark.skipif(sys.platform != "darwin", reason="uses the real MacSandbox")
def test_acp_stdio_timeout_sends_cancel_and_reaps(stdio_runner):
    sandbox, adapter = stdio_runner
    adapter = replace(adapter, arguments=(*adapter.arguments[:-1], "timeout"))
    with pytest.raises(SandboxError, match="protocol timed out"):
        adapter.run(
            sandbox,
            TARGET,
            "stdio-run",
            "do work",
            scanner=SecretScanner(),
            timeout=1,
            epoch=12,
        )
    assert [request["method"] for request in requests(sandbox.cache)][-2:] == [
        "session/prompt",
        "session/cancel",
    ]
    with pytest.raises(ProcessLookupError):
        os.kill(int((sandbox.cache / "pid").read_text()), 0)

"""Native Codex JSON-RPC and Claude stream-JSON adapters."""

import json
import os
import select
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ..routing.router import (
    RouteTarget,
    StartupObservation,
    StartupReceipt,
    StartupVerifier,
)
from ..sandbox.macos import MacSandbox, SandboxError
from ..sandbox.scanner import SecretScanner


@dataclass(frozen=True, slots=True)
class RunnerCapability:
    provider: str
    executable: Path
    version: str
    capabilities: frozenset[str]
    observable_fields: frozenset[str]


@dataclass(frozen=True, slots=True)
class RunResult:
    startup: StartupReceipt
    success: bool
    rate_limited: bool = False
    events: tuple[dict, ...] = field(default=(), repr=False)
    exit_code: int | None = None


class RunnerAdapter(Protocol):
    provider: str
    executable: Path

    def probe(self, sandbox: MacSandbox) -> RunnerCapability: ...

    def run(
        self,
        sandbox: MacSandbox,
        target: RouteTarget,
        run_id: str,
        prompt: str | None,
        *,
        scanner: SecretScanner,
        timeout: float = 30,
        allow_unobservable_readonly: bool = False,
    ) -> RunResult: ...


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _version(sandbox: MacSandbox, executable: Path, pattern: str) -> str:
    result = sandbox.run((str(executable), "--version"), timeout=5, max_output=8192)
    version = result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode or pattern not in version or "\n" in version:
        raise SandboxError("CLI version probe failed")
    SecretScanner().check(result.stdout)
    return version


def _json_object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _http_429(value: object) -> bool:
    fields = _json_object(value)
    return any(
        fields.get(key) == 429 for key in ("httpStatusCode", "status", "status_code")
    )


def _check_gateway(sandbox: MacSandbox, target: RouteTarget) -> None:
    if sandbox.gateway is not None and (
        sandbox.gateway.provider,
        sandbox.gateway.account,
    ) != (target.provider, target.account):
        raise PermissionError("provider gateway does not match the authorized account")


class _RpcTimeout(SandboxError):
    pass


class _Rpc:
    """Sequential local JSON-RPC with a single deadline and bounded output."""

    def __init__(
        self, process: subprocess.Popen[bytes], scanner: SecretScanner, timeout: float
    ):
        assert process.stdin and process.stdout and process.stderr
        self._input = process.stdin.fileno()
        self._output = process.stdout.fileno()
        self._error = process.stderr.fileno()
        self._scanner = scanner
        self._deadline = time.monotonic() + timeout
        self._next_id = 0
        self._buffer = bytearray()
        self._errors = bytearray()
        self._received = 0
        self._streams = [self._output, self._error]
        self.rate_limited = False
        os.set_blocking(self._input, False)

    def _remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise _RpcTimeout("CLI protocol timed out")
        return remaining

    def send(self, method: str, params: dict, *, request_id: int | None = None) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        self._send_message(message)

    def _send_message(self, message: dict) -> None:
        data = memoryview(self._scanner.json_bytes(message) + b"\n")
        while data:
            _, writable, _ = select.select([], [self._input], [], self._remaining())
            if not writable:
                raise _RpcTimeout("CLI protocol timed out")
            try:
                data = data[os.write(self._input, data[:65536]) :]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                raise SandboxError("CLI protocol closed its input") from None

    def _receive_message(self, on_tick: Callable[[], None] | None = None) -> dict:
        if on_tick is not None:
            on_tick()
            self._remaining()
        while b"\n" not in self._buffer:
            remaining = self._remaining()
            wait = min(remaining, 0.05) if on_tick is not None else remaining
            ready, _, _ = select.select(self._streams, [], [], wait)
            if not ready:
                if on_tick is None:
                    raise _RpcTimeout("CLI protocol timed out")
                on_tick()
            for descriptor in ready:
                data = os.read(descriptor, 65536)
                if not data:
                    if descriptor == self._output:
                        raise SandboxError("CLI protocol closed its output")
                    self._streams.remove(descriptor)
                self._received += len(data)
                if self._received > 1_048_576:
                    raise SandboxError("CLI protocol output limit reached")
                if descriptor == self._output:
                    self._buffer.extend(data)
                else:
                    self._errors.extend(data)
                    self._scanner.check(bytes(self._errors))
        line, _, self._buffer = self._buffer.partition(b"\n")
        try:
            message = _json_object(json.loads(self._scanner.check(bytes(line))))
        except (json.JSONDecodeError, UnicodeError):
            raise SandboxError("CLI emitted invalid JSON-RPC") from None
        self._scanner.json_bytes(message)
        return message

    def receive(self, on_tick: Callable[[], None] | None = None) -> dict:
        message = self._receive_message(on_tick)
        if "method" in message and "id" in message:
            # No server-initiated tool or permission requests are authorized by this adapter.
            raise SandboxError("CLI requested an unsupported host action")
        return message

    def start_request(self, method: str, params: dict) -> int:
        self._next_id += 1
        self.send(method, params, request_id=self._next_id)
        return self._next_id

    def request(self, method: str, params: dict) -> dict:
        request_id = self.start_request(method, params)
        while True:
            message = self.receive()
            if message.get("id") == request_id:
                if "error" in message:
                    error = _json_object(message["error"])
                    self.rate_limited |= _http_429(error) or _http_429(
                        error.get("data")
                    )
                    return {}
                return _json_object(message.get("result"))


def _codex_rate_limit(error: dict) -> bool:
    item = _json_object(error.get("error"))
    info = _json_object(item.get("codexErrorInfo"))
    return _http_429(item) or any(_http_429(detail) for detail in info.values())


@dataclass(frozen=True, slots=True)
class CodexCliAdapter:
    executable: Path
    provider = "codex"

    def probe(self, sandbox: MacSandbox) -> RunnerCapability:
        return RunnerCapability(
            self.provider,
            self.executable,
            _version(sandbox, self.executable, "codex-cli "),
            frozenset({"coding", "structured_events"}),
            frozenset({"provider", "model", "effort", "account", "tools"}),
        )

    @staticmethod
    def observe(
        thread_result: dict,
        account_result: dict,
        config_result: dict,
        *,
        native_provider_expected: str = "openai",
    ) -> StartupObservation:
        native_provider = _text(thread_result.get("modelProvider"))
        provider = (
            "codex"
            if native_provider == native_provider_expected
            else (f"codex:{native_provider}" if native_provider else None)
        )
        thread = _json_object(thread_result.get("thread"))
        features = _json_object(
            _json_object(config_result.get("config")).get("features")
        )
        tools = None
        if (
            type(features.get("shell_tool")) is bool
            and features.get("apps") is False
            and features.get("plugins") is False
        ):
            tools = frozenset({"shell"} if features["shell_tool"] else ())
        return StartupObservation(
            provider=provider,
            model=_text(thread_result.get("model")),
            effort=_text(thread_result.get("reasoningEffort")),
            account=_text(account_result.get("userId")),
            tools=tools,
            source="codex:thread/start+account/read+config/read",
            session_id=_text(thread.get("id")),
        )

    def run(
        self,
        sandbox: MacSandbox,
        target: RouteTarget,
        run_id: str,
        prompt: str | None,
        *,
        scanner: SecretScanner,
        timeout: float = 30,
        allow_unobservable_readonly: bool = False,
        host_account: bool = False,
        cancel=None,
        steering=None,
        epoch=None,
        output_schema: dict | None = None,
    ) -> RunResult:
        if target.provider != self.provider or not target.tools <= {"shell"}:
            raise ValueError("unsupported Codex route")
        if host_account:
            if target.tools or sandbox.gateway is not None or allow_unobservable_readonly:
                raise PermissionError("native host account requires verifiable tool-free execution")
        else:
            _check_gateway(sandbox, target)
        if prompt is not None:
            scanner.check(prompt.encode())
        argv = (
            str(self.executable),
            "app-server",
            "--listen",
            "stdio://",
            "--disable",
            "apps",
            "--disable",
            "plugins",
            "--enable" if "shell" in target.tools else "--disable",
            "shell_tool",
            "-c",
            'web_search="disabled"',
            "-c",
            "model_reasoning_effort=" + json.dumps(target.effort),
        )
        native_provider = "openai"
        endpoint = None
        if sandbox.gateway is not None:
            native_provider = "autoloop_gateway"
            endpoint = "OPENAI_BASE_URL"
            provider_config = {
                "name": "AutoLoop local gateway",
                "base_url": f"http://127.0.0.1:{sandbox.gateway.port}/v1",
                "env_key": "OPENAI_API_KEY",
                "wire_api": "responses",
                "requires_openai_auth": False,
                "supports_websockets": False,
                "request_max_retries": 0,
                "stream_max_retries": 0,
            }
            for key, value in provider_config.items():
                argv += (
                    "-c",
                    f"model_providers.{native_provider}.{key}={json.dumps(value)}",
                )
        if host_account:
            from .host_codex import authenticated_host
            transport = authenticated_host(sandbox.cache, argv)
        else:
            transport = sandbox.open(argv, provider_endpoint_var=endpoint, codex_startup=True)
        with transport as started:
            process, cwd = started if host_account else (started, str(sandbox.worktree))

            rpc = _Rpc(process, scanner, timeout)
            rpc.request(
                "initialize", {"clientInfo": {"name": "autoloop", "version": "0.1"}}
            )
            rpc.send("initialized", {})
            thread = rpc.request(
                "thread/start",
                {
                    "model": target.model,
                    "modelProvider": native_provider,
                    "cwd": cwd,
                    "ephemeral": True,
                    "sandbox": "read-only",
                    "approvalPolicy": "never",
                },
            )
            account = rpc.request("account/read", {"refreshToken": False})
            config = rpc.request("config/read", {"cwd": cwd})
            if host_account:
                settings = _json_object(config.get("config"))
                mcp = _json_object(settings.get("mcp_servers"))
                features = _json_object(settings.get("features"))
                if (
                    not settings or features.get("multi_agent") is not False
                    or settings.get("web_search") != "disabled"
                    or any(_json_object(server).get("enabled") is not False for server in mcp.values())
                    or thread.get("approvalPolicy") != "never"
                    or _json_object(thread.get("sandbox")).get("type") != "readOnly"
                ):
                    raise PermissionError("native Codex did not confirm tool-free read-only execution")
            observation = self.observe(
                thread, account, config, native_provider_expected=native_provider
            )
            receipt = StartupVerifier().verify(
                run_id,
                target,
                observation,
                allow_unobservable_readonly=allow_unobservable_readonly,
            )
            if (
                not receipt.may_continue_readonly
                or prompt is None
                or not observation.session_id
                or (observation.account != target.account and sandbox.gateway is None)
            ):
                return RunResult(receipt, False, rpc.rate_limited)
            turn = rpc.request(
                "turn/start",
                {
                    "threadId": observation.session_id,
                    "input": [{"type": "text", "text": prompt, "text_elements": []}],
                    **({"outputSchema": output_schema} if output_schema else {}),
                },
            )
            turn_id = _text(_json_object(turn.get("turn")).get("id"))
            if turn_id is None:
                return RunResult(receipt, False, rpc.rate_limited)
            events = []
            terminal_429 = False
            stopped = False

            def control():
                nonlocal stopped
                if cancel is not None and cancel.is_set():
                    if not stopped:
                        rpc.start_request("turn/interrupt", {"threadId": observation.session_id, "turnId": turn_id})
                        stopped = True
                elif steering is not None:
                    from queue import Empty
                    try:
                        message = steering.get_nowait()
                    except Empty:
                        return
                    rpc.start_request("turn/steer", {
                        "threadId": observation.session_id, "expectedTurnId": turn_id,
                        "input": [{"type": "text", "text": message, "text_elements": []}],
                    })

            while True:
                event = rpc.receive(control if host_account else None)
                params = _json_object(event.get("params"))
                if params.get("threadId") != observation.session_id:
                    continue
                events.append(event)
                if (
                    event.get("method") == "error"
                    and params.get("turnId") == turn_id
                    and params.get("willRetry") is False
                ):
                    terminal_429 = _codex_rate_limit(params)
                completed = _json_object(params.get("turn"))
                if (
                    event.get("method") == "turn/completed"
                    and completed.get("id") == turn_id
                ):
                    success = completed.get("status") == "completed" and not stopped
                    rate_limited = terminal_429 or _codex_rate_limit(
                        {"error": completed.get("error")}
                    )
                    return RunResult(
                        receipt, success, rate_limited and not success, tuple(events)
                    )


@dataclass(frozen=True, slots=True)
class ClaudeCliAdapter:
    executable: Path
    provider = "claude"

    def probe(self, sandbox: MacSandbox) -> RunnerCapability:
        return RunnerCapability(
            self.provider,
            self.executable,
            _version(sandbox, self.executable, "(Claude Code)"),
            frozenset({"coding", "structured_events"}),
            frozenset({"provider", "model", "tools"}),
        )

    @staticmethod
    def observe(events: tuple[dict, ...]) -> StartupObservation:
        for event in events:
            if event.get("type") != "system" or event.get("subtype") != "init":
                continue
            tools = event.get("tools")
            return StartupObservation(
                provider="claude",
                model=_text(event.get("model")),
                tools=frozenset(tools)
                if isinstance(tools, list)
                and all(isinstance(tool, str) for tool in tools)
                else None,
                source="claude:system/init",
                session_id=_text(event.get("session_id")),
            )
        return StartupObservation()

    def run(
        self,
        sandbox: MacSandbox,
        target: RouteTarget,
        run_id: str,
        prompt: str | None,
        *,
        scanner: SecretScanner,
        timeout: float = 30,
        allow_unobservable_readonly: bool = False,
    ) -> RunResult:
        if target.provider != self.provider or not target.tools <= {
            "Read",
            "Glob",
            "Grep",
        }:
            raise ValueError("unsupported Claude route")
        _check_gateway(sandbox, target)
        # This protocol does not attest the account and effort. An explicit read-only
        # waiver and a dedicated authorized gateway are required before sending task data.
        send_task = (
            prompt is not None
            and allow_unobservable_readonly
            and sandbox.gateway is not None
        )
        if sandbox.gateway is not None and not send_task:
            receipt = StartupVerifier().verify(run_id, target, StartupObservation())
            return RunResult(receipt, False)
        argv = (
            str(self.executable),
            "--bare",
            "--print",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--no-chrome",
            "--permission-mode",
            "plan",
            "--permission-prompts",
            "none",
            "--tools",
            ",".join(sorted(target.tools)),
            "--model",
            target.model,
            "--effort",
            target.effort,
        )
        raw = sandbox.run(
            argv,
            stdin=scanner.check(prompt.encode()) if send_task else b"Reply with OK.",
            timeout=timeout,
            provider_endpoint_var="ANTHROPIC_BASE_URL" if send_task else None,
        )
        scanner.check(raw.stderr)
        events = []
        for line in scanner.check(raw.stdout).splitlines():
            try:
                event = _json_object(json.loads(line))
            except (json.JSONDecodeError, UnicodeError):
                continue
            scanner.json_bytes(event)
            events.append(event)
        receipt = StartupVerifier().verify(
            run_id,
            target,
            self.observe(tuple(events)),
            allow_unobservable_readonly=allow_unobservable_readonly,
        )
        result = next(
            (event for event in reversed(events) if event.get("type") == "result"), {}
        )
        same_session = (
            receipt.observed.session_id is not None
            and result.get("session_id") == receipt.observed.session_id
        )
        rate_limited = (
            same_session
            and result.get("is_error") is True
            and (
                result.get("api_error_status") == 429
                or _http_429(result)
                or _http_429(result.get("error"))
            )
        )
        return RunResult(
            receipt,
            raw.returncode == 0
            and result.get("subtype") == "success"
            and result.get("is_error") is False
            and same_session
            and receipt.may_continue_readonly,
            rate_limited,
            tuple(events) if receipt.may_continue_readonly else (),
            raw.returncode,
        )


_NATIVE_ADAPTERS = {cls.provider: cls for cls in (CodexCliAdapter, ClaudeCliAdapter)}


def create_adapter(
    provider: str,
    executable: Path,
    *,
    acp_args: tuple[str, ...] | None = None,
) -> RunnerAdapter:
    executable = executable.resolve(strict=True)
    if acp_args is not None or provider == "acp":
        from .acp import AcpRunnerAdapter

        return AcpRunnerAdapter(executable, acp_args or (), provider)
    return _NATIVE_ADAPTERS[provider](executable)


class CapabilityCatalog:
    """Discovery only. Availability is neither an account check nor an authorization."""

    @staticmethod
    def discover(
        *, acp_commands: Mapping[str, tuple[str, ...]] | None = None
    ) -> dict[str, RunnerAdapter]:
        """Find native CLIs and explicitly registered ACP argv on the local PATH."""
        adapters: dict[str, RunnerAdapter] = {}
        for provider in _NATIVE_ADAPTERS:
            if executable := shutil.which(provider):
                adapters[provider] = create_adapter(provider, Path(executable))
        for provider, argv in (acp_commands or {}).items():
            if provider in _NATIVE_ADAPTERS or not provider or not argv:
                raise ValueError("ACP needs a distinct provider and a nonempty argv")
            if executable := shutil.which(argv[0]):
                adapters[provider] = create_adapter(
                    provider, Path(executable), acp_args=tuple(argv[1:])
                )
        return adapters

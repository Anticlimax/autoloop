"""ACP v1 adapter for explicitly registered stdio agents."""

import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event
from time import monotonic

from ..routing.router import (
    RouteTarget,
    StartupObservation,
    StartupReceipt,
    StartupVerifier,
)
from ..sandbox.macos import MacSandbox, SandboxError
from ..sandbox.scanner import SecretScanner
from .adapters import (
    RunnerCapability,
    RunResult,
    _check_gateway,
    _http_429,
    _json_object,
    _Rpc,
    _RpcTimeout,
    _text,
)

_STEERING = "_session/steering"
_CANCEL_GRACE = 0.25


def _objects(value: object) -> Iterator[dict]:
    if isinstance(value, list):
        yield from (item for item in value if isinstance(item, dict))


def _option(config: object, category: str) -> dict:
    matches = [item for item in _objects(config) if item.get("category") == category]
    if len(matches) == 1 and matches[0].get("type") == "select":
        return matches[0]
    return {}


def _choices(option: dict) -> Iterator[object]:
    for item in _objects(option.get("options")):
        if "options" in item:
            yield from (choice.get("value") for choice in _objects(item["options"]))
        else:
            yield item.get("value")


def _content(text: str) -> list[dict]:
    return [{"type": "text", "text": text}]


def _supports_steering(initialized: dict) -> bool:
    meta = _json_object(initialized.get("_meta"))
    return _json_object(meta.get("steering")).get("supported") is True


def _epoch_for(run_id: str, epoch: int | None) -> int:
    if not run_id or "\0" in run_id or "=" in run_id:
        raise ValueError("invalid AutoLoop run ID")
    if epoch is None and os.environ.get("AUTOLOOP_RUN_ID") == run_id:
        value = os.environ.get("AUTOLOOP_EPOCH", "")
        if value.isascii() and value.isdecimal():
            epoch = int(value)
    if type(epoch) is not int or epoch < 1:
        raise ValueError("ACP requires a positive AutoLoop epoch for this run")
    return epoch


class _AcpRpc(_Rpc):
    """ACP messages share the native stdio framing and process deadline."""

    def next_message(self, on_tick: Callable[[], None] | None = None) -> dict:
        while True:
            message = self._receive_message(on_tick)
            if message.get("jsonrpc") != "2.0":
                raise SandboxError("ACP emitted an invalid JSON-RPC envelope")
            if "method" not in message or "id" not in message:
                return message
            # ACP permission requests can always be declined. Host file, terminal,
            # and other actions have no grants on this transport.
            response = {"jsonrpc": "2.0", "id": message["id"]}
            if message["method"] == "session/request_permission":
                response["result"] = {"outcome": {"outcome": "cancelled"}}
            else:
                response["error"] = {"code": -32601, "message": "Unsupported method"}
            self._send_message(response)

    def outcome(self, message: dict, *, check_rate_limit: bool = False) -> dict | None:
        if "error" in message:
            if check_rate_limit:
                error = _json_object(message["error"])
                self.rate_limited = _http_429(error) or _http_429(error.get("data"))
            return None
        if not isinstance(message.get("result"), dict):
            raise SandboxError("ACP response must contain a result object")
        return message["result"]

    @staticmethod
    def is_response(message: dict, request_id: int) -> bool:
        return type(message.get("id")) is int and message["id"] == request_id

    def request(self, method: str, params: dict) -> dict:
        request_id = self.start_request(method, params)
        while True:
            message = self.next_message()
            if self.is_response(message, request_id):
                result = self.outcome(message)
                if result is None:
                    raise SandboxError(f"ACP rejected {method}")
                return result

    def initialize(self) -> dict:
        result = self.request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "autoloop", "version": "0.1.0"},
            },
        )
        if (
            type(result.get("protocolVersion")) is not int
            or result["protocolVersion"] != 1
        ):
            raise SandboxError("unsupported ACP protocol version")
        return result

    def cancel(self, session_id: str) -> None:
        self.send("session/cancel", {"sessionId": session_id})

    def limit_cancellation_wait(self) -> None:
        self._deadline = min(self._deadline, monotonic() + _CANCEL_GRACE)

    def drain_cancel(
        self, session_id: str, prompt_id: int, *, already_sent: bool
    ) -> None:
        # A short, independent grace lets the agent acknowledge cancellation even
        # after the run deadline; MacSandbox still reaps the entire process group.
        self._deadline = monotonic() + _CANCEL_GRACE
        try:
            if not already_sent:
                self.cancel(session_id)
            while not self.is_response(self.next_message(), prompt_id):
                self._remaining()
        except SandboxError:
            pass


@dataclass(frozen=True, slots=True)
class AcpRunnerAdapter:
    """Run one ACP session in a read-only worktree.

    A bridge may attest the effective provider, account and complete tool set
    through session/new result._meta.autoloop {provider, account, tools}.
    Those fields have no portable ACP equivalents. Models and effort are read
    from the negotiated session config, never inferred from the launch request.
    """

    executable: Path
    arguments: tuple[str, ...] = ()
    provider: str = "acp"

    def __post_init__(self) -> None:
        if not self.executable.is_absolute() or not self.provider:
            raise ValueError("ACP requires an absolute executable and provider")

    @property
    def _argv(self) -> tuple[str, ...]:
        return (str(self.executable), *self.arguments)

    def probe(self, sandbox: MacSandbox) -> RunnerCapability:
        with sandbox.open(self._argv) as process:
            result = _AcpRpc(process, SecretScanner(), 5).initialize()
        features = {"coding", "structured_events", "cancel"}
        if _supports_steering(result):
            features.add("live_steering")
        capabilities = _json_object(result.get("agentCapabilities"))
        if capabilities.get("loadSession") is True:
            features.add("load_session")
        # Only session setup and config read-back can establish route fields.
        agent = _json_object(result.get("agentInfo"))
        return RunnerCapability(
            self.provider,
            self.executable,
            _text(agent.get("version")) or "unknown",
            frozenset(features),
            frozenset(),
        )

    @staticmethod
    def observe(session: dict) -> StartupObservation:
        config = session.get("configOptions")
        model = _text(_option(config, "model").get("currentValue"))
        legacy_models = _json_object(session.get("models"))
        if not any(item.get("category") == "model" for item in _objects(config)):
            model = _text(legacy_models.get("currentModelId"))
        meta = _json_object(_json_object(session.get("_meta")).get("autoloop"))
        tools = meta.get("tools")
        return StartupObservation(
            provider=_text(meta.get("provider")),
            model=model,
            effort=_text(_option(config, "thought_level").get("currentValue")),
            account=_text(meta.get("account")),
            tools=(
                frozenset(tools)
                if isinstance(tools, list) and all(_text(tool) for tool in tools)
                else None
            ),
            source="acp:session/new+configOptions",
            session_id=_text(session.get("sessionId")),
        )

    @staticmethod
    def _configure(
        rpc: _AcpRpc, session: dict, session_id: str, target: RouteTarget
    ) -> dict:
        config = session.get("configOptions")
        for category, requested in (
            ("model", target.model),
            ("thought_level", target.effort),
        ):
            option = _option(config, category)
            config_id = _text(option.get("id"))
            if (
                config_id
                and option.get("currentValue") != requested
                and requested in _choices(option)
            ):
                configured = rpc.request(
                    "session/set_config_option",
                    {
                        "sessionId": session_id,
                        "configId": config_id,
                        "value": requested,
                    },
                )
                config = configured.get("configOptions")
                # A setter returns a complete snapshot. Earlier model state
                # cannot be reused if the agent omits it after reconfiguration.
                session = {**session, "configOptions": config, "models": None}
        return session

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
        epoch: int | None = None,
        cancel: Event | None = None,
        steering: SimpleQueue[str] | None = None,
        on_event: Callable[[dict], None] | None = None,
    ) -> RunResult:
        if target.provider != self.provider or not isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid ACP route or timeout")
        _check_gateway(sandbox, target)
        verifier = StartupVerifier()

        def receipt_for(observed: StartupObservation) -> StartupReceipt:
            return verifier.verify(
                run_id,
                target,
                observed,
                allow_unobservable_readonly=allow_unobservable_readonly,
            )

        epoch = _epoch_for(run_id, epoch)
        if prompt is not None:
            scanner.check(prompt.encode())
        if cancel is not None and cancel.is_set():
            return RunResult(receipt_for(StartupObservation()), False)
        # The fixed env wrapper adds only the fenced identity to MacSandbox's
        # cleared environment and uses exec directly without shell expansion.
        argv = (
            "/usr/bin/env",
            f"AUTOLOOP_RUN_ID={run_id}",
            f"AUTOLOOP_EPOCH={epoch}",
            *self._argv,
        )
        with sandbox.open(argv) as process:
            rpc = _AcpRpc(process, scanner, timeout)
            initialized = rpc.initialize()
            session = rpc.request(
                "session/new", {"cwd": str(sandbox.worktree), "mcpServers": []}
            )
            observed = self.observe(session)
            session_id = observed.session_id
            initial_receipt = receipt_for(observed)
            if session_id is None or {"provider", "account", "tools"}.intersection(
                initial_receipt.mismatched
            ):
                return RunResult(initial_receipt, False)
            session = self._configure(rpc, session, session_id, target)
            receipt = receipt_for(self.observe(session))
            if (
                not receipt.may_continue_readonly
                or prompt is None
                or (cancel is not None and cancel.is_set())
            ):
                return RunResult(receipt, False)
            return self._prompt(
                rpc,
                session,
                receipt,
                receipt_for,
                session_id,
                prompt,
                cancel=cancel,
                steering=steering if _supports_steering(initialized) else None,
                on_event=on_event,
            )

    def _prompt(
        self,
        rpc: _AcpRpc,
        session: dict,
        receipt: StartupReceipt,
        receipt_for: Callable[[StartupObservation], StartupReceipt],
        session_id: str,
        prompt: str,
        *,
        cancel: Event | None,
        steering: SimpleQueue[str] | None,
        on_event: Callable[[dict], None] | None,
    ) -> RunResult:
        events: list[dict] = []
        prompt_id = rpc.start_request(
            "session/prompt", {"sessionId": session_id, "prompt": _content(prompt)}
        )
        steer_id = None
        prompt_done = False
        success = False
        cancel_sent = False

        def tick() -> None:
            nonlocal cancel_sent, steer_id
            if prompt_done or cancel_sent:
                return
            if cancel is not None and cancel.is_set():
                rpc.cancel(session_id)
                cancel_sent = True
                rpc.limit_cancellation_wait()
                return
            if steering is None or steer_id is not None:
                return
            try:
                text = steering.get_nowait()
            except Empty:
                return
            steer_id = rpc.start_request(
                _STEERING,
                {
                    "sessionId": session_id,
                    "prompt": _content(text),
                    "_meta": {"steering": {"idleBehavior": "promptRequired"}},
                },
            )

        try:
            while not prompt_done or steer_id is not None:
                message = rpc.next_message(tick)
                if rpc.is_response(message, prompt_id):
                    prompt_done = True
                    outcome = rpc.outcome(message, check_rate_limit=True) or {}
                    success = (
                        outcome.get("stopReason") == "end_turn" and not cancel_sent
                    )
                    continue
                if steer_id is not None and rpc.is_response(message, steer_id):
                    steer_id = None
                    outcome = rpc.outcome(message) or {}
                    if outcome.get("outcome") == "startedNewTurn":
                        rpc.cancel(session_id)
                        return RunResult(receipt, False)
                    event = {
                        "method": _STEERING,
                        "result": outcome or {"outcome": "failed"},
                    }
                    events.append(event)
                    if on_event is not None:
                        on_event(event)
                    continue
                params = _json_object(message.get("params"))
                update = _json_object(params.get("update"))
                if (
                    prompt_done
                    or message.get("method") != "session/update"
                    or params.get("sessionId") != session_id
                    or not _text(update.get("sessionUpdate"))
                ):
                    continue
                if update["sessionUpdate"] == "config_option_update":
                    session = {
                        **session,
                        "configOptions": update.get("configOptions"),
                        "models": None,
                    }
                    updated_receipt = receipt_for(self.observe(session))
                    if not updated_receipt.may_continue_readonly:
                        rpc.drain_cancel(
                            session_id, prompt_id, already_sent=cancel_sent
                        )
                        return RunResult(updated_receipt, False)
                    if not updated_receipt.may_write:
                        receipt = updated_receipt
                events.append(message)
                if on_event is not None:
                    on_event(message)
        except _RpcTimeout:
            if not prompt_done:
                rpc.drain_cancel(session_id, prompt_id, already_sent=cancel_sent)
            if not cancel_sent:
                raise
        # A cancelled or mismatched execution must never enter rate-limit fallback.
        rate_limited = not success and not cancel_sent and rpc.rate_limited
        return RunResult(receipt, success, rate_limited, tuple(events))

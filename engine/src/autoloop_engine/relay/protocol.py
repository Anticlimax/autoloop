"""Relay frames, request authentication and the offline push field boundary."""

import ast
import hmac
import json
import re
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from threading import Lock
from uuid import uuid4

from autoloop_engine.models import JSONObject, JSONValue

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", re.ASCII)
_SIGNATURE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_PUSH_ID = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", re.ASCII)
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII)
_TITLE = re.compile(r"[A-Za-z0-9\u3400-\u9fff ,!?，。！？、：-]+")
_SENSITIVE = re.compile(
    r"token|secret|pass(?:word|wd|phrase)|credential|bearer|private[-_ ]?key|"
    r"api[-_ ]?key|access[-_ ]?key|authorization|source[-_ ]?code|"
    r"凭证|密钥|口令|密码|令牌|源码|私钥|验证码|手机号|"
    r"\b(?:import|from|def|function|class|const|var|let|return|print|sudo|curl|"
    r"eval|exec|SELECT|INSERT|DELETE|DROP)\b|(?:^| )[-]{1,2}[A-Za-z]|"
    r"(?:^|[-_ ])(?:sk|pk|ghp|github_pat|glpat|xox[baprs]|AIza|AKIA)(?:[-_]|[0-9A-Z])|"
    r"[A-Za-z0-9]{20,}|[0-9]{7,}",
    re.IGNORECASE | re.ASCII,
)


class RelayError(ValueError):
    """A public, data-free error code at the relay boundary."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def canonical_json(value: JSONValue) -> bytes:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise RelayError("invalid_json") from None


def decode_json(data: bytes) -> JSONValue:
    def unique_keys(pairs: list[tuple[str, JSONValue]]) -> JSONObject:
        result: JSONObject = {}
        for key, value in pairs:
            if key in result:
                raise RelayError("invalid_json")
            result[key] = value
        return result

    try:
        result = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
        canonical_json(result)
        return result
    except (ValueError, UnicodeError, RecursionError):
        raise RelayError("invalid_json") from None


def object_value(value: JSONValue) -> JSONObject:
    if not isinstance(value, dict):
        raise RelayError("invalid_frame")
    return value


def require_fields(frame: Mapping[str, JSONValue], *fields: str) -> None:
    if frame.keys() != set(fields):
        raise RelayError("invalid_frame")


def identifier(value: JSONValue) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise RelayError("invalid_frame")
    return value


def sequence(value: JSONValue, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= (1 << 63) - 1:
        raise RelayError("invalid_frame")
    return value


@dataclass(frozen=True, slots=True)
class DeviceRegistration:
    """A server-side provisioned identity and its single allowed host."""

    device_id: str
    host_id: str
    secret: bytes = field(repr=False)
    approver_id: str | None = None  # None identifies a host device.

    def __post_init__(self) -> None:
        identifier(self.device_id)
        identifier(self.host_id)
        if self.approver_id is not None:
            identifier(self.approver_id)
        if not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise ValueError("device secret must contain at least 32 bytes")


@dataclass(frozen=True, slots=True)
class AuthToken:
    device_id: str
    timestamp: int
    nonce: str
    signature: str = field(repr=False)

    def to_wire(self) -> JSONObject:
        return {
            "device_id": self.device_id,
            "timestamp": self.timestamp,
            "nonce": self.nonce,
            "signature": self.signature,
        }

    @classmethod
    def from_wire(cls, value: JSONValue) -> "AuthToken":
        frame = object_value(value)
        require_fields(frame, "device_id", "timestamp", "nonce", "signature")
        signature = frame["signature"]
        if not isinstance(signature, str) or not _SIGNATURE.fullmatch(signature):
            raise RelayError("invalid_auth")
        return cls(
            identifier(frame["device_id"]),
            sequence(frame["timestamp"]),
            identifier(frame["nonce"]),
            signature,
        )


def _signature(
    secret: bytes, token: AuthToken, operation: str, payload: JSONObject
) -> str:
    message = canonical_json(
        [
            "autoloop-relay-v1",
            token.device_id,
            token.timestamp,
            token.nonce,
            operation,
            payload,
        ]
    )
    return hmac.digest(secret, message, "sha256").hex()


def sign_request(
    device: DeviceRegistration,
    operation: str,
    payload: JSONObject,
    *,
    timestamp: int | None = None,
    nonce: str | None = None,
) -> AuthToken:
    token = AuthToken(
        device.device_id,
        int(time.time()) if timestamp is None else sequence(timestamp),
        uuid4().hex if nonce is None else identifier(nonce),
        "",
    )
    return replace(
        token, signature=_signature(device.secret, token, operation, payload)
    )


class RelayAuthenticator:
    """Accept a signed operation once within its timestamp window."""

    def __init__(
        self,
        devices: list[DeviceRegistration],
        *,
        window_seconds: int = 60,
        nonce_capacity: int = 4096,
        clock: Callable[[], float] = time.time,
    ):
        if window_seconds < 1 or nonce_capacity < 1:
            raise ValueError("window and nonce capacity must be positive")
        self._devices = {device.device_id: device for device in devices}
        if len(self._devices) != len(devices) or len(
            {device.secret for device in devices}
        ) != len(devices):
            raise ValueError("each relay device requires a unique identity and secret")
        self._window = window_seconds
        self._capacity = nonce_capacity
        self._clock = clock
        self._latest_time = 0
        self._seen: dict[tuple[str, str], int] = {}
        self._lock = Lock()

    def verify(
        self, token: AuthToken, operation: str, payload: JSONObject
    ) -> DeviceRegistration:
        token = AuthToken.from_wire(token.to_wire())
        device = self._devices.get(token.device_id)
        if device is None or not hmac.compare_digest(
            token.signature, _signature(device.secret, token, operation, payload)
        ):
            raise RelayError("invalid_auth")

        with self._lock:
            # A backwards wall clock must not revive a nonce already removed from the window.
            now = self._latest_time = max(self._latest_time, int(self._clock()))
            if abs(now - token.timestamp) > self._window:
                raise RelayError("expired_auth")
            self._seen = {
                key: expiry for key, expiry in self._seen.items() if expiry >= now
            }
            key = (token.device_id, token.nonce)
            if key in self._seen:
                raise RelayError("replayed_auth")
            if len(self._seen) >= self._capacity:
                raise RelayError("auth_capacity")
            self._seen[key] = token.timestamp + self._window
        return device


@dataclass(frozen=True, slots=True)
class RelayEventFrame:
    event_seq: int
    event: JSONObject = field(repr=False)

    def to_wire(self) -> JSONObject:
        return {"event_seq": self.event_seq, "event": self.event}

    @classmethod
    def from_wire(cls, value: JSONValue) -> "RelayEventFrame":
        frame = object_value(value)
        require_fields(frame, "event_seq", "event")
        return cls(
            sequence(frame["event_seq"], minimum=1), object_value(frame["event"])
        )


@dataclass(frozen=True, slots=True)
class ApprovalRequestFrame:
    approver_id: str
    device_id: str
    idempotency_key: str
    request: JSONObject = field(repr=False)

    def to_wire(self) -> JSONObject:
        return {
            "approver_id": self.approver_id,
            "device_id": self.device_id,
            "idempotency_key": self.idempotency_key,
            "request": self.request,
        }

    @classmethod
    def from_wire(cls, value: JSONValue) -> "ApprovalRequestFrame":
        frame = object_value(value)
        require_fields(frame, "approver_id", "device_id", "idempotency_key", "request")
        return cls(
            identifier(frame["approver_id"]),
            identifier(frame["device_id"]),
            identifier(frame["idempotency_key"]),
            object_value(frame["request"]),
        )


def _contains_python_statement(title: str) -> bool:
    try:
        statements = ast.parse(title).body
    except SyntaxError:
        return False
    # Ordinary titles can parse as expressions, such as "Review - update".
    return any(not isinstance(statement, ast.Expr) for statement in statements)


def sanitize_push_payload(payload: Mapping[str, JSONValue]) -> JSONObject:
    """Screen identifiers and a plain title written for public notification."""
    if payload.keys() != {"event_id", "project_slug", "title"}:
        raise RelayError("unsafe_push")

    event_id, slug, title = (
        payload["event_id"],
        payload["project_slug"],
        payload["title"],
    )
    if (
        not isinstance(event_id, str)
        or not isinstance(slug, str)
        or not isinstance(title, str)
    ):
        raise RelayError("unsafe_push")

    normalized_title = unicodedata.normalize("NFKC", title)
    safe_event_id = (
        len(event_id) <= 48
        and _PUSH_ID.fullmatch(event_id)
        and (_UUID.fullmatch(event_id) or not _SENSITIVE.search(event_id))
    )
    if (
        not safe_event_id
        or len(slug) > 40
        or not _PUSH_ID.fullmatch(slug)
        or _SENSITIVE.search(slug)
        or not 1 <= len(title) <= 60
        or len(normalized_title) > 60
        or title != title.strip()
        or not _TITLE.fullmatch(title)
        or not any(char.isalpha() for char in title)
        or _SENSITIVE.search(normalized_title)
        or _contains_python_statement(normalized_title)
    ):
        raise RelayError("unsafe_push")
    return {"event_id": event_id, "project_slug": slug, "title": title}

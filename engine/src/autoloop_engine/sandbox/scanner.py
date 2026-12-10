"""Fail-closed checks before persisting runner data and publishing changes."""

import base64
import json
import re
from urllib.parse import quote_from_bytes

_CREDENTIAL_PATTERNS = re.compile(
    rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"
    rb"|\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
    rb"|github_pat_[A-Za-z0-9_]{20,}|xox[baprs]-[A-Za-z0-9-]{16,}"
    rb"|AKIA[A-Z0-9]{16}|Bearer[ \t]+[A-Za-z0-9_./+-]{12,})\b"
    rb"|\b(?:api[_-]?key|password|client[_-]?secret|access[_-]?token)[\"']?"
    rb"\s*[:=]\s*[\"']?[A-Za-z0-9_./+=-]{8,}",
    re.IGNORECASE,
)


class PlaintextSecretError(ValueError):
    """A sensitive payload was withheld before any persistence."""


class SecretScanner:
    def __init__(self, *known: bytes) -> None:
        self._markers = frozenset(
            representation
            for value in known
            if value
            for representation in (
                value,
                base64.b64encode(value).rstrip(b"="),
                base64.urlsafe_b64encode(value).rstrip(b"="),
                value.hex().encode(),
                value.hex().upper().encode(),
                quote_from_bytes(value, safe="").encode(),
                json.dumps(value.decode("utf-8", errors="replace"))[1:-1].encode(),
            )
        )

    def check(self, data: bytes) -> bytes:
        if any(
            marker in data for marker in self._markers
        ) or _CREDENTIAL_PATTERNS.search(data):
            raise PlaintextSecretError("credential detected, payload withheld")
        return data

    def json_bytes(self, value: object) -> bytes:
        return self.check(
            json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        )

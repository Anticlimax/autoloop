"""Authenticated HTTP/JSON transport bound to IPv4 loopback."""

import re
from collections.abc import Mapping
from http import HTTPStatus
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from autoloop_engine.models import JSONObject
from autoloop_engine.relay.hub import HostHandlers, RelayHub
from autoloop_engine.relay.protocol import (
    ApprovalRequestFrame,
    AuthToken,
    DeviceRegistration,
    RelayAuthenticator,
    RelayError,
    RelayEventFrame,
    canonical_json,
    decode_json,
    object_value,
    require_fields,
    sequence,
    sign_request,
)

_LOOPBACK = "127.0.0.1"
_ENDPOINT = "/relay"
_MAX_REQUEST = 64 * 1024
_TIMEOUT = 3.0
_ERROR_STATUS = {
    "invalid_auth": HTTPStatus.UNAUTHORIZED,
    "expired_auth": HTTPStatus.UNAUTHORIZED,
    "replayed_auth": HTTPStatus.UNAUTHORIZED,
    "forbidden": HTTPStatus.FORBIDDEN,
    "host_offline": HTTPStatus.SERVICE_UNAVAILABLE,
    "auth_capacity": HTTPStatus.SERVICE_UNAVAILABLE,
    "approval_capacity": HTTPStatus.SERVICE_UNAVAILABLE,
    "approval_outcome_unknown": HTTPStatus.BAD_GATEWAY,
    "query_failed": HTTPStatus.BAD_GATEWAY,
    "host_online": HTTPStatus.CONFLICT,
    "tunnel_active": HTTPStatus.CONFLICT,
    "approval_in_progress": HTTPStatus.CONFLICT,
    "idempotency_conflict": HTTPStatus.CONFLICT,
}


class RelayApplication:
    """Accept signed JSON frames. Host callbacks are provisioned in-process."""

    def __init__(
        self,
        hub: RelayHub,
        authenticator: RelayAuthenticator,
        host_handlers: Mapping[str, HostHandlers],
    ):
        self._hub = hub
        self._authenticator = authenticator
        self._host_handlers = dict(host_handlers)

    def handle(self, frame: JSONObject) -> JSONObject:
        require_fields(frame, "operation", "auth", "payload")
        operation = frame["operation"]
        payload = object_value(frame["payload"])
        if not isinstance(operation, str):
            raise RelayError("invalid_frame")
        device = self._authenticator.verify(
            AuthToken.from_wire(frame["auth"]), operation, payload
        )

        match operation:
            case "register":
                require_fields(payload)
                handlers = self._host_handlers.get(device.device_id)
                if handlers is None:
                    raise RelayError("forbidden")
                return self._hub.register_host(device, handlers)
            case "heartbeat":
                require_fields(payload)
                return self._hub.heartbeat(device)
            case "publish":
                return self._hub.publish(device, RelayEventFrame.from_wire(payload))
            case "events":
                require_fields(payload, "last_event_seq")
                return self._hub.events_since(
                    device, sequence(payload["last_event_seq"])
                )
            case "query":
                return self._hub.query(device, payload)
            case "approve":
                return self._hub.approve(
                    device, ApprovalRequestFrame.from_wire(payload)
                )
            case "offline_notice":
                return self._hub.offline_notice(device, payload)
            case _:
                raise RelayError("invalid_operation")


class RelayHTTPServer(ThreadingHTTPServer):
    """Run with serve_forever() and stop with shutdown() from another thread."""

    def __init__(self, application: RelayApplication, *, port: int = 0):
        self.application = application
        super().__init__((_LOOPBACK, port), _RelayHandler)


class _RelayHandler(BaseHTTPRequestHandler):
    server: RelayHTTPServer
    timeout = _TIMEOUT

    def log_message(self, *_args: object) -> None:
        # Headers, URL and request bodies may contain transient sensitive data.
        pass

    def _respond(self, status: int, response: JSONObject) -> None:
        body = canonical_json(response)
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass

    def send_error(
        self, code: int, message: str | None = None, explain: str | None = None
    ) -> None:
        self._respond(code, {"status": "invalid_http"})

    def do_POST(self) -> None:
        if self.path != _ENDPOINT:
            self._respond(HTTPStatus.NOT_FOUND, {"status": "invalid_endpoint"})
            return
        if self.headers.get_all("Host") != [f"{_LOOPBACK}:{self.server.server_port}"]:
            self._respond(HTTPStatus.BAD_REQUEST, {"status": "invalid_host"})
            return
        lengths = self.headers.get_all("Content-Length", [])
        if (
            self.headers.get("Transfer-Encoding") is not None
            or self.headers.get_content_type() != "application/json"
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,8}", lengths[0], re.ASCII)
        ):
            self._respond(HTTPStatus.BAD_REQUEST, {"status": "invalid_http"})
            return
        length = int(lengths[0])
        if length > _MAX_REQUEST:
            self._respond(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"status": "request_too_large"}
            )
            return

        try:
            body = self.rfile.read(length)
            if len(body) != length:
                raise RelayError("invalid_http")
            response = self.server.application.handle(object_value(decode_json(body)))
        except RelayError as error:
            self._respond(
                _ERROR_STATUS.get(error.code, HTTPStatus.BAD_REQUEST),
                {"status": error.code},
            )
        except TimeoutError:
            self._respond(HTTPStatus.REQUEST_TIMEOUT, {"status": "request_timeout"})
        except OSError:
            self.close_connection = True
        else:
            self._respond(
                _ERROR_STATUS.get(response["status"], HTTPStatus.OK), response
            )


class RelayClient:
    """Local helper that signs each operation with a fresh nonce."""

    def __init__(self, port: int, device: DeviceRegistration):
        self._port = port
        self._device = device

    def request(self, operation: str, payload: JSONObject) -> JSONObject:
        token = sign_request(self._device, operation, payload)
        frame = {"operation": operation, "auth": token.to_wire(), "payload": payload}
        connection = HTTPConnection(_LOOPBACK, self._port, timeout=_TIMEOUT)
        try:
            connection.request(
                "POST",
                _ENDPOINT,
                canonical_json(frame),
                {"Content-Type": "application/json"},
            )
            return object_value(decode_json(connection.getresponse().read()))
        finally:
            connection.close()

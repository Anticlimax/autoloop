"""In-process tunnel routing and per-host relay state."""

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Lock

from autoloop_engine.models import JSONObject
from autoloop_engine.relay.protocol import (
    ApprovalRequestFrame,
    DeviceRegistration,
    RelayError,
    RelayEventFrame,
    canonical_json,
    decode_json,
    object_value,
    sanitize_push_payload,
    sequence,
)

OFFLINE_NOTICE_TITLE = "宿主机暂时离线"


@dataclass(frozen=True, slots=True)
class HostHandlers:
    query: Callable[[JSONObject], JSONObject]
    approve: Callable[[ApprovalRequestFrame], JSONObject]


@dataclass(slots=True)
class _Approval:
    fingerprint: bytes
    status: str = "approval_in_progress"
    result: bytes | None = field(default=None, repr=False)


@dataclass(slots=True)
class _Tunnel:
    device_id: str
    last_heartbeat: float
    handlers: HostHandlers


@dataclass(slots=True)
class _Host:
    events: deque[bytes] = field(repr=False)
    event_seq: int = 0
    tunnel: _Tunnel | None = None
    approvals: dict[str, _Approval] = field(default_factory=dict, repr=False)


class RelayHub:
    """Routes verified identities. Host handlers run outside the state lock.

    Sequence and idempotency state survives tunnel reconnects within this hub.
    Approval entries stay until process exit; a full table rejects new keys.
    """

    def __init__(
        self,
        *,
        buffer_capacity: int = 128,
        approval_capacity: int = 4096,
        heartbeat_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        if buffer_capacity < 1 or approval_capacity < 1 or heartbeat_timeout <= 0:
            raise ValueError("relay capacities and heartbeat timeout must be positive")
        self._buffer_capacity = buffer_capacity
        self._approval_capacity = approval_capacity
        self._timeout = heartbeat_timeout
        self._clock = clock
        self._hosts: dict[str, _Host] = {}
        self._lock = Lock()

    @staticmethod
    def _require_host(device: DeviceRegistration) -> None:
        if device.approver_id is not None:
            raise RelayError("forbidden")

    @staticmethod
    def _require_client(device: DeviceRegistration) -> None:
        if device.approver_id is None:
            raise RelayError("forbidden")

    def _active_host(self, host_id: str) -> tuple[_Host, _Tunnel]:
        host = self._hosts.get(host_id)
        if host is not None and host.tunnel is not None:
            if self._clock() - host.tunnel.last_heartbeat < self._timeout:
                return host, host.tunnel
            host.tunnel = None
        raise RelayError("host_offline")

    def _owned_tunnel(self, device: DeviceRegistration) -> tuple[_Host, _Tunnel]:
        self._require_host(device)
        host, tunnel = self._active_host(device.host_id)
        if tunnel.device_id != device.device_id:
            raise RelayError("forbidden")
        return host, tunnel

    def register_host(
        self, device: DeviceRegistration, handlers: HostHandlers
    ) -> JSONObject:
        self._require_host(device)
        with self._lock:
            host = self._hosts.get(device.host_id)
            if host is None:
                host = self._hosts[device.host_id] = _Host(
                    deque(maxlen=self._buffer_capacity)
                )
            elif (
                host.tunnel is not None
                and host.tunnel.device_id != device.device_id
                and self._clock() - host.tunnel.last_heartbeat < self._timeout
            ):
                raise RelayError("tunnel_active")
            host.tunnel = _Tunnel(device.device_id, self._clock(), handlers)
            return {"status": "ok", "latest_event_seq": host.event_seq}

    def heartbeat(self, device: DeviceRegistration) -> JSONObject:
        with self._lock:
            host, tunnel = self._owned_tunnel(device)
            tunnel.last_heartbeat = self._clock()
            return {"status": "ok", "latest_event_seq": host.event_seq}

    def publish(self, device: DeviceRegistration, frame: RelayEventFrame) -> JSONObject:
        frame = RelayEventFrame.from_wire(frame.to_wire())
        data = canonical_json(frame.to_wire())
        with self._lock:
            host, _ = self._owned_tunnel(device)
            if frame.event_seq != host.event_seq + 1:
                raise RelayError("invalid_event_seq")
            host.events.append(data)
            host.event_seq = frame.event_seq
        return {"status": "ok", "event_seq": frame.event_seq}

    def events_since(
        self, device: DeviceRegistration, last_event_seq: int
    ) -> JSONObject:
        self._require_client(device)
        last_event_seq = sequence(last_event_seq)
        with self._lock:
            host, _ = self._active_host(device.host_id)
            latest = host.event_seq
            oldest = latest - len(host.events) + 1
            if last_event_seq > latest or last_event_seq < oldest - 1:
                return {
                    "status": "resync_required",
                    "oldest_event_seq": oldest if host.events else None,
                    "latest_event_seq": latest,
                }
            pending = list(host.events)[last_event_seq - oldest + 1 :]
        return {
            "status": "ok",
            "latest_event_seq": latest,
            "events": [decode_json(event) for event in pending],
        }

    def query(self, device: DeviceRegistration, request: JSONObject) -> JSONObject:
        self._require_client(device)
        with self._lock:
            _, tunnel = self._active_host(device.host_id)
        try:
            result = object_value(tunnel.handlers.query(request))
            return {"status": "ok", "result": decode_json(canonical_json(result))}
        except Exception:
            raise RelayError("query_failed") from None

    def approve(
        self, device: DeviceRegistration, frame: ApprovalRequestFrame
    ) -> JSONObject:
        self._require_client(device)
        frame = ApprovalRequestFrame.from_wire(frame.to_wire())
        if (
            frame.approver_id != device.approver_id
            or frame.device_id != device.device_id
        ):
            raise RelayError("forbidden")
        key = frame.idempotency_key
        request_data = canonical_json(frame.request)
        bound_request = ApprovalRequestFrame(
            frame.approver_id,
            frame.device_id,
            frame.idempotency_key,
            object_value(decode_json(request_data)),
        )
        fingerprint = sha256(
            canonical_json([frame.approver_id, bound_request.request])
        ).digest()
        with self._lock:
            host, tunnel = self._active_host(device.host_id)
            prior = host.approvals.get(key)
            if prior is not None:
                if prior.fingerprint != fingerprint:
                    raise RelayError("idempotency_conflict")
                if prior.result is None:
                    raise RelayError(prior.status)
                return {
                    "status": "ok",
                    "result": decode_json(prior.result),
                    "duplicate": True,
                }
            if len(host.approvals) >= self._approval_capacity:
                raise RelayError("approval_capacity")
            approval = host.approvals[key] = _Approval(fingerprint)

        try:
            result = canonical_json(
                object_value(tunnel.handlers.approve(bound_request))
            )
        except Exception:
            # The handler may have applied the action before its response failed.
            with self._lock:
                approval.status = "approval_outcome_unknown"
            raise RelayError("approval_outcome_unknown") from None

        with self._lock:
            approval.result = result
        return {"status": "ok", "result": decode_json(result), "duplicate": False}

    def offline_notice(
        self, device: DeviceRegistration, payload: JSONObject
    ) -> JSONObject:
        self._require_client(device)
        notice = sanitize_push_payload(payload)
        # The offline record uses relay-owned copy, with no task title interpolation.
        if notice["title"] != OFFLINE_NOTICE_TITLE:
            raise RelayError("unsafe_push")
        with self._lock:
            try:
                self._active_host(device.host_id)
            except RelayError as error:
                if error.code == "host_offline":
                    return {"status": "host_offline", "notification": notice}
                raise
        raise RelayError("host_online")

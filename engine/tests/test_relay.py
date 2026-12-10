from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.client import HTTPConnection
from threading import Event, Thread

import pytest

from autoloop_engine.relay.hub import HostHandlers, RelayHub
from autoloop_engine.relay.protocol import (
    ApprovalRequestFrame,
    DeviceRegistration,
    RelayAuthenticator,
    RelayError,
    RelayEventFrame,
    canonical_json,
    sanitize_push_payload,
    sign_request,
)
from autoloop_engine.relay.server import RelayApplication, RelayClient, RelayHTTPServer


@pytest.fixture
def devices():
    return (
        DeviceRegistration("host-device", "host-a", b"H" * 32),
        DeviceRegistration("desktop", "host-a", b"D" * 32, "person-a"),
        DeviceRegistration("phone", "host-a", b"P" * 32, "person-a"),
        DeviceRegistration("other-desktop", "host-b", b"O" * 32, "person-b"),
    )


def test_auth_binds_identity_operation_and_payload_and_consumes_once(devices):
    _, desktop, phone, _ = devices
    auth = RelayAuthenticator(list(devices), clock=lambda: 100)
    payload = {"last_event_seq": 3}
    token = sign_request(desktop, "events", payload, timestamp=100, nonce="test-nonce")

    with pytest.raises(RelayError, match="invalid_auth"):
        auth.verify(replace(token, device_id=phone.device_id), "events", payload)
    with pytest.raises(RelayError, match="invalid_auth"):
        auth.verify(token, "approve", payload)
    with pytest.raises(RelayError, match="invalid_auth"):
        auth.verify(token, "events", {"last_event_seq": 4})
    assert auth.verify(token, "events", payload) is desktop
    with pytest.raises(RelayError, match="replayed_auth"):
        auth.verify(token, "events", payload)
    renewed = sign_request(desktop, "events", payload, timestamp=101, nonce=token.nonce)
    with pytest.raises(RelayError, match="replayed_auth"):
        auth.verify(renewed, "events", payload)
    separately_signed = sign_request(
        phone, "events", payload, timestamp=100, nonce=token.nonce
    )
    assert auth.verify(separately_signed, "events", payload) is phone


def test_auth_expiry_future_budget_and_clock_rollback(devices):
    now = 100
    host = devices[0]
    auth = RelayAuthenticator(
        list(devices), window_seconds=10, nonce_capacity=1, clock=lambda: now
    )
    for timestamp in (89, 111):
        with pytest.raises(RelayError, match="expired_auth"):
            auth.verify(
                sign_request(host, "heartbeat", {}, timestamp=timestamp),
                "heartbeat",
                {},
            )
    old = sign_request(host, "heartbeat", {}, timestamp=90)
    assert auth.verify(old, "heartbeat", {}) is host
    fresh = sign_request(host, "heartbeat", {}, timestamp=100)
    with pytest.raises(RelayError, match="auth_capacity"):
        auth.verify(fresh, "heartbeat", {})
    now = 101
    assert auth.verify(fresh, "heartbeat", {}) is host
    now = 100
    with pytest.raises(RelayError, match="expired_auth"):
        auth.verify(old, "heartbeat", {})


def test_bounded_incremental_events_reconnect_and_scope(devices):
    host, desktop, _, other = devices
    hub = RelayHub(buffer_capacity=2)
    handlers = HostHandlers(lambda request: request, lambda _: {})
    assert hub.register_host(host, handlers)["latest_event_seq"] == 0
    with pytest.raises(RelayError, match="host_offline"):
        hub.events_since(other, 0)
    with pytest.raises(RelayError, match="forbidden"):
        hub.publish(desktop, RelayEventFrame(1, {}))
    with pytest.raises(RelayError, match="invalid_event_seq"):
        hub.publish(host, RelayEventFrame(2, {}))
    with pytest.raises(RelayError, match="invalid_frame"):
        hub.publish(host, RelayEventFrame(True, {}))

    for seq in range(1, 4):
        data = {"example": [seq]}
        hub.publish(host, RelayEventFrame(seq, data))
        data["example"].clear()
    assert hub.events_since(desktop, 0) == {
        "status": "resync_required",
        "oldest_event_seq": 2,
        "latest_event_seq": 3,
    }
    assert hub.events_since(desktop, 4)["status"] == "resync_required"
    replay = hub.events_since(desktop, 1)
    assert replay == {
        "status": "ok",
        "latest_event_seq": 3,
        "events": [
            {"event_seq": 2, "event": {"example": [2]}},
            {"event_seq": 3, "event": {"example": [3]}},
        ],
    }
    replay["events"][0]["event"].clear()
    assert hub.events_since(desktop, 1)["events"][0]["event"] == {"example": [2]}
    assert hub.events_since(desktop, 3)["events"] == []
    assert hub.register_host(host, handlers)["latest_event_seq"] == 3
    with pytest.raises(RelayError, match="invalid_event_seq"):
        hub.publish(host, RelayEventFrame(3, {}))


def test_heartbeat_timeout_tunnel_ownership_and_offline_notice(devices):
    now = 5
    host, desktop, _, _ = devices
    standby = DeviceRegistration("spare", host.host_id, b"S" * 32)
    hub = RelayHub(heartbeat_timeout=10, clock=lambda: now)
    handlers = HostHandlers(lambda request: request, lambda _: {})
    hub.register_host(host, handlers)
    payload = {
        "event_id": "event-1",
        "project_slug": "test-project",
        "title": "宿主机暂时离线",
    }
    with pytest.raises(RelayError, match="host_online"):
        hub.offline_notice(desktop, payload)
    with pytest.raises(RelayError, match="tunnel_active"):
        hub.register_host(standby, handlers)
    now = 14
    assert hub.heartbeat(host)["status"] == "ok"
    now = 23
    assert hub.query(desktop, {"query": "status"})["result"] == {"query": "status"}
    now = 24
    with pytest.raises(RelayError, match="host_offline"):
        hub.heartbeat(host)
    with pytest.raises(RelayError, match="host_offline"):
        hub.query(desktop, {})
    with pytest.raises(RelayError, match="host_offline"):
        hub.approve(desktop, ApprovalRequestFrame("person-a", "desktop", "key", {}))
    assert hub.offline_notice(desktop, payload) == {
        "status": "host_offline",
        "notification": payload,
    }
    assert hub.register_host(standby, handlers)["status"] == "ok"
    with pytest.raises(RelayError, match="forbidden"):
        hub.heartbeat(host)


@pytest.mark.parametrize(
    "field", ["approver_id", "device_id", "idempotency_key", "request"]
)
def test_approval_requires_identifiers_and_request(field):
    payload = {
        "approver_id": "person-a",
        "device_id": "desktop",
        "idempotency_key": "a",
        "request": {},
    }
    del payload[field]
    with pytest.raises(RelayError, match="invalid_frame"):
        ApprovalRequestFrame.from_wire(payload)


def test_multi_device_approval_dedup_conflict_and_capacity(devices):
    host, desktop, phone, _ = devices
    hub = RelayHub(approval_capacity=1)
    calls = []

    def approve(frame):
        calls.append(frame)
        return {"receipt": {"index": len(calls)}}

    handlers = HostHandlers(lambda _: {}, approve)
    hub.register_host(host, handlers)
    frame = ApprovalRequestFrame(
        "person-a", "desktop", "approve-1", {"action": "synthetic"}
    )
    with pytest.raises(RelayError, match="forbidden"):
        hub.approve(phone, frame)
    with pytest.raises(RelayError, match="forbidden"):
        hub.approve(desktop, replace(frame, approver_id="person-b"))
    approval = hub.approve(desktop, frame)
    assert approval == {
        "status": "ok",
        "result": {"receipt": {"index": 1}},
        "duplicate": False,
    }
    approval["result"]["receipt"]["index"] = -1
    hub.register_host(host, handlers)
    followup = replace(frame, device_id="phone")
    assert hub.approve(phone, followup) == {
        "status": "ok",
        "result": {"receipt": {"index": 1}},
        "duplicate": True,
    }
    with pytest.raises(RelayError, match="idempotency_conflict"):
        hub.approve(phone, replace(followup, request={"action": "other"}))
    with pytest.raises(RelayError, match="approval_capacity"):
        hub.approve(phone, replace(followup, idempotency_key="approve-2"))
    assert calls == [frame]


def test_concurrent_approval_and_unknown_outcome_never_reinvoked(devices):
    host, desktop, phone, _ = devices
    entered, release = Event(), Event()
    calls = []

    def approve(frame):
        calls.append(frame)
        entered.set()
        assert release.wait(3)
        raise RuntimeError("synthetic host response failed")

    hub = RelayHub()
    hub.register_host(host, HostHandlers(lambda request: request, approve))
    frame = ApprovalRequestFrame("person-a", "desktop", "test-approval", {})
    duplicate = replace(frame, device_id="phone")
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(hub.approve, desktop, frame)
        try:
            assert entered.wait(3)
            with pytest.raises(RelayError, match="approval_in_progress"):
                hub.approve(phone, duplicate)
            assert hub.heartbeat(host)["status"] == "ok"
        finally:
            release.set()
        with pytest.raises(RelayError, match="approval_outcome_unknown"):
            pending.result(timeout=3)
    with pytest.raises(RelayError, match="approval_outcome_unknown"):
        hub.approve(phone, duplicate)
    assert calls == [frame]


def test_push_accepts_plain_title_at_sixty_character_limit():
    payload = {
        "event_id": "aa522927-a74d-4a2f-8cc0-178e867ba954",
        "project_slug": "test-project",
        "title": "审批有进展" * 12,
    }
    assert len(payload["title"]) == 60
    assert sanitize_push_payload(payload) == payload


@pytest.mark.parametrize("title", ["Review - update", "审批，待处理"])
def test_push_accepts_plain_titles_that_parse_as_expressions(title):
    payload = {"event_id": "test-1", "project_slug": "test-project", "title": title}
    assert sanitize_push_payload(payload) == payload


@pytest.mark.parametrize(
    "updates",
    [
        {"body": "example"},
        {"title": "审批有进展" * 12 + "。"},
        {"title": ""},
        {"title": "contact@example.invalid"},
        {"title": "Bearer EXAMPLE"},
        {"title": "api key EXAMPLE"},
        {"title": "凭证更新"},
        {"title": "def run(): pass"},
        {"title": "raise RuntimeError"},
        {"title": "assert ready"},
        {"title": "rm -rf example"},
        {"title": "审批\n请求"},
        {"title": "审批\u200b请求"},
        {"title": "abcdefghijklmnopqrstuvwxyz"},
        {"event_id": "sk-example-synthetic"},
        {"project_slug": "example-secret"},
        {"project_slug": ["example"]},
    ],
)
def test_push_rejects_extra_fields_sensitive_values_and_code(updates):
    payload = {
        "event_id": "test-1",
        "project_slug": "test-project",
        "title": "有新的审批请求",
    }
    with pytest.raises(RelayError, match="unsafe_push"):
        sanitize_push_payload(payload | updates)


@pytest.mark.slow
def test_real_loopback_relay(devices, capsys):
    host, desktop, phone, other = devices
    now = 1
    calls = []

    def synthetic_approve(frame):
        calls.append(frame)
        return {"receipt": "test-only"}

    hub = RelayHub(heartbeat_timeout=10, clock=lambda: now)
    application = RelayApplication(
        hub,
        RelayAuthenticator(list(devices)),
        {host.device_id: HostHandlers(lambda request: request, synthetic_approve)},
    )
    with RelayHTTPServer(application) as server:
        assert server.server_address == ("127.0.0.1", server.server_port)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            host_client, desktop_client, phone_client, other_client = [
                RelayClient(server.server_port, identity) for identity in devices
            ]
            request = {"query": "synthetic"}
            assert desktop_client.request("query", request) == {
                "status": "host_offline"
            }
            assert desktop_client.request("register", {}) == {"status": "forbidden"}
            assert host_client.request("register", {}) == {
                "status": "ok",
                "latest_event_seq": 0,
            }
            assert desktop_client.request("query", request)["result"] == request
            assert other_client.request("query", request) == {"status": "host_offline"}
            for seq in (1, 2):
                event = {"event_seq": seq, "event": {"progress": seq}}
                assert host_client.request("publish", event) == {
                    "status": "ok",
                    "event_seq": seq,
                }
            assert desktop_client.request("events", {"last_event_seq": 1})[
                "events"
            ] == [event]
            approval = {
                "approver_id": "person-a",
                "device_id": "desktop",
                "idempotency_key": "approve-1",
                "request": {"action": "fixture"},
            }
            assert phone_client.request("approve", approval) == {"status": "forbidden"}
            assert desktop_client.request("approve", approval) == {
                "status": "ok",
                "result": {"receipt": "test-only"},
                "duplicate": False,
            }
            replay = phone_client.request("approve", approval | {"device_id": "phone"})
            assert replay == {
                "status": "ok",
                "result": {"receipt": "test-only"},
                "duplicate": True,
            }
            assert len(calls) == 1
            assert host_client.request("heartbeat", {})["status"] == "ok"
            now = 11
            notice = {
                "event_id": "event-2",
                "project_slug": "fixture",
                "title": "宿主机暂时离线",
            }
            assert desktop_client.request(
                "offline_notice", notice | {"title": "Token EXAMPLE"}
            ) == {
                "status": "unsafe_push",
            }
            assert desktop_client.request(
                "offline_notice", notice | {"title": "项目正文"}
            ) == {
                "status": "unsafe_push",
            }
            assert desktop_client.request("offline_notice", notice) == {
                "status": "host_offline",
                "notification": notice,
            }
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                connection.request("GET", "/synthetic-unlogged-path")
                response = connection.getresponse()
                assert response.status == 501
                assert response.read() == b'{"status":"invalid_http"}'
                token = sign_request(host, "register", {})
                signed = canonical_json(
                    {"operation": "register", "auth": token.to_wire(), "payload": {}}
                )
                for status in (200, 401):
                    connection.request(
                        "POST", "/relay", signed, {"Content-Type": "application/json"}
                    )
                    response = connection.getresponse()
                    assert response.status == status
                    body = response.read()
                assert body == b'{"status":"replayed_auth"}'
            finally:
                connection.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    assert not thread.is_alive()
    assert capsys.readouterr().err == ""

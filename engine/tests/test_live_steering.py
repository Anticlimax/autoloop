import json
from queue import Empty
from threading import Thread

import pytest

from autoloop_engine.daemon.steering import RunControl
from autoloop_engine.db.ledger import Ledger
from autoloop_engine.web_api.server import ConsoleServer
from autoloop_engine.web_api.viewmodels import public_key
from test_daemon_mcp import PROJECT, isolated  # noqa: F401
from test_web_api import request

RUN = "c" * 32


def test_live_controls_require_current_version_and_are_idempotent(isolated):  # noqa: F811
    state, _ = isolated
    ledger = Ledger(state / "ledger.sqlite3")
    ledger.create_task("example", PROJECT, "修改首页")
    with ledger._write() as db:
        db.execute(
            """INSERT INTO runs (id, task_id, spec_version, fencing_epoch, role, runner_type,
                dispatch_state, requested_provider, requested_model, requested_effort)
            VALUES (?, 'example', 1, 4, 'builder', 'local', 'running', 'agy', 'test', 'high')""",
            (RUN,),
        )
    directory = state / "runs" / RUN
    directory.mkdir(parents=True)
    (directory / "request.json").write_text(json.dumps({"route": {"acp_command": ["agy", "acp"]}}))
    payload = {"version": 1, "epoch": 4, "key": "d" * 32, "action": "steer", "message": "保留原来的按钮"}
    with ConsoleServer(ledger, port=0, approver="local-owner") as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            port = server.server_port
            path = "/api/live-runs/" + RUN
            status, live, _ = request(port, "/api/live-runs")
            assert status == 200 and live[0]["task"] == public_key("example")
            assert request(port, path, method="POST", payload={**payload, "epoch": 3})[0] == 400
            assert request(port, path, method="POST", payload=payload)[0] == 200
            assert request(port, path, method="POST", payload=payload)[0] == 200
            control = RunControl(directory)
            assert control.get_nowait() == payload["message"]
            with pytest.raises(Empty):
                control.get_nowait()
            stop = {**payload, "action": "stop", "key": "e" * 32, "message": ""}
            card_stop = f"/api/projects/{PROJECT}/tasks/{public_key('example')}/stop"
            assert request(port, card_stop, method="POST", payload={"key": stop["key"]})[0] == 200
            assert request(port, path, method="POST", payload=stop)[0] == 200
            assert control.is_set()
            assert request(port, path, method="POST", payload={**payload, "key": "f" * 32})[0] == 400
        finally:
            server.shutdown()
            thread.join()

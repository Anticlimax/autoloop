"""Private, version-bound controls for a live local ACP run."""

import json
import re
from pathlib import Path
from queue import Empty

from ..execution_profiles import REGISTERED_CHECKS
from .api import scan_input
from .local import write_record


class RunControl:
    def __init__(self, directory: Path):
        self.directory = directory
        self.seen: set[str] = set()

    def is_set(self):
        return (self.directory / "stop.json").is_file()

    def get_nowait(self):
        for path in sorted((self.directory / "steer").glob("*.json"), key=lambda item: item.stat().st_mtime_ns):
            if path.name not in self.seen:
                self.seen.add(path.name)
                return json.loads(path.read_text())["message"]
        raise Empty


def available_controls(config: dict) -> frozenset[str]:
    route = config.get("route", {})
    if route.get("acp_command") or route.get("host_account") is True:
        return frozenset({"steer", "stop"})
    requested = config.get("launch", {}).get("requested", {})
    if (requested.get("provider"), requested.get("model")) == (
        REGISTERED_CHECKS.provider, REGISTERED_CHECKS.model
    ):
        return frozenset({"stop"})
    return frozenset()


def enqueue(ledger, state: Path, run_id: str, payload: dict):
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise KeyError(run_id)
    if set(payload) != {"version", "epoch", "key", "action", "message"}:
        raise ValueError("invalid live control")
    action, key, message = (payload[name] for name in ("action", "key", "message"))
    if action not in ("steer", "stop") or not isinstance(key, str) or not re.fullmatch(
        r"[0-9a-f]{32}", key
    ) or not isinstance(message, str) or len(message) > 3000 or (action == "steer" and not message.strip()):
        raise ValueError("invalid live control contents")
    scan_input(message)
    if type(payload["version"]) is not int or type(payload["epoch"]) is not int:
        raise ValueError("invalid control version")
    directory = state / "runs" / run_id
    with ledger._write() as db:
        run = db.execute(
            """SELECT r.spec_version, r.fencing_epoch
            FROM runs r JOIN tasks t ON t.id = r.task_id JOIN projects p ON p.id = t.project_id
            WHERE r.id = ? AND r.spec_version = t.spec_version AND r.is_drill = 0
                AND r.dispatch_state IN ('spawned', 'running')
                AND p.paused = 0 AND r.fencing_epoch = (
                    SELECT max(newer.fencing_epoch) FROM runs newer WHERE newer.task_id = t.id
                )""",
            (run_id,),
        ).fetchone()
        if run is None or tuple(run) != (payload["version"], payload["epoch"]):
            raise ValueError("run is no longer current")
        if any((directory / marker).exists() for marker in ("receipt.json", "publishing.json")) or not (directory / "request.json").exists():
            raise ValueError("run has ended or cannot be controlled locally")
        config = json.loads((directory / "request.json").read_text())
        if action not in available_controls(config):
            raise ValueError("run does not support this control")
        if action == "stop":
            path = directory / "stop.json"
        else:
            if (directory / "stop.json").exists():
                raise ValueError("run is stopping")
            folder = directory / "steer"
            folder.mkdir(mode=0o700, exist_ok=True)
            path = folder / f"{key}.json"
        if path.exists():
            if json.loads(path.read_text()) != payload:
                raise ValueError("control key already used")
        else:
            write_record(path, payload)
    return {"accepted": True}

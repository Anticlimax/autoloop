"""Read the bound T3 workbench configuration stream with a short-lived read grant."""

import json
import plistlib
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

from ..routing.usage import UsageSnapshot, record, records

_CACHE_SECONDS = 30
_READ_TIMEOUT = 2


class _LocalOnly(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _cli(base):
    # Managed workbenches may run a different schema/version than the shell's
    # t3 CLI. Use the existing launcher's executable for its own state directory.
    launch_agents = Path.home() / "Library" / "LaunchAgents"
    for path in sorted(launch_agents.glob("com.autoloop.t3-fork*.plist")):
        try:
            argv = plistlib.loads(path.read_bytes()).get("ProgramArguments", [])
            serve = argv.index("serve")
            if (
                serve in (1, 2)
                and argv[argv.index("--base-dir") + 1] == str(base)
                and all(Path(part).is_absolute() for part in argv[:serve])
            ):
                return argv[:serve]
        except (OSError, ValueError, IndexError, plistlib.InvalidFileException):
            continue
    if cli := shutil.which("t3"):
        return [cli]
    raise FileNotFoundError("T3 CLI")


class T3UsageReader:
    def __init__(self, url, environment_file, environment_id):
        parsed = urlsplit(url)
        if parsed.hostname not in ("127.0.0.1", "localhost") or parsed.scheme != "http":
            raise ValueError("T3 usage requires a bound loopback workbench")
        self.origin = f"http://{parsed.hostname}:{parsed.port}"
        self.base = environment_file.parent.parent
        self.environment_id = environment_id
        self._lock = Lock()
        self._refresh_at = 0
        self._snapshot = None

    def current(self):
        with self._lock:
            if monotonic() >= self._refresh_at:
                try:
                    self._snapshot = self._read()
                except (
                    OSError,
                    ValueError,
                    KeyError,
                    TypeError,
                    subprocess.SubprocessError,
                    WebSocketException,
                ):
                    self._snapshot = None
                self._refresh_at = monotonic() + _CACHE_SECONDS
            return self._snapshot

    def _read(self):
        args = [*_cli(self.base), "auth", "session"]
        session = json.loads(
            subprocess.run(
                [
                    *args,
                    "issue",
                    "--base-dir",
                    str(self.base),
                    "--scope",
                    "orchestration:read",
                    "--ttl",
                    "2m",
                    "--label",
                    "AutoLoop usage snapshot",
                    "--json",
                ],
                check=True,
                capture_output=True,
                timeout=_READ_TIMEOUT,
            ).stdout
        )
        try:
            request = Request(
                self.origin + "/api/auth/websocket-ticket",
                method="POST",
                headers={"Authorization": "Bearer " + session["token"]},
            )
            with build_opener(ProxyHandler({}), _LocalOnly()).open(
                request, timeout=_READ_TIMEOUT
            ) as response:
                ticket = json.loads(response.read(8192))["ticket"]
            return self._snapshot_from_socket(ticket)
        finally:
            try:
                subprocess.run(
                    [
                        *args,
                        "revoke",
                        "--base-dir",
                        str(self.base),
                        session["sessionId"],
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=_READ_TIMEOUT,
                )
            except (OSError, subprocess.SubprocessError):
                # The short session TTL also bounds failed revocations.
                pass

    def _snapshot_from_socket(self, ticket):
        query = urlencode({"orchestrationProtocol": "2", "wsTicket": ticket})
        with connect(
            "ws" + self.origin[4:] + "/ws?" + query,
            proxy=None,
            open_timeout=_READ_TIMEOUT,
            close_timeout=0.2,
            max_size=8_000_000,
        ) as socket:
            socket.send(
                json.dumps(
                    {
                        "_tag": "Request",
                        "id": "1",
                        "tag": "subscribeServerConfig",
                        "headers": [],
                        "payload": {
                            "usageLimitSources": True,
                            "workspaceSnapshotsOnDemand": True,
                            "omitKeybindings": True,
                        },
                    }
                )
            )
            end = monotonic() + _READ_TIMEOUT
            config, sources = None, None
            while (remaining := end - monotonic()) > 0:
                try:
                    frame = json.loads(socket.recv(timeout=remaining))
                except TimeoutError:
                    break
                for event in records(frame.get("values")):
                    if event.get("type") == "snapshot":
                        config = event["config"]
                    if event.get("type") == "usageLimitSourcesUpdated":
                        sources = event["payload"]["sources"]
                if config is not None and sources is not None:
                    break
        if (
            not config
            or record(config.get("environment")).get("environmentId")
            != self.environment_id
        ):
            return None
        settings = record(config.get("settings"))
        activity = record(settings.get("backgroundActivity"))
        refresh_ms = record(activity.get("overrides")).get(
            "providerHealthRefreshInterval"
        )
        # T3 defaults to five minutes. Leave room for its scheduled probe to
        # complete while capping older observations, including when refresh is off.
        minutes = (
            max(15, min(refresh_ms / 60_000 * 3, 60)) if type(refresh_ms) is int else 15
        )
        return UsageSnapshot(
            datetime.now(UTC),
            records(config.get("providers")),
            records(sources),
            timedelta(minutes=minutes),
        )

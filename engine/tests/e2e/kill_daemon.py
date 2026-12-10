"""Child process for the three deterministic SIGKILL points in gate 4."""

import json
import os
import signal
import sys
import time
from pathlib import Path
from unittest.mock import patch

from autoloop_engine.daemon.entry import run_daemon
from autoloop_engine.daemon.local import LocalHost, config
from autoloop_engine.daemon.service import Daemon
from autoloop_engine.db.ledger import Ledger


def main():
    state, config_path, point = sys.argv[1:]
    state = Path(state)
    settings = config(Path(config_path))
    original = LocalHost.start

    def start(host, launch):
        pid = None
        if point == "after_spawn":
            original(host, launch)
            pid = host.children[-1].pid
            assert host.children[-1].poll() is None
        stop(launch.run_id, pid)

    def stop(run_id, pid):
        (state / "checkpoint.json").write_text(
            json.dumps({"id": run_id, "worker_pid": pid, "point": point})
        )
        os.kill(os.getpid(), signal.SIGKILL)

    tick = Daemon.tick

    def finished_tick(daemon):
        tick(daemon)
        # Wait only after spawn has committed its handle and released the
        # dispatcher write lock. The worker needs SQLite to publish its result.
        deadline = time.monotonic() + 15
        while not list((state / "runs").glob("*/receipt.json")):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        [receipt] = (state / "runs").glob("*/receipt.json")
        [child] = daemon.host.children
        assert child.wait(timeout=5) == 0
        stop(receipt.parent.name, child.pid)

    hook = (
        patch.object(Daemon, "tick", finished_tick)
        if point == "after_finish"
        else patch.object(LocalHost, "start", start)
    )
    with hook:
        run_daemon(
            Ledger(state / "ledger.sqlite3"), "fixture", settings, state, once=True
        )
    raise RuntimeError("checkpoint did not terminate the daemon")


if __name__ == "__main__":
    main()

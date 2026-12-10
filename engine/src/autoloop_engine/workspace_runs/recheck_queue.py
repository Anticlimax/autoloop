"""Store a live recheck request with its accepted receipt and wake the console."""

import fcntl
import json
import os
import selectors
import stat
from pathlib import Path
from threading import Thread

from ..db.ledger import _json


def claim_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def _fifo(ledger_path):
    return ledger_path.with_suffix(".workspace-review-wake")


def queue_live_recheck(db, row, gate):
    policy = json.loads(row["policy_override_json"])
    policy["workspace_run"]["live_recheck_request"] = {"gate": gate, "spec_version": row["spec_version"]}
    db.execute("UPDATE tasks SET policy_override_json=? WHERE id=?", (_json(policy), row["id"]))
    # The listener takes the ledger writer before reading requests. This event
    # can be sent inside the receipt transaction without losing a commit race.
    path = _fifo(Path(db.execute("PRAGMA database_list").fetchone()["file"]))
    try:
        fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                os.write(fd, b"+")
        finally:
            os.close(fd)
    except OSError:
        pass  # The committed queue remains available to the next console poll.


def listen_for_rechecks(ledger, consume):
    path = _fifo(ledger.path)
    lock = claim_lock(path.with_suffix(".workspace-review-listener.lock"))
    if lock is None:
        return
    try:
        try:
            os.mkfifo(path, 0o600)
        except FileExistsError:
            if not stat.S_ISFIFO(path.lstat().st_mode):
                raise
        fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        os.close(lock)
        raise

    def listen():
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(fd, selectors.EVENT_READ)
                consume()
                while selector.select(60):
                    os.read(fd, 65536)
                    consume()
        finally:
            os.close(fd)
            os.close(lock)

    try:
        Thread(target=listen, daemon=True, name="workspace-review-wake").start()
    except RuntimeError:
        os.close(fd)
        os.close(lock)
        raise

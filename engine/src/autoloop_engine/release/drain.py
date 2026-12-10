"""Serialize the local release window with workspace launch reservations."""

import json
from datetime import datetime, timedelta

from ..daemon.local import write_record
from ..db.ledger import _timestamp
from .contracts import FULL_OID

DEFAULT_SECONDS = 120
MAX_SECONDS = 180
WAIT_REASON = "工作台正在切换版本，完成后自动开始"


def marker_path(ledger):
    return ledger.path.with_name(ledger.path.name + ".t3-release-drain.json")


def active_drain(ledger, now):
    path = marker_path(ledger)
    try:
        if not path.is_file():
            return None
        with path.open("rb") as source:
            raw = source.read(1025)
        if len(raw) > 1024:
            return None
        marker = json.loads(raw)
        if not isinstance(marker, dict) or marker.keys() != {"target_commit", "started_at", "expires_at"}:
            return None
        if not FULL_OID.fullmatch(marker["target_commit"]):
            return None
        start = datetime.fromisoformat(marker["started_at"])
        end = datetime.fromisoformat(marker["expires_at"])
        if start <= now < end and timedelta(seconds=1) <= end - start <= timedelta(seconds=MAX_SECONDS):
            return marker
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        # A missing, expired or unusable local marker cannot strand the queue.
        pass
    return None


def release_drain(ledger, command, *, commit=None, seconds=DEFAULT_SECONDS):
    if command in ("drain", "undrain") and not FULL_OID.fullmatch(commit or ""):
        raise ValueError("a full target Git commit ID is required")
    if command == "drain" and not 1 <= seconds <= MAX_SECONDS:
        raise ValueError(f"drain duration must be 1..{MAX_SECONDS} seconds")
    with ledger._write() as db:
        now = ledger._clock()
        marker = active_drain(ledger, now)
        if commit and marker and marker["target_commit"] != commit:
            raise ValueError(f'drain already held for {marker["target_commit"]}')
        # Read the reservations under the same lock as the marker and poll.
        starting = db.execute("""
            SELECT count(*) FROM tasks
            WHERE json_extract(policy_override_json, '$.workspace_run.status')='starting'
        """).fetchone()[0]
        if command == "drain" and marker is None:
            marker = {
                "target_commit": commit,
                "started_at": _timestamp(now),
                "expires_at": _timestamp(now + timedelta(seconds=seconds)),
            }
            write_record(marker_path(ledger), marker)
        elif command == "undrain" and marker is not None:
            marker_path(ledger).unlink(missing_ok=True)
            marker = None
        return {
            "status": "active" if marker else "inactive",
            "target_commit": marker["target_commit"] if marker else None,
            "expires_at": marker["expires_at"] if marker else None,
            "starting_count": starting,
        }

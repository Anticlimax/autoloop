#!/usr/bin/env python3
"""Read registered local timers and rehearse a reversible handover in temporary SQLite."""

import argparse
import hashlib
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier


def snapshot(orca: str, bindings: Path) -> dict:
    projects = json.loads(bindings.read_text())["projects"]
    timers = {}
    for key, project in projects.items():
        timer_id = project["automationId"]
        if timer_id in timers:
            raise ValueError(f"ambiguous automationId {timer_id}")
        result = subprocess.run(
            [
                orca,
                "automations",
                "show",
                "--environment",
                "local",
                "--id",
                timer_id,
                "--json",
            ],
            check=True,
            capture_output=True,
            timeout=15,
        )
        readback = json.loads(result.stdout)["result"]["automation"]
        binding = project["automationBinding"]
        if (
            readback["id"] != timer_id
            or readback["workspaceId"] != binding["workspaceId"]
            or readback["bot"]["botId"] != binding["botId"]
            or type(readback["enabled"]) is not bool
            or readback["enabled"] != (not project.get("paused", False))
        ):
            raise ValueError(f"binding drift for {key} ({timer_id})")
        for field in ("nextRunAt", "lastRunAt"):
            readback.pop(field, None)
        digest = hashlib.sha256(
            json.dumps(readback, sort_keys=True).encode()
        ).hexdigest()
        timers[timer_id] = {
            "project": key,
            "enabled": readback["enabled"],
            "bot_id": binding["botId"],
            "workspace_id": binding["workspaceId"],
            "rrule": readback["rrule"],
            "timezone": readback["timezone"],
            "config_sha256": digest,
        }
    return timers


def inventory(db):
    return {
        row[0]: {"old": bool(row[1]), "new": bool(row[2]), "inflight": row[3]}
        for row in db.execute("SELECT id, old, new, inflight FROM timers ORDER BY id")
    }


def change(db, timer_id, *, previous, desired):
    old, new, inflight = db.execute(
        "SELECT old, new, inflight FROM timers WHERE id = ?", (timer_id,)
    ).fetchone()
    if (old, new) != previous or inflight:
        raise ValueError(
            "handover requires expected ownership and accounted-for in-flight work"
        )
    db.execute("UPDATE timers SET old = ?, new = ? WHERE id = ?", (*desired, timer_id))


def compete(path, timer_id, event):
    barrier = Barrier(2, timeout=5)

    def claim(scheduler):
        with closing(sqlite3.connect(path)) as db, db:
            barrier.wait()
            # Names come exclusively from the two constants below. Admission is
            # one SQL statement, against shared state with a unique event key.
            return db.execute(
                f"INSERT OR IGNORE INTO claims SELECT id, ?, ? FROM timers "
                f"WHERE id = ? AND {scheduler} = 1",
                (event, scheduler, timer_id),
            ).rowcount

    with ThreadPoolExecutor(max_workers=2) as pool:
        return dict(zip(("old", "new"), pool.map(claim, ("old", "new")), strict=True))


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def rehearse(timers, timer_id, *, dry_run):
    with TemporaryDirectory(prefix="autoloop-handover-") as tmp:
        path = Path(tmp) / "handover.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE timers (id TEXT PRIMARY KEY, old INTEGER, new INTEGER, inflight INTEGER,
                    CHECK (old + new <= 1), CHECK (inflight >= 0));
                CREATE TABLE claims (timer TEXT, event TEXT, owner TEXT, PRIMARY KEY (timer,event));
                CREATE TABLE carry (id TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE queue (id TEXT PRIMARY KEY, dependency TEXT, write_scope TEXT);
                INSERT INTO carry VALUES ('commit', 'fixture-commit'), ('review', 'pending'),
                    ('approval', 'fixture-signed-approval'), ('external_id', 'FIXTURE-1');
                INSERT INTO queue VALUES ('T0', NULL, 'contract.txt'),
                    ('T1', 'T0', 'api.txt'), ('T2', 'T0', 'ui.txt'),
                    ('inflight', NULL, 'contract.txt');
            """)
            with db:
                db.executemany(
                    "INSERT INTO timers VALUES (?, ?, 0, ?)",
                    [
                        (key, timer["enabled"], int(key == timer_id))
                        for key, timer in timers.items()
                    ],
                )
            before = inventory(db)
            carried = dict(db.execute("SELECT id, value FROM carry"))
            # Shadow analysis reads the same synthetic queue twice, with no writes or claims.
            db.execute("PRAGMA query_only = ON")
            shadow = {
                "decomposition": db.execute(
                    "SELECT id, dependency FROM queue WHERE id != 'inflight' ORDER BY id"
                ).fetchall(),
                "conflicts": db.execute(
                    "SELECT q.id FROM queue q JOIN queue live ON q.write_scope = live.write_scope "
                    "WHERE live.id = 'inflight' AND q.id != live.id"
                ).fetchall(),
                "new_claims": db.execute("SELECT count(*) FROM claims").fetchone()[0],
            }
            db.execute("PRAGMA query_only = OFF")
            require(
                shadow
                == {
                    "decomposition": [("T0", None), ("T1", "T0"), ("T2", "T0")],
                    "conflicts": [("T0",)],
                    "new_claims": 0,
                },
                "shadow read-back differed",
            )
            require(inventory(db) == before, "shadow inventory changed")
            if dry_run:
                return {
                    "mode": "dry-run",
                    "shadow": shadow,
                    "before": before,
                    "after": inventory(db),
                    "carried": carried,
                    "plan": [
                        "account for in-flight",
                        "stop old",
                        "start new",
                        "race same Ready event",
                        "stop new",
                        "restore old",
                        "verify carry",
                    ],
                }

            try:
                with db:
                    change(db, timer_id, previous=(1, 0), desired=(0, 0))
            except ValueError:
                require(inventory(db) == before, "failed cutover changed state")
            else:
                raise RuntimeError("live execution failed to block cutover")

            with db:
                db.execute("UPDATE timers SET inflight = 0 WHERE id = ?", (timer_id,))
                change(db, timer_id, previous=(1, 0), desired=(0, 0))
            stopped = inventory(db)
            require(
                compete(path, timer_id, "Ready:v1") == {"old": 0, "new": 0},
                "claim while stopped",
            )
            with db:
                change(db, timer_id, previous=(0, 0), desired=(0, 1))
            active = inventory(db)
            try:
                first_claim = compete(path, timer_id, "Ready:v1")
                require(
                    first_claim == {"old": 0, "new": 1},
                    "new scheduler did not claim exactly once",
                )
            finally:
                with db:
                    change(db, timer_id, previous=(0, 1), desired=(0, 0))
                    change(db, timer_id, previous=(0, 0), desired=(1, 0))
            replay = compete(path, timer_id, "Ready:v1")
            next_claim = compete(path, timer_id, "Ready:v2")
            require(replay == {"old": 0, "new": 0}, "replay duplicated a claim")
            require(
                next_claim == {"old": 1, "new": 0},
                "old scheduler did not resume exclusively",
            )
            after = inventory(db)
            for current in (stopped, active, after):
                require(
                    {k: v for k, v in current.items() if k != timer_id}
                    == {k: v for k, v in before.items() if k != timer_id},
                    "unrelated timer changed",
                )
            require(
                after[timer_id] == {"old": True, "new": False, "inflight": 0},
                "old ownership was not restored",
            )
            require(
                dict(db.execute("SELECT id, value FROM carry")) == carried,
                "in-flight records changed",
            )
            return {
                "mode": "local-rehearsal",
                "shadow": shadow,
                "before": before,
                "old_stopped": stopped,
                "new_active": active,
                "after": after,
                "claims": {
                    "cutover": first_claim,
                    "replay": replay,
                    "rollback": next_claim,
                },
                "carried": carried,
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--automation-id", required=True)
    parser.add_argument("--bindings", required=True, type=Path)
    parser.add_argument(
        "--orca", default="orca", help="local Orca CLI, used only for automations show"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="preview plan and shadow analysis (default)",
    )
    mode.add_argument(
        "--rehearse",
        action="store_true",
        help="execute and roll back inside temporary SQLite",
    )
    args = parser.parse_args()
    before = snapshot(args.orca, args.bindings)
    target = before.get(args.automation_id)
    if not target or not target["enabled"]:
        parser.error("automationId must be a registered enabled timer")
    try:
        result = rehearse(before, args.automation_id, dry_run=not args.rehearse)
    finally:
        after = snapshot(args.orca, args.bindings)
        require(
            before == after,
            "live timer configuration changed during read-only comparison",
        )
    print(
        json.dumps(
            {
                "automation_id": args.automation_id,
                "rehearsal": result,
                "live_before": before,
                "live_after": after,
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()

"""Expose current live runs and their fenced local controls to the console."""

import json
from contextlib import closing
from pathlib import Path

from ..daemon.steering import available_controls, enqueue
from .starts import StartUnavailable
from .viewmodels import business_text, public_key


class LiveRuns:
    def __init__(self, ledger, state: Path, approver: str | None):
        self.ledger = ledger
        self.state = state
        self.approver = approver

    def list(self):
        with closing(self.ledger._connect()) as db:
            rows = db.execute(
                """SELECT r.id, r.spec_version, r.fencing_epoch, t.title, t.id AS task_id
                FROM runs r JOIN tasks t ON t.id = r.task_id
                JOIN projects p ON p.id = t.project_id
                WHERE r.spec_version = t.spec_version AND r.is_drill = 0
                  AND p.paused = 0 AND r.dispatch_state IN ('spawned','running')
                  AND r.fencing_epoch = (SELECT max(x.fencing_epoch)
                                         FROM runs x WHERE x.task_id = t.id)"""
            ).fetchall()
        items = []
        for row in rows:
            directory = self.state / "runs" / row["id"]
            request = directory / "request.json"
            if not request.exists() or any(
                (directory / marker).exists() for marker in ("receipt.json", "publishing.json")
            ):
                continue
            actions = available_controls(json.loads(request.read_text()))
            if actions:
                items.append({
                    "run": row["id"], "version": row["spec_version"],
                    "epoch": row["fencing_epoch"], "title": business_text(row["title"], "当前任务"),
                    "task": public_key(row["task_id"]), "can_steer": "steer" in actions,
                    "stopping": (directory / "stop.json").is_file(),
                })
        return items

    def control(self, run, body):
        if not self.approver:
            raise ValueError("a host-bound approver is required")
        return enqueue(self.ledger, self.state, run, json.loads(body))

    def stop_task(self, views, slug, task_key, key):
        if not self.approver:
            raise ValueError("a host-bound approver is required")
        with closing(self.ledger._connect()) as db:
            project = views._project_row(db, slug)
            db.create_function("public_key", 1, public_key, deterministic=True)
            run = db.execute("""SELECT r.id,r.spec_version,r.fencing_epoch FROM runs r
                JOIN tasks t ON t.id=r.task_id
                WHERE t.project_id=? AND public_key(t.id)=? AND t.spec_version=r.spec_version
                  AND r.is_drill=0 ORDER BY r.fencing_epoch DESC LIMIT 1""",
                (project["id"], task_key),
            ).fetchone()
        if not run:
            raise StartUnavailable("这张卡当前没有可停止的执行")
        try:
            return enqueue(self.ledger, self.state, run["id"], {
                "action": "stop", "key": key, "version": run["spec_version"],
                "epoch": run["fencing_epoch"], "message": "",
            })
        except ValueError as exc:
            raise StartUnavailable("这张卡当前的运行无法接收停止请求，请查看执行状态") from exc

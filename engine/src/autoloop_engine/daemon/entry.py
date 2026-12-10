"""Run the local event loop, secure input listener and read-only audit."""

import fcntl
import hashlib
import io
import json
import logging
import os
import re
import selectors
import socket
import sqlite3
import stat
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import SubprocessError

from ..db.ledger import (
    ApprovalDenied,
    InvalidTransition,
    Ledger,
    VersionConflict,
    _timestamp,
)
from ..live_test.readback import LIVE_GATE, secure_readback
from ..release.gc import WORKTREE_ARCHIVE_DIR, run_gc, worktree_gc_options
from ..sandbox.secrets import CredentialScope, SecretStore
from .api import Commands
from .evolution import record_nightly_friction, reflect, settle_approved
from .inbox import SHANGHAI
from .local import private, schedule, sync_directory, wake, write_record
from .service import Daemon


def endpoint(state: Path) -> Path:
    digest = hashlib.sha256(os.fsencode(state)).hexdigest()[:24]
    return Path(f"/tmp/autoloop-{os.getuid()}") / digest


def secure_input(ledger: Ledger, project_id: str, settings: dict, gate_id: str):
    gate = Commands(ledger, project_id).gate(gate_id)
    if gate["gate_type"] != "credential" or gate["status"] != "open":
        raise PermissionError("requires an active credential gate")
    context = json.loads(gate["scope_json"])
    with closing(ledger._connect()) as db:
        run = db.execute(
            """
            SELECT r.*, t.state, p.paused FROM runs r JOIN tasks t ON t.id = r.task_id
            JOIN projects p ON p.id = t.project_id
            WHERE r.id = ? AND r.task_id = ? AND r.spec_version = ? AND r.is_drill = 0
              AND r.fencing_epoch = (SELECT max(fencing_epoch) FROM runs WHERE task_id = t.id)
        """,
            (context["run_id"], gate["task_id"], gate["spec_version"]),
        ).fetchone()
    if (
        run is None
        or run["state"] != "WaitingHuman"
        or run["paused"]
        or run["dispatch_state"] not in ("spawned", "running")
        or not run["worktree_path"]
    ):
        raise PermissionError("credential gate has no current local run")
    route = settings[run["role"]]
    if (
        run["requested_provider"] != route["provider"]
        or context.get("account") != route["account"]
    ):
        raise PermissionError("credential gate differs from the exact account route")
    return CredentialScope(
        project_id,
        gate["task_id"],
        gate["spec_version"],
        context["step_id"],
        run["id"],
        route["provider"],
        route["account"],
        gate["target_env"],
        Path(run["worktree_path"]),
    )


def _receive(listener, ledger, project_id, settings, store):
    connection, _ = listener.accept()
    with connection, connection.makefile("rwb", buffering=0) as stream:
        connection.settimeout(1)
        response = {"error": "secure input rejected"}
        try:
            request = json.loads(stream.readline(1024))
            if set(request) != {"gate_id", "length"}:
                raise ValueError("invalid local input metadata")
            size = request["length"]
            if type(size) is not int or not 1 <= size <= 65536:
                raise ValueError("invalid local input size")
            gate_id = request["gate_id"]
            if isinstance(gate_id, str) and LIVE_GATE.fullmatch(gate_id):
                with connection.makefile("rb") as source:
                    raw = source.read(size)
                if len(raw) != size:
                    raise PermissionError("incomplete secure input")
                response = secure_readback(ledger, store, gate_id, raw, store.root.parent,
                                           project_id=project_id)
            else:
                response = _store_native_ref(connection, ledger, project_id, settings, store, gate_id, size)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, sqlite3.Error):
            pass
        try:
            connection.sendall((json.dumps(response) + "\n").encode())
        except OSError:
            pass


def _store_native_ref(connection, ledger, project_id, settings, store, gate_id, size):
    if project_id is None:
        with closing(ledger._connect()) as db:
            project = db.execute(
                "SELECT t.project_id FROM decision_gates g JOIN tasks t ON t.id = g.task_id WHERE g.id = ?",
                (gate_id,),
            ).fetchone()
        if project is None:
            raise PermissionError("credential gate is not registered")
        project_id = project[0]
    scope = secure_input(ledger, project_id, settings, gate_id)
    with connection.makefile("rb") as source:
        raw = source.read(size)
    if len(raw) != size or scope != secure_input(ledger, project_id, settings, gate_id):
        raise PermissionError("credential input no longer matches the gate")
    ref = store.put_from_local_input(scope, io.BytesIO(raw))
    with ledger._write() as db:
        db.execute(
            """INSERT INTO secret_refs(id, project_id, run_id, scope_env_key, storage_handle, ttl_expires_at)
               VALUES(?,?,?,?,?,?)""",
            (ref.id, scope.project_id, scope.run_id, scope.target_env, ref.id,
             _timestamp(datetime.fromtimestamp(ref.expires_at, UTC))),
        )
    return {"secret_ref": ref.id, "expires_at": ref.expires_at}


def _reap_refs(ledger, store, *, restarting=False):
    now = _timestamp(datetime.now(UTC))
    store.reap_expired()
    with closing(ledger._connect()) as db:
        stale = db.execute(
            """SELECT s.id, s.project_id, s.run_id, r.ended_at FROM secret_refs s JOIN runs r ON r.id=s.run_id
               WHERE s.destroyed_at IS NULL AND (? OR s.ttl_expires_at <= ? OR r.ended_at IS NOT NULL)""",
            (restarting, now),
        ).fetchall()
    if not stale:
        return
    with ledger._write() as db:
        for ref in stale:
            if ref["ended_at"] is not None:
                store.finish_run(ref["project_id"], ref["run_id"])
            db.execute("UPDATE secret_refs SET destroyed_at = ? WHERE id = ?", (now, ref["id"]))


def _audit(ledger: Ledger, project_id: str, state: Path) -> None:
    now = ledger._clock()
    local = now.astimezone(SHANGHAI)
    if local.hour < 22:
        return
    day = local.date().isoformat()
    report_id = f"nightly:{project_id}:{day}"
    with closing(ledger._connect()) as db:
        prior = db.execute(
            "SELECT report_json FROM audit_reports WHERE id = ?", (report_id,)
        ).fetchone()
    summary = json.loads(prior[0]) if prior else Commands(ledger, project_id).audit()
    if summary["findings"]:
        alert = (
            state
            / "outbox"
            / f"audit-{hashlib.sha256(project_id.encode()).hexdigest()[:12]}-{day}.json"
        )
        if not alert.exists():
            write_record(alert, {"date": day, "findings": summary["findings"]})
    if prior:
        return
    project = Commands(ledger, project_id)._project()
    try:
        record_nightly_friction(
            ledger,
            project,
            local.replace(hour=0, minute=0, second=0, microsecond=0)
            - timedelta(days=1),
        )
    except (OSError, ValueError, ApprovalDenied, InvalidTransition, VersionConflict):
        logging.getLogger(__name__).warning(
            "could not record project verification friction"
        )
    with ledger._write() as db:
        db.execute(
            """
            INSERT INTO audit_reports (id, project_id, report_date, report_json, created_at)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING
        """,
            (
                report_id,
                project_id,
                day,
                json.dumps(summary),
                _timestamp(now),
            ),
        )


class MultiProjectDaemon:
    def __init__(self, ledger, state, settings, primary, *, all_projects, owner):
        self.ledger = ledger
        self.state = state
        self.outbox = private(state / "outbox")
        self.settings = settings
        self.primary = primary
        self.all_projects = all_projects
        self.owner = owner
        self.daemons = {}
        self.recovered = {}
        self._last_gc_monotonic: float | None = (
            None if settings.get("gc_run_on_start") is True else time.monotonic()
        )

    def refresh(self):
        with closing(self.ledger._connect()) as db:
            projects = {
                row["id"]: dict(row)
                for row in db.execute(
                    "SELECT * FROM projects WHERE ? OR id = ?",
                    (self.all_projects, self.primary),
                )
            }
        for removed in self.daemons.keys() - projects.keys():
            del self.daemons[removed]
        for project_id, project in projects.items():
            current = self.daemons.get(project_id)
            identity = (project["repo_path"], project["default_branch"])
            if current and current[0] == identity:
                continue
            try:
                self.daemons[project_id] = identity, self.start_project(project_id)
            except (OSError, ValueError, SubprocessError):
                self.daemons.pop(project_id, None)
                logging.getLogger(__name__).debug(
                    "project repository not ready: %s", project_id
                )

    def start_project(self, project_id):
        daemon = Daemon(
            self.ledger,
            project_id,
            self.settings,
            schedule(self.settings),
            self.state,
            send=self.deliver,
            half_hour_batches=True,
        )
        self.recovered.update(daemon.startup())
        return daemon

    def deliver(self, cards):
        refs = {}
        for card in cards:
            key = card["delivery_id"]
            write_record(self.outbox / f"{key}.json", card, replace=False)
            refs[key] = f"local:{key}"
        return refs

    def recover_delivery(self, key: str, payload: str | None) -> str | None:
        if not re.fullmatch(r"[0-9a-f]{64}:[0-9a-f]{32}", key):
            return None
        path = self.outbox / f"{key}.json"
        try:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                if payload is None:
                    return None
                card = json.loads(payload)
                if not isinstance(card, dict) or card.get("delivery_id") != key:
                    return None
                write_record(path, card, replace=False)
            else:
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        return None
                    observed = stream.read()
                if payload is None:
                    # Historical receipts can only prove delivery by their file ID.
                    card = json.loads(observed)
                    if not isinstance(card, dict) or card.get("delivery_id") != key:
                        return None
                elif observed != payload.encode("utf-8"):
                    return None
                sync_directory(self.outbox)
        except (OSError, ValueError):
            return None
        return f"local:{key}"

    def tick(self):
        self.refresh()
        changed = False
        for project_id, (_, daemon) in self.daemons.items():
            try:
                daemon.inbox.reconcile_local(project_id, self.recover_delivery)
                changed = daemon.tick() or changed
                project = Commands(self.ledger, project_id)._project()
                settle_approved(self.ledger, self.state, project)
                _audit(self.ledger, project_id, self.state)
                changed = reflect(self.ledger, self.state, project) or changed
            except (
                OSError,
                ValueError,
                ApprovalDenied,
                InvalidTransition,
                VersionConflict,
                SubprocessError,
            ):
                logging.getLogger(__name__).debug(
                    "project tick needs recovery: %s", project_id
                )
        self._periodic_gc()
        return changed

    def _periodic_gc(self) -> None:
        interval = self.settings.get("gc_interval_seconds", 3600)
        if not isinstance(interval, (int, float)) or interval <= 0:
            return
        now = time.monotonic()
        if self._last_gc_monotonic is not None and (now - self._last_gc_monotonic) < interval:
            return
        try:
            worktree_options = worktree_gc_options(self.state, self.settings)
            plists = worktree_options["worktree_launch_agents"]
            releases_dir = Path(self.settings.get("gc_releases_dir") or (self.state / "releases"))
            has_release_target = bool(plists) and releases_dir.is_dir()
            has_worktree_gc = any(
                len(daemon.worktrees._worktrees()) > 1
                or (daemon.worktrees.common_dir / WORKTREE_ARCHIVE_DIR).is_dir()
                for _, daemon in self.daemons.values()
            )
            if not has_release_target and not has_worktree_gc:
                self._last_gc_monotonic = now
                return

            release_targets = []
            if has_release_target:
                primary_repo = (
                    self.daemons[self.primary][1].worktrees.repo
                    if self.primary in self.daemons
                    else None
                )
                release_targets.append(("engine", releases_dir, plists, primary_repo))

            keep = self.settings.get("gc_keep_releases", 3)
            repos: list[dict] = []
            if self.daemons:
                placeholders = ",".join("?" for _ in self.daemons)
                with closing(self.ledger._connect()) as db:
                    for row in db.execute(
                        f"SELECT id, slug, repo_path, default_branch, integration_branch FROM projects WHERE id IN ({placeholders})",
                        tuple(self.daemons.keys()),
                    ):
                        repos.append(
                            {
                                "id": row["id"],
                                "slug": row["slug"],
                                "repo_path": row["repo_path"],
                                "default_branch": row["default_branch"],
                                "integration_branch": row["integration_branch"],
                            }
                        )
            report = run_gc(
                release_targets=release_targets,
                repos=repos,
                ledger_path=self.ledger.path,
                keep=keep if isinstance(keep, int) and keep >= 1 else 3,
                dry_run=self.settings.get("gc_apply", True) is not True,
                release_dry_run=self.settings.get("gc_apply") is not True,
                all_projects=False,
                **worktree_options,
            )
            write_record(self.state / "gc-report.json", report)
        except (OSError, ValueError, sqlite3.Error, SubprocessError):
            logging.getLogger(__name__).debug("periodic gc skipped", exc_info=True)
        finally:
            self._last_gc_monotonic = now


def run_daemon(
    ledger: Ledger,
    project_id: str,
    settings: dict,
    state: Path,
    *,
    interval: float = 900,
    once: bool = False,
    all_projects: bool = False,
    owner: str | None = None,
) -> dict:
    if not 0 < interval < float("inf"):
        raise ValueError("fallback interval must be positive and finite")
    state = private(state)
    fd = os.open(state / "daemon.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        daemon = MultiProjectDaemon(
            ledger,
            state,
            settings,
            project_id,
            all_projects=all_projects,
            owner=owner,
        )
        if once:
            daemon.tick()
            return {"reconciled": daemon.recovered}
        daemon.refresh()
        return _loop(
            daemon,
            ledger,
            None if all_projects else project_id,
            settings,
            state,
            interval,
            daemon.recovered,
        )
    finally:
        os.close(fd)


def _loop(daemon, ledger, project_id, settings, state, interval, recovered):
    fifo = state / "wake"
    try:
        os.mkfifo(fifo, 0o600)
    except FileExistsError:
        if not stat.S_ISFIFO(fifo.lstat().st_mode):
            raise PermissionError("wake path must be a local FIFO") from None
    wake_fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
    address = endpoint(state)
    try:
        private(address.parent)
        address.unlink(missing_ok=True)
        with (
            selectors.DefaultSelector() as selector,
            socket.socket(socket.AF_UNIX) as listener,
            SecretStore(state / "vault") as store,
        ):
            _reap_refs(ledger, store, restarting=True)
            listener.bind(str(address))
            address.chmod(0o600)
            listener.listen()
            selector.register(wake_fd, selectors.EVENT_READ, "wake")
            selector.register(listener, selectors.EVENT_READ, "secure-input")
            tick = True
            while True:
                if tick:
                    if daemon.tick():
                        wake(state)
                    _reap_refs(ledger, store)
                events = selector.select(interval)
                tick = not events
                for key, _ in events:
                    if key.data == "wake":
                        os.read(wake_fd, 65536)
                        tick = True
                    else:
                        _receive(listener, ledger, project_id, settings, store)
                        _reap_refs(ledger, store)
    except KeyboardInterrupt:
        return {"reconciled": recovered, "stopped": True}
    finally:
        os.close(wake_fd)
        address.unlink(missing_ok=True)

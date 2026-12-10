"""Reconcile integrated workspace cards from an independent, trusted release host."""

import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
from http.client import HTTPException
from pathlib import Path

from ..daemon.local import wake, write_record
from ..db.ledger import _json, _timestamp
from ..merge.worktree import _git
from ..planner.target_availability import (
    availability,
    record_availability,
    validate_target,
)
from ..workspace_runs.retry import EVIDENCE_POLL, retry_at, transient_error
from .contracts import (
    DEFAULT_HEALTH,
    FULL_OID,
    PackagePending,
    ReleaseAssertion,
    ReleasePhase,
    ReleaseReadback,
    ReleaseVersion,
    RollbackRequest,
)
from .drain import active_drain, release_drain
from .hosts import release_host

_LOG = logging.getLogger(__name__)


def _host_call(plan, phase: ReleasePhase, context, directory, *, timeout=12):
    return release_host(plan).call(plan, phase, context, directory, timeout=timeout)


def _host_plan(plan):
    validate_target(plan["target"])
    readback_timeout = plan.get("readback_timeout_seconds", 45)
    if type(readback_timeout) is not int or not 45 <= readback_timeout <= 120:
        raise ValueError("workspace readback timeout must be an integer from 45 to 120 seconds")
    if not isinstance(plan["project"], str) or not plan["project"]:
        raise ValueError("release plan requires a project ID")
    release_host(plan).validate(plan)
    for entry in plan["assertions"].values():
        cases = entry["scenarios"]
        if (type(entry["spec_version"]) is not int or not isinstance(cases, list) or not cases
                or not all(isinstance(case, str) and case for case in cases) or len(set(cases)) != len(cases)):
            raise ValueError("release plan requires the current spec and its exact original assertions")
        if "backfill_integration" in entry and not FULL_OID.fullmatch(entry["backfill_integration"]):
            raise ValueError("backfill requires an exact integrated Git commit")
        paths = entry.get("evidence_paths", {})
        if (not isinstance(paths, dict) or paths.keys() - set(cases) or not all(
            isinstance(path, str) and "\0" not in path and Path(path).is_absolute()
            for path in paths.values()
        )):
            raise ValueError("evidence paths must be absolute and bound to original scenarios")
    return plan


def _status(ledger, db, task, current, status, path, **details):
    identifier = "workspace-release:" + current["merge_evidence"]
    previous = db.execute("SELECT summary FROM evidences WHERE id=?", (identifier,)).fetchone()
    previous = json.loads(previous[0]) if previous else {}
    if (status in {"awaiting_assertions", "readback_unverified", "readback_retry", "readback_error"}
            and previous.get("status") == status and all(previous.get(k) == v for k, v in details.items())):
        return
    event = {"status": status, "at": _timestamp(ledger._clock()), "evidence": str(path), **details}
    history = previous.get("history", [])
    repeated_wait = status == "readback_unverified" and any(
        item["status"] == status and item.get("published_commit") == details.get("published_commit")
        for item in history
    )
    if previous.get("status") != status and not repeated_wait:
        history = [*history, event]
    db.execute("""INSERT INTO evidences
        (id,task_id,spec_version,kind,commit_sha,passed,summary,artifact_path)
        VALUES(?,?,?,'workspace_release',?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET passed=excluded.passed,
            summary=excluded.summary,artifact_path=excluded.artifact_path""",
        (identifier, task["id"], task["spec_version"],
         current["integration"], status == "available",
         _json({**event, "history": history}),
         str(path)),
    )


def _members(ledger, plan):
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        project = db.execute("SELECT * FROM projects WHERE id=?", (plan["project"],)).fetchone()
        if not project:
            raise ValueError("unknown release project")
        rows = db.execute("""SELECT * FROM tasks WHERE project_id=? AND state='Done'
            AND source_type IS NOT 'linear_history' AND source_type IS NOT 'graph_analysis'
            AND json_type(policy_override_json,'$.workspace_run')='object'
            AND (json_extract(policy_override_json,'$.availability_target.environment')=?
                 OR json_extract(policy_override_json,'$.availability_target') IS NULL)
            ORDER BY completed_at DESC,rowid DESC""", (project["id"], plan["target"]["environment"]))
        members = []
        for task in rows:
            policy = json.loads(task["policy_override_json"])
            entry = plan["assertions"].get(task["id"])
            target = policy.get("availability_target")
            backfill = target is None and entry and entry.get("backfill_integration")
            if target != plan["target"] and not backfill:
                continue
            current = availability(db, task, {"availability_target": plan["target"]})
            if current["status"] != "waiting_for_availability" or (backfill and backfill != current["integration"]):
                continue
            if entry is not None:
                entry = entry if entry["spec_version"] == task["spec_version"] else {}
            elif (plan.get("default_assertions") and not current["legacy_merge"]
                  and db.execute("""SELECT 1 FROM evidences m JOIN evidences v
                      ON v.id=json_extract(m.summary,'$.review_evidence_id')
                      WHERE m.id=? AND v.kind='independent_review' AND v.passed=1""",
                                 (current["merge_evidence"],)).fetchone()):
                entry = {"scenarios": plan["default_assertions"], "project_default": True}
            members.append((task, current, entry or {}))
        return project, members


def _ancestor(repo, before, after):
    return _git(repo, "merge-base", "--is-ancestor", before, after, check=False).returncode == 0


def _health(plan, ctx, directory):
    state: ReleaseVersion = _host_call(plan, "health", ctx, directory)
    if state.get("target") != plan["target"] or not FULL_OID.fullmatch(state.get("commit") or ""):
        raise ValueError("live endpoint did not return its exact release identity")
    return state["commit"]


def _idle(ledger, plan, ctx, directory):
    with closing(ledger._connect()) as db:
        busy = db.execute("""SELECT 1 FROM tasks WHERE
            json_extract(policy_override_json,'$.workspace_run.status') IN ('starting','running','waiting','stopping','checking')
            LIMIT 1""").fetchone()
    # The host also probes sessions outside the ledger.
    return not busy and _host_call(plan, "quiescent", ctx, directory).get("idle") is True


def _stage(ledger, members, journal, status, **details):
    with ledger._write() as db:
        for task, current, _ in members:
            _status(ledger, db, task, current, status, journal, **details)


def _store_readback(ledger, members, plan, path, observed, passed_by_task, stamp, deferred=None):
    available = False
    with ledger._write() as db:
        for task, expected, entry in members:
            current = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if not current or current["spec_version"] != task["spec_version"]:
                continue
            policy = json.loads(current["policy_override_json"])
            target = plan["target"]
            if policy.get("availability_target", target) != target:
                continue
            bound = availability(db, current, {"availability_target": target})
            if bound["status"] != "waiting_for_availability" or bound["merge_evidence"] != expected["merge_evidence"]:
                continue
            result = passed_by_task.get(task["id"])
            if result != "passed":
                _status(ledger, db, current, bound, result or "awaiting_assertions", path,
                        published_commit=observed, **(deferred or {}).get(task["id"], {}))
                continue
            if "availability_target" not in policy:
                if entry.get("backfill_integration") != bound["integration"]:
                    continue
                # Bind the narrowly authorized legacy merge in the same transaction as its receipt.
                policy["availability_target"] = target
            if not policy.get("workspace_release_managed"):
                policy["workspace_release_managed"] = True
                db.execute("UPDATE tasks SET policy_override_json=?,version=version+1 WHERE id=?",
                           (_json(policy), current["id"]))
                current = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            record_availability(ledger, db, current, target=target, spec_version=current["spec_version"],
                                commit=bound["integration"], release_commit=observed,
                                available_at=stamp, evidence=str(path))
            _status(ledger, db, current, bound, "available", path, published_commit=observed)
            db.execute("""INSERT INTO activity_events
                (task_id,spec_version,source,source_id,kind,occurred_at,priority)
                VALUES(?,?,'workspace_release',?,'completed',?,?)""",
                (current["id"], current["spec_version"], bound["merge_evidence"], stamp, current["priority"]))
            available = True
    if available:
        wake(ledger.path.parent)


def _readback(plan, ctx, directory) -> ReleaseReadback:
    report = _host_call(plan, "readback", ctx, directory,
                        timeout=plan.get("readback_timeout_seconds", 45))
    if report.get("commit") != ctx["observed_commit"] or report.get("target") != plan["target"]:
        raise ValueError("assertion results are for a different live release or target")
    cases = report.get("tasks", {})
    if not isinstance(cases, dict):
        raise ValueError("expected per-card target evidence")
    return report


def _evidence_version(path):
    try:
        info = Path(path).stat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _readback_progress(ledger, plan, ctx, directory):
    """Read due assertions and persist one record per task/spec/commit/scenario.

    A host file event can invoke the publisher as soon as a registered evidence
    path changes. Stat changes only wake the original assertion; they are not proof.
    """
    now = ledger._clock()
    stamp = _timestamp(now)
    live = ctx["observed_commit"]
    progress = directory / "readback-progress"
    progress.mkdir(mode=0o700, exist_ok=True)
    records, due = {}, []
    for card in ctx["cards"]:
        task = card["id"]
        pending = []
        for case in card["scenarios"]:
            binding = [task, card["spec_version"], card["candidate"], card["integration"], live, case]
            path = progress / (hashlib.sha256(_json(binding).encode()).hexdigest() + ".json")
            prior = json.loads(path.read_text()) if path.exists() else {}
            command = plan["commands"]["readback"] if not card.get("project_default") else [DEFAULT_HEALTH]
            registered = plan["assertions"].get(task, {}).get("evidence_paths", {}).get(case)
            revision = hashlib.sha256(_json([command, registered]).encode()).hexdigest()
            watched = set(prior.get("inputs", {})) if prior.get("revision") == revision else set()
            if registered:
                watched.add(registered)
            versions = {source: _evidence_version(source) for source in watched}
            entry = (binding, path, prior, revision, versions)
            records[task, case] = entry
            if (prior.get("revision") != revision or
                    (prior["status"] not in {"passed", "failed"} and
                     (prior.get("inputs") != versions or prior["next_at"] <= stamp))):
                pending.append(case)
        if pending:
            due.append({**card, "scenarios": pending})

    explicit = [card for card in due if not card.get("project_default")]
    raw, problem = {}, None
    if explicit:
        try:
            raw = _readback(plan, {**ctx, "cards": explicit}, directory).get("tasks", {})
        except (OSError, HTTPException, ValueError, subprocess.SubprocessError) as error:
            status = "retry" if transient_error(error) else "error"
            problem = {"status": status, "evidence": type(error).__name__}

    if _health(plan, ctx, directory) != live:
        raise ValueError("target changed while collecting its user assertions")
    checked_at = ledger._clock()
    for card in due:
        task = card["id"]
        proofs = raw.get(task)
        for case in card["scenarios"]:
            binding, path, prior, revision, versions = records[task, case]
            proof = problem or (proofs.get(case) if isinstance(proofs, dict) else None)
            if card.get("project_default"):
                proof = {"status": "passed", "evidence":
                         release_host(plan).default_health_evidence({"commit": live, "target": plan["target"]})}
            if not isinstance(proof, dict):
                proof = {}
            evidence = proof.get("evidence")
            evidence = evidence if isinstance(evidence, str) and evidence.strip() else ""
            status = proof.get("status") if evidence else None
            if status not in ("passed", "failed", "retry", "error"):
                status = "unverified"
            if status == "unverified" and evidence.startswith((
                "TimeoutError(", "TimeoutExpired(", "URLError(TimeoutError(", "ConnectionResetError(",
            )):
                status = "retry"
            if status == "unverified":
                # Existing host adapters also return the receipt path as evidence.
                source = proof.get("evidence_path", evidence)
                if isinstance(source, str) and len(source) < 4096 and "\0" not in source and Path(source).is_absolute():
                    versions.setdefault(source, None)
            failures = (prior.get("failures", 0) if prior.get("revision") == revision else 0) + 1
            record = {"binding": binding, "revision": revision, "inputs": versions, "status": status,
                      "evidence": evidence or "等待正式入口的原始场景回执",
                      "first_seen_at": prior.get("first_seen_at", stamp)}
            for field in ("waiting", "transient"):
                if field in prior:
                    record[field] = prior[field]
            if status == "retry":
                record.update(failures=failures, next_at=retry_at(checked_at, failures))
                record["transient"] = {"reason": evidence, "at": _timestamp(checked_at), "failures": failures}
            elif status in ("unverified", "error"):
                record["next_at"] = _timestamp(checked_at + EVIDENCE_POLL)
                if status == "unverified" and "waiting" not in record:
                    record["waiting"] = {"reason": record["evidence"], "at": stamp}
            write_record(path, record)
            records[task, case] = (binding, path, record, revision, versions)

    report = {"target": plan["target"], "commit": live, "tasks": {}}
    outcomes, deferred = {}, {}
    for card in ctx["cards"]:
        task = card["id"]
        proofs, waiting = {}, {}
        for case in card["scenarios"]:
            _, path, record, _, _ = records[task, case]
            status = record["status"]
            proofs[case] = {"status": status, "evidence": record["evidence"]}
            if status not in {"passed", "failed"}:
                waiting[case] = {"status": status, "reason": record["evidence"], "record": str(path)}
        statuses = {proof["status"] for proof in proofs.values()}
        outcomes[task] = ("assertion_failed" if "failed" in statuses else
                          "readback_error" if "error" in statuses else
                          "readback_retry" if "retry" in statuses else
                          "readback_unverified" if waiting else "passed")
        if waiting:
            deferred[task] = {"scenarios": waiting}
        report["tasks"][task] = proofs
    return report, outcomes, deferred


def _rollback(ledger, plan, ctx: RollbackRequest, directory, journal, members, error):
    _stage(ledger, members, journal, "rollback_pending", error=error)
    _host_call(plan, "rollback", ctx, directory, timeout=25)
    if _health(plan, ctx, directory) != ctx["previous_commit"]:
        raise ValueError("could not verify the recovered release")
    write_record(journal, {**ctx, "phase": "rolled_back", "error": error})
    _stage(ledger, members, journal, "rolled_back", error=error, observed_commit=ctx["previous_commit"])


@contextmanager
def _lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _reconcile(ledger, plan, plans, directory):
    project, pending = _members(ledger, plan)
    repo = Path(project["repo_path"])
    branch = f"refs/heads/{project['integration_branch']}"
    members = [m for m in pending if _ancestor(repo, m[1]["integration"], branch)]
    actionable = [m for m in members if m[2]]
    active_journal = directory / "switch.json"
    if active_journal.exists():
        with _lock(directory.parent / "host.lock") as acquired:
            if not acquired:
                return {"status": "waiting_for_switch"}
            journal = Path(json.loads(active_journal.read_text())["journal"])
            saved = json.loads(journal.read_text())
            if saved["phase"] == "switching":
                _rollback(ledger, plan, saved, directory, journal, members, "interrupted_switch")
            active_journal.unlink()
            return {"status": "recovered"}
    if not actionable:
        if members:
            _stage(ledger, members, directory, "awaiting_assertions")
        return {"status": "awaiting_assertions" if members else "idle", "cards": len(members)}

    # The newest eligible integrated commit contains the other cards in this batch.
    commit = actionable[0][1]["integration"]
    for _, current, _ in actionable[1:]:
        if _ancestor(repo, commit, current["integration"]):
            commit = current["integration"]
    members = [m for m in members if _ancestor(repo, m[1]["integration"], commit)]
    cards: list[ReleaseAssertion] = [
        {"id": task["id"], "spec_version": task["spec_version"],
         "candidate": current["candidate"], "integration": current["integration"],
         "scenarios": entry["scenarios"],
         **({"project_default": True} if entry.get("project_default") else {}),
         **{k: json.loads(task["policy_override_json"])["workspace_run"].get(k)
            for k in ("thread", "run")}}
        for task, current, entry in members if entry
    ]
    ctx = {"project": plan["project"], "target": plan["target"], "repo": str(repo), "commit": commit,
           "ledger": str(ledger.path), "state": str(ledger.path.parent), "cards": cards}
    attempt = hashlib.sha256(_json([plan, commit, ctx["cards"]]).encode()).hexdigest()
    journal = directory / (attempt + ".json")
    prior = json.loads(journal.read_text()) if journal.exists() else {}
    if prior.get("phase") in ("prepare_failed", "rolled_back", "assertion_failed"):
        return {"status": prior["phase"], "evidence": str(journal)}
    live = _health(plan, ctx, directory)
    already_live = _ancestor(repo, commit, live) and _ancestor(repo, live, branch)
    if not already_live and not _ancestor(repo, live, commit):
        raise ValueError("integrated release would rewind or diverge from the live target")
    if already_live and prior.get("phase") == "published" and prior.get("observed_commit") == live:
        artifact = Path(prior["evidence"])
        proof = json.loads(artifact.read_text())
        outcomes = proof.get("outcomes", {})
        if (outcomes.keys() == {card["id"] for card in ctx["cards"]}
                and all(value == "passed" for value in outcomes.values())):
            _store_readback(ledger, members, plan, artifact, live, outcomes, proof["available_at"])
            return {"status": "readback", "commit": live, "reused": True, "evidence": str(artifact)}
    ctx.update(started_at=prior.get("started_at") or _timestamp(ledger._clock()), previous_commit=live,
               evidence_dir=str(directory), attempt=attempt)
    with ExitStack() as locks:
        if not already_live:
            prepared = (prior.get("prepared") if prior.get("previous_commit") == live else None)
            if prepared is None:
                try:
                    write_record(journal, {**ctx, "phase": "preparing"})
                    _stage(ledger, members, journal, "preparing", release_commit=commit)
                    prepared = _host_call(plan, "prepare", ctx, directory, timeout=900)
                    if prepared.get("commit") != commit:
                        raise ValueError("prepared artifact does not match the integrated commit")
                except PackagePending:
                    return {"status": "preparing", "commit": commit, "evidence": str(journal)}
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    write_record(journal, {**ctx, "phase": "prepare_failed", "error": type(error).__name__})
                    _stage(ledger, members, journal, "prepare_failed", release_commit=commit, error=type(error).__name__)
                    return {"status": "prepare_failed", "evidence": str(journal)}
            ctx["prepared"] = prepared
            write_record(journal, {**ctx, "phase": "prepared"})
            acquired = locks.enter_context(_lock(directory.parent / "host.lock"))
            if not acquired or any(directory.parent.glob("*/switch.json")):
                return {"status": "waiting_for_switch", "evidence": str(journal)}
            if _health(plan, ctx, directory) != live or not _ancestor(repo, commit, branch):
                raise ValueError("release baseline or integration moved after preparation")
        return _publish(ledger, plan, plans, ctx, directory, journal, members, active_journal, already_live)


def _publish(ledger, plan, plans, ctx, directory, journal, members, active_journal, already_live):
    live, commit, attempt = ctx["previous_commit"], ctx["commit"], ctx["attempt"]
    drained = False
    switched = False
    try:
        if not already_live:
            existing = active_drain(ledger, ledger._clock())
            if existing and existing["target_commit"] != commit:
                return {"status": "waiting_for_release_window", "evidence": str(journal)}
            drain = release_drain(ledger, "drain", commit=commit, seconds=180)
            drained = True
            if drain["starting_count"] or not _idle(ledger, plan, ctx, directory):
                _stage(ledger, members, journal, "waiting_for_sessions", release_commit=commit)
                # Hold the bounded window across host ticks so new queued sessions cannot starve release.
                drained = False
                return {"status": "waiting_for_sessions", "evidence": str(journal)}
            compatibility = release_host(plan).compatibility(ledger, plan, plans, ctx, directory, _health)
            if compatibility:
                ctx["protocol_compatibility"] = compatibility
                if compatibility["status"] == "incompatible":
                    status = "protocol_incompatible"
                    error = compatibility["error"]
                    write_record(journal, {**ctx, "phase": status, "error": error})
                    _stage(ledger, members, journal, status, release_commit=commit, error=error,
                           protocol_compatibility=compatibility)
                    return {"status": status, "error": error, "evidence": str(journal)}
            readback_timeout = plan.get("readback_timeout_seconds", 45)
            window_seconds = max(90, readback_timeout + 55) if readback_timeout > 45 else 90
            if datetime.fromisoformat(drain["expires_at"]) - ledger._clock() < timedelta(seconds=window_seconds):
                _stage(ledger, members, journal, "waiting_for_sessions", release_commit=commit)
                drained = False
                return {"status": "waiting_for_release_window", "evidence": str(journal)}
            if warning := ctx.get("protocol_compatibility", {}).get("warning"):
                _LOG.warning("%s; proceeding with release %s", warning, commit)
            write_record(journal, {**ctx, "phase": "switching"})
            write_record(active_journal, {"journal": str(journal)})
            _stage(ledger, members, journal, "publishing", release_commit=commit)
            switched = True
            _host_call(plan, "activate", ctx, directory, timeout=25)
            live = _health(plan, ctx, directory)
            if live != commit:
                raise ValueError("activation did not serve the integrated version")
        ctx["observed_commit"] = live
        report, outcomes, deferred = _readback_progress(ledger, plan, ctx, directory)
        if switched and "assertion_failed" in outcomes.values():
            rejected = journal.with_suffix(".readback.json")
            write_record(rejected, {**ctx, "report": report, "outcomes": outcomes})
            ctx["readback_evidence"] = str(rejected)
            _rollback(ledger, plan, ctx, directory, journal, members, "user_assertion_failed")
            active_journal.unlink()
            return {"status": "rolled_back", "evidence": str(rejected)}
        stamp = _timestamp(ledger._clock())
        artifact = journal
        terminal = {task: status for task, status in outcomes.items() if task not in deferred}
        if terminal:
            proofs = {task: report["tasks"][task] for task in terminal}
            identity = hashlib.sha256(_json([live, terminal, proofs]).encode()).hexdigest()
            artifact = directory / f"{attempt}.{identity}.json"
            if artifact.exists():
                stamp = json.loads(artifact.read_text())["available_at"]
            else:
                write_record(artifact, {**ctx, "report": {**report, "tasks": proofs},
                                        "outcomes": terminal, "available_at": stamp})
        # A healthy switch is durable even if its business evidence is still pending.
        if artifact != journal or switched or not journal.exists():
            write_record(journal, {**ctx, "phase": "published", "evidence": str(artifact)})
        if switched:
            active_journal.unlink()
        switched = False
        _store_readback(ledger, members, plan, artifact, live, outcomes, stamp, deferred)
        return {"status": "readback", "commit": live, "outcomes": outcomes, "evidence": str(artifact)}
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if not switched:
            raise
        _rollback(ledger, plan, ctx, directory, journal, members, type(error).__name__)
        active_journal.unlink()
        return {"status": "rolled_back", "evidence": str(journal)}
    finally:
        if drained:
            release_drain(ledger, "undrain", commit=commit)


def publish_workspace(ledger, settings):
    """Run one host cycle. The process must be independent of the services it switches."""
    plans = [_host_plan(value) for value in settings["workspace_releases"]]
    root = ledger.path.parent / "workspace-releases"
    root.mkdir(mode=0o700, exist_ok=True)
    identities = [_json([plan["project"], plan["target"]]) for plan in plans]
    if len(identities) != len(set(identities)):
        raise ValueError("register only one release plan per project and target")
    if not plans:
        return {"status": "reconciled", "targets": []}

    def reconcile(plan, identity):
        directory = root / hashlib.sha256(identity.encode()).hexdigest()
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            with _lock(directory / "target.lock") as acquired:
                result = _reconcile(ledger, plan, plans, directory) if acquired else {"status": "busy"}
        except (OSError, ValueError, sqlite3.OperationalError, subprocess.SubprocessError) as error:
            result = {"status": "host_attention", "error": type(error).__name__}
        return {"project": plan["project"], "target": plan["target"], **result}

    with ThreadPoolExecutor(max_workers=len(plans)) as workers:
        results = list(workers.map(reconcile, plans, identities))
    return {"status": "reconciled", "targets": results}

"""Edit task card fields using the ledger's existing version and transaction."""

import json
import re
from contextlib import closing
from datetime import date
from pathlib import Path
from queue import SimpleQueue
from sqlite3 import OperationalError
from threading import Lock, Thread
from uuid import uuid4

from ..daemon.api import scan_input
from ..daemon.local import config as runner_config
from ..db.ledger import ApprovalDenied, VersionConflict, _json, _timestamp
from ..human_brief import (
    generate_ai_brief,
    stored_brief,
    valid_stored_brief,
    validate_brief,
)
from ..merge.worktree import _git
from ..models import TaskState
from ..planner.target_availability import declared_target
from ..planner.write_scope import write_paths
from ..review_policy._scope import out_of_scope
from ..routing.task_type import classify
from ..sandbox.scanner import PlaintextSecretError
from .graph import _group
from .task_state import editable_states, is_completed_linear_import
from .viewmodels import _display_correction, business_text, editable_content, public_key


def _manual_state(db, row, target, evidence, approver, now):
    policy = json.loads(row["policy_override_json"])
    job = policy.pop("workspace_run", None)
    if job:
        policy.setdefault("execution_history", []).append(job)
    for key in ("execution_blocker", "recovery_analysis", "review_resume", "retry_context",
                "retry_candidate", "start_request"):
        policy.pop(key, None)
    if hold := policy.pop("automation_hold", None):
        policy.setdefault("automation_hold_history", []).append(hold)
    record = {"kind": "manual_requeue", "task_id": row["id"], "spec_version": row["spec_version"],
              "operator": approver, "before": row["state"], "after": target, "recorded_at": now}
    if target == TaskState.DONE:
        target_binding = declared_target(row)
        expected = {"note_id", "candidate", "release_commit"} if target_binding else {"note_id"}
        if (not isinstance(evidence, dict) or evidence.keys() != expected
                or not isinstance(evidence["note_id"], str)):
            raise ValueError("人工结单需要原卡的验收备注，有发布目标时还需候选和发布版本")
        note = db.execute(
            "SELECT content FROM task_notes WHERE id=? AND task_id=? AND kind='note' AND author_type='human'",
            (evidence["note_id"], row["id"]),
        ).fetchone()
        if not note:
            raise ValueError("验收备注必须属于当前任务")
        if target_binding:
            candidate, release = evidence["candidate"], evidence["release_commit"]
            candidates = {entry.get("head") for entry in policy.get("execution_history", ())}
            candidates.update(r[0] for r in db.execute(
                "SELECT head_commit FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0",
                (row["id"], row["spec_version"]),
            ))
            if (not all(isinstance(sha, str) and re.fullmatch("[a-f0-9]{40}", sha)
                        for sha in (candidate, release)) or candidate not in candidates):
                raise ValueError("人工核验必须关联原卡曾交付的候选和完整的发布版本")
            project = db.execute("SELECT repo_path,integration_branch FROM projects WHERE id=?",
                                 (row["project_id"],)).fetchone()
            repo = Path(project["repo_path"])
            for before, after in ((candidate, release), (release, f"refs/heads/{project['integration_branch']}")):
                if _git(repo, "merge-base", "--is-ancestor", before, after, check=False, timeout=3).returncode:
                    raise ValueError("正式集成分支中的发布版本必须包含原候选")
        record.update(evidence, kind="manual_closeout", target=target_binding,
                      note=note["content"])
        policy["manual_closeout"] = record
    # A task revision changes the spec version. Closeout is an operator action on
    # the same spec, so retain that version and append to the existing audit log.
    db.execute("INSERT INTO audit_reports VALUES (?, ?, ?, ?, ?)",
               (uuid4().hex, row["project_id"], now[:10], _json(record), now))
    return {"policy_override_json": _json(policy),
            "completed_at": now if target == TaskState.DONE else None}


def _visible_task(db, key):
    db.create_function("web_public_key", 1, public_key, deterministic=True)
    row = db.execute(
        """SELECT * FROM tasks WHERE web_public_key(id)=?
        AND json_extract(policy_override_json, '$.inbox.tracking_only') IS NOT 1""",
        (key,),
    ).fetchone()
    if row is None:
        raise KeyError(key)
    return row


def refresh_human_brief(views, key, payload, approver):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if not isinstance(payload, dict) or payload.keys() - {"version", "human_brief"}:
        raise ValueError("invalid brief refresh request")
    if ("version" in payload and type(payload["version"]) is not int) or (
        "human_brief" in payload and "version" not in payload
    ):
        raise ValueError("expected current card version")
    _refresh_brief(views.ledger, key, payload, manual=True)
    detail = views.task_detail(key)
    return {"version": detail["version"], "human_brief": detail["human_brief"]}


def _refresh_brief(ledger, key, payload, *, manual):
    with closing(ledger._connect()) as db:
        row = _visible_task(db, key)
        if payload.get("version", row["version"]) != row["version"]:
            raise VersionConflict("card changed")
        existing = stored_brief(row["human_brief_json"])
        if manual and "human_brief" not in payload and valid_stored_brief(existing):
            return
        project = db.execute("SELECT policy_json FROM projects WHERE id=?", (row["project_id"],)).fetchone()
    if "human_brief" in payload:
        brief = validate_brief(payload["human_brief"])
    else:
        policy = json.loads(row["policy_override_json"])
        display = _display_correction(row, policy)
        step = policy.get("plan_step") or {}
        description = display.get("description", row["raw_request"] or row["description"])
        if row["description"] and row["description"] != description:
            description += "\n### 技术规格\n" + row["description"]
        brief = generate_ai_brief(
            ledger.path.parent / "native-runner.json", json.loads(project["policy_json"]),
            display.get("title", row["title"]),
            description + "\n### 验收要求\n" + row["acceptance_criteria_json"],
            state=row["state"], outcome=step.get("output", ""),
            scope=", ".join(json.loads(row["write_scope_json"])),
        )
    with ledger._write() as db:
        current = _visible_task(db, key)
        if any(current[field] != row[field] for field in
               ("version", "state", "spec_version", "human_brief_json",
                "title", "raw_request", "description")):
            raise VersionConflict("card changed")
        if existing != brief:
            db.execute(
                "UPDATE tasks SET human_brief_json=?, version=version+?, updated_at=? WHERE id=?",
                (_json(brief), int(manual), ledger._clock().isoformat(), row["id"]),
            )


_brief_jobs = SimpleQueue()
_brief_worker_lock = Lock()
_brief_worker = None


def _refresh_queued_briefs():
    while True:
        ledger, task_id, version = _brief_jobs.get()
        try:
            _refresh_brief(ledger, public_key(task_id), {"version": version}, manual=False)
        except (VersionConflict, KeyError, OSError, OperationalError, ValueError):
            # A later edit has its own job. A refresh must never undo that edit
            # or interfere with the original card write.
            continue


def schedule_human_briefs(ledger, tasks):
    if not tasks:
        return
    try:
        settings = runner_config(ledger.path.parent / "native-runner.json")
    except (OSError, ValueError):
        return
    if not any(settings.get(name) for name in ("builder", "builders", "lightweight")):
        return
    global _brief_worker
    with _brief_worker_lock:
        if _brief_worker is None:
            _brief_worker = Thread(
                target=_refresh_queued_briefs, name="autoloop-human-brief", daemon=True
            )
            _brief_worker.start()
    for task_id, version in dict.fromkeys(tasks):
        _brief_jobs.put((ledger, task_id, version))


def update_card(ledger, key, payload, approver):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if (
        not isinstance(payload, dict)
        or set(payload) != {"version", "changes"}
        or type(payload["version"]) is not int
    ):
        raise ValueError("expected version and changes")
    changes = payload["changes"]
    if (
        not isinstance(changes, dict)
        or not changes
        or changes.keys() - {"title", "description", "priority", "due_date", "state", "write_scope",
                             "manual_closeout", "group"}
    ):
        raise ValueError("invalid editable fields")
    scan_input(changes)
    with ledger._write() as db:
        row = _visible_task(db, key)
        if row["version"] != payload["version"]:
            raise VersionConflict("card changed")
        content = {}
        if {"title", "description"} & changes.keys() and not editable_content(row):
            raise ApprovalDenied("execution contract cannot be edited here")
        if "title" in changes:
            title = changes["title"]
            if (
                not isinstance(title, str)
                or len(title) > 600
                or not business_text(title, "")
            ):
                raise ValueError("invalid title")
            content["title"] = title.strip()
        if "description" in changes:
            description = changes["description"]
            if not isinstance(description, str) or len(description) > 12000:
                raise ValueError("invalid description")
            try:
                scan_input(row["raw_request"])
            except PlaintextSecretError as exc:
                raise ApprovalDenied("masked text cannot replace source text") from exc
            content["description"] = description
        values = {}
        policy = json.loads(row["policy_override_json"])
        if content and is_completed_linear_import(row):
            policy.setdefault("display_correction", {}).update(content)
            values["policy_override_json"] = _json(policy)
        else:
            if "title" in content:
                values["title"] = content["title"]
            if "description" in content:
                values["raw_request"] = content["description"]
                if row["description"] == row["raw_request"]:
                    values["description"] = content["description"]
            if content and row["task_type"] is not None:
                policy["task_type"] = classify(
                    values.get("title", row["title"]),
                    values.get("raw_request", row["raw_request"]) or values.get("description", row["description"]),
                    policy,
                )
                values["policy_override_json"] = _json(policy)
        if "write_scope" in changes:
            job = policy.get("workspace_run", {})
            retaining = (job.get("status") == "review" and job.get("failure_kind") == "write_scope"
                         and job.get("head"))
            queued = job.get("status") == "queued" and not job.get("conflict_resolution")
            editable = editable_content(row) and row["state"] != "Done"
            if row["archetype"] or policy.get("plan_digest") or not (retaining or queued or editable):
                raise ApprovalDenied("当前任务的修改范围须通过原计划调整")
            scope = write_paths(changes["write_scope"])
            if out_of_scope(policy.get("builder_sources", ()), scope):
                raise ValueError("修改范围必须覆盖导入清单")
            values["write_scope_json"] = _json(scope)
            if retaining:
                actual = job.get("scope_changed_paths", job.get("scope_outside", ()))
                job["scope_confirmed"] = bool(scope and not out_of_scope(actual, scope))
                values["policy_override_json"] = _json(policy)
        if "group" in changes:
            policy["group"] = _group(changes["group"])
            values["policy_override_json"] = _json(policy)
        if "priority" in changes:
            priority = changes["priority"]
            if type(priority) is not int or priority not in range(1, 5):
                raise ValueError("invalid priority")
            values["priority"] = priority
        if "due_date" in changes:
            due = changes["due_date"]
            if due is not None and (
                not isinstance(due, str) or date.fromisoformat(due).isoformat() != due
            ):
                raise ValueError("invalid due date")
            values["due_at"] = due
        stamp = _timestamp(ledger._clock())
        if "manual_closeout" in changes and (
            row["state"] not in (TaskState.BLOCKED, TaskState.WAITING_HUMAN) or changes.get("state") != TaskState.DONE
            or changes.keys() != {"state", "manual_closeout"}
        ):
            raise ValueError("人工结单必须单独提交")
        if "state" in changes:
            target = changes["state"]
            if not isinstance(target, str) or target not in editable_states(
                db, row, with_closeout="manual_closeout" in changes
            ):
                raise ValueError("invalid task state transition")
            values["state"] = TaskState(target).value
            if row["state"] in (TaskState.BLOCKED, TaskState.WAITING_HUMAN) and target != row["state"]:
                if changes.keys() - {"state", "manual_closeout"}:
                    raise ValueError("解阻必须单独提交")
                values.update(_manual_state(db, row, target, changes.get("manual_closeout"), approver, stamp))
        assignments = ", ".join(column + "=?" for column in values)
        db.execute(
            f"UPDATE tasks SET {assignments}, version=version+1, updated_at=? WHERE id=?",
            (*values.values(), stamp, row["id"]),
        )
        version = row["version"] + 1
    if changes.keys() & {"title", "description", "write_scope"}:
        schedule_human_briefs(ledger, ((row["id"], version),))
    return {"version": version}


def archive_card(views, slug, task_key, payload, approver):
    from .graph import project_tasks, resolve_task
    from .starts import StartUnavailable

    if not approver:
        raise ApprovalDenied("read-only workbench")
    if (not isinstance(payload, dict) or payload.keys() - {"reason", "version"}
            or not isinstance(payload.get("reason"), str) or not payload["reason"].strip()
            or len(payload["reason"]) > 500
            or ("version" in payload and type(payload["version"]) is not int)):
        raise ValueError("归档需要提供原因，可附当前任务版本")
    reason = payload["reason"].strip()
    scan_input(reason)
    ledger = views.ledger
    with ledger._write() as db:
        project = views._project_row(db, slug)
        row = db.execute("SELECT * FROM tasks WHERE project_id=? AND id=? "
                         "AND source_type='graph_analysis'",
                         (project["id"], task_key)).fetchone()
        if row is None:
            row = resolve_task(project_tasks(db, project["id"]), task_key)
        if row["state"] == TaskState.CANCELLED:
            if row["archive"] is None:
                raise KeyError(task_key)
            return {"state": row["state"], "version": row["version"], "archive": json.loads(row["archive"])}
        policy = json.loads(row["policy_override_json"])
        if payload.get("version", row["version"]) != row["version"]:
            raise VersionConflict("card changed")
        job = policy.get("workspace_run")
        if (row["state"] not in {TaskState.INBOX, TaskState.BACKLOG, TaskState.TODO, TaskState.READY,
                                TaskState.IN_REVIEW, TaskState.BLOCKED, TaskState.WAITING_HUMAN,
                                TaskState.DONE}
                or (job and job["status"] in ("starting", "running", "waiting", "stopping", "checking"))
                or db.execute("""
                    SELECT 1 FROM runs WHERE task_id=? AND is_drill=0
                    AND dispatch_state IN ('intent_written','spawned','running','frozen_unreconciled')
                """, (row["id"],)).fetchone()):
            raise StartUnavailable("仅可归档当前没有运行的任务")
        now = _timestamp(ledger._clock())
        record = {"kind": "task_archived", "task_id": row["id"], "spec_version": row["spec_version"],
                  "reason": reason, "operator": approver, "before": row["state"], "recorded_at": now}
        policy["archive"] = record
        if job:
            policy.setdefault("execution_history", []).append(policy.pop("workspace_run"))
        if start := policy.pop("start_request", None):
            policy["archived_start_request"] = start
        db.execute("UPDATE decision_gates SET status='expired' WHERE task_id=? "
                   "AND status IN ('open','approved','awaiting_execution')", (row["id"],))
        db.execute("INSERT INTO audit_reports VALUES(?,?,?,?,?)",
                   (uuid4().hex, row["project_id"], now[:10], _json(record), now))
        db.execute("UPDATE tasks SET state='Cancelled',policy_override_json=?,version=version+1,updated_at=? WHERE id=?",
                   (_json(policy), now, row["id"]))
        return {"state": TaskState.CANCELLED, "version": row["version"] + 1, "archive": record}

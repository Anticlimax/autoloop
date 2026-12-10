"""Match local availability receipts to the exact integration of a task spec."""

import json
import re
from datetime import datetime
from pathlib import Path

from ..db.ledger import _json, _timestamp
from ..merge.worktree import _git

PENDING_LABEL = "待发布或目标回读"
_COMMIT = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


def _text(value, limit):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and value.isprintable()
    )


def validate_target(target):
    if not (
        isinstance(target, dict)
        and target.keys() == {"environment", "entrypoint"}
        and _text(target["environment"], 100)
        and _text(target["entrypoint"], 1000)
    ):
        raise ValueError("availability_target requires environment and entrypoint")


def integration_binding(db, task_id, integrated_at):
    target = db.execute(
        "SELECT availability_target FROM tasks WHERE id=?",
        (task_id,),
    ).fetchone()[0]
    return (
        {"target": json.loads(target), "integrated_at": _timestamp(integrated_at)}
        if target
        else None
    )


def _same_target(left, right):
    # Targets have exactly these two fields. Compare values regardless of JSON key order.
    return f"""(json_extract({left},'$.environment'), json_extract({left},'$.entrypoint'))
             = (json_extract({right},'$.environment'), json_extract({right},'$.entrypoint'))"""


def _current_integration():
    # Both refinery versions write their merge event immediately before the
    # completion event in one transaction. A later Done transition cannot
    # inherit an earlier merge, even when it used the same task and spec.
    target = "upstream.availability_target"
    binding = "json_extract(m.summary,'$.availability')"
    return f"""
        SELECT upstream.id AS task_id, m.id, m.commit_sha, {binding} AS binding,
               COALESCE(json_extract(CASE WHEN json_valid(v.summary) THEN v.summary END,'$.builder_head'),
                        v.commit_sha) AS candidate, r.summary AS receipt
        FROM tasks upstream JOIN activity_events c ON c.task_id=upstream.id
        JOIN activity_events a ON a.sequence=c.sequence-1
          AND a.task_id=c.task_id AND a.spec_version=c.spec_version AND a.source='refinery' AND a.kind='merged'
        JOIN evidences m ON m.id=a.source_id AND m.task_id=c.task_id AND m.spec_version=c.spec_version
        JOIN evidences v ON v.id=json_extract(m.summary,'$.review_evidence_id')
          AND v.task_id=m.task_id AND v.spec_version=m.spec_version AND v.passed=1
          AND v.kind IN ('independent_review','verification_waiver')
          AND v.commit_sha=json_extract(m.summary,'$.head_commit')
        LEFT JOIN evidences r ON r.id='target-availability:' || m.id
          AND r.task_id=m.task_id AND r.spec_version=m.spec_version AND r.kind='target_availability' AND r.passed=1
        WHERE upstream.state='Done' AND m.spec_version=upstream.spec_version
          AND m.kind='refinery' AND m.passed=1
          AND json_extract(m.summary,'$.status')='promoted'
          AND m.commit_sha=json_extract(m.summary,'$.candidate_sha')
          AND c.occurred_at=upstream.completed_at AND c.sequence=(SELECT max(sequence) FROM activity_events
            WHERE task_id=m.task_id AND source='task' AND kind='completed')
          AND ({binding} IS NULL OR {_same_target("json_extract(m.summary,'$.availability.target')", target)})
          AND (r.summary IS NULL OR {_same_target("json_extract(r.summary,'$.target')", target)})
    """


def waiting_for_target(task):
    return f"""({task}.state='Done'
        AND {task}.availability_target IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM ({_current_integration()})
                        WHERE task_id={task}.id AND receipt IS NOT NULL))"""


def declared_target(task):
    value = task["availability_target"]
    return json.loads(value) if value is not None else None


def task_availability(db, task, policy):
    return _availability(db, task, declared_target(task), policy.get("manual_closeout"))


def availability(db, task, policy):
    # The release host can supply a prospective target when probing a legacy merge.
    return _availability(db, task, policy.get("availability_target"), policy.get("manual_closeout"))


def _availability(db, task, target, manual):
    if target is None:
        return None
    pending = {
        "target": target,
        "spec_version": task["spec_version"],
        "status": "waiting_for_integration",
    }
    if task["state"] != "Done" or not task["completed_at"]:
        return pending
    if manual and manual["spec_version"] == task["spec_version"] and manual["target"] == target:
        return {
            **pending,
            "status": "available",
            "source": "manual_closeout",
            "candidate": manual["candidate"],
            "observed_commit": manual["release_commit"],
            "available_at": manual["recorded_at"],
            "evidence": manual["note_id"],
        }
    row = db.execute(
        f"SELECT * FROM ({_current_integration()}) WHERE task_id=?",
        (task["id"],),
    ).fetchone()
    if row is None:
        return pending
    binding = json.loads(row["binding"]) if row["binding"] else None
    receipt = json.loads(row["receipt"]) if row["receipt"] else None
    release = db.execute("SELECT summary FROM evidences WHERE id=? AND kind='workspace_release'",
                         ("workspace-release:" + row["id"],)).fetchone()
    return {
        **pending,
        "status": "available" if receipt else "waiting_for_availability",
        "candidate": row["candidate"],
        "integration": row["commit_sha"],
        "merge_evidence": row["id"],
        "integrated_at": binding["integrated_at"]
        if binding
        else _timestamp(datetime.fromisoformat(task["completed_at"])),
        "legacy_merge": binding is None,
        **({"release": json.loads(release["summary"])} if release else {}),
        **(receipt or {}),
    }


def delivered_at(task, target):
    if target is not None:
        return (
            datetime.fromisoformat(target["available_at"])
            if target["status"] == "available"
            else None
        )
    return (
        datetime.fromisoformat(task["completed_at"])
        if task["state"] == "Done" and task["completed_at"]
        else None
    )


def record_availability(
    ledger, db, task, *, target, spec_version, commit, evidence, available_at, release_commit=None
):
    """Record the first verified readback through the local host CLI transaction."""
    validate_target(target)
    if type(spec_version) is not int or spec_version != task["spec_version"]:
        raise ValueError("receipt does not match the current task spec")
    if not _COMMIT.fullmatch(commit) or not _text(evidence, 2000):
        raise ValueError("receipt requires a full commit SHA and an evidence reference")
    stamp = _timestamp(datetime.fromisoformat(available_at))
    current = task_availability(db, task, json.loads(task["policy_override_json"]))
    if not current or current["target"] != target:
        raise ValueError("receipt does not match the declared target")
    if commit not in (current.get("candidate"), current.get("integration")):
        raise ValueError("receipt does not refer to the current integrated candidate")
    project = None
    if release_commit is not None or current["legacy_merge"]:
        project = db.execute(
            "SELECT repo_path,integration_branch FROM projects WHERE id=?", (task["project_id"],)
        ).fetchone()
        repo = Path(project["repo_path"])
    if release_commit is not None and (
        not _COMMIT.fullmatch(release_commit)
        or _git(repo, "merge-base", "--is-ancestor", current["integration"], release_commit, check=False).returncode
        or _git(repo, "merge-base", "--is-ancestor", release_commit,
                f"refs/heads/{project['integration_branch']}", check=False).returncode
    ):
        raise ValueError("read-back release does not contain the current integration")
    payload = {"available_at": stamp, "evidence": evidence, "observed_commit": release_commit or commit}
    if current["status"] == "available":
        if all(current[key] == value for key, value in payload.items()):
            return current
        raise ValueError("an availability receipt already exists for this integration")
    recorded_at = _timestamp(ledger._clock())
    if not current["integrated_at"] <= stamp <= recorded_at:
        raise ValueError(
            "availability time must fall between integration and recording"
        )
    if current["legacy_merge"]:
        applied = _git(
            repo,
            "rev-parse",
            "--verify",
            f"refs/autoloop/refinery/applied/{current['merge_evidence']}",
            check=False,
        )
        if (
            applied.returncode
            or applied.stdout.strip() != current["integration"]
            or _git(
                repo,
                "merge-base",
                "--is-ancestor",
                current["integration"],
                f"refs/heads/{project['integration_branch']}",
                check=False,
            ).returncode
        ):
            raise ValueError(
                "legacy integration could not be verified against the project's Git refs"
            )
    receipt = {**payload, "target": target, "recorded_at": recorded_at}
    db.execute(
        """
        INSERT INTO evidences(id,task_id,spec_version,kind,commit_sha,passed,artifact_path,summary)
        VALUES(?,?,?,'target_availability',?,1,?,?)
    """,
        (
            "target-availability:" + current["merge_evidence"],
            task["id"],
            spec_version,
            commit,
            evidence,
            _json(receipt),
        ),
    )
    return {**current, **receipt, "status": "available"}

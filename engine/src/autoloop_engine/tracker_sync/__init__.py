"""Project-scoped, one-time Linear snapshot and disposable ledger."""

import hashlib
import json
import re
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID

from ..bots.storage import BotStore
from ..models import ProjectBot, TaskState
from ..onboarding import PROJECT_ID, WORKSPACE_ID
from ..sandbox.scanner import SecretScanner

STATES = {
    "Backlog": ("backlog", TaskState.BACKLOG),
    "Todo": ("unstarted", TaskState.TODO),
    "Ready": ("unstarted", TaskState.READY),
    "In Progress": ("started", TaskState.IN_PROGRESS),
    "In Review": ("started", TaskState.IN_REVIEW),
    "Blocked": ("started", TaskState.BLOCKED),
    "Done": ("completed", TaskState.DONE),
    # The live Engine has no cancellation state. Keep a distinct historical status.
    "Canceled": ("canceled", None),
    "Cancelled": ("canceled", None),
    "Duplicate": ("duplicate", None),
}
SECTIONS = ("comments", "attachments", "relations", "children")
RELATIONS = {
    ("blocks", "outbound", "blocks"): ("hard_blocks", False),
    ("blocks", "inbound", "blockedBy"): ("hard_blocks", True),
    ("related", "outbound", "relatedTo"): ("related", False),
    ("related", "inbound", "relatedTo"): ("related", False),
    ("duplicate", "outbound", "duplicateOf"): ("duplicate_of", False),
    ("duplicate", "inbound", "duplicatedBy"): ("duplicate_of", True),
}


def _uuid(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("missing stable Linear UUID")
    return str(UUID(value))


def _key(issue_id: str) -> str:
    return f"linear:{WORKSPACE_ID}:{PROJECT_ID}:{_uuid(issue_id)}"


def _scope(issue: dict, workspace_id: str) -> None:
    if (
        workspace_id != WORKSPACE_ID
        or (issue.get("project") or {}).get("id") != PROJECT_ID
    ):
        raise ValueError("Linear issue is outside this workspace and project")


def _issue_ref(issue: dict) -> dict:
    url = urlsplit(issue["url"])
    identifier = issue["identifier"]
    if (
        not re.fullmatch(r"[A-Z][A-Z0-9]*-[1-9][0-9]*", identifier)
        or url.scheme != "https"
        or url.netloc != "linear.app"
        or url.path.split("/")[1:4] != ["jacob-personal-project", "issue", identifier]
        or url.query
        or url.fragment
    ):
        raise ValueError("invalid Linear issue reference")
    return {"id": _uuid(issue["id"]), "identifier": identifier, "url": issue["url"]}


def _comment(comment: dict, issue_url: str) -> dict:
    if comment.get("bodyTruncated") is not False:
        raise ValueError("incomplete Linear comment")
    comment_id = _uuid(comment["id"])
    body = comment["body"]
    # Persist a fixed vocabulary only. The anchored original remains at Linear.
    markers = {
        "独立验收结论": "independent review",
        "AutoLoop 接单": "claim receipt",
        "AutoLoop 交接": "handoff",
        "AutoLoop 收口": "completion receipt",
        "待你处理": "human decision requested",
        "git_tree_sha": "Git tree evidence referenced",
    }
    tags = [summary for marker, summary in markers.items() if marker in body]
    return {
        "id": comment_id,
        "parent_id": _uuid(comment["parentId"]) if comment["parentId"] else None,
        "created_at": comment["createdAt"],
        "summary": tags or ["comment retained by reference"],
        "url": f"{issue_url}#comment-{comment_id}",
    }


def _attachment(attachment: dict) -> dict:
    url = urlsplit(attachment["url"])
    # Keep the attachment ID even when its URL is private, signed or local.
    public_entry = (
        url.scheme == "https"
        and url.netloc in {"linear.app", "github.com"}
        and not url.query
    )
    return {
        "id": _uuid(attachment["id"]),
        "url": urlunsplit(url) if public_entry else None,
    }


def _relation(source: dict, relation: dict) -> dict:
    signature = (relation["type"], relation["direction"], relation["relationship"])
    kind, reverse = RELATIONS[signature]
    left, right = source, _issue_ref(relation["relatedIssue"])
    if reverse or (kind == "related" and left["id"] > right["id"]):
        left, right = right, left
    if left["id"] == right["id"]:
        raise ValueError("Linear relation has identical endpoints")
    return {"id": _uuid(relation["id"]), "kind": kind, "from": left, "to": right}


def _detail(result: dict) -> tuple[dict, list[dict]]:
    issue, meta = result["issue"], result["meta"]
    _scope(issue, meta["resolved"]["workspaceId"])
    ref = _issue_ref(issue)
    if _uuid(meta["resolved"]["id"]) != ref["id"]:
        raise ValueError("resolved Linear UUID does not match issue")
    if meta.get("partial") is not False or meta.get("includeErrors") != []:
        raise ValueError("incomplete Linear issue read")
    for name in SECTIONS:
        section = meta["sections"][name]
        more = "mayHaveMore" if name == "children" else "hasMore"
        if section.get(more) is not False or section["returned"] != len(result[name]):
            raise ValueError("incomplete Linear issue section")
    state = issue["state"]
    source_type, target = STATES[state["name"]]
    if state["type"] != source_type:
        raise ValueError("unexpected Linear workflow state type")
    comments = sorted(
        (_comment(row, ref["url"]) for row in result["comments"]),
        key=lambda row: row["id"],
    )
    comment_ids = {row["id"] for row in comments}
    if len(comment_ids) != len(comments) or any(
        row["parent_id"] and row["parent_id"] not in comment_ids for row in comments
    ):
        raise ValueError("inconsistent Linear comment thread")
    row = {
        "source_key": _key(ref["id"]),
        "external": ref,
        "title": issue["title"],
        "raw_request": issue["description"],
        "source_state": {
            "name": state["name"],
            "type": state["type"],
            "id": _uuid(state["id"]),
        },
        "target_state": target,
        "source_updated_at": issue["updatedAt"],
        "priority": issue["priority"],
        "labels": sorted(label["name"] for label in issue["labels"]),
        "comments": comments,
        "evidence": sorted(
            (_attachment(item) for item in result["attachments"]),
            key=lambda item: item["id"],
        ),
    }
    edges = [_relation(ref, item) for item in result["relations"]]
    for child in result["children"]:
        related = _issue_ref(child)
        if related["id"] == ref["id"]:
            raise ValueError("Linear parent is also its own child")
        edges.append(
            {
                "id": f"parent:{ref['id']}:{related['id']}",
                "kind": "parent_of",
                "from": ref,
                "to": related,
            }
        )
    return row, edges


def _encode(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _normalize(details: Iterable[dict]) -> tuple[dict, dict]:
    records, relations = {}, {}
    for result in details:
        record, edges = _detail(result)
        key = record["source_key"]
        if key in records:
            raise ValueError("duplicate Linear issue in project snapshot")
        records[key] = record
        for edge in edges:
            uid = edge["id"]
            if relations.setdefault(uid, edge) != edge:
                raise ValueError("conflicting Linear relation read-back")
    if not records:
        raise ValueError("empty Linear project snapshot")
    identifiers = {record["external"]["identifier"] for record in records.values()}
    if len(identifiers) != len(records):
        raise ValueError("nonunique Linear issue identifier")
    for edge in relations.values():
        for side in ("from", "to"):
            ref = edge[side]
            endpoint = records.get(_key(ref["id"]))
            if endpoint and endpoint["external"] != ref:
                raise ValueError("conflicting Linear relation endpoint")
            edge[side + "_key"] = endpoint["source_key"] if endpoint else None
    SecretScanner().json_bytes([records, relations])
    return records, relations


class OrcaLinear:
    """Use only project-filtered listing and read-only issue detail commands."""

    def __init__(self, executable: Path):
        self.executable = executable

    def _read(self, *args: str) -> dict:
        command = (
            str(self.executable),
            "linear",
            *args,
            "--workspace",
            WORKSPACE_ID,
            "--environment",
            "local",
            "--json",
        )
        response = subprocess.run(command, capture_output=True, check=False, timeout=45)
        if response.returncode:
            raise RuntimeError("Orca Linear read failed")
        payload = json.loads(response.stdout)
        if payload.get("ok") is not True:
            raise RuntimeError("Orca Linear read returned an error")
        return payload["result"]

    def list_issues(self) -> dict[str, tuple[str, str]]:
        result = self._read(
            "list-issues", "--project", PROJECT_ID, "--include-archived"
        )
        meta = result["meta"]
        if (
            result.get("truncated") is not False
            or meta.get("hasMore") is not False
            or meta.get("partial") is not False
            or meta.get("workspaceErrors") != []
            or meta["workspaceId"] != WORKSPACE_ID
            or meta["returned"] != len(result["issues"])
        ):
            raise ValueError("incomplete Linear project listing")
        rows = {}
        for issue in result["issues"]:
            _scope(issue, issue["workspace"]["id"])
            ref = _issue_ref(issue)
            if ref["id"] in rows:
                raise ValueError("duplicate Linear issue in listing")
            rows[ref["id"]] = (ref["identifier"], issue["updatedAt"])
        return rows

    def detail(self, identifier: str) -> dict:
        if not re.fullmatch(r"JAC-[1-9][0-9]*", identifier):
            raise ValueError("invalid AutoLoop Engine issue identifier")
        return self._read(
            "issue",
            identifier,
            "--comments",
            "--attachments",
            "--relations",
            "--children",
            "--depth",
            "2",
        )

    def snapshot(self) -> list[dict]:
        before = self.list_issues()
        details = []
        for issue_id, (identifier, timestamp) in sorted(before.items()):
            result = self.detail(identifier)
            issue = result["issue"]
            if (
                _issue_ref(issue)["id"] != issue_id
                or issue["identifier"] != identifier
                or issue["updatedAt"] != timestamp
            ):
                raise ValueError("Linear issue changed during snapshot")
            details.append(result)
        if self.list_issues() != before:
            raise ValueError("Linear project changed during snapshot")
        return details


def _init(db: sqlite3.Connection) -> None:
    db.executescript("""
        PRAGMA foreign_keys = ON;
        CREATE TABLE import_snapshot (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), digest TEXT NOT NULL);
        CREATE TABLE issue_history (source_key TEXT PRIMARY KEY, payload TEXT NOT NULL CHECK (json_valid(payload)));
        CREATE TABLE relation_history (
            native_id TEXT PRIMARY KEY,
            from_key TEXT REFERENCES issue_history,
            to_key TEXT REFERENCES issue_history,
            payload TEXT NOT NULL CHECK (json_valid(payload)),
            CHECK (from_key IS NOT NULL OR to_key IS NOT NULL)
        );
    """)


def _import(db: sqlite3.Connection, records: dict, relations: dict) -> dict:
    issues = sorted((key, _encode(row)) for key, row in records.items())
    edges = sorted(
        (key, edge["from_key"], edge["to_key"], _encode(edge))
        for key, edge in relations.items()
    )
    digest = hashlib.sha256(_encode([issues, edges]).encode()).hexdigest()
    db.execute("BEGIN IMMEDIATE")
    try:
        prior = db.execute(
            "SELECT digest FROM import_snapshot WHERE singleton=1"
        ).fetchone()
        if prior is None:
            db.executemany("INSERT INTO issue_history VALUES (?, ?)", issues)
            db.executemany("INSERT INTO relation_history VALUES (?, ?, ?, ?)", edges)
            db.execute("INSERT INTO import_snapshot VALUES (1, ?)", (digest,))
        elif prior[0] != digest:
            raise ValueError("isolated ledger already holds a different snapshot")
        actual_issues = db.execute(
            "SELECT * FROM issue_history ORDER BY source_key"
        ).fetchall()
        actual_edges = db.execute(
            "SELECT * FROM relation_history ORDER BY native_id"
        ).fetchall()
        if (
            actual_issues != issues
            or actual_edges != edges
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise RuntimeError("isolated import read-back mismatch")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    issue_rows = [json.loads(payload) for _, payload in actual_issues]
    relation_rows = [json.loads(payload) for _, _, _, payload in actual_edges]
    return {
        "inserted": len(issue_rows) if prior is None else 0,
        "issues": len(issue_rows),
        "source_states": dict(
            Counter(row["source_state"]["name"] for row in issue_rows)
        ),
        "target_states": dict(
            Counter(row["target_state"] or "archived-only" for row in issue_rows)
        ),
        "relations": dict(Counter(row["kind"] for row in relation_rows)),
        "external_relations": sum(
            not left or not right for _, left, right, _ in actual_edges
        ),
        "comment_summaries": sum(len(row["comments"]) for row in issue_rows),
        "issue_evidence_entries": len(issue_rows),
        "attachment_entries": sum(len(row["evidence"]) for row in issue_rows),
        "snapshot_sha256": digest,
    }


def rehearse(read_snapshot: Callable[[], Iterable[dict]]) -> dict:
    """Import twice and read back across connections, with no caller-chosen destination."""
    records, relations = _normalize(read_snapshot())
    with TemporaryDirectory(prefix="autoloop-linear-rehearsal-") as directory:
        path = Path(directory) / "rehearsal.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            _init(db)
            first = _import(db, records, relations)
        with closing(sqlite3.connect(path)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            repeat = _import(db, records, relations)
    reference_edges = [
        f"{edge['from']['identifier']} -> {edge['to']['identifier']}"
        for edge in relations.values()
        if edge["kind"] == "hard_blocks"
        and "JAC-202" in {edge["from"]["identifier"], edge["to"]["identifier"]}
    ]
    return {
        "project_id": PROJECT_ID,
        "workspace_id": WORKSPACE_ID,
        "first": first,
        "repeat": repeat,
        "jac_202_hard_blocks": sorted(reference_edges),
    }


def import_ledger(ledger, read_snapshot: Callable[[], Iterable[dict]]) -> dict:
    """Move one verified Linear snapshot into the paused Engine ledger."""
    records, relations = _normalize(read_snapshot())
    snapshot = _encode({"issues": records, "relations": relations})
    stamp = hashlib.sha256(snapshot.encode()).hexdigest()
    ids = {
        key: hashlib.sha256(key.encode()).hexdigest()[:32]
        for key, issue in records.items()
        if issue["target_state"] is not None
    }
    with ledger._write() as db:
        project = db.execute("SELECT * FROM projects WHERE id = ?", (PROJECT_ID,)).fetchone()
        if not project or not project["paused"]:
            raise ValueError("history import requires the paused Engine project")
        fields = ProjectBot.__dataclass_fields__
        BotStore(ledger.path.parent / "bots").initialize(
            ProjectBot(**{name: bool(project[name]) if name == "paused" else project[name] for name in fields})
        )
        db.execute("""CREATE TABLE IF NOT EXISTS linear_cutover_history (
            project_id TEXT PRIMARY KEY REFERENCES projects(id),
            digest TEXT NOT NULL, snapshot TEXT NOT NULL CHECK (json_valid(snapshot))
        ) STRICT""")
        prior = db.execute("SELECT digest FROM linear_cutover_history WHERE project_id = ?", (PROJECT_ID,)).fetchone()
        if prior:
            if prior["digest"] != stamp:
                raise ValueError("a different Linear snapshot is already imported")
            return {"inserted": 0, "tasks": len(ids), "archived": len(records) - len(ids), "snapshot_sha256": stamp}
        for key, task_id in ids.items():
            item = records[key]
            external = item["external"]
            db.execute(
                """INSERT INTO tasks (
                    id, project_id, title, raw_request, state, client_scope,
                    source_type, source_event_id, external_source, external_id, external_url, updated_at
                ) VALUES (?,?,?,?,?,?, 'linear_history',?, 'linear',?,?,?)""",
                (task_id, PROJECT_ID, item["title"], item["raw_request"], item["target_state"],
                 project["client_scope"], key, external["identifier"], external["url"], item["source_updated_at"]),
            )
        for relation in relations.values():
            left = ids.get(relation["from_key"])
            right = ids.get(relation["to_key"])
            kind = relation["kind"]
            if left and right and kind in {"hard_blocks", "related"}:
                db.execute(
                    "INSERT OR IGNORE INTO task_dependencies VALUES (?,?,?)", (right, left, kind),
                )
        db.execute("INSERT INTO linear_cutover_history VALUES (?,?,?)", (PROJECT_ID, stamp, snapshot))
        staged = db.execute(
            "SELECT count(*) FROM tasks WHERE project_id = ? AND source_type = 'linear_history'", (PROJECT_ID,)
        ).fetchone()[0]
        if staged != len(ids):
            raise RuntimeError("target ledger task count differs from source")
    return {"inserted": len(ids), "tasks": len(ids), "archived": len(records) - len(ids), "snapshot_sha256": stamp}

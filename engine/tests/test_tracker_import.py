import sqlite3
from contextlib import closing
from copy import deepcopy
from uuid import UUID

import pytest

from autoloop_engine.onboarding import PROJECT_ID, WORKSPACE_ID
from autoloop_engine.tracker_sync import (
    SECTIONS,
    OrcaLinear,
    _import,
    _init,
    _key,
    _normalize,
    rehearse,
)


def uid(number):
    return str(UUID(int=number))


def issue_ref(number):
    return dict(
        id=uid(number),
        identifier=f"JAC-{number}",
        url=f"https://linear.app/jacob-personal-project/issue/JAC-{number}",
    )


def detail(number, name="In Progress", state_type="started"):
    issue = issue_ref(number)
    issue.update(
        title="标题",
        description="原始需求\n保留原文",
        state={"id": uid(100), "name": name, "type": state_type},
        project={"id": PROJECT_ID},
        priority=2,
        labels=[],
        updatedAt="2026-12-04T16:00:00Z",
    )
    return {
        "issue": issue,
        "meta": {
            "resolved": {"workspaceId": WORKSPACE_ID, "id": issue["id"]},
            "partial": False,
            "includeErrors": [],
            "sections": {
                section: {
                    "returned": 0,
                    "mayHaveMore" if section == "children" else "hasMore": False,
                }
                for section in SECTIONS
            },
        },
        **{section: [] for section in SECTIONS},
    }


def add(row, section, record):
    row[section].append(record)
    row["meta"]["sections"][section]["returned"] += 1


def native(relation_id, to, direction="outbound"):
    return {
        "id": uid(relation_id),
        "relatedIssue": issue_ref(to),
        "type": "blocks",
        "direction": direction,
        "relationship": "blockedBy" if direction == "inbound" else "blocks",
    }


@pytest.fixture
def source():
    first = detail(1, "Ready", "unstarted")
    second = detail(2, "Canceled", "canceled")
    add(first, "relations", native(8, 2))
    add(second, "relations", native(8, 1, "inbound"))
    add(second, "relations", native(9, 3, "inbound"))
    add(first, "children", issue_ref(2))
    add(
        first,
        "attachments",
        {"id": uid(10), "url": "https://uploads.linear.app/test?private=private"},
    )
    add(
        first,
        "comments",
        {
            "id": uid(11),
            "parentId": None,
            "createdAt": "2026-12-04T16:00:00Z",
            "bodyTruncated": False,
            "body": "AutoLoop 交接：password=abc123abc123",
        },
    )
    return first, second


def test_states_stable_keys_dependencies_and_redacted_evidence(source):
    rows, edges = _normalize(source)
    assert list(rows) == [_key(uid(1)), _key(uid(2))]
    first, second = rows.values()
    assert first["raw_request"] == source[0]["issue"]["description"]
    assert first["target_state"] == "Ready"
    assert first["external"] == issue_ref(1)
    assert second["target_state"] is None
    assert second["source_state"]["name"] == "Canceled"
    assert first["comments"][0]["summary"] == ["handoff"]
    assert first["comments"][0]["url"].endswith(f"#comment-{uid(11)}")
    assert "abc123" not in str(rows)
    assert first["evidence"] == [{"id": uid(10), "url": None}]
    assert edges[uid(8)]["from_key"] == first["source_key"]
    assert edges[uid(8)]["to_key"] == second["source_key"]
    assert edges[uid(9)]["from_key"] is None
    assert edges[uid(9)]["from"]["identifier"] == "JAC-3"
    assert len(edges) == 3


def test_scope_partial_source_and_secret_rejected_before_write(source):
    separate = deepcopy(source)
    separate[1]["issue"]["project"]["id"] = uid(301)
    with pytest.raises(ValueError, match="outside"):
        _normalize(separate)
    separate = deepcopy(source)
    separate[0]["meta"]["sections"]["comments"]["hasMore"] = True
    with pytest.raises(ValueError, match="incomplete"):
        _normalize(separate)
    separate = deepcopy(source)
    separate[0]["issue"]["description"] = "password=abc123abc123"
    with pytest.raises(ValueError, match="credential detected"):
        _normalize(separate)
    with pytest.raises(ValueError, match="duplicate"):
        _normalize((*source, source[0]))


def test_rolls_back_edge_failure_and_retries_idempotently(source):
    rows, edges = _normalize(source)
    with closing(sqlite3.connect(":memory:")) as db:
        _init(db)
        db.executescript("""
            CREATE TRIGGER fault BEFORE INSERT ON relation_history
            BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            _import(db, rows, edges)
        for table in ("issue_history", "relation_history", "import_snapshot"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)
        db.execute("DROP TRIGGER fault")
        assert _import(db, rows, edges)["inserted"] == 2
        assert _import(db, rows, edges)["inserted"] == 0
        changed = deepcopy(rows)
        changed[_key(uid(1))]["title"] = "changed"
        with pytest.raises(ValueError, match="different snapshot"):
            _import(db, changed, edges)
        assert _import(db, rows, edges)["issues"] == 2


def test_source_refuses_changed_membership_or_uuid(source, monkeypatch):
    client = OrcaLinear(None)
    members = {uid(1): ("JAC-1", source[0]["issue"]["updatedAt"])}
    monkeypatch.setattr(client, "list_issues", iter([members, {}]).__next__)
    monkeypatch.setattr(client, "detail", lambda _: source[0])
    with pytest.raises(ValueError, match="project changed"):
        client.snapshot()
    monkeypatch.setattr(client, "list_issues", lambda: members)
    monkeypatch.setattr(client, "detail", lambda _: source[1])
    with pytest.raises(ValueError, match="issue changed"):
        client.snapshot()


@pytest.mark.slow
def test_real_disposable_ledger_reopens_and_leaves_no_snapshot(
    source, tmp_path, monkeypatch
):
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    result = rehearse(lambda: source)
    assert result["first"]["inserted"] == 2
    assert result["repeat"]["inserted"] == 0
    assert result["repeat"]["target_states"] == {"Ready": 1, "archived-only": 1}
    assert result["repeat"]["relations"] == {"hard_blocks": 2, "parent_of": 1}
    assert result["repeat"]["snapshot_sha256"] == result["first"]["snapshot_sha256"]
    assert "原始需求" not in str(result)
    assert list(tmp_path.iterdir()) == []

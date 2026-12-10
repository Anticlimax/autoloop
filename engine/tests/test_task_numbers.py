import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

from test_graph_proposal import CREATE
from test_web_api import OWNER, PROJECT

from autoloop_engine.db.ledger import Ledger
from autoloop_engine.web_api import backlog, graph
from autoloop_engine.web_api.viewmodels import ViewModels


def test_concurrent_proposal_and_backlog_share_numbers_across_replays(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_project(PROJECT)
    ledger.create_task("legacy", PROJECT.id, "已有记录")
    with ledger._write() as db:
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='legacy'", (
            json.dumps({"linear_migration": {"task_number": "LEGACY-093"}}),
        ))
    views = ViewModels(ledger)
    proposal = {
        "revision": views.graph(PROJECT.slug)["revision"],
        "key": "proposal",
        "actions": [CREATE],
    }
    card = {"key": "backlog", "title": "核对订单"}
    batch = {"cards": [card]}
    allocated = Event()
    start_backlog = Event()
    allocate = graph.allocate_task_numbers

    def allocate_proposal(db, project_id, count):
        numbers = allocate(db, project_id, count)
        allocated.set()
        assert start_backlog.wait(3)
        return numbers

    def submit_backlog():
        assert allocated.wait(3)
        start_backlog.set()
        return backlog.create_cards(views, PROJECT.slug, batch, OWNER)

    monkeypatch.setattr(graph, "allocate_task_numbers", allocate_proposal)
    with ThreadPoolExecutor(max_workers=2) as workers:
        proposal_result = workers.submit(graph.apply_proposal, views, PROJECT.slug, proposal, OWNER)
        backlog_result = workers.submit(submit_backlog)
        proposed = proposal_result.result()
        created = backlog_result.result()

    assert proposed["applied"][0]["task_number"] == "LEGACY-094"
    assert created["cards"][0]["task_number"] == "LEGACY-095"
    assert graph.apply_proposal(views, PROJECT.slug, proposal, OWNER) == proposed

    mixed = backlog.create_cards(views, PROJECT.slug, {
        "cards": [card, {"key": "mixed", "title": "补充订单说明", "after": ["backlog"]}],
    }, OWNER)
    assert mixed["cards"][0] == created["cards"][0]
    assert mixed["cards"][1]["task_number"] == "LEGACY-096"
    with closing(ledger._connect()) as db:
        assert [row[0] for row in db.execute(
            "SELECT task_number FROM tasks WHERE project_id=? ORDER BY task_number", (PROJECT.id,),
        )] == ["LEGACY-093", "LEGACY-094", "LEGACY-095", "LEGACY-096"]

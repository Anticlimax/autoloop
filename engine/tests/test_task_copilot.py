import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from test_web_api import OWNER, PROJECT, request, running_server
from test_web_api import ledger as ledger_fixture

from autoloop_engine.web_api import task_copilot

STOCK = "/api/tasks/stock"
ledger = ledger_fixture
CHECK = {
    "id": "stock",
    "method": "inspect",
    "target": "stock.txt",
    "operator": "contains",
    "expected": "可售",
}


def post(port, path, body):
    status, result, _ = request(port, path, method="POST", payload=body)
    assert status == 200, result
    return result


def test_ask_uses_only_the_card_context_and_records_an_answer(ledger, monkeypatch):
    ledger.create_task("stock", PROJECT.id, "查看门店库存")
    ledger.create_task("import", PROJECT.id, "库存导入")
    ledger.create_task("other", PROJECT.id, "无关事项")
    ledger.create_task("display", PROJECT.id, "门店货架展示")
    monkeypatch.setattr(task_copilot, "project_guidance", lambda *_: {"MEMORY.md": "门店结论需有库存回执。"})
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES ('stock','import','hard_blocks')"
        )
        db.execute("INSERT INTO task_dependencies VALUES ('display','stock','hard_blocks')")
        db.execute("UPDATE tasks SET policy_override_json=? WHERE id='display'", (
            json.dumps({"task_number": "TEST-42", "dependency_reasons": {"stock": "需要可售数量"}}),))
        db.execute(
            """UPDATE tasks SET policy_override_json=? WHERE id='stock'""",
            (json.dumps({"start_request": {"status": "queued", "scope": "task"},
                         "dependency_reasons": {"import": "需要完成库存清单导入"}}),),
        )
        db.execute("""INSERT INTO evidences (id,task_id,spec_version,kind,commit_sha,passed,summary)
                      VALUES ('e1','stock',1,'check','candidate',0,'库存表还未导入')""")

    def respond(config, prompt):
        context = prompt["context"]
        assert prompt["question"] == "这单卡在哪？"
        assert context["execution"]["status"] == "queued"
        assert "等待前置任务" in context["execution"]["issue"]
        assert context["dependencies"] == [
            {
                "blocker_task_id": "import",
                "relation_type": "hard_blocks",
                "title": "库存导入",
                "state": "Inbox",
            }
        ]
        assert context["relations"] == [
            {"direction": "downstream", "number": "TEST-42", "title": "门店货架展示",
             "state": "Inbox", "reason": "需要可售数量", "relation_type": "hard_blocks"},
            {"direction": "upstream", "number": "import", "title": "库存导入",
             "state": "Inbox", "reason": "需要完成库存清单导入", "relation_type": "hard_blocks"},
        ]
        assert context["project_memory"] == "门店结论需有库存回执。"
        assert context["latest_result"]["receipt"]["summary"] == "库存表还未导入"
        assert context["evidence"] == [
            {"kind": "check", "passed": 0, "summary": "库存表还未导入"}
        ]
        assert [note["content"] for note in context["notes"]] == ["等待库存组交付清单"]
        assert "另一个任务的备注" not in json.dumps(context, ensure_ascii=False)
        return "fixture-model", {"answer": "正在等待库存导入，尚无通过验收的记录。"}

    monkeypatch.setattr(task_copilot, "complete_card", respond)
    with running_server(ledger, approver=OWNER) as port:
        post(port, STOCK + "/notes", {"content": "等待库存组交付清单"})
        post(port, "/api/tasks/other/notes", {"content": "另一个任务的备注"})
        before = ledger.get_task("stock")
        answer = post(port, STOCK + "/ask", {"question": "这单卡在哪？"})
        notes = request(port, STOCK + "/notes")[1]["notes"]
        assert [note["kind"] for note in notes] == ["answer", "question", "note"]
        assert answer == notes[0]
        assert answer["author_type"] == "ai" and answer["model_used"] == "fixture-model"
        assert notes[1]["author_type"] == "human"
        assert ledger.get_task("stock") == before


@pytest.mark.parametrize(
    "instruction, acceptance, description, status, error",
    [
        ("只改描述，不修改验收项", [{"id": "stock", "target": "other.txt"}], True, 200, ""),
        ("只改描述", {"id": "stock"}, True, 200, ""),
        ("只改描述", [{**CHECK, "argv": []}], True, 200, ""),
        ("改描述并更新验收项", [{"id": "stock", "target": "stock.txt"}], True, 200, ""),
        ("修改验收项", [{"id": "stock", "target": "other.txt"}], True, 409,
         "验收项格式无效"),
        ("Update the acceptance criteria", [{"id": "stock", "target": "other.txt"}],
         True, 409, "验收项格式无效"),
        ("只改描述", ["incomplete"], False, 409, "提案没有可应用的更改"),
    ],
)
def test_proposal_preserves_existing_acceptance_when_model_echoes_bad_criteria(
    ledger, monkeypatch, instruction, acceptance, description, status, error
):
    ledger.create_task("stock", PROJECT.id, "查看门店库存")
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET acceptance_criteria_json=? WHERE id='stock'",
            (json.dumps([CHECK]),),
        )
    changes = {"acceptance": acceptance}
    if description:
        changes["description"] = "展示门店库存"

    def respond(config, prompt):
        assert "Omit acceptance unless" in prompt["instructions"]
        assert "id, method, target, operator and expected" in prompt["instructions"]
        assert prompt["context"]["contract"]["acceptance"] == [CHECK]
        return "fixture-model", {"summary": "修改库存卡", "changes": changes}

    monkeypatch.setattr(task_copilot, "complete_card", respond)
    with running_server(ledger, approver=OWNER) as port:
        actual, result, _ = request(
            port, STOCK + "/propose-edit", method="POST", payload={"instruction": instruction}
        )
        assert actual == status, result
        if error:
            assert error in result["error"]
            assert request(port, STOCK + "/notes")[1]["notes"] == []
        else:
            assert result["proposed_patch"]["after"] == {"description": "展示门店库存"}
            post(port, STOCK + "/apply-proposal", {"proposal_id": result["id"]})
        assert request(port, STOCK)[1]["technical_spec"]["acceptance"] == [CHECK]


def test_confirmed_proposal_is_atomic_idempotent_and_fences_old_workspace_run(
    ledger, monkeypatch
):
    ledger.create_task("stock", PROJECT.id, "查看门店库存")
    ledger.create_task("import", PROJECT.id, "库存导入")
    with ledger._write() as db:
        db.execute(
            "INSERT INTO task_dependencies VALUES ('stock','import','hard_blocks')"
        )
        db.execute(
            """UPDATE tasks SET state='InProgress',raw_request='库存与在途',
                      description='库存与在途',acceptance_criteria_json=?,policy_override_json=?
                      WHERE id='stock'""",
            (
                json.dumps([CHECK]),
                json.dumps(
                    {
                        "workspace_run": {
                            "status": "running",
                            "thread": "thread",
                            "run": "run",
                            "profile": {
                                "provider": "codex",
                                "model": "fixture",
                                "effort": "high",
                            },
                        },
                        "dependency_reasons": {"import": "在途数据"},
                    }
                ),
            ),
        )
    revised = {**CHECK, "expected": "现货"}
    change = {
        "description": "查看门店现货",
        "acceptance": [revised],
        "dependencies": [],
    }
    monkeypatch.setattr(
        task_copilot,
        "complete_card",
        lambda *_: ("fixture-model", {"summary": "去掉在途需求", "changes": change}),
    )
    with running_server(ledger, approver=OWNER) as port:
        before = request(port, STOCK)[1]
        proposal = post(port, STOCK + "/propose-edit", {"instruction": "只看现货"})
        stale = post(port, STOCK + "/propose-edit", {"instruction": "也是只看现货"})
        assert request(port, STOCK)[1] == before
        assert proposal["patch_status"] == "pending"
        patch = proposal["proposed_patch"]
        assert patch["before"] == {
            "description": "库存与在途",
            "acceptance": [CHECK],
            "dependencies": ["import"],
        }
        assert patch["after"] == change
        payload = {"proposal_id": proposal["id"]}
        assert (
            request(
                port, "/api/tasks/import/apply-proposal", method="POST", payload=payload
            )[0]
            == 404
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(
                lambda _: post(port, STOCK + "/apply-proposal", payload), range(2)
            )
        assert first == second and first["spec_drift"] is True
        assert first["spec_version"] == 2
        assert (
            request(
                port,
                STOCK + "/apply-proposal",
                method="POST",
                payload={"proposal_id": stale["id"]},
            )[0]
            == 409
        )
        after = request(port, STOCK)[1]
        assert after["description"] == change["description"]
        assert after["technical_spec"]["acceptance"] == [revised]
        assert after["relations"] == []
        assert after["execution"]["status"] == "stopping"
        latest = post(
            port,
            "/api/workspace/report",
            {
                "task": "stock",
                "thread": "thread",
                "run": "run",
                "attempt": "thread",
                "status": "review",
                "delivery": {"worktree": "/old-candidate"},
            },
        )
        assert latest == {"status": "stopped"}
        assert post(port, STOCK + "/apply-proposal", payload) == first
    with closing(ledger._connect()) as db:
        rows = db.execute(
            "SELECT spec_version, changed_by, diff_json FROM task_revisions "
            "WHERE task_id='stock' ORDER BY spec_version"
        ).fetchall()
        assert [row["spec_version"] for row in rows] == [1, 2]
        assert rows[1]["changed_by"] == OWNER
        assert json.loads(rows[1]["diff_json"])["patch"] == patch
        assert (
            db.execute(
                "SELECT patch_status FROM task_notes WHERE id=?", (proposal["id"],)
            ).fetchone()[0]
            == "applied"
        )
        policy = json.loads(
            db.execute(
                "SELECT policy_override_json FROM tasks WHERE id='stock'"
            ).fetchone()[0]
        )
        assert policy["spec_drift"] is True
        assert policy["dependency_reasons"] == {}
        assert "pending_delivery" not in policy["workspace_run"]


def test_pinned_human_notes_and_ai_answers_reach_later_agent_launch(
    ledger, monkeypatch
):
    ledger.create_task("stock", PROJECT.id, "查看门店库存")
    ledger.create_task("other", PROJECT.id, "无关事项")
    monkeypatch.setattr(
        task_copilot,
        "complete_card",
        lambda *_: ("fixture-model", {"answer": "以仓库盘点为准"}),
    )
    with running_server(ledger, approver=OWNER) as port:
        post(port, STOCK + "/notes", {"content": "先核对一号门店", "pinned": True})
        note = post(
            port, STOCK + "/notes", {"content": "普通备注不可注入", "pinned": True}
        )
        post(port, STOCK + "/notes", {"note_id": note["id"], "pinned": False})
        answer = post(port, STOCK + "/ask", {"question": "库存以什么为准"})
        post(port, STOCK + "/notes", {"note_id": answer["id"], "pinned": True})
        post(port, "/api/tasks/other/notes", {"content": "另一张卡", "pinned": True})
        with ledger._write() as db:
            db.execute(
                "UPDATE projects SET repo_path=? WHERE id=?",
                (str(ledger.path.parent), PROJECT.id),
            )
            db.execute(
                "UPDATE tasks SET state='Ready',policy_override_json=? WHERE id='stock'",
                (
                    json.dumps(
                        {
                            "deliverable": "text",
                            "workspace_run": {
                                "status": "queued",
                                "thread": "later-launch",
                                "profile": {
                                    "provider": "codex",
                                    "model": "fixture",
                                    "effort": "high",
                                },
                            },
                        }
                    ),
                ),
            )
        jobs = post(
            port, "/api/workspace/poll", {"project_roots": [str(ledger.path.parent)]}
        )["jobs"]
        assert len(jobs) == 1 and jobs[0]["status"] == "starting"
        context = jobs[0]["request"]
        assert "先核对一号门店" in context and "以仓库盘点为准" in context
        assert not any(
            text in context
            for text in ("普通备注不可注入", "另一张卡", "库存以什么为准")
        )


def test_copilot_blocks_secret_inputs_and_outputs_and_masks_legacy_context(
    ledger, monkeypatch
):
    ledger.create_task("stock", PROJECT.id, "查看门店库存")
    marker = "ghp_" + "q" * 30
    with ledger._write() as db:
        db.execute(
            "UPDATE tasks SET description=?,policy_override_json=? WHERE id='stock'",
            ("旧记录 " + marker, json.dumps({"start_request": {
                "status": "prepared", "scope": "task", "issue": "旧验收回执 " + marker,
            }})),
        )
    calls = []

    def respond(config, prompt):
        calls.append(prompt)
        assert marker not in json.dumps(prompt)
        assert prompt["context"]["contract"]["description"] == "【疑似凭据已隐藏】"
        if "question" in prompt:
            return "fixture-model", {"answer": marker}
        return "fixture-model", {"summary": "编辑任务", "changes": {"title": marker}}

    monkeypatch.setattr(task_copilot, "complete_card", respond)
    with running_server(ledger, approver=OWNER) as port:
        status, detail, _ = request(port, STOCK)
        assert status == 200
        assert detail["execution"]["issue"] == "【疑似凭据已隐藏】"
        assert marker not in json.dumps(detail)
        for path, data in (
            ("/notes", {"content": marker}),
            ("/ask", {"question": marker}),
            ("/propose-edit", {"instruction": marker}),
        ):
            response = request(port, STOCK + path, method="POST", payload=data)
            assert response[0] == 400 and marker not in json.dumps(response)
        assert not calls
        for path, data in (
            ("/ask", {"question": "卡在哪？", "pinned": True}),
            ("/propose-edit", {"instruction": "改标题"}),
        ):
            response = request(port, STOCK + path, method="POST", payload=data)
            assert response[0] == 400 and marker not in json.dumps(response)
        assert len(calls) == 2
        assert request(port, STOCK + "/notes")[1] == {"notes": []}
    with running_server(ledger) as port:
        assert (
            request(
                port,
                STOCK + "/apply-proposal",
                method="POST",
                payload={"proposal_id": "some-proposal"},
            )[0]
            == 400
        )

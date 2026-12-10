import json
from types import SimpleNamespace

from test_panel_intake import loopback as loopback_fixture
from test_panel_intake import service as service_fixture

from autoloop_engine.planner import spec_compiler
from autoloop_engine.planner.intake import draft_plan

COMPILE = "/api/intake/compile"
loopback = loopback_fixture
service = service_fixture


def test_compile_uses_committed_project_context_and_filters_scope(
    service, loopback, monkeypatch
):
    def respond(config, prompt, *, policy):
        assert prompt["raw_request"] == "让店员看到门店库存"
        assert prompt["clarification"] == "保留原有权限"
        assert "web/overview.ts" in prompt["context"]["modules"]
        assert "项目总览" in prompt["context"]["guidance"]["MEMORY.md"]
        assert prompt["context"]["friction_signals"][0]["frequency"] == 2
        return "fixture", {
            "goal_and_requirements": "1. 显示门店可售库存。",
            "prohibitions": "保留原有库存权限。",
            "write_boundaries": "禁止调整后台权限。",
            "acceptance": "核对展示、原入口和无权限时的提示。",
            "dependencies_and_context": "依赖现有库存数据。",
            "confirmation_summary": "店员在原页面上就能看到可售数量。",
            "write_scope": [
                "web/overview.ts",
                "web/ghost.ts",
                "../external",
                ".",
                "srv",
                "srv",
            ],
        }

    monkeypatch.setattr(spec_compiler, "complete_readonly", respond)
    with service.ledger._write() as db:
        db.executemany(
            "INSERT INTO friction_signals VALUES (?, 'project', NULL, NULL, 'scope', '{}', ?)",
            [
                ("first", "2026-10-01T01:00:00+00:00"),
                ("second", "2026-10-01T01:01:00+00:00"),
                ("old", "2026-06-01T01:01:00+00:00"),
            ],
        )
    status, result = loopback(
        COMPILE,
        {
            "project": "engine",
            "raw_request": "让店员看到门店库存",
            "clarification": "保留原有权限",
        },
    )
    assert status == 200, result
    assert len(result["spec"]) == 5
    assert result["description"].count("## ") == 5
    assert result["write_scope"] == ["web/overview.ts", "srv"]
    assert result["rejected_write_scope"] == ["web/ghost.ts", "../external", "."]
    assert "web/ghost.ts" not in result["description"]
    assert loopback(COMPILE, {"project": "engine", "raw_request": "  "})[0] == 400
    with service.ledger._write() as db:
        assert db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0
    recon = spec_compiler.inspect_repository(
        service.ledger,
        "project",
        service.ledger.path.parent / "repo",
        revision=result["baseline"],
    )
    form = {
        "environment": "本地",
        "entry": "门店总览",
        "example": "有库存的门店",
        "result": "显示可售数量",
        "preserve": "原有权限",
        "acceptance": "显示可售数量",
        "parallel": False,
        "write_scope": result["write_scope"],
    }
    plan = draft_plan(recon, "让店员看到库存", form)
    assert plan["steps"][0]["paths"] == result["write_scope"]
    assert not draft_plan(
        recon, "让店员看到库存", {**form, "write_scope": ["web/ghost.ts"]}
    )["plan"]


def test_lightweight_route_supports_non_codex_and_disables_tools(tmp_path, monkeypatch):
    config = tmp_path / "runner.json"
    config.write_text(
        json.dumps(
            {
                "builder": {
                    "provider": "codex",
                    "model": "default",
                    "effort": "high",
                    "account": "codex",
                    "host_account": True,
                },
                "builders": {
                    "quick": {
                        "provider": "claude",
                        "model": "light",
                        "effort": "low",
                        "account": "anthropic",
                        "gateway_port": 8080,
                        "tools": ["Read"],
                    }
                },
            }
        )
    )
    config.chmod(0o600)
    monkeypatch.setattr(spec_compiler.shutil, "which", lambda name: f"/bin/{name}")

    def run(sandbox, target, run_id, prompt, **options):
        assert target.provider == "claude"
        assert not target.tools
        assert sandbox.gateway.account == "anthropic"
        assert not list(sandbox.worktree.iterdir())
        assert options["allow_unobservable_readonly"] is True
        assert 0 < options["timeout"] <= 45
        assert json.loads(prompt) == {"request": "测试"}
        return SimpleNamespace(
            success=True,
            events=(
                {
                    "type": "result",
                    "subtype": "success",
                    "result": '{"answer":"通过"}',
                },
            ),
        )

    def adapter(provider, executable):
        assert provider == "claude"
        return SimpleNamespace(run=run)

    monkeypatch.setattr(spec_compiler, "create_adapter", adapter)
    assert spec_compiler.complete_readonly(
        config, {"request": "测试"}, policy={"lightweight_route": "quick"}
    ) == ("light", {"answer": "通过"})

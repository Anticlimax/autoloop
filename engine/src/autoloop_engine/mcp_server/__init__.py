"""A project-bound MCP server over standard input and output."""

import json
from asyncio import to_thread
from subprocess import SubprocessError

from mcp import types
from mcp.server import Server

from ..daemon.api import Commands, scan_input
from ..daemon.execution_mode import registered_checks
from ..daemon.local import wake
from ..db.ledger import ApprovalDenied
from ..planner.spec_compiler import compile_spec
from ..sandbox.scanner import PlaintextSecretError, SecretScanner

_SPECS = {
    "task_add": ("建单", ("title",), ()),
    "task_list": ("查任务队列", (), ("task_id",)),
    "run_list": ("查看运行", (), ("task_id",)),
    "spec_compile": ("只读探查当前项目并编译五段式规格", ("raw_request",), ("notes",)),
    "decision_list": ("查看决策收件箱与 gate:plan", (), ()),
    "decision_approve": (
        "记录精确授权及幂等回执",
        ("gate_id", "action_kind", "target_env", "exact_version", "idempotency_key"),
        (),
    ),
    "secure_input_instructions": ("获取独立本地安全录入指引", (), ()),
}


def build_server(commands: Commands) -> Server:
    server = Server("autoloop")

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=name,
                description=description,
                inputSchema={
                    "type": "object",
                    "properties": {
                        key: {"type": "string", "minLength": 1}
                        for key in (*required, *optional)
                    },
                    "required": required,
                    "additionalProperties": False,
                },
            )
            for name, (description, required, optional) in _SPECS.items()
        ]

    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict):
        try:
            scan_input(arguments)
            _, required, optional = _SPECS[name]
            keys = set(arguments)
            if not set(required) <= keys <= set((*required, *optional)) or any(
                not isinstance(value, str) or not value.strip()
                for value in arguments.values()
            ):
                raise ValueError("invalid tool arguments")
            if name == "task_add":
                result = commands.add(arguments["title"])
                wake(commands.ledger.path.parent)
            elif name == "task_list":
                result = {"tasks": commands.tasks(arguments.get("task_id"))}
            elif name == "run_list":
                result = {"runs": commands.runs(arguments.get("task_id"))}
            elif name == "spec_compile":
                raw_request = arguments["raw_request"].strip()
                notes = arguments.get("notes", "").strip()
                if len(raw_request) > 10000 or len(notes) > 2500:
                    raise ValueError("spec compiler input is too long")
                project = commands._project()
                result = await to_thread(
                    compile_spec,
                    commands.ledger,
                    project,
                    commands.ledger.path.parent / "native-runner.json",
                    raw_request,
                    notes,
                    revision="refs/heads/" + project["integration_branch"],
                    checks=registered_checks(project["policy_json"]),
                )
            elif name == "decision_list":
                decisions = commands.inbox.cards(
                    commands.project_id, approver=commands.approver
                )
                for card in decisions:
                    if "plan_draft" in card:
                        try:
                            scan_input(card["plan_draft"])
                        except PlaintextSecretError:
                            del card["plan_draft"]
                result = {"decisions": decisions}
            elif name == "decision_approve":
                result = commands.approve(
                    arguments["gate_id"],
                    action_kind=arguments["action_kind"],
                    target_env=arguments["target_env"],
                    exact_version_id=arguments["exact_version"],
                    idempotency_key=arguments["idempotency_key"],
                )
                wake(commands.ledger.path.parent)
            else:
                result = {
                    "instruction": "请在本机私有终端运行 autoloop secret-input，输入不会回显。将返回的短期引用交给本机执行方。",
                    "command": [
                        "autoloop",
                        "--state",
                        str(commands.ledger.path.parent),
                        "--project",
                        commands.project_id,
                        "secret-input",
                        "--gate-id",
                        "<gate_id>",
                    ],
                }
            SecretScanner().json_bytes(result)
        except PlaintextSecretError:
            return _error("plaintext_rejected", "凭据请通过独立本机入口录入")
        except ApprovalDenied:
            return _error("approval_denied", "审批人、动作、环境、版本或回执不匹配")
        except (ValueError, RuntimeError, KeyError, TypeError, OSError, SubprocessError):
            return _error("invalid_request", "工具请求未通过校验")
        return types.CallToolResult(
            content=[
                types.TextContent(
                    type="text", text=json.dumps(result, ensure_ascii=False)
                )
            ],
            structuredContent=result,
        )

    return server


def _error(code: str, message: str) -> types.CallToolResult:
    return types.CallToolResult(
        isError=True,
        content=[
            types.TextContent(
                type="text",
                text=json.dumps(
                    {"error": code, "message": message}, ensure_ascii=False
                ),
            )
        ],
    )

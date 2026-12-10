"""Local command-line entry point for AutoLoop."""

import argparse
import fcntl
import getpass
import json
import os
import socket
import sqlite3
import sys
import warnings
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from subprocess import SubprocessError

from ..bots.context import TaskSlice
from ..bots.storage import BotStore
from ..daemon.api import Commands, scan_input
from ..daemon.entry import endpoint, run_daemon
from ..daemon.local import config, private, wake
from ..db.ledger import Ledger
from ..drill.runner import DrillAction, DrillCase, DrillKind, DrillRunner, DrillStep
from ..merge.worktree import INTEGRATION_BRANCH, WorktreeManager
from ..models import ProjectBot, RoleProfile, WorkerRole


def _arguments():
    root = argparse.ArgumentParser(
        prog="autoloop",
        description="本地 AutoLoop 控制面",
        epilog="隔离接入命令无需 --state：autoloop onboarding --help / autoloop tracker-sync --help",
    )
    root.add_argument("--state", required=True, type=Path, help="本地私有状态目录")
    root.add_argument("--project", required=True, help="已注册的项目 ID")
    root.add_argument("--approver", help="本机调用者对应的账本审批者 ID")
    root.add_argument("--json", action="store_true", help="输出 JSON")
    commands = root.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="注册仓库及 Project Bot")
    init.add_argument("--repo", required=True, type=Path)
    init.add_argument("--slug", required=True)
    init.add_argument("--client-scope", required=True)
    init.add_argument("--default-branch", default="main")
    start = commands.add_parser(
        "start",
        help="启动事件循环及低频巡检",
        epilog=(
            "配置使用 JSON。builder 和 verifier 分别配置 provider、model、effort、"
            "account、gateway_port、estimated_cost、budget，可提供 tools、capabilities、"
            "runtime_read、executable_dirs。assertions 为受信任的绝对路径命令 argv 数组。"
            "可另设 assertion_runtime_read 和 assertion_executable_dirs。"
        ),
    )
    start.add_argument(
        "--config", required=True, type=Path, help="权限 0600 的本地 Runner 配置"
    )
    start.add_argument("--interval", default=900, type=float)
    start.add_argument(
        "--all-projects", action="store_true", help="调度本账本的所有项目"
    )
    start.add_argument("--once", action="store_true", help="对账并处理一轮后退出")
    commands.add_parser("status", help="查看任务、运行和决策收件箱")
    commands.add_parser("audit", help="只读巡检")
    check_audit = commands.add_parser("check-audit", help="查询根需求及子卡的验收、授权请求与等待时间")
    check_audit.add_argument("--task", required=True, help="本项目的根任务 ID")
    check_audit.add_argument("--sessions-db", type=Path, required=True, help="该账本绑定的 T3 会话数据库")
    available = commands.add_parser("record-availability", help="本机发布或验收宿主记录已验证的目标可用回执")
    available.add_argument("task", help="任务编号或公开键")
    available.add_argument("--environment", required=True)
    available.add_argument("--entrypoint", required=True)
    available.add_argument("--spec-version", type=int, required=True)
    available.add_argument("--commit", required=True, help="完整候选或集成提交 SHA")
    available.add_argument("--evidence", required=True, help="实际目标读数的证据路径或引用")
    available.add_argument("--available-at", required=True, help="目标实际可用的 ISO 8601 时间，包含时区")
    publish = commands.add_parser("publish-workspace", help="独立宿主执行已登记工作台发布和实际目标回读")
    publish.add_argument("--config", type=Path, required=True, help="权限 0600 的本机发布方案")
    contract = commands.add_parser("register-workspace-contracts", help="从本机受控文件登记项目验收契约")
    contract.add_argument("--config", type=Path, required=True, help="权限 0600 的当前任务规格与断言")
    task = commands.add_parser("task").add_subparsers(dest="operation", required=True)
    task.add_parser("add").add_argument("title")
    task.add_parser("list")
    task.add_parser("show").add_argument("task_id")
    plan = task.add_parser("plan")
    plan.add_argument("task_id")
    plan.add_argument("plan", type=Path)
    plan.add_argument("--expected-version", type=int, required=True)
    plan.add_argument("--approval-key")
    approve = task.add_parser("approve")
    approve.add_argument("gate_id")
    approve.add_argument("--action-kind", required=True)
    approve.add_argument("--target-env", required=True)
    approve.add_argument("--exact-version", required=True)
    approve.add_argument("--idempotency-key", required=True)
    scope = commands.add_parser("scope", help="在本机审批、应用、恢复或回读项目规则")
    operations = scope.add_subparsers(dest="operation", required=True)
    operations.add_parser("prepare").add_argument("directive", type=Path)
    apply_scope = operations.add_parser("apply")
    apply_scope.add_argument("gate_id")
    apply_scope.add_argument("approval_id")
    apply_scope.add_argument("--expected-version", type=int, required=True)
    operations.add_parser("show").add_argument("directive_id")
    operations.add_parser("recover")
    drill = commands.add_parser("drill", help="在隔离演习树运行指定演习夹具")
    drill.add_argument("case_file", type=Path)
    evolve = commands.add_parser("evolve", help="读取或生成既有演进提案")
    evolve.add_argument("operation", choices=("show", "propose"))
    evolve.add_argument("proposal", type=Path)
    gc_cmd = commands.add_parser("gc", help="预览或清理过期发布包与已合入历史工作树")
    gc_mode = gc_cmd.add_mutually_exclusive_group()
    gc_mode.add_argument("--dry-run", action="store_true", default=True, help="仅预览，不实际删除（默认）")
    gc_mode.add_argument("--apply", action="store_true", help="实际执行清理")
    gc_cmd.add_argument("--keep", type=int, default=3, help="每个发布目录保留的版本数（默认 3）")
    gc_cmd.add_argument("--launch-agent", action="append", type=Path, default=[], help="LaunchAgent plist 路径")
    gc_cmd.add_argument("--releases-dir", type=Path, help="发布目录路径（默认 <state>/releases）")
    gc_cmd.add_argument("--all-projects", action="store_true", help="检查账本中的全部已注册项目工作树")
    gc_cmd.add_argument("--t3-state-db", action="append", type=Path, default=[], help="T3 statev2.sqlite 路径")
    gc_cmd.add_argument("--report-out", type=Path, help="保存 JSON 报告的路径")
    secure = commands.add_parser("secret-input", help="在本机终端安全录入短期凭据")
    secure.add_argument("--gate-id", required=True)
    return root


def _secure(state: Path, gate_id: str) -> dict:
    scan_input(gate_id)
    address = endpoint(state)
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        raw = getpass.getpass("在本机录入凭据（输入不回显） ").encode()
    with socket.socket(socket.AF_UNIX) as conn:
        conn.settimeout(15)
        conn.connect(str(address))
        conn.sendall(
            (json.dumps({"gate_id": gate_id, "length": len(raw)}) + "\n").encode()
            + raw,
        )
        with conn.makefile("rb") as stream:
            response = json.loads(stream.readline(1024))
    if "secret_ref" not in response:
        raise PermissionError("secure input was rejected")
    return response


def _init(command, args, state):
    repo = args.repo.resolve(strict=True)
    scan_input(
        [str(repo), args.slug, args.project, args.client_scope, args.default_branch]
    )
    manager = WorktreeManager(repo, default_branch=args.default_branch)
    manager.verified_base()
    if manager.integration_checked_out() or args.default_branch == INTEGRATION_BRANCH:
        raise ValueError("configure a separate, unchecked-out local integration ref")
    project = ProjectBot(
        args.project,
        args.slug,
        args.slug,
        args.client_scope,
        str(repo),
        args.default_branch,
        INTEGRATION_BRANCH,
    )
    lock = os.open(
        state / "initialize.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with closing(command.ledger._connect()) as db:
            existing = db.execute("SELECT * FROM projects").fetchone()
        if existing and any(
            existing[name] != value for name, value in asdict(project).items()
        ):
            raise ValueError(
                "use a separate state directory for different project settings"
            )
        BotStore(state / "bots").initialize(project)
        if not existing:
            command.ledger.create_project(project)
    finally:
        os.close(lock)
    return {"project_id": project.id, "state": "initialized"}


def _drill(command, state, file):
    project = command._project()
    fixture = json.loads(file.read_text())
    scan_input(fixture)
    cases = tuple(
        DrillCase(
            TaskSlice(
                project["id"],
                project["client_scope"],
                case["id"],
                case["spec_version"],
                tuple(case.get("write_scope", ())),
            ),
            case["commit"],
            tuple(
                DrillStep(DrillAction(step["action"]), tuple(step["argv"]))
                for step in case["steps"]
            ),
        )
        for case in fixture["cases"]
    )
    runner = DrillRunner(
        BotStore(state / "bots"), project["slug"], client_scope=project["client_scope"]
    )
    profile = RoleProfile(WorkerRole.AUDITOR, "local", "deterministic", "none")
    return asdict(runner.run(DrillKind(fixture["kind"]), cases, requested=profile))


def _evolve(command, state, args):
    from ..memory.service import MemoryService

    project = command._project()
    memory = MemoryService(
        command.ledger,
        BotStore(state / "bots"),
        project["slug"],
        client_scope=project["client_scope"],
    )
    if args.operation == "show":
        proposal, audit = memory.get(str(args.proposal))
        return {"proposal": asdict(proposal), "audit": audit}
    payload = json.loads(args.proposal.read_text())
    scan_input(payload)
    return asdict(
        memory.propose_change(tuple(payload["signal_ids"]), payload["change"])
    )


def _task(command, args, state):
    if args.operation == "list":
        return {"tasks": command.tasks()}
    if args.operation == "show":
        return {
            "tasks": command.tasks(args.task_id),
            "runs": command.runs(args.task_id),
        }
    if args.operation == "add":
        result = command.add(args.title)
    elif args.operation == "plan":
        result = command.plan(
            args.task_id,
            json.loads(args.plan.read_text()),
            expected_version=args.expected_version,
            approval_key=args.approval_key,
        )
    else:
        result = command.approve(
            args.gate_id,
            action_kind=args.action_kind,
            target_env=args.target_env,
            exact_version_id=args.exact_version,
            idempotency_key=args.idempotency_key,
        )
    wake(state)
    return result


def _scope(command, args, state):
    if args.operation == "show":
        return command.scope_report(args.directive_id)
    if args.operation == "recover":
        result = {"recovered": command.scope_recover()}
    elif args.operation == "prepare":
        result = command.scope_prepare(json.loads(args.directive.read_text()))
    else:
        result = command.scope_apply(
            args.gate_id, args.approval_id, expected_version=args.expected_version
        )
    wake(state)
    return result


def _gc(command, state, args):
    from ..release.gc import run_gc

    project = command._project()
    release_targets = []
    if args.releases_dir is not None and not args.launch_agent:
        raise ValueError("--launch-agent is required when --releases-dir is specified")
    if args.launch_agent:
        releases_dir = args.releases_dir if args.releases_dir is not None else (state / "releases")
        release_targets.append(("engine", releases_dir, args.launch_agent, project["repo_path"]))
    repos = [
        {
            "id": project["id"],
            "slug": project["slug"],
            "repo_path": project["repo_path"],
            "default_branch": project["default_branch"],
            "integration_branch": project["integration_branch"],
        }
    ]
    report = run_gc(
        release_targets=release_targets,
        repos=repos,
        ledger_path=command.ledger.path,
        t3_state_dbs=args.t3_state_db,
        keep=args.keep,
        dry_run=not args.apply,
        all_projects=args.all_projects,
    )
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    return report


def _run(args):
    state = args.state.expanduser().absolute()
    if args.command == "secret-input":
        return _secure(private(state).resolve(), args.gate_id)
    state = private(state).resolve()
    path = state / "ledger.sqlite3"
    if args.command != "init" and not path.is_file():
        raise ValueError("initialize the local ledger first")
    if args.command == "check-audit":
        from ..workspace_runs.check_audit import read_check_audit

        return read_check_audit(path, args.sessions_db, args.project, args.task)
    command = Commands(Ledger(path, migrate=args.command != "publish-workspace"), args.project, approver=args.approver)
    if args.command == "init":
        return _init(command, args, state)
    command._project()
    if args.command == "publish-workspace":
        from ..release.workspace import publish_workspace

        return publish_workspace(command.ledger, config(args.config))
    if args.command == "register-workspace-contracts":
        from ..web_api.workspace_contracts import register_contracts

        return register_contracts(command.ledger, args.project, config(args.config))
    if args.command == "record-availability":
        from ..planner.target_availability import record_availability
        from ..web_api.graph import project_tasks, resolve_task

        target = {"environment": args.environment, "entrypoint": args.entrypoint}
        scan_input([args.task, target, args.commit, args.evidence, args.available_at])
        with command.ledger._write() as db:
            task = resolve_task(project_tasks(db, args.project), args.task)
            receipt = record_availability(command.ledger, db, task, target=target,
                                          spec_version=args.spec_version, commit=args.commit,
                                          evidence=args.evidence, available_at=args.available_at)
        wake(state)
        return receipt
    if args.command == "start":
        return run_daemon(
            command.ledger,
            args.project,
            config(args.config),
            state,
            interval=args.interval,
            once=args.once,
            all_projects=args.all_projects,
            owner=args.approver,
        )
    if args.command == "task":
        return _task(command, args, state)
    if args.command == "scope":
        return _scope(command, args, state)
    if args.command == "audit":
        return command.audit()
    if args.command == "drill":
        return _drill(command, state, args.case_file)
    if args.command == "evolve":
        return _evolve(command, state, args)
    if args.command == "gc":
        return _gc(command, state, args)
    return {
        "tasks": command.tasks(),
        "runs": command.runs(),
        "decisions": command.inbox.cards(args.project),
    }


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in {"onboarding", "tracker-sync"}:
        from .migration import main as migration_main

        return migration_main(argv)
    args = _arguments().parse_args(argv)
    try:
        result = _run(args)
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        TypeError,
        sqlite3.Error,
        getpass.GetPassWarning,
        SubprocessError,
    ) as exc:
        error = {
            "error": type(exc).__name__,
            "message": "命令未完成，请核对项目、版本及本机配置",
        }
        print(
            json.dumps(error, ensure_ascii=False) if args.json else error["message"],
            file=sys.stderr,
        )
        return 1
    if not args.json:
        print(f"AutoLoop {args.command} · {args.project}")
    print(
        json.dumps(
            result, ensure_ascii=False, default=str, indent=None if args.json else 2
        )
    )
    return 0

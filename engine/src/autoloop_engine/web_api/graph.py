"""The project graph is a projection of the scheduler's dependency rows."""

import json
import re
from collections import Counter
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from uuid import uuid4

from ..bots.context import project_assets
from ..bots.storage import BotStore
from ..daemon.api import scan_input
from ..daemon.execution_mode import workspace_request
from ..db.ledger import ApprovalDenied, VersionConflict, _json, _timestamp
from ..db.task_numbers import allocate_task_numbers
from ..human_brief import generate_brief
from ..planner.board_proposal import (
    MAX_ACTIONS,
    normalize_action,
    validate_board_proposal,
)
from ..planner.delivery_contract import (
    BLOCKING,
    dependency_decision_sql,
    dependency_input_sql,
)
from ..planner.recon import git
from ..planner.replan import _check_dependencies, _digest, _link
from ..planner.task_lanes import TASK_LANES
from ..planner.task_lanes import apply_lane as _apply_lane
from ..planner.validator import Criterion, InvalidPlan, criterion_executable
from ..planner.write_scope import NATIVE_OCCUPIED, WORKSPACE_OCCUPIED, write_paths
from ..routing.task_type import classify
from ..workspace_runs.service import analysis_report
from .project_memory import receipt_facts
from .starts import StartUnavailable
from .viewmodels import business_text, public_key, task_display_title

FOCUS = ("interface", "implementation", "unit", "live", "docs", "decision")
VISIBLE = """json_extract(policy_override_json,'$.inbox.tracking_only') IS NOT 1
    AND source_type IS NOT 'graph_analysis'"""
_GROUP_SENTINELS = {"independent", "ungrouped", "none", "null", "other", "n/a", "undefined"}
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U000323af]")
_LANE_LINE = re.compile(r"\Alane[ \t]*[:：][ \t]*([^\r\n]*)")

GRAPH_ANALYSIS_PROFILE = {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}


PROJECT_REVIEW = """按本次用户目标复核项目。没有指定目标时，从项目说明、原需求和已有决策归纳。
查看任务账本、相关卡最近一次回执、项目 SOUL.md、MEMORY.md 和集成 HEAD。只读会改变结论的正式入口、代码或产物。
分别核对集成版本、当前检出和未集成候选。仅当最新回执指向可能改变结论的候选时查看该候选，跳过过期工作树。
卡为空不能推出未开发，Done 不能代替业务验收。缺少证据时标明未知，优先复用已交付产物和进行中的卡。
目标已满足时，给出依据和零新增。
拆卡和发车建议默认分三类：
- 本期可闭环（run_queue）：有明确的修改范围、可自动验收的断言和所需前置，进入 Todo。按依赖列出先发哪些、各自验收什么。
- 外部人工门控（external_wait）：外部协调、授权、签认或人工拍板。说明由谁确认、需要什么回执、阻塞哪些本期卡。落入 Blocked，由负责人核验后人工结单。
- 非本期规划（roadmap）：二三期或远期事项，进入 Backlog，说明归属阶段和回看条件，本期不发车。
需求草稿和看板提案都可登记外部等待和远期规划。需求确认仅授权执行跑道内的工作，提案保存和应用不启动任务。
复核结论用业务白话先说现状、缺口和建议，未核实或推断项单独标明，不把排查过程、代码报错原文和文件路径堆进正文。
"""


_GRAPH_ANALYSIS_REPORT = """最终答复必须先写完整的人读分析正文，再在文末附提案代码块，不得只输出 JSON 或把结论留在过程说明里。
读这份报告的人刚从别的事切回来看看板，只关心现状、这次到底改什么、以及要拍板什么。
正文严格按以下四节写，不用多列大表格，不在句子里加粗碎片，不写排查过程、试错弯路或代码报错原文：
一、一句话结论：用两三句大白话说明项目现在做到哪了、最卡住目标的是哪件事、这次看板建议大改还是小调（零新增或零重开直接说清）。
二、本次建议改什么（勾选提案会实际改动的内容）：只写这次提案真会改看板的动作，按「依赖调整」「建议归档」「重开、新建或改分类」「业务分组」四类分开写。每条先写业务理由再带可读卡号，动作之间必须一起勾选的要注明；无变更的类别直接写「无」。最后单列「需要你决定的」，每件事一行并附建议，没有就写「没有」。
三、接下来先推进什么：列出最影响当前目标的 2 到 4 件本期事项的发车顺序、前置和验收，再交代外部门控由谁解阻、远期事项何时回看。没有可发车的卡时直接说明。
四、未核实项与核对依据：先用几句话写明哪些内容未重跑、未连上或缺少外部凭证（推断的要标明是推断），再把仓库相对路径、短提交号和回执编号或日期统一列在这里，不要穿插在前面三节的句子里。完整任务 key 只放在提案数组里。

提案由用户勾选后应用。本次只做分析。全文仅输出一个标记为 json 的代码块，放在正文末尾，内容为提案数组；无可执行调整时用 []。
"""


BOARD_PROPOSAL_GUIDANCE = """优先复用已有卡。保存提案供用户在工作台勾选，确认写回只更新看板，不启动任务。
每项必须使用 "op" 字段指定操作名并填写具体 "reason"，使用当前图快照里已有的任务 key；无卡号时，卡号字段可填 JSON null。
动作之间有依赖时，在正文注明哪些必须一起勾选。当前无法应用的建议写在正文。
- "op": "archive_task" 填 task、task_number。仅归档未运行且未处于执行中、合并中或已取消的卡。
  若仍有保留的卡依赖它，须同批移除可编辑的硬依赖。无法移除的边仍存在时，将归档建议写在正文。
- "op": "reopen_task" 填 task、task_number。仅重开已完成、没有运行且没有子计划的卡。保留原分类，run_queue 回到 Ready，external_wait 回到 Blocked，roadmap 回到 Backlog。
- "op": "set_lane" 填 task、task_number、lane，将已有卡改为 "run_queue"、"external_wait" 或 "roadmap"。改到 run_queue 前，卡上须已有非空修改范围和可自动执行的验收断言。其余两类允许验收为空。外部等待卡由操作者提交回执完成。
- "op": "add_edge" 或 "remove_edge" 填 from、from_number、to、to_number，方向为前置卡到后续卡。
  只操作硬依赖。后续卡必须 editable，或在同批合法重开。禁止改动接口约定边和父子汇总边。
  新增依赖不得指向自身、形成环，或涉及本批归档卡。按同一条边和同一卡状态去重。
- "op": "create_task" 填 title、description、group、lane，并按分类填写 write_scope、acceptance。
  lane 使用 "run_queue"、"external_wait" 或 "roadmap"。若提案或批量建卡的客户端没有 lane 字段，在 description 首行填写 "lane: run_queue" 等显式声明。
  run_queue 的修改范围使用非空的仓库相对路径列表；批量建卡也可在正文用「修改范围：」列出路径。验收项须有唯一 id，说明可复核的入口、产物或命令及预期结果。
  external_wait 和 roadmap 可将 write_scope、acceptance 留空，在描述中写明需要的人工回执或重新评估条件。
  行为变更卡按业务结果填写断言：明确操作、输入及可观察的预期，用仓库已有脚本或具体测试用例验证。构建、类型检查和文件存在只能作为补充。把独立的命令分别写成 argv，沿用项目声明的工具、参数和选择器；确实依赖 shell 语义时保留原命令。
  新卡落库后才分配 key，后续连线建议写在正文。
- "op": "set_group" 填 task、task_number、group。分组操作不改变依赖。
  为所有非 Done、非 Cancelled、且不在本次归档范围内的活跃卡保留或补齐非空中文业务分组，新建和重开的卡也须有分组。
  原分组为空、为英文占位值或没有中文业务名时，必须逐卡提出 set_group，标题已有阶段前缀的主线卡也要补齐。
  使用能说明业务归属的中文名称；已有正确分组的卡无需重复提案。输出前对照完整快照逐卡检查覆盖情况。
"""

GRAPH_ANALYSIS_OUTPUT = _GRAPH_ANALYSIS_REPORT + BOARD_PROPOSAL_GUIDANCE


def task_lane(item):
    declaration = _LANE_LINE.match(item.get("description", ""))
    declared = declaration[1].strip() if declaration else None
    if "lane" not in item and declaration is None:
        return None
    lane = item.get("lane", declared)
    if not isinstance(lane, str) or lane not in TASK_LANES:
        raise ValueError("lane 须为 run_queue、external_wait 或 roadmap")
    if declaration and declared != lane:
        raise ValueError("lane 与描述首行的分流声明不一致")
    return lane


def validate_run_queue(description, scope, criteria):
    if not _LANE_LINE.sub("", description, count=1).strip() or not scope:
        raise ValueError("run_queue 须明确任务内容和修改范围")
    _validate_run_queue_acceptance(criteria)


def _validate_run_queue_acceptance(criteria):
    if (not criteria or any(check.method == "manual" or not criterion_executable(check) for check in criteria)
            or len({check.id for check in criteria}) != len(criteria)):
        raise ValueError("run_queue 须提供可自动验收且 ID 唯一的断言")


def _stored_lane(policy):
    if "lane" in policy:
        return policy["lane"]
    if policy.get("manual_gate"):
        return "external_wait"
    if policy.get("deferred_scope"):
        return "roadmap"
    return None


def repository_context(project):
    root = Path(project["repo_path"])
    try:
        if (
            Path(git(root, "rev-parse", "--show-toplevel").decode().strip()).resolve()
            != root.resolve()
        ):
            return {"status": "unavailable"}
        refs = {}
        for key, ref in (
            ("integration", "refs/heads/" + project["integration_branch"]),
            ("checkout", "HEAD"),
        ):
            try:
                refs[key] = (
                    git(root, "rev-parse", "--verify", ref + "^{commit}")
                    .decode()
                    .strip()
                )
            except CalledProcessError:
                refs[key] = None
        commit = refs["integration"] or refs["checkout"]
        entries = (
            git(root, "ls-tree", "--name-only", "-z", commit).split(b"\0")[:-1]
            if commit
            else []
        )
        changes = git(
            root,
            "status",
            "--porcelain=v1",
            "--no-renames",
            "-z",
            "--untracked-files=normal",
        ).split(b"\0")[:-1]
        return {
            "status": "committed" if commit else "no_commit",
            **refs,
            "root": str(root),
            "root_entries": [item.decode(errors="replace") for item in entries[:60]],
            "root_entry_count": len(entries),
            "working_changes": [item.decode(errors="replace") for item in changes[:60]],
            "working_change_count": len(changes),
        }
    except (OSError, CalledProcessError, TimeoutExpired):
        return {"status": "unavailable"}


def project_tasks(db, project):
    return db.execute(
        f"""SELECT * FROM tasks WHERE project_id=? AND {VISIBLE}
                         ORDER BY id""",
        (project,),
    ).fetchall()


def focus_for(task, policy):
    if policy.get("focus") in FOCUS:
        return policy["focus"]
    title = task["title"].lower()
    kind = policy.get("deliverable")
    if task["archetype"] == "human" or task["state"] == "WaitingHuman":
        return "decision"
    if kind in ("computer", "readback") or any(
        word in title for word in ("真机", "联调", "正式验收", "真实测试")
    ):
        return "live"
    if any(word in title for word in ("单测", "单元测试", "unit test")):
        return "unit"
    if kind in ("file", "text") or any(
        word in title for word in ("文档", "说明", "readme")
    ):
        return "docs"
    if kind == "browser" or any(
        word in title for word in ("界面", "页面", "视觉", "ui ")
    ):
        return "interface"
    return "implementation"


def edge_contract(link):
    return {
        "from": link["from"], "to": link["to"], "kind": link["kind"], "reason": link["reason"],
        **({"input": link["declared_input"]} if "declared_input" in link else {}),
        **({"consumes": link["consumes"]} if "consumes" in link else {}),
    }


def snapshot(db, project):
    tasks = [row for row in project_tasks(db, project) if row["state"] != "Cancelled"]
    policies = {row["id"]: json.loads(row["policy_override_json"]) for row in tasks}
    nodes = {
        public_key(row["id"]): {
            "title": task_display_title(row, policies[row["id"]]),
            "focus": focus_for(row, policies[row["id"]]),
            "group": _stored_group(row),
            "optional": policies[row["id"]].get("project_optional", False),
            "state": row["state"],
            **({"lane": lane} if (lane := _stored_lane(policies[row["id"]])) else {}),
            **{flag: True for flag in ("manual_gate", "deferred_scope")
               if policies[row["id"]].get(flag)},
            "parent": public_key(row["parent_task_id"])
            if row["parent_task_id"]
            else None,
            "editable": editable(row, policies[row["id"]]),
            "scope": json.loads(row["write_scope_json"]),
            "artifact": business_text(
                policies[row["id"]].get("plan_step", {}).get("output", ""), ""
            ),
            "architecture": business_text(
                policies[row["id"]].get("plan_step", {}).get("architecture", ""), ""
            ),
        }
        for row in tasks
    }
    links = [
        {
            "from": public_key(source),
            "to": public_key(target),
            "kind": kind,
            **({"input": input_kind, "decision": decision} if decision is not None else {}),
            **({"declared_input": policies[target]["dependency_inputs"][source]}
               if source in policies[target].get("dependency_inputs", {}) else {}),
            **({"consumes": business_text(consumes, "")}
               if (consumes := policies[target].get("dependency_consumes", {}).get(source)) else {}),
            "reason": business_text(
                policies[target].get("dependency_reasons", {}).get(source, ""), ""
            ),
        }
        for target, source, kind, input_kind, decision in db.execute(
            f"""SELECT d.task_id,d.blocker_task_id,d.relation_type,
                       CASE WHEN d.relation_type IN ({BLOCKING}) THEN {dependency_input_sql()} END,
                       CASE WHEN d.relation_type IN ({BLOCKING}) THEN {dependency_decision_sql()} END
                FROM task_dependencies d JOIN tasks t ON t.id=d.task_id
                JOIN tasks b ON b.id=d.blocker_task_id WHERE t.project_id=? ORDER BY 1,2,3""",
            (project,),
        )
        if target in policies and (source in policies or decision is not None)
    ]
    revision = _digest([edge_contract(link) for link in links], [
        (row["id"], row["spec_version"], row["title"], node["state"], node["editable"],
         policies[row["id"]].get("focus"), node["optional"], node["group"], node.get("lane"))
        for row, node in zip(tasks, nodes.values(), strict=True)
    ])
    groups = sorted({node["group"] for node in nodes.values() if node["group"]})
    active_groups = Counter(node["group"] for node in nodes.values() if _active(node["state"]))
    return {
        "revision": revision, "nodes": nodes, "links": links, "groups": groups,
        "active_total": active_groups.total(),
        "ungrouped_active_count": active_groups[None],
        "group_stats": [{"group": group, "active_count": active_groups[group]} for group in groups],
    }


def _active(state):
    return state not in ("Done", "Cancelled")


def _stored_group(task):
    try:
        return _group(task["group"])
    except ValueError:
        return None


def _group(value):
    if value is None or isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, str) and value.strip().casefold() in _GROUP_SENTINELS:
        raise ValueError("分组不能使用英文占位值，请填写中文业务分组名")
    if not isinstance(value, str) or len(value) > 100 or not (group := business_text(value, "")):
        raise ValueError("分组须为空或 100 字以内的名称")
    return group


def _has_chinese_group(group):
    return bool(group and _HAN.search(group))


def _proposal_group(value, *, required=True):
    group = _group(value)
    if (required or group) and not _has_chinese_group(group):
        raise ValueError("请填写非空中文业务分组名")
    return group


def editable(row, policy):
    state = row["state"]
    status = policy.get("workspace_run", {}).get("status")
    return (
        state in ("Inbox", "Backlog", "Todo", "Ready", "Blocked")
        and status in (None, "queued")
        and not policy.get("plan_children")
        and not policy.get("execution_blocker")
    )


def resolve_task(tasks, value):
    for row in tasks:
        if public_key(row["id"]) == value:
            return row
    matches = [row for row in tasks if row["task_number"] and row["task_number"] == value]
    if len(matches) != 1:
        raise ValueError("无法定位唯一的项目任务：" + value)
    return matches[0]


def _check_edit_request(body, approver):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if (not isinstance(body, dict) or not isinstance(body.get("revision"), str)
            or not isinstance(body.get("key"), str) or not 1 <= len(body["key"]) <= 100):
        raise ValueError("invalid graph edit")
    scan_input(body)


def _edit_revision(db, project, body):
    signature = _digest(body)
    previous = db.execute(
        "SELECT signature,changes FROM project_graph_edits WHERE project_id=? AND key=?",
        (project, body["key"]),
    ).fetchone()
    if previous:
        if previous["signature"] != signature:
            raise VersionConflict("edit key used for a different change")
        return signature, json.loads(previous["changes"])
    if body["revision"] != snapshot(db, project)["revision"]:
        raise VersionConflict("graph changed")
    return signature, None


def _record_edit(db, project, body, signature, approver, now, changes):
    db.execute("INSERT INTO project_graph_edits VALUES (?,?,?,?,?,?)",
               (project, body["key"], signature, approver, now, _json(changes)))


def _check_edge(db, target, source, policy):
    if not editable(target, policy):
        raise StartUnavailable("该任务已有执行结果或正在运行，请通过任务修订调整前置")
    if source == target["id"]:
        raise StartUnavailable("任务不能依赖自身")
    if db.execute(
        """SELECT 1 FROM task_dependencies WHERE task_id=? AND blocker_task_id=?
           AND relation_type='contract_then_parallel'""", (target["id"], source),
    ).fetchone():
        raise StartUnavailable("该连线来自接口约定")


def _edit_edge(db, op, target, source, policy, change):
    reasons = policy.setdefault("dependency_reasons", {})
    inputs = policy.setdefault("dependency_inputs", {})
    if op == "add_edge":
        reason = change.get("reason", "")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 350:
            raise StartUnavailable("请写明后项开工要用到的产物")
        if change.get("input", "delivery") not in ("delivery", "behavior"):
            raise ValueError("invalid dependency input")
        _link(db, target, source)
        reasons[source] = reason.strip()
        if "input" in change:
            inputs[source] = change["input"]
    elif op == "remove_edge":
        db.execute(
            """DELETE FROM task_dependencies WHERE task_id=? AND blocker_task_id=?
               AND relation_type='hard_blocks'""", (target, source),
        )
        reasons.pop(source, None)
        inputs.pop(source, None)
        policy.get("dependency_consumes", {}).pop(source, None)
    else:
        raise ValueError("invalid graph operation")


def _save_policy(db, task_id, policy):
    db.execute("UPDATE tasks SET policy_override_json=?,version=version+1 WHERE id=?",
               (_json(policy), task_id))


def _ensure_acyclic(db, project):
    try:
        _check_dependencies(db, project)
    except InvalidPlan as exc:
        raise StartUnavailable("这次变更会形成循环依赖") from exc


def save_graph(views, slug, body, approver):
    _check_edit_request(body, approver)
    if (set(body) != {"revision", "key", "changes"} or not isinstance(body["changes"], list)
            or not 1 <= len(body["changes"]) <= 50):
        raise ValueError("invalid graph edit")
    ledger = views.ledger
    with ledger._write() as db:
        project = views._project_row(db, slug)["id"]
        signature, previous = _edit_revision(db, project, body)
        if previous is not None:
            return snapshot(db, project)
        tasks = {public_key(row["id"]): row for row in project_tasks(db, project)
                 if row["state"] != "Cancelled"}
        policies = {}
        for change in body["changes"]:
            if not isinstance(change, dict):
                raise ValueError("invalid graph operation")
            op = change.get("op")
            reference = change.get("to", change.get("task"))
            if not isinstance(reference, str):
                raise ValueError("invalid graph task")
            target = tasks[reference]
            target_id = target["id"]
            policy = policies.setdefault(target_id, json.loads(target["policy_override_json"]))
            if op == "optional":
                if not isinstance(change.get("value"), bool):
                    raise ValueError("invalid optional flag")
                policy["project_optional"] = change["value"]
            elif op == "focus":
                if change.get("focus") not in FOCUS:
                    raise ValueError("invalid focus")
                policy["focus"] = change["focus"]
            elif op in ("group", "set_group"):
                if "group" not in change and "value" not in change:
                    raise ValueError("missing group")
                policy["group"] = _group(change.get("group", change.get("value")))
            elif op in ("add", "remove"):
                if not isinstance(change.get("from"), str):
                    raise ValueError("invalid prerequisite task")
                source = tasks[change["from"]]["id"]
                _check_edge(db, target, source, policy)
                _edit_edge(db, op + "_edge", target_id, source, policy, change)
            else:
                raise ValueError("invalid graph operation")
        _ensure_acyclic(db, project)
        for task_id, policy in policies.items():
            _save_policy(db, task_id, policy)
        _record_edit(db, project, body, signature, approver, _timestamp(ledger._clock()), body["changes"])
        return snapshot(db, project)


_PROPOSAL_BLOCK = re.compile(r"^\s*```json[ \t]*\r?\n(.*?)^\s*```[ \t]*$", re.M | re.S | re.I)
_ORDER = {"reopen_task": 0, "create_task": 0, "set_lane": 0, "set_group": 1,
          "remove_edge": 1, "add_edge": 1, "archive_task": 2}
_ARCHIVABLE = {"Inbox", "Backlog", "Todo", "Ready", "InReview", "Blocked", "WaitingHuman", "Done"}


def parse_proposal(report):
    for block in _PROPOSAL_BLOCK.finditer(report):
        try:
            value = json.loads(block[1])
        except ValueError:
            continue
        if isinstance(value, list):
            return value
    return []


def _current_tasks(db, project):
    return [row for row in project_tasks(db, project) if row["state"] != "Cancelled"]


def project_awareness(db, project, ledger):
    graph = snapshot(db, project["id"])
    tasks = []
    for row in _current_tasks(db, project["id"]):
        tasks.append({
            "key": public_key(row["id"]),
            "task_number": row["task_number"],
            "goal": business_text(row["raw_request"], "")[:380],
        })
    assets = asdict(project_assets(
        BotStore(ledger.path.parent / "bots"), project["slug"], project_id=project["id"],
        client_scope=project["client_scope"], repo_path=project["repo_path"],
    ))
    if facts := receipt_facts(ledger, project["id"], project["client_scope"]):
        assets["verification_facts"] = facts
    return {
        "graph": graph, "tasks": tasks, "repository": repository_context(project),
        "project_assets": assets, "review_guidance": PROJECT_REVIEW,
        "board_proposal_guidance": BOARD_PROPOSAL_GUIDANCE,
    }


def _resolve_proposal_task(tasks, reference):
    if not isinstance(reference, str) or not reference.strip():
        raise ValueError("提案须指定任务卡号或完整 key")
    for row in tasks:
        if row["id"] == reference:
            return row
    return resolve_task(tasks, reference)


def _idle(db, row, policy):
    return (
        policy.get("workspace_run", {}).get("status") not in WORKSPACE_OCCUPIED
        and not db.execute(
            """SELECT 1 FROM runs WHERE task_id=? AND is_drill=0
               AND dispatch_state IN (?,?,?,?) LIMIT 1""",
            (row["id"], *NATIVE_OCCUPIED),
        ).fetchone()
    )


def _reopen_state(policy):
    lane = _stored_lane(policy)
    return TASK_LANES[lane][0] if lane in ("external_wait", "roadmap") else "Ready"


def _reopened_policy(policy):
    policy = policy.copy()
    if job := policy.pop("workspace_run", None):
        policy["execution_history"] = [*policy.get("execution_history", []), job]
    for field in ("execution_blocker", "recovery_analysis", "review_resume", "retry_context",
                  "retry_candidate", "start_request", "repair_attempt", "manual_closeout",
                  "pending_delivery"):
        policy.pop(field, None)
    if hold := policy.pop("automation_hold", None):
        policy["automation_hold_history"] = [*policy.get("automation_hold_history", []), hold]
    return policy


def _required_text(action, field, limit):
    value = action.get(field)
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
        raise ValueError(f"{field} 须为 1–{limit} 字的正文")
    return value.strip()


def _proposal_write_scope(paths):
    if not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths):
        raise ValueError("新卡修改范围须为非空的仓库相对路径列表")
    normalized = []
    for path in paths:
        path = path.strip().strip("`").strip()
        path = re.sub(r"^(?:\./)+", "", path)
        if re.match(r"^[A-Za-z]:", path):
            raise ValueError("新卡修改范围须为仓库相对路径")
        normalized.append(path.rstrip("/"))
    return write_paths(normalized)


def _prepare_action(db, tasks, action, reopening):
    op = action.get("op")
    if not isinstance(op, str) or op not in _ORDER:
        raise ValueError("未知的重规划操作")
    scan_input(action)
    action["reason"] = _required_text(action, "reason", 350 if op == "add_edge" else 500)
    if op == "create_task":
        action["title"] = _required_text(action, "title", 600)
        if not business_text(action["title"], ""):
            raise ValueError("新卡标题须描述可读的业务结果")
        action["description"] = _required_text(action, "description", 12000)
        action["group"] = _proposal_group(action.get("group"))
        lane = task_lane(action)
        if lane is not None:
            action["lane"] = lane
        parked = lane in ("external_wait", "roadmap")
        paths = action.get("write_scope", [] if parked else None)
        action["write_scope"] = [] if parked and paths == [] else _proposal_write_scope(paths)
        acceptance = action.get("acceptance", [] if parked else None)
        if not isinstance(acceptance, list) or (lane is None and not acceptance):
            raise ValueError("新卡须提供 Phase 1 验收断言")
        criteria = [Criterion.model_validate_json(_json(item)) for item in acceptance]
        if (not all(map(criterion_executable, criteria))
                or len({criterion.id for criterion in criteria}) != len(criteria)):
            raise ValueError("新卡验收断言须具体且 ID 唯一")
        if lane == "run_queue":
            validate_run_queue(action["description"], action["write_scope"], criteria)
        action["acceptance"] = acceptance
        return None, None

    edge = op in ("add_edge", "remove_edge")
    reference = action.get("to" if edge else "task")
    if op == "set_lane" and reference is None:
        reference = action.get("task_number")
    row = _resolve_proposal_task(tasks, reference)
    policy = json.loads(row["policy_override_json"])
    if edge:
        source = _resolve_proposal_task(tasks, action.get("from"))["id"]
        if row["id"] in reopening:
            _check_edge(db, {**dict(row), "state": reopening[row["id"]]}, source, _reopened_policy(policy))
        else:
            _check_edge(db, row, source, policy)
        if action.get("input", "delivery") not in ("delivery", "behavior"):
            raise ValueError("invalid dependency input")
        return row, source

    if op == "reopen_task":
        target_state = _reopen_state(policy)
        if action.get("target_state", target_state) not in ("Ready", target_state):
            raise ValueError("重开后的状态由原分类决定")
        action["target_state"] = target_state
        if row["state"] != "Done" or not _idle(db, row, policy):
            raise StartUnavailable("仅可重开已完成且没有运行的任务")
        if policy.get("plan_children"):
            raise StartUnavailable("已有子计划的任务请通过计划修订重新打开")
    elif op == "set_lane":
        lane = action.get("lane")
        if not isinstance(lane, str) or lane not in TASK_LANES:
            raise ValueError("lane 须为 run_queue、external_wait 或 roadmap")
        if row["state"] not in _ARCHIVABLE or not _idle(db, row, policy) or policy.get("plan_children"):
            raise StartUnavailable("仅可调整当前没有运行且没有子计划的任务分类")
        if lane == "run_queue":
            _proposal_write_scope(json.loads(row["write_scope_json"]))
            criteria = [Criterion.model_validate_json(_json(item))
                        for item in json.loads(row["acceptance_criteria_json"])]
            _validate_run_queue_acceptance(criteria)
    elif op == "archive_task":
        if row["state"] not in _ARCHIVABLE or not _idle(db, row, policy):
            raise StartUnavailable("仅可归档当前没有运行的任务")
    elif op == "set_group":
        if "group" not in action:
            raise ValueError("缺少分组，请填写中文业务分组名")
        action["group"] = group = _proposal_group(
            action["group"], required=_active(row["state"]) or row["id"] in reopening,
        )
        current = row["group"]
        if group is None:
            unchanged = current is None or isinstance(current, str) and not current.strip()
        else:
            unchanged = group == _stored_group(row)
        if unchanged:
            return None, None
    return row, None


def _proposal_batch(db, project, tasks, actions):
    prepared = [[normalize_action(item), None, None, None] for item in actions]
    titles = {business_text(row["title"], "").casefold() for row in tasks}
    reopening = {}
    seen = {}
    for entry in sorted(prepared, key=lambda entry: entry[0].get("op") not in ("reopen_task", "set_lane")):
        action = entry[0]
        try:
            row, source = _prepare_action(db, tasks, action, reopening)
            operation = action["op"]
            if operation == "create_task":
                title = business_text(action["title"], "").casefold()
                if title in titles:
                    raise ValueError("已有同名任务，请复用已有卡")
                titles.add(title)
            if operation == "set_group" and row is None:
                # Keep the report's index, but leave the target unset for a no-op.
                continue
            if source is not None:
                operation = "edge"
            elif operation in ("reopen_task", "archive_task", "set_lane"):
                operation = "state"
            resource = (operation, row["id"], source) if row else None
            if resource and resource in seen:
                if operation == "set_group" and seen[resource]["group"] == action["group"]:
                    continue
                raise ValueError("同一批提案重复操作同一任务或连线")
            if resource:
                seen[resource] = action
            if action["op"] == "reopen_task":
                reopening[row["id"]] = action["target_state"]
            elif action["op"] == "set_lane" and row["state"] == "Done":
                reopening[row["id"]] = TASK_LANES[action["lane"]][0]
            entry[1:3] = row, source
        except ValueError as exc:
            entry[3] = str(exc).splitlines()[0]

    _check_proposal_dependencies(db, project, prepared)
    return prepared


def _group_coverage(tasks, batch):
    archived, reopened, groups = set(), set(), {}
    active_total = 0
    for action, row, _, reason in batch:
        if reason:
            continue
        if action["op"] == "create_task":
            active_total += 1
        elif row is not None:
            if action["op"] == "archive_task":
                archived.add(row["id"])
            elif action["op"] in ("reopen_task", "set_lane"):
                reopened.add(row["id"])
            elif action["op"] == "set_group":
                groups[row["id"]] = action["group"]

    ungrouped = []
    for row in tasks:
        task_id = row["id"]
        if task_id in archived or not (_active(row["state"]) or task_id in reopened):
            continue
        active_total += 1
        policy = json.loads(row["policy_override_json"])
        group = groups[task_id] if task_id in groups else _stored_group(row)
        if not _has_chinese_group(group):
            ungrouped.append({
                "task": public_key(task_id),
                "task_number": row["task_number"],
                "title": task_display_title(row, policy),
            })
    return {
        "active_total": active_total,
        "ungrouped_active_count": len(ungrouped),
        "ungrouped_tasks": ungrouped,
        "warning": f"还有 {len(ungrouped)} 张活跃卡缺少中文业务分组，请补齐。" if ungrouped else None,
    }


def _check_proposal_dependencies(db, project, prepared):
    edges = {
        (target, source, kind)
        for target, source, kind in db.execute(
            """SELECT d.task_id,d.blocker_task_id,d.relation_type FROM task_dependencies d
               JOIN tasks t ON t.id=d.task_id
               WHERE t.project_id=? AND t.state!='Cancelled'
                 AND d.relation_type IN ('hard_blocks','contract_then_parallel','parent_rollup')""",
            (project,),
        )
    }
    applicable = [entry for entry in prepared if entry[1] is not None and not entry[3]]
    for action, row, source, _ in applicable:
        if action["op"] == "remove_edge":
            edges.discard((row["id"], source, "hard_blocks"))
    for action, row, source, _ in applicable:
        if action["op"] == "add_edge":
            edges.add((row["id"], source, "hard_blocks"))
    blockers = {}
    for target, source, _ in edges:
        blockers.setdefault(target, set()).add(source)
    archiving = {entry[1]["id"]: entry for entry in applicable if entry[0]["op"] == "archive_task"}

    # An archived prerequisite would leave its surviving dependents blocked
    # while the prerequisite disappears from the graph.
    survivors = set(blockers) - archiving.keys()
    while blocked := ({source for target in survivors for source in blockers[target]} & archiving.keys()):
        survivors = blocked & blockers.keys()
        for task_id in blocked:
            archiving.pop(task_id)[3] = "其他任务仍依赖这张卡，请先移除对应前置关系"

    for entry in applicable:
        action, row, source, _ = entry
        if action["op"] != "add_edge":
            continue
        pending, visited = [source], set()
        while pending:
            current = pending.pop()
            if current == row["id"]:
                entry[3] = "这次变更会形成循环依赖"
                break
            if current not in visited:
                visited.add(current)
                pending.extend(blockers.get(current, ()))
        if source in archiving or row["id"] in archiving:
            entry[3] = "不能为本批归档的任务新增前置关系"


def _close_old_gates(db, task_id):
    db.execute("""UPDATE decision_gates SET status='expired' WHERE task_id=?
                  AND status IN ('open','approved','awaiting_execution')""", (task_id,))


def _discard_unstarted_queue(db, row, policy):
    job = policy.get("workspace_run") or {}
    start = policy.get("start_request") or {}
    if (job.get("status") or start.get("status")) != "queued":
        return
    key = job.get("key") or start.get("key")
    # A queued workspace request may already have a reserved thread key.
    reserved = workspace_request(row, row["project_id"], key, {})["thread"] if key else None
    if any(item.get("run") or item.get("resume_worktree") or item.get("attempt")
           or item.get("thread") not in (None, reserved) for item in (job, start)):
        return
    if db.execute("SELECT 1 FROM runs WHERE task_id=? AND spec_version=? AND is_drill=0",
                  (row["id"], row["spec_version"])).fetchone():
        return
    policy.pop("workspace_run", None)
    policy.pop("start_request", None)
    policy.pop("workspace_release_drain", None)


def _change_task_state(db, row, action, approver, now):
    policy = json.loads(row["policy_override_json"])
    op = action["op"]
    reopening = op == "reopen_task" or (op == "set_lane" and row["state"] == "Done")
    archetype = row["archetype"]
    if op == "set_lane":
        previous_lane = _stored_lane(policy)
        target, archetype = _apply_lane(policy, action["lane"])
        if action["lane"] != "run_queue":
            _discard_unstarted_queue(db, row, policy)
            if job := policy.pop("workspace_run", None):
                policy.setdefault("execution_history", []).append(job)
            policy["board_reopen_requires_start"] = True
        elif previous_lane != "run_queue":
            policy.pop("board_reopen_requires_start", None)
    elif reopening:
        target = _reopen_state(policy)
        lane = _stored_lane(policy)
        # Reopening must not turn an inferred roadmap lane into an explicit deferral.
        if lane and (lane != "roadmap" or policy.get("deferred_scope")):
            _, archetype = _apply_lane(policy, lane)
    else:
        target = "Cancelled"
    record = {"kind": "task_reopened" if reopening else "task_archived",
              "task_id": row["id"], "spec_version": row["spec_version"],
              "reason": action["reason"], "operator": approver, "before": row["state"],
              "after": target, "recorded_at": now}
    if reopening:
        policy = _reopened_policy(policy)
        policy["board_reopen_requires_start"] = True
        revision_id = uuid4().hex
        db.execute("INSERT INTO task_revisions VALUES (?,?,?,?,?,?,?)",
                   (revision_id, row["id"], row["spec_version"] + 1, approver,
                    action["reason"], _json(record), now))
        db.execute("""INSERT INTO activity_events
                      (task_id,spec_version,source,source_id,kind,occurred_at,priority)
                      VALUES (?,?,'revision',?,'delivery_reopened',?,?)""",
                   (row["id"], row["spec_version"] + 1, revision_id, now, row["priority"]))
    elif op == "archive_task":
        policy["archive"] = record
        if job := policy.pop("workspace_run", None):
            policy.setdefault("execution_history", []).append(job)
        if start := policy.pop("start_request", None):
            policy["archived_start_request"] = start
    _close_old_gates(db, row["id"])
    if reopening or op == "archive_task":
        db.execute("INSERT INTO audit_reports VALUES (?,?,?,?,?)",
                   (uuid4().hex, row["project_id"], now[:10], _json(record), now))
    db.execute("""UPDATE tasks SET state=?,archetype=?,spec_version=spec_version+?,policy_override_json=?,
                  version=version+1,updated_at=?,completed_at=NULL WHERE id=?""",
               (target, archetype, int(reopening), _json(policy), now, row["id"]))
    return target


def complete_external_wait(views, slug, task_key, payload, approver):
    if not approver:
        raise ApprovalDenied("read-only workbench")
    if not isinstance(payload, dict) or payload.keys() != {"receipt"}:
        raise ValueError("须提交外部等待回执")
    note = _required_text(payload, "receipt", 2000)
    scan_input(note)
    from ..inbox.business import close_external_wait

    ledger = views.ledger
    with ledger._write() as db:
        project = views._project_row(db, slug)
        row = _resolve_proposal_task(_current_tasks(db, project["id"]), task_key)
        policy = json.loads(row["policy_override_json"])
        if _stored_lane(policy) != "external_wait":
            raise StartUnavailable("仅外部等待任务可以凭回执完成")
        if row["state"] == "Done":
            record = policy.get("manual_closeout", {})
            if record.get("lane") == "external_wait" and record.get("note") == note:
                return {"task": public_key(row["id"]), "state": "Done", "receipt": record}
            raise StartUnavailable("这张任务卡已完成")
        if not _idle(db, row, policy):
            raise StartUnavailable("请先停止任务运行，再提交外部等待回执")
        if db.execute(
            """SELECT 1 FROM decision_gates WHERE task_id=? AND spec_version=? AND status='open'
                 AND json_type(scope_json, '$.business_choice')='object'""",
            (row["id"], row["spec_version"]),
        ).fetchone():
            raise StartUnavailable("请先在待我拍板中选择业务选项")
        _close_old_gates(db, row["id"])
        record = close_external_wait(db, row, policy, approver, note, _timestamp(ledger._clock()))
        return {"task": public_key(row["id"]), "state": "Done", "receipt": record}


def _create_tasks(db, project, batch, entries, now):
    numbers = allocate_task_numbers(db, project["id"], len(entries))
    for (index, action), number in zip(entries, numbers, strict=True):
        task_id = _digest("graph_proposal_task", project["id"], batch, index)
        title, description = action["title"], action["description"]
        kind = classify(title, description, action)
        policy = {"task_number": number, "group": action["group"], "task_type": kind,
                  "execution_mode": "implementation", "first_submitted_at": now,
                  "chat_signature": _digest(action),
                  "delivery_batch": _digest("graph_proposal_batch", project["id"], batch)}
        lane = action.get("lane")
        state, archetype = _apply_lane(policy, lane) if lane else TASK_LANES[None][:2]
        db.execute(
            """INSERT INTO tasks(id,project_id,title,raw_request,description,client_scope,state,archetype,
               policy_override_json,acceptance_criteria_json,required_capabilities_json,
               updated_at,human_brief_json,write_scope_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (task_id, project["id"], title, description, description, project["client_scope"], state, archetype,
             _json(policy), _json(action["acceptance"]), _json([kind]), now,
             _json(generate_brief(title, description)), _json(action["write_scope"])),
        )
        yield index, task_id, {"task": public_key(task_id), "task_number": number, "state": state}


def _selected_actions(db, project, body, analysis_state):
    if "actions" in body:
        return list(enumerate(body["actions"]))
    key = body.get("proposal_key", body.get("analysis_key"))
    proposal = _load_proposal(db, project, key, analysis_state, analysis_only="analysis_key" in body)
    if proposal["revision"] != body["revision"]:
        raise VersionConflict("proposal describes a different graph")
    if proposal["status"] != "done" or not proposal["report_complete"]:
        raise StartUnavailable("提案尚未准备完成")
    actions = proposal["actions"]
    if max(body["selected_indices"]) >= len(actions):
        raise ValueError("selected proposal index does not exist")
    return [(index, actions[index]) for index in body["selected_indices"]]


def apply_proposal(views, slug, body, approver):
    from .task_edits import schedule_human_briefs

    _check_edit_request(body, approver)
    references = {"revision", "key", "selected_indices"}
    if set(body) in (references | {"analysis_key"}, references | {"proposal_key"}):
        indices = body["selected_indices"]
        if (not isinstance(body.get("proposal_key", body.get("analysis_key")), str)
                or not isinstance(indices, list) or not 1 <= len(indices) <= MAX_ACTIONS
                or any(type(index) is not int or index < 0 for index in indices)
                or len(set(indices)) != len(indices)):
            raise ValueError("invalid proposal selection")
    elif (set(body) != {"revision", "key", "actions"} or not isinstance(body["actions"], list)
          or not 1 <= len(body["actions"]) <= MAX_ACTIONS):
        raise ValueError("invalid proposal request")

    ledger = views.ledger
    with ledger._write() as db:
        project_id = views._project_row(db, slug)["id"]
        signature, previous = _edit_revision(db, project_id, body)
        if previous is not None:
            return previous["result"]
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        selected = _selected_actions(db, project_id, body, views.analysis_state)
        prepared = _proposal_batch(db, project_id, _current_tasks(db, project_id), [item for _, item in selected])
        entries = [(index, *entry) for (index, _), entry in zip(selected, prepared, strict=True)]
        for index, _, _, _, reason in entries:
            if reason:
                raise StartUnavailable(f"提案第 {index + 1} 项：{reason}")
        entries = [entry for entry in entries if entry[1]["op"] != "set_group" or entry[2] is not None]

        now = _timestamp(ledger._clock())
        new_tasks = list(_create_tasks(db, project, body["key"], [
            (index, action) for index, action, _, _, _ in entries if action["op"] == "create_task"
        ], now))
        created = {index: receipt for index, _, receipt in new_tasks}
        applied = []
        for index, action, row, source, _ in sorted(entries, key=lambda entry: _ORDER[entry[1]["op"]]):
            op = action["op"]
            result = {"index": index, "op": op}
            if op == "create_task":
                result.update(created[index])
            elif op in ("reopen_task", "archive_task", "set_lane"):
                # Earlier actions in the same transaction may have updated the policy.
                row = db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
                state = _change_task_state(db, row, action, approver, now)
                result.update(task=public_key(row["id"]), state=state)
                if op == "set_lane":
                    result["lane"] = action["lane"]
            else:
                target = row["id"]
                policy = json.loads(db.execute(
                    "SELECT policy_override_json FROM tasks WHERE id=?", (target,),
                ).fetchone()[0])
                if op == "set_group":
                    policy["group"] = action["group"]
                    result.update(task=public_key(target), group=action["group"])
                else:
                    _edit_edge(db, op, target, source, policy, action)
                    result.update({"from": public_key(source), "to": public_key(target)})
                _save_policy(db, target, policy)
            applied.append(result)
        _ensure_acyclic(db, project_id)
        result = {"revision": snapshot(db, project_id)["revision"],
                  "applied": sorted(applied, key=lambda item: item["index"])}
        _record_edit(db, project_id, body, signature, approver, now,
                     {"actions": [entry[1] for entry in entries], "result": result})
    schedule_human_briefs(ledger, [(task_id, 1) for _, task_id, _ in new_tasks])
    return result


def _analysis_proposal(row, analysis_state):
    policy = json.loads(row["policy_override_json"])
    job = policy["workspace_run"]
    full_report = analysis_report(job, analysis_state, complete_only=True)
    report = full_report or analysis_report(job)
    return {
        "key": public_key(row["id"]), "revision": policy["graph_revision"],
        "status": job["status"], "thread": job["thread"], "source": "graph_analysis",
        "report": report or job.get("reason", ""), "report_complete": bool(full_report),
        "actions": parse_proposal(report),
    }


def _load_proposal(db, project, key, analysis_state=None, *, analysis_only=False):
    if not analysis_only:
        row = db.execute(
            "SELECT * FROM board_proposals WHERE project_id=? AND key=?", (project, key),
        ).fetchone()
        if row is not None:
            return {
                "key": key, "revision": row["revision"], "status": "done", "thread": None,
                "source": "shape", "report": row["report"], "report_complete": True,
                "actions": json.loads(row["actions"]),
            }
    db.create_function("graph_public_key", 1, public_key, deterministic=True)
    row = db.execute(
        """SELECT id,policy_override_json FROM tasks WHERE project_id=? AND source_type='graph_analysis'
           AND source_ref IS NULL AND state!='Cancelled' AND (NOT ? OR state='Done')
           AND graph_public_key(id)=?""",
        (project, analysis_only, key),
    ).fetchone()
    if row is None:
        raise KeyError(key)
    return _analysis_proposal(row, analysis_state)


def _proposal_view(db, project, slug, revision, tasks, proposal):
    view = {field: value for field, value in proposal.items() if field != "actions"}
    batch = _proposal_batch(db, project, tasks, proposal["actions"]) if proposal["actions"] else []
    unavailable = None
    if view["status"] != "done":
        unavailable = "分析尚未完成"
    elif not view["report_complete"]:
        unavailable = "缺少完整分析正文"
    elif view["revision"] != revision:
        unavailable = "提案所用依赖图已更新，请重新预览"
    actions = []
    for action, task, _, reason in batch:
        if not reason and action["op"] == "set_group" and task is None:
            reason = "该分组已存在或在本批中重复，无需变更"
        reason = reason or unavailable
        actions.append({**action, "applicable": not reason, "blocked_reason": reason})
    return {
        **view, "preview_href": f"/autoloop#/projects/{slug}/proposal/{view['key']}",
        "proposal_actions": actions,
        "group_coverage": _group_coverage(tasks, batch) if not unavailable else None,
    }


def save_board_proposal(views, body, approver):
    validate_board_proposal(body)
    _check_edit_request(body, approver)
    slug = body["project"]
    with views.ledger._write() as db:
        project = views._project_row(db, slug)["id"]
        key = _digest("shape_board_proposal", project, body["key"])
        signature = _digest(body)
        revision = snapshot(db, project)["revision"]
        stored = db.execute(
            "SELECT signature FROM board_proposals WHERE project_id=? AND key=?", (project, key),
        ).fetchone()
        if stored is not None:
            if stored["signature"] != signature:
                raise VersionConflict("proposal key used for a different draft")
        else:
            if body["revision"] != revision:
                raise VersionConflict("graph changed")
            db.execute("INSERT INTO board_proposals VALUES (?,?,?,?,?,?)", (
                project, key, signature, revision, body.get("report", ""), _json(body["actions"]),
            ))
        return _proposal_view(db, project, slug, revision, _current_tasks(db, project),
                              _load_proposal(db, project, key))


def read_board_proposal(views, slug, key):
    with closing(views.ledger._connect()) as db:
        db.execute("BEGIN")
        project = views._project_row(db, slug)["id"]
        return _proposal_view(db, project, slug, snapshot(db, project)["revision"],
                              _current_tasks(db, project), _load_proposal(db, project, key, views.analysis_state))


def analyses(db, project, revision, analysis_state=None):
    rows = db.execute(
        """SELECT id,policy_override_json FROM tasks
           WHERE project_id=? AND source_type='graph_analysis' AND source_ref IS NULL
             AND state!='Cancelled' ORDER BY rowid DESC LIMIT 5""",
        (project,),
    ).fetchall()
    if not rows:
        return []
    slug = public_key(db.execute("SELECT slug FROM projects WHERE id=?", (project,)).fetchone()[0])
    tasks = _current_tasks(db, project)
    return [_proposal_view(db, project, slug, revision, tasks, _analysis_proposal(row, analysis_state))
            for row in rows]


def analyze_graph(views, slug, body, approver, runtime):
    if not approver or not runtime.get("workspace_sessions"):
        raise StartUnavailable("此工作台尚未启用项目会话")
    if not isinstance(body, dict) or set(body) not in ({"revision", "key", "task"}, {"revision", "key", "task", "goal"}):
        raise ValueError("invalid analysis request")
    goal = body.get("goal", "")
    if not isinstance(goal, str) or len(goal) > 1600:
        raise ValueError("invalid analysis goal")
    scan_input(body)
    if not isinstance(body["key"], str) or not 1 <= len(body["key"]) <= 100:
        raise ValueError("invalid analysis key")
    ledger = views.ledger
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        project_id = views._project_row(db, slug)["id"]
        project = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        task_id = _digest("graph_analysis", project_id, body["key"])
        if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            return {"key": public_key(task_id)}
        awareness = project_awareness(db, project, ledger)
        if body["revision"] != awareness["graph"]["revision"]:
            raise VersionConflict("graph changed")
        selected = resolve_task(_current_tasks(db, project_id), body["task"]) if body["task"] else None
    guidance = awareness.pop("review_guidance")
    awareness.pop("board_proposal_guidance")  # Included in GRAPH_ANALYSIS_OUTPUT.
    prompt = (
        guidance + "\n" + GRAPH_ANALYSIS_OUTPUT + "\n项目：" + project["name"]
        + "\n本次分析目标：" + (goal.strip() or "从项目资料归纳")
        + "\n下方为提交时的项目快照。仅对影响决定的卡用 autoloop_tasks(action=read) 读取原验收和最近回执。"
        "\n分析范围为整个项目。"
        + ("\n选中卡供参考：" + selected["title"] if selected else "")
        + "\n" + _json(awareness)
    )
    with ledger._write() as db:
        if db.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
            return {"key": public_key(task_id)}
        if body["revision"] != snapshot(db, project_id)["revision"]:
            raise VersionConflict("graph changed")
        job = workspace_request(
            {"id": task_id, "spec_version": 1}, project["id"], body["key"], GRAPH_ANALYSIS_PROFILE
        )
        policy = {
            "deliverable": "text",
            "graph_revision": body["revision"],
            "workspace_run": job,
        }
        db.execute(
            """INSERT INTO tasks(id, project_id, title, raw_request, client_scope, source_type,
                          state, updated_at, policy_override_json)
                      VALUES(?,?,?,?,?,'graph_analysis','Ready',?,?)""",
            (
                task_id,
                project["id"],
                "项目独立分析",
                prompt,
                project["client_scope"],
                _timestamp(ledger._clock()),
                _json(policy),
            ),
        )
        return {"key": public_key(task_id)}

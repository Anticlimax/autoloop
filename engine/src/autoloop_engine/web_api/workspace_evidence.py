"""Observe the target specified on a task card with a host-owned, read-only tool."""

import json
import re
import shutil
import subprocess
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from ..live_test.browser import (
    BrowserAssertionMismatch,
    BrowserUnavailable,
    observe_browser,
)
from ..planner.delivery_contract import workspace_contract
from .starts import StartUnavailable
from .viewmodels import public_key

_FIELDS = {
    "browser": {"title", "visibleText"},
    "computer": {"application", "title"},
    "readback": {
        "task.task_number",
        "task.title",
        "task.status_label",
        "state",
        "version",
    },
}


def validate_observations(criteria):
    if not isinstance(criteria, list):
        raise ValueError("observations must be a list")
    ids = set()
    for check in criteria:
        if not isinstance(check, dict) or set(check) != {
            "id",
            "method",
            "target",
            "field",
            "operator",
            "expected",
        }:
            raise ValueError("invalid observation")
        identifier, method, target = (check[key] for key in ("id", "method", "target"))
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[\w.-]{1,128}", identifier)
            or identifier in ids
        ):
            raise ValueError("invalid or duplicate observation id")
        ids.add(identifier)
        if (
            method not in _FIELDS
            or check["field"] not in _FIELDS[method]
            or not isinstance(target, str)
            or not target.strip()
        ):
            raise ValueError("invalid observation target or field")
        if method == "browser" and (
            urlsplit(target).scheme not in ("http", "https")
            or not urlsplit(target).hostname
        ):
            raise ValueError("expected a browser URL")
        if check["operator"] not in ("equals", "contains") or type(
            check["expected"]
        ) not in (str, int, bool):
            raise ValueError("invalid observation comparison")
        if isinstance(check["expected"], str) and not check["expected"].strip():
            raise ValueError("observation needs a concrete expected value")
        if check["operator"] == "contains" and not isinstance(check["expected"], str):
            raise ValueError("contains requires text")


def verify_workspace_evidence(criteria, tools, *, thread, run):
    assertions = []
    for check in criteria:
        rows = [
            r
            for r in tools
            if isinstance(r, dict)
            and r.get("id") == check["id"]
            and r.get("thread") == thread
            and r.get("run") == run
            and run
            and r.get("method") == check["method"]
            and r.get("target") == check["target"]
            and r.get("field") == check["field"]
        ]
        row = rows[-1] if rows else {}
        value, expected = row.get("value"), check["expected"]
        passed = (
            isinstance(value, str) and expected in value
            if check["operator"] == "contains"
            else type(value) is type(expected) and value == expected
        )
        passed = bool(row.get("item") and not row.get("issue") and not row.get("business_mismatch") and passed)
        mismatch = bool(row.get("item") and not row.get("issue") and not passed)
        assertions.append(
            {
                "id": check["id"],
                "channel": check["method"],
                "passed": passed,
                "item": row.get("item"),
                **({"retryable": True, "evidence": row.get("evidence")} if row.get("retryable") else {}),
                **({"failure_kind": "business", "actual": value, "expected": expected,
                    "target": check["target"], "evidence": row.get("evidence")} if mismatch else {}),
                **(
                    {}
                    if passed
                    else {
                        "issue": row.get("issue")
                        or (
                            "观察结果与原卡验收条件不符"
                            if row
                            else "缺少本次运行对指定目标的观察"
                        )
                    }
                ),
            }
        )
    return {
        "passed": bool(assertions) and all(a["passed"] for a in assertions),
        "assertions": assertions,
    }


def _tool(name, *args):
    binary = shutil.which(name) or str(Path.home() / ".local/bin" / name)
    completed = subprocess.run(
        [binary, *args], capture_output=True, text=True, timeout=25, check=True
    )
    return completed.stdout


def _window(check):
    result = json.loads(
        _tool(
            "cua-driver",
            "call",
            "list_windows",
            json.dumps({"app": check["target"], "on_screen_only": True}),
        )
    )
    body = (
        result.get("structuredContent", result) if isinstance(result, dict) else result
    )
    windows = body.get("windows", []) if isinstance(body, dict) else body
    visible = [
        w
        for w in windows
        if w.get("app_name") == check["target"] and w.get("layer") == 0
    ]
    if not visible:
        raise ValueError("未找到目标应用的可见窗口")
    window = max(visible, key=lambda w: w.get("z_index") or 0)
    return window["app_name" if check["field"] == "application" else "title"]


def _readback(views, slug, check):
    board = views.board(public_key(slug))
    for column in board["columns"]:
        for task in column["tasks"]:
            if check["target"] not in (task["task_key"], task.get("task_number")):
                continue
            value = views.task_detail(task["task_key"])
            for key in check["field"].split("."):
                value = value[key]
            return value
    raise ValueError("当前项目没有对应业务记录")


def observe(views, payload, *, recheck=False):
    phase = "checking" if recheck else "running"
    thread, identifier = payload.get("thread"), payload.get("observation")
    with closing(views.ledger._connect()) as db:
        row = db.execute(
            """SELECT t.id,t.spec_version,t.policy_override_json,p.slug,p.policy_json
                FROM tasks t JOIN projects p ON p.id=t.project_id
                WHERE json_extract(t.policy_override_json,'$.workspace_run.thread')=?""",
            (thread,),
        ).fetchone()
    if not row:
        raise StartUnavailable("当前会话没有已绑定的任务")
    policy = workspace_contract(row, json.loads(row["policy_override_json"]), row["policy_json"])
    job = policy["workspace_run"]
    check = next(
        (c for c in policy.get("observations", []) if c["id"] == identifier), None
    )
    if not check or not job.get("run") or job["status"] != phase:
        raise StartUnavailable("本次运行没有此观察项，或运行已经结束")
    receipt = {k: check[k] for k in ("id", "method", "target", "field")}
    receipt.update(thread=thread, run=job["run"], item=uuid4().hex)
    try:
        if check["method"] == "browser":
            evidence = views.ledger.path.parent / "browser-observations" / receipt["item"]
            receipt["evidence"] = str(evidence / "receipt.json")
            value = observe_browser(check, evidence)
        elif check["method"] == "computer":
            value = _window(check)
        else:
            value = _readback(views, row["slug"], check)
        # Only persist the value needed for this assertion, never a full UI dump.
        if (
            isinstance(value, str)
            and check["operator"] == "contains"
            and check["expected"] in value
        ):
            value = check["expected"]
        if isinstance(value, str) and len(value) > max(
            512, len(str(check["expected"]))
        ):
            receipt["issue"] = "实际文本与预期不匹配"
        else:
            receipt["value"] = value
    except BrowserAssertionMismatch as exc:
        receipt["value"] = exc.actual
        receipt["business_mismatch"] = True
    except BrowserUnavailable as exc:
        receipt["issue"] = str(exc)
        receipt["retryable"] = True
    except (OSError, subprocess.SubprocessError, KeyError, ValueError) as exc:
        receipt["issue"] = (
            str(exc)
            if isinstance(exc, ValueError)
            else f"读取目标失败（{type(exc).__name__}）"
        )
    with views.ledger._write() as db:
        current = db.execute(
            "SELECT policy_override_json FROM tasks WHERE id=?", (row["id"],)
        ).fetchone()
        policy = json.loads(current[0])
        job = policy["workspace_run"]
        if (
            job.get("run") != receipt["run"]
            or job["thread"] != thread
            or job["status"] != phase
        ):
            raise StartUnavailable("任务运行已经变更")
        job["observed"] = [
            r for r in job.get("observed", []) if r["id"] != identifier
        ] + [receipt]
        db.execute(
            "UPDATE tasks SET policy_override_json=? WHERE id=?",
            (json.dumps(policy, ensure_ascii=False), row["id"]),
        )
    return {"observation": receipt}

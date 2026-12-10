"""Recover a stopped candidate whose historical pytest run failed in setup."""

import re
from pathlib import Path


def stopped_environment_candidate(ledger, row, policy, head):
    stopped = policy.get("workspace_run", {})
    delivery = policy.get("first_delivery", {})
    matches = [attempt for attempt in policy.get("execution_history", ())
               if attempt.get("head") == head and attempt.get("run") == delivery.get("run")]
    if (row["state"] != "Blocked" or policy.get("automation_hold") or row["archive"]
            or stopped.get("status") != "stopped" or stopped.get("repair_head") != head
            or delivery.get("head") != head or len(matches) != 1):
        raise ValueError("历史回执与停止的原候选不一致")
    [original] = matches
    start = policy.get("start_request", {})
    if (not start.get("key") or original.get("key") != start["key"]
            or stopped.get("key") != "repair-" + start["key"]
            or original.get("candidate_spec_version") != row["spec_version"]
            or original.get("status") != "failed" or not original.get("thread") or not original.get("base")
            or original.get("thread") != stopped.get("thread") or not original.get("evidence")):
        raise ValueError("原候选缺少同规格的历史独验回执")
    evidence = Path(original["evidence"]).resolve()
    if not evidence.is_relative_to(ledger.path.parent.resolve() / "workspace-reviews"):
        raise ValueError("历史日志不在工作区独验目录")
    with evidence.open(encoding="utf-8", errors="replace") as log:
        # This older host recorded an exit code from pytest as a business failure
        # even when PostgreSQL failed to start during test setup.
        output = log.read(256_000)
    summary = output.rsplit("short test summary info", 1)
    failures = re.findall(r"^ERROR tests/[^\r\n]+", summary[-1], re.MULTILINE)
    startup_errors = re.findall(r"subprocess\.CalledProcessError: Command .*[/\\]pg_ctl['\"]", summary[0])
    if (len(summary) != 2 or not failures or len(failures) != len(startup_errors)
            or re.search(r"^FAILED |\b\d+ (?:failed|passed|skipped)\b", summary[1], re.MULTILINE)):
        raise ValueError("历史日志没有证明业务断言前的 PostgreSQL 启动失败")
    return {
        **original,
        "failure_kind": "environment",
        "reason": "原候选的 PostgreSQL 测试环境未能启动，按原断言复验",
    }

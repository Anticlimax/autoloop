"""Keep the host's failed assertions and their original log with the candidate."""

import hashlib
import json
import re
from pathlib import Path

from ..memory.signals import harness_failure
from .viewmodels import business_text


def command_failure_reason(log_path: Path, returncode: int, *, offset=0) -> str:
    with log_path.open("rb") as log:
        log.seek(max(offset, log_path.stat().st_size - 65_536))
        output = log.read().decode("utf-8", errors="replace")
    if code := harness_failure({"reason": output}):
        return {
            "selector_missing": "验收选择器缺失，详见运行记录",
            "fixture_missing": "验收缺少测试夹具，详见运行记录",
            "dependency_service_unavailable": "验收依赖服务未就绪，详见运行记录",
        }[code]
    if "pytest evidence missing:" in output or "No pytest cases executed." in output:
        return "验收结果未覆盖原命令要求的场景，详见运行记录"
    messages = []
    for match in re.finditer(r"^E\s+AssertionError: ([^\r\n]{1,200})(?:\r?$)", output, re.MULTILINE):
        message = business_text(match[1], "")
        if message and message not in messages:
            messages.append(message)
            if len(messages) == 4:
                break
    if messages:
        return "验收未通过：" + "；".join(messages)
    return f"宿主验收命令失败（退出码 {returncode}）"


def record_failed_candidate(db, task, verifier_id, result):
    evidence_path = result.get("evidence")
    if not evidence_path:
        return
    evidence_id = "workspace-failure-" + hashlib.sha256(evidence_path.encode()).hexdigest()
    db.execute("""
        INSERT OR IGNORE INTO evidences
            (id,task_id,run_id,spec_version,kind,commit_sha,artifact_path,passed,summary)
        VALUES(?,?,?,?,'independent_review',?,?,0,?)
    """, (evidence_id, task["id"], verifier_id, task["spec_version"], result["head"], evidence_path,
          json.dumps({"source": "workspace_host", "reason": result["reason"]}, ensure_ascii=False)))

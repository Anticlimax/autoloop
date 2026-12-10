"""Record scoped friction in the same transaction as the originating action."""

import hashlib
import json
import re
from enum import StrEnum

from ..sandbox.scanner import SecretScanner


class FrictionKind(StrEnum):
    HUMAN_CORRECTION = "human_correction"
    INDEPENDENT_REVIEW_REJECTION = "independent_review_rejection"
    DONE_REOPENED = "done_reopened"
    REPEATED_PITFALL = "repeated_pitfall"
    REPEATED_SCRIPT = "repeated_script"
    SLOW_TEST = "slow_test"
    RECURSION_CAPPED = "recursion_capped"
    BUDGET_EXCEEDED = "budget_exceeded"
    HARNESS_FAILURE = "harness_failure"
    TASK_BLOCKED = "task_blocked"
    TASK_CLOSEOUT = "task_closeout"


def record_friction(db, *, task_id, spec_version, kind, source, details, created_at):
    """Deduplicate retries by source event, without copying notes or transcripts."""
    kind = FrictionKind(kind)
    key = json.dumps([task_id, spec_version, kind, source], separators=(",", ":"))
    signal_id = hashlib.sha256(key.encode()).hexdigest()[:32]
    payload = SecretScanner().json_bytes(details).decode()
    db.execute(
        """INSERT INTO friction_signals
           (id, project_id, task_id, spec_version, kind, details_json, created_at)
           SELECT ?, project_id, id, ?, ?, ?, ? FROM tasks
           WHERE id = ? AND spec_version >= ?
           ON CONFLICT(id) DO NOTHING""",
        (signal_id, spec_version, kind, payload, created_at, task_id, spec_version),
    )
    return signal_id


# These codes describe platform behavior independently of an individual test.
_PLATFORM_CAPABILITIES = {
    "missing_platform_state": "补齐平台任务状态",
    "missing_platform_api": "补齐平台接口",
    "dependency_service_unavailable": "补齐验收依赖就绪检查",
}

_HARNESS_REASONS = {
    "selector_missing", "fixture_missing", "dependency_service_unavailable",
    "missing_platform_state", "missing_platform_api",
}


_SELECTOR = re.compile(
    r"(?:selector|locator).{0,120}(?:not found|missing|resolved to 0|no matching)|"
    r"missing (?:selector|locator)|选择器.{0,30}(?:缺失|未找到)|浏览器没有返回页面读数", re.I
)
_FIXTURE = re.compile(r"fixture.{0,120}(?:not found|missing|unavailable)|missing fixture|缺少.{0,30}夹具", re.I)
_DEPENDENCY = re.compile(
    r"(?:dependency|dependent) service.{0,100}(?:not ready|unavailable)|"
    r"依赖服务.{0,30}(?:未就绪|不可用)", re.I
)


def harness_failure(receipt):
    """Classify structured reasons and known harness diagnostics, not value mismatches."""
    for field in ("harness_code", "failure_kind", "review_rejection"):
        code = receipt.get(field)
        if isinstance(code, str) and code in _HARNESS_REASONS:
            return code
    if receipt.get("failure_kind") == "harness_failure":
        return "harness_failure"
    messages = [receipt.get("reason"), receipt.get("error")]
    messages.extend(item.get("issue") for field in ("observations", "assertions", "observed")
                    for item in receipt.get(field, ()) if isinstance(item, dict))
    for message in messages:
        if not isinstance(message, str):
            continue
        if _SELECTOR.search(message):
            return "selector_missing"
        if _FIXTURE.search(message):
            return "fixture_missing"
        if _DEPENDENCY.search(message):
            return "dependency_service_unavailable"
    return None

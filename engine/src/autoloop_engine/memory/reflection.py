"""Render automatic reflections from scoped, recorded execution events."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from subprocess import SubprocessError

from ..merge.worktree import _git
from .policy import (
    Layer,
    ProtectedPolicyError,
    Slot,
    reflection_guidance_slot,
    reflection_skill_slot,
)
from .scope_assets import split_scope
from .signals import FrictionKind

LEGACY_REFLECTION_VERSION = 3
REFLECTION_VERSION = 4
START = "<!-- autoloop managed: reflections -->"
END = "<!-- /autoloop managed: reflections -->"
_ENTRY = re.compile(r"^- .* <!-- reflection:[0-9a-f]{32} -->\n$")
_CARD_NUMBER = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+")
_SHA = re.compile(r"[0-9a-f]{40}")
_CLOSEOUT_FRICTION = (
    FrictionKind.TASK_BLOCKED, FrictionKind.INDEPENDENT_REVIEW_REJECTION,
    FrictionKind.HUMAN_CORRECTION, FrictionKind.DONE_REOPENED,
)

_IMMEDIATE = {
    FrictionKind.TASK_BLOCKED,
    FrictionKind.BUDGET_EXCEEDED,
    FrictionKind.RECURSION_CAPPED,
    FrictionKind.HARNESS_FAILURE,
    FrictionKind.HUMAN_CORRECTION,
    FrictionKind.DONE_REOPENED,
}
_CROSS_TASK_KINDS = (
    FrictionKind.TASK_BLOCKED, FrictionKind.HARNESS_FAILURE,
    FrictionKind.BUDGET_EXCEEDED, FrictionKind.RECURSION_CAPPED,
)
_CROSS_TASK_WINDOW = timedelta(days=7)
_MISSING_HOST_CHECK = "缺少可交回的宿主检查"
_UNUSED_SIGNAL = """
    NOT EXISTS (SELECT 1 FROM reflection_sources r WHERE r.signal_id=f.id)
    AND (
        json_extract(f.details_json, '$.reflection_logged') IS NOT 1
        OR (? AND json_extract(f.details_json, '$.reflection_outcome.decision')='skipped'
              AND json_type(f.details_json, '$.reflection_outcome.batch_mode') IS NULL)
    )
"""


@dataclass(frozen=True, slots=True)
class CrossTaskBatch:
    signal_ids: tuple[str, ...]
    task_count: int
    pattern: tuple[str, str, str]

    @property
    def fingerprint(self):
        canonical = json.dumps(self.pattern, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def _reflection_cutoff(now):
    return (now.astimezone(UTC) - _CROSS_TASK_WINDOW).isoformat(timespec="microseconds")


def cross_task_already_recorded(db, project_id, client_scope, fingerprint, now):
    return db.execute(
        """SELECT 1 FROM friction_signals f JOIN tasks t ON t.id=f.task_id AND t.project_id=f.project_id
           WHERE f.project_id=? AND t.client_scope=?
             AND json_extract(f.details_json, '$.reflection_outcome.batch_fingerprint')=?
             AND json_extract(f.details_json, '$.reflection_outcome.recorded_at')>=?
           LIMIT 1""",
        (project_id, client_scope, fingerprint, _reflection_cutoff(now)),
    ).fetchone() is not None


def reflection_sources_available(db, signal_ids, *, cross_task):
    return db.execute(
        f"""SELECT count(*) FROM friction_signals f
            WHERE f.id IN (SELECT value FROM json_each(?)) AND {_UNUSED_SIGNAL}""",
        (json.dumps(signal_ids), cross_task),
    ).fetchone()[0] == len(signal_ids)


def _normalize_reason(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _friction_pattern(row, details, *, latest):
    failure_kind = details.get("failure_kind")
    reason = details.get("reason") or details.get("fingerprint")
    if row["kind"] == FrictionKind.TASK_BLOCKED:
        policy = json.loads(row["policy_override_json"])
        if not reason and "reason" not in details and latest and row["spec_version"] == row["task_spec"]:
            # Older triggers kept the failure kind but omitted the reason. Only
            # the most recent event can borrow it from the matching current job.
            job = policy.get("workspace_run") or {}
            if (job.get("status") == details.get("status")
                    and (job.get("failure_kind") or policy.get("failure_kind")) == failure_kind):
                reason = job.get("reason") or policy.get("execution_blocker")
    if not isinstance(reason, str) or not reason.strip():
        return None
    reason = _normalize_reason(reason)
    failure_kind = _normalize_reason(failure_kind) if isinstance(failure_kind, str) else ""
    if row["kind"] == FrictionKind.TASK_BLOCKED:
        for ref in (row["task_id"], card_ref(row["task_id"], policy)):
            reason = re.sub(rf"^{re.escape(_normalize_reason(ref))}\s*\(规格\s*\d+\)\s*", "", reason)
        if reason.partition("。")[0] == _MISSING_HOST_CHECK:
            reason = _MISSING_HOST_CHECK
    return row["kind"], failure_kind, reason


def _cross_task_batches(db, project_id, client_scope, now):
    rows = db.execute(
        f"""SELECT f.id, f.kind, f.task_id, f.spec_version, f.details_json,
                   t.spec_version AS task_spec, t.policy_override_json, ({_UNUSED_SIGNAL}) AS available
            FROM friction_signals f JOIN tasks t ON t.id=f.task_id AND t.project_id=f.project_id
            WHERE f.project_id=? AND t.client_scope=? AND f.created_at>=?
              AND f.kind IN ({",".join("?" for _ in _CROSS_TASK_KINDS)})
            ORDER BY f.created_at, f.rowid""",
        (True, project_id, client_scope, _reflection_cutoff(now), *_CROSS_TASK_KINDS),
    ).fetchall()
    latest = {(row["task_id"], row["spec_version"], row["kind"]): row["id"] for row in rows}
    groups = defaultdict(list)
    for row in rows:
        if not row["available"]:
            continue
        details = json.loads(row["details_json"])
        if not isinstance(details, dict):
            continue
        key = (row["task_id"], row["spec_version"], row["kind"])
        pattern = _friction_pattern(row, details, latest=latest[key] == row["id"])
        if pattern:
            groups[pattern].append(row)
    for pattern, group in groups.items():
        count = len({row["task_id"] for row in group})
        if count < 2:
            continue
        batch = CrossTaskBatch(tuple(row["id"] for row in group), count, pattern)
        if not cross_task_already_recorded(db, project_id, client_scope, batch.fingerprint, now):
            yield batch


# Version 3 patches must still reproduce the bytes covered by their approvals.
_LEGACY_LESSONS = {
    FrictionKind.TASK_BLOCKED: ("任务状态进入 Blocked", "保留原回执，确认阻塞原因后沿同一卡片恢复。"),
    FrictionKind.TASK_CLOSEOUT: ("任务运行已收口", "后续复验沿用原验收条件与对应候选回执。"),
    FrictionKind.BUDGET_EXCEEDED: ("触发单卡自动执行预算", "保留现有候选，核对剩余预算和回执后再决定如何续跑。"),
    FrictionKind.RECURSION_CAPPED: ("触发派生深度或数量上限", "沿原卡提交已有诊断，由负责人决定后续处置。"),
    FrictionKind.HARNESS_FAILURE: ("验收工具报告故障", "先恢复夹具、定位器或依赖，再复验原业务断言。"),
    FrictionKind.INDEPENDENT_REVIEW_REJECTION: (
        "独立验收记录驳回", "定位未满足的业务断言，保留失败回执，并用同一断言复验。",
    ),
    FrictionKind.HUMAN_CORRECTION: ("任务要求经人工纠正", "运行前核对当前版本的交付和验收要求。"),
    FrictionKind.DONE_REOPENED: ("已完成任务需要补正", "关联原卡并复验变更影响的验收条件。"),
    FrictionKind.REPEATED_PITFALL: ("重复出现已记录的问题", "在执行前检查历史问题及适用条件。"),
    FrictionKind.REPEATED_SCRIPT: ("重复执行同类脚本", "核对脚本输入和范围，再评估复用。"),
    FrictionKind.SLOW_TEST: ("验收耗时达到记录门槛", "保留用时证据，复用匹配候选与环境的通过回执。"),
}
_LEGACY_FAILURES = {
    "startup": "启动失败", "failed": "执行失败", "stopped": "执行已停止",
    "business": "业务断言未通过", "evidence": "交付证据不足", "plan": "计划条件未满足",
    "integration": "集成存在阻塞", "environment": "目标环境不可用",
    "write_scope": "候选超出写入范围", "harness_failure": "验收工具故障",
    "budget_exceeded": "自动执行预算耗尽", "recursion_capped": "派生达到上限",
    "selector_missing": "页面定位器缺失", "fixture_missing": "夹具缺失",
    "dependency_service_unavailable": "验收依赖不可用", "missing_platform_state": "平台状态缺失",
    "missing_platform_api": "平台接口缺失", "host_assertion_failed": "宿主验收断言失败",
}


def legacy_lesson(kind, details):
    diagnosis, advice = _LEGACY_LESSONS[FrictionKind(kind)]
    if not isinstance(details, dict):
        return diagnosis, advice
    for key in ("failure_kind", "fingerprint", "reason", "status"):
        value = details.get(key)
        if isinstance(value, str) and value in _LEGACY_FAILURES:
            return _LEGACY_FAILURES[value], advice
    if kind == FrictionKind.TASK_CLOSEOUT and details.get("state") == "Done":
        return "卡片已进入 Done", advice
    return diagnosis, advice


def change_for(signal_ids, version=REFLECTION_VERSION):
    canonical = json.dumps(sorted(signal_ids), separators=(",", ":"))
    fingerprint = hashlib.sha256(canonical.encode()).hexdigest()[:32]
    return {"version": version, "op": "add", "card_id": fingerprint}


def proposal_slot(change, sources, review=None):
    version = LEGACY_REFLECTION_VERSION if review is None else REFLECTION_VERSION
    if change != change_for([source["id"] for source in sources], version):
        raise ProtectedPolicyError("reflection fingerprint differs from its sources")
    fingerprint = change["card_id"]
    if review is not None and review.get("kind") == "guidance":
        return reflection_guidance_slot(fingerprint, review["actionable_rule"])
    if review is not None and review.get("kind") == "skill":
        slug = review["skill_slug"]
        description = json.dumps(review["actionable_rule"], ensure_ascii=False)
        content = (
            f"---\nname: {slug}\ndescription: {description}\n---\n\n"
            f'# {review["skill_title"]}\n\n{review["skill_body"].strip()}\n'
        )
        return reflection_skill_slot(slug, version, fingerprint, content)
    if review is None:
        content = "".join(dict.fromkeys(f'- {source["advice"]}\n' for source in sources))
        template = "# Adopted reflection\n\n{}"
    else:
        content = f'## {review["title"]}\n\n- {review["actionable_rule"]}\n'
        template = "# 已采纳的复盘建议\n\n{}"
    return Slot(
        Layer.PROJECT_MEMORY, f"memory/reflections/{fingerprint}.md", (),
        version, None, template, ((fingerprint, content),),
    )


def is_done_closeout(kind, details):
    return (kind == FrictionKind.TASK_CLOSEOUT and isinstance(details, dict)
            and details.get("state") == "Done")


def had_execution_friction(attempt):
    return (attempt.get("status") in {"failed", "blocked", "Blocked", "stopped"}
            or bool(attempt.get("failure_kind") or attempt.get("execution_blocker"))
            or (attempt.get("outcome") or {}).get("status") in {"failed", "blocked"})


def final_candidate_pairs(db, task_id, version, job):
    handoff = job.get("handoff") or {}
    if job.get("candidate_spec_version", handoff.get("spec_version", version)) == version:
        yield job.get("base"), job.get("head") or handoff.get("candidate")
    integration = db.execute(
        """SELECT json_extract(summary, '$.verified_base') AS base, commit_sha
           FROM evidences WHERE task_id=? AND spec_version=? AND passed=1 AND kind='refinery'
             AND json_valid(summary) ORDER BY rowid DESC LIMIT 1""",
        (task_id, version),
    ).fetchone()
    if integration:
        yield integration["base"], integration["commit_sha"]
    run = db.execute(
        """SELECT base_commit, head_commit FROM runs
           WHERE task_id=? AND spec_version=? AND is_drill=0 AND role IN ('builder','fix')
             AND head_commit IS NOT NULL AND dispatch_state='completed'
           ORDER BY rowid DESC LIMIT 1""",
        (task_id, version),
    ).fetchone()
    if run:
        yield run["base_commit"], run["head_commit"]


def candidate_diff(repo, pairs, *options):
    for base, head in dict.fromkeys(pairs):
        if not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in (base, head)):
            continue
        try:
            diff = _git(repo, "diff", "--no-ext-diff", "--no-textconv", *options,
                        base, head, "--", timeout=3)
        except (OSError, SubprocessError):
            continue
        return head, diff.stdout
    return None, ""


def _worth_closeout(db, row):
    policy = json.loads(row["policy_override_json"])
    job = policy.get("workspace_run") or {}
    history = policy.get("execution_history", [])
    if (row["spec_version"] > 1 or job.get("rechecks")
            or any(had_execution_friction(attempt) or attempt.get("rechecks") for attempt in history)):
        return True
    task_id, version = row["task_id"], row["spec_version"]
    if db.execute(
        """SELECT 1 FROM task_notes WHERE task_id=?
           UNION ALL SELECT 1 FROM friction_signals
           WHERE project_id=? AND task_id=? AND spec_version<=? AND kind IN (?,?,?,?)
           LIMIT 1""",
        (task_id, row["project_id"], task_id, version, *_CLOSEOUT_FRICTION),
    ).fetchone():
        return True
    # A notification receipt is insufficient on its own. Require formal
    # acceptance evidence and confirm the breadth from the recorded Git candidate.
    if not db.execute(
        """SELECT 1 FROM delivery_receipts WHERE project_id=? AND task_id=?
           AND EXISTS (SELECT 1 FROM evidences WHERE task_id=? AND spec_version=?
                       AND passed=1 AND kind IN ('independent_review', 'target_availability',
                                                 'workspace_release', 'live_test_readback'))
           LIMIT 1""",
        (row["project_id"], task_id, task_id, version),
    ).fetchone():
        return False
    _, diff = candidate_diff(Path(row["repo_path"]),
                             final_candidate_pairs(db, task_id, version, job),
                             "--name-only", "--find-renames", "-z")
    return diff.count("\0") >= 2


def batches(db, project_id, client_scope, *, now=None):
    claimed = set()
    for batch in _cross_task_batches(db, project_id, client_scope, now or datetime.now(UTC)):
        claimed.update(batch.signal_ids)
        yield batch
    kinds = (*_IMMEDIATE, FrictionKind.INDEPENDENT_REVIEW_REJECTION, FrictionKind.TASK_CLOSEOUT)
    signals = db.execute(
        """SELECT f.id, f.kind, f.task_id, f.spec_version, f.details_json, f.project_id,
                  t.policy_override_json, p.repo_path FROM friction_signals f
           LEFT JOIN tasks t ON t.id = f.task_id AND t.project_id = f.project_id
           JOIN projects p ON p.id = f.project_id
           WHERE f.project_id = ? AND (f.task_id IS NULL OR t.client_scope = ?)
             AND json_extract(f.details_json, '$.reflection_logged') IS NOT 1
             AND f.kind IN ({})
             AND (f.kind != 'task_closeout' OR (t.state='Done' AND t.spec_version=f.spec_version
                  AND json_extract(f.details_json, '$.state')='Done'))
             AND NOT EXISTS (SELECT 1 FROM reflection_sources r WHERE r.signal_id = f.id)
           ORDER BY f.created_at, f.rowid""".format(",".join("?" for _ in kinds)),
        (project_id, client_scope, *kinds),
    )
    immediate = defaultdict(list)
    review = defaultdict(list)
    ordered = []
    for row in signals:
        if row["id"] in claimed:
            continue
        kind = row["kind"]
        if kind == FrictionKind.TASK_CLOSEOUT and not _worth_closeout(db, row):
            continue
        ordered.append(row["id"])
        if kind in _IMMEDIATE or kind == FrictionKind.TASK_CLOSEOUT:
            key = (row["task_id"] or row["id"], row["spec_version"])
            immediate[key].append(row["id"])
        else:
            details = json.loads(row["details_json"])
            if not isinstance(details, dict):
                continue
            reason = next((details[key] for key in ("fingerprint", "reason", "failure_kind")
                           if isinstance(details.get(key), str) and details[key]), None)
            if reason:
                review[reason].append(row["id"])
    ready = {ids[0]: tuple(ids) for ids in immediate.values()}
    for ids in review.values():
        ready.update({ids[i]: tuple(ids[i:i + 2]) for i in range(0, len(ids) - 1, 2)})
    for signal_id in ordered:
        if signal_id in ready:
            yield ready[signal_id]


def card_ref(task_id, policy):
    number = policy.get("task_number") or (policy.get("linear_migration") or {}).get("task_number")
    if isinstance(number, str) and _CARD_NUMBER.fullmatch(number):
        return number
    return "ref-" + hashlib.sha256(task_id.encode()).hexdigest() if task_id else "项目"


def normalize_reflection_dates(content):
    """Convert old timestamps only on the engine's managed reflection lines."""
    prefix, start, rest = content.partition(START)
    section, end, suffix = rest.partition(END)
    if not start or not end:
        return content
    lines = []
    for line in section.splitlines(keepends=True):
        if _ENTRY.fullmatch(line):
            token = line[2:].split(" · ", 1)[0]
            if "T" in token:
                try:
                    line = line.replace(token, local_date(token), 1)
                except ValueError:
                    pass
        lines.append(line)
    return prefix + start + "".join(lines) + end + suffix


def local_date(stamp):
    return datetime.fromisoformat(stamp).astimezone().strftime("%Y-%m-%d %H:%M")


def append_entry(content, fingerprint, sources, labels, review=None):
    content = normalize_reflection_dates(content)
    original, scope = split_scope(content)
    prefix, marker, section = original.partition(START)
    if marker:
        section, end, suffix = section.partition(END)
        if not end or START in section + suffix or END in suffix or END in prefix:
            raise ProtectedPolicyError("invalid managed reflection section")
    elif END in original:
        raise ProtectedPolicyError("invalid managed reflection section")
    else:
        prefix += "\n" if prefix.endswith("\n") else "\n\n"
        section, suffix = "\n\n## 自动复盘\n\n", "\n"
    tag = f"<!-- reflection:{fingerprint} -->"
    if any(line.endswith(f" {tag}\n") for line in section.splitlines(keepends=True)):
        return content
    if review is None:
        diagnosis = "；".join(dict.fromkeys(source["diagnosis"] for source in sources))
        advice = " ".join(dict.fromkeys(source["advice"] for source in sources))
        title = ""
    else:
        diagnosis, advice = review["root_cause"], review["actionable_rule"]
        title = f'{review["title"]} · '
    stamp = local_date(max(source["created_at"] for source in sources))
    refs = "、".join(dict.fromkeys(labels)) if labels else "项目"
    entry = f"- {stamp} · {refs} · {title}根因：{diagnosis} 建议：{advice} {tag}\n"
    lines = section.splitlines(keepends=True) + [entry]
    # Keep the active Bot context small. Git and the proposals retain every entry.
    managed = [index for index, line in enumerate(lines) if _ENTRY.fullmatch(line)]
    for index in managed:
        if len(managed) <= 12 and sum(len(lines[i].encode()) for i in managed) <= 4096:
            break
        lines[index] = ""
        managed = managed[1:]
    return prefix + START + "".join(lines) + END + suffix + scope

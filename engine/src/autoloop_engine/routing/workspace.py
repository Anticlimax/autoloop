"""Dispatch-time ranking for the candidate scope saved by the workbench start."""

import json
from dataclasses import asdict

from .router import ModelPin
from .task_type import LABELS, rank, task_type
from .usage import Quota, record, records


def authorized_candidates(candidates, configured, required, budget):
    for pin, index in candidates.items():
        route = configured.get(pin, {})
        capabilities = route.get("capabilities", ())
        missing = sorted(required - set(capabilities))
        item = {**asdict(pin), "index": index, "capabilities": list(capabilities)}
        if missing:
            item.update(excluded="missing_capability", missing=missing)
        elif route.get("estimated_cost", 0) > budget:
            item["excluded"] = "execution_budget"
        yield item


def _preference(pin, provider):
    driver = provider.get("driver", pin.provider).lower()
    identity = f"{pin.provider}/{pin.model}".lower()
    if driver == "codex":
        return 5
    if "opencode-go/" in identity:
        return 2
    if "gemini" in identity and "pro" in pin.model.lower():
        return 4
    if "grok" in identity:
        return 3
    if "minimax" in identity:
        return 1
    return 0


def _health(provider, pin):
    if not provider:
        return "unknown"
    if (
        provider.get("availability") == "unavailable"
        or provider.get("enabled") is False
        or provider.get("installed") is False
        or record(provider.get("auth")).get("status") == "unauthenticated"
        or provider.get("status") in ("disabled", "error")
    ):
        return "unavailable"
    models = {item.get("slug"): item for item in records(provider.get("models"))}
    if models and pin.model not in models:
        return "unavailable"
    subprovider = models.get(pin.model, {}).get("subProvider")
    if any(
        item.get("name") == subprovider and item.get("unavailableReason")
        for item in records(provider.get("subProviders"))
    ):
        return "unavailable"
    return "degraded" if provider.get("status") == "warning" else "ready"


def decide(row, policy, candidates, history, snapshot, now):
    kind = task_type(row, policy)
    bias = json.loads(row["policy_json"]).get("routing_bias", {}).get(kind, {})
    job = policy["workspace_run"]
    failed = {
        (entry["profile"]["provider"], entry["profile"]["model"]): entry["at"]
        for entry in job.get("startup_quota_failures", ())
    }
    ranked, skipped = [], []
    for candidate in candidates:
        pin = ModelPin(*(candidate[key] for key in ("provider", "model", "effort")))
        profile = asdict(pin)
        if exclusion := candidate.get("excluded"):
            skipped.append(
                {
                    "profile": profile,
                    "reason": exclusion,
                    "missing": candidate.get("missing", []),
                }
            )
            continue
        provider = snapshot.provider(pin.provider) if snapshot else {}
        health = _health(provider, pin)
        if health == "unavailable":
            skipped.append({"profile": profile, "reason": "provider_unavailable"})
            continue
        quota = snapshot.quota(pin.provider, pin.model, now) if snapshot else Quota()
        evidence = list(quota.windows)
        if not evidence:
            evidence = [
                {
                    "unknown": "no_readable_window"
                    if snapshot
                    else "snapshot_unavailable"
                }
            ]
        if quota.exhausted:
            skipped.append(
                {
                    "profile": profile,
                    "reason": "quota_exhausted",
                    "recovers_at": quota.recovers_at,
                    "windows": evidence,
                }
            )
            continue
        if failure := failed.get((pin.provider, pin.model)):
            # A startup refusal consumes this model's attempt under the
            # current authorization. An alternate effort uses the same meter.
            skipped.append(
                {
                    "profile": profile,
                    "reason": "startup_quota_failure",
                    "at": failure,
                    "windows": evidence,
                }
            )
            continue
        fit, rate, project_bias, passed, total = rank(
            pin,
            kind,
            history,
            candidate.get("capabilities", ()),
            bias.get(pin.model, 0),
        )
        priority = (
            fit,
            health != "degraded",
            -quota.pressure(now),
            rate,
            project_bias,
            _preference(pin, provider),
            quota.headroom,
            -candidate["index"],
        )
        ranked.append((priority, profile, evidence, passed, total))

    receipt = {
        "snapshot_at": snapshot.checked_at.isoformat() if snapshot else None,
        "source": "T3 subscribeServerConfig" if snapshot else None,
        "skipped": skipped,
    }
    if not ranked:
        recovery = min(
            (entry["recovers_at"] for entry in skipped if entry.get("recovers_at")),
            default=None,
        )
        if recovery:
            reason = f"符合能力要求的候选当前受限，最早预计恢复 {recovery}，等待 T3 更新回执。"
        elif any(
            entry["reason"] in ("quota_exhausted", "startup_quota_failure")
            for entry in skipped
        ):
            reason = "符合能力要求的候选当前受限，恢复时间未知。可等待 T3 更新回执或手选其他 Agent。"
        else:
            reason = "当前没有可派发的候选，请核对 T3 Provider 状态或手选合适的 Agent。"
        receipt.update(reason=reason, earliest_recovery_at=recovery)
        return None, receipt

    score, profile, evidence, passed, total = max(ranked, key=lambda item: item[0])
    fit = "匹配任务类型" if score[0] else "满足已声明的能力要求"
    history_text = f"同类通过 {passed}/{total} 次" if total else "暂无同类历史"
    windows = [window for window in evidence if "remaining" in window]
    quota_text = (
        (
            "各适用窗口剩余 "
            + "、".join(
                f"{window.get('kind') or window['id']} {window['remaining']:g}%"
                for window in windows
            )
        )
        if windows
        else "额度未知"
    )
    fallback = (
        "。已跳过明确额度受限的候选"
        if any(
            item["reason"] in ("quota_exhausted", "startup_quota_failure")
            for item in skipped
        )
        else ""
    )
    reason = f"{LABELS[kind]}任务，{fit}，{quota_text}，{history_text}{fallback}。"
    factors = (
        "task_fit",
        "provider_health",
        "quota_pressure",
        "project_history",
        "project_preference",
        "default_preference",
        "headroom",
        "candidate_order",
    )
    receipt.update(
        profile=profile,
        reason=reason,
        windows=evidence,
        alternatives=[
            {
                "profile": other,
                "reason": next(
                    (
                        factor
                        for factor, chosen, alternate in zip(
                            factors, score, other_score, strict=True
                        )
                        if chosen != alternate
                    ),
                    "candidate_order",
                ),
            }
            for other_score, other, *_ in sorted(
                ranked, key=lambda item: item[0], reverse=True
            )
            if other != profile
        ],
    )
    return profile, receipt

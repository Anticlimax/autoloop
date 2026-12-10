"""Interpret the T3 ServerProviderUsageLimits and UsageLimitSourceSnapshot contracts."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta


@dataclass(frozen=True)
class Quota:
    windows: tuple[dict, ...] = ()
    pool: tuple["Quota", ...] = ()

    @property
    def exhausted(self):
        if self.pool:
            return (
                tuple(window for account in self.pool for window in account.exhausted)
                if all(account.exhausted for account in self.pool)
                else ()
            )
        return tuple(window for window in self.windows if window.get("remaining") == 0)

    @property
    def recovers_at(self):
        if self.pool:
            return (
                min(
                    (
                        account.recovers_at
                        for account in self.pool
                        if account.recovers_at
                    ),
                    default=None,
                )
                if self.exhausted
                else None
            )
        exhausted = self.exhausted
        if exhausted and all(window.get("resets_at") for window in exhausted):
            # All binding windows must reset before this account can recover.
            return max(window["resets_at"] for window in exhausted)
        return None

    @property
    def headroom(self):
        if self.pool:
            return (
                max(account.headroom for account in self.pool if not account.exhausted)
                if not self.exhausted
                else 0
            )
        known = [
            window["remaining"] for window in self.windows if "remaining" in window
        ]
        # Healthy windows and unknown data receive a neutral score. A low
        # window that resets soon exerts less pressure than a low weekly one.
        return min(known, default=100)

    def pressure(self, now):
        if self.pool:
            return (
                min(
                    account.pressure(now)
                    for account in self.pool
                    if not account.exhausted
                )
                if not self.exhausted
                else 25
            )
        pressure = 0
        for window in self.windows:
            remaining = window.get("remaining")
            if remaining is None or remaining >= 25:
                continue
            reset = timestamp(window.get("resets_at"))
            hours = (reset - now).total_seconds() / 3600 if reset else 24
            pressure = max(pressure, (25 - remaining) * min(1, hours / 24))
        return pressure


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.utcoffset() is not None:
                return parsed.astimezone(UTC)
        except ValueError:
            pass
    return None


def record(value):
    return value if isinstance(value, dict) else {}


def records(value):
    return (
        tuple(item for item in value if isinstance(item, dict))
        if isinstance(value, list)
        else ()
    )


def _identity(driver, email, limits):
    if isinstance(email, str) and email.strip():
        return driver, email.strip().casefold()
    if fingerprint := limits.get("credentialFingerprint"):
        return driver, fingerprint
    return None


def _account(provider):
    auth = record(provider.get("auth"))
    limits = record(provider.get("usageLimits"))
    return _identity(provider.get("driver"), auth.get("email"), limits), auth.get(
        "workspaceId"
    )


def _applies(window, driver, model, subprovider, plan_windows):
    model_ids, provider_ids = window.get("modelIds"), window.get("providerIds")
    if model_ids is not None and model not in model_ids:
        return False
    if provider_ids is not None and not {
        subprovider,
        model.partition("/")[0],
    }.intersection(provider_ids):
        return False
    # Match T3's legacy meter semantics for windows predating explicit scopes.
    window_id = window["id"]
    if driver == "codex" and plan_windows and window_id == "individual":
        return False
    if driver == "antigravity" and model.startswith(("gemini-", "claude-", "gpt-")):
        if window_id.startswith(("gemini-", "3p-")):
            return window_id.startswith("gemini-") == model.startswith("gemini-")
    if driver == "opencode" and window_id.startswith("go_"):
        return (subprovider or model.partition("/")[0]) == "opencode-go"
    if driver == "cursor" and window_id == "autoPercentUsed":
        return model.startswith(("auto", "default", "grok", "composer"))
    return True


@dataclass(frozen=True)
class UsageSnapshot:
    checked_at: datetime
    providers: tuple[dict, ...] = ()
    sources: tuple[dict, ...] = ()
    max_age: timedelta = timedelta(minutes=15)

    def provider(self, instance):
        return next(
            (row for row in self.providers if row.get("instanceId") == instance), {}
        )

    def _http_reports(self, instance):
        reports = []
        for source in self.sources:
            quotas = [
                quota
                for quota in records(source.get("quotaAccounts"))
                if quota.get("providerInstanceId") == instance
            ]
            if len(quotas) == 1:
                reports.append(
                    (
                        "usageLimitSources:" + source["id"],
                        {
                            **quotas[0],
                            "checkedAt": source.get("checkedAt"),
                            "unavailable": bool(source.get("error")),
                        },
                    )
                )
        return reports

    def quota(self, instance, model, now):
        provider = self.provider(instance)
        entry = next(
            (
                row
                for row in records(provider.get("models"))
                if row.get("slug") == model
            ),
            {},
        )
        driver = provider.get("driver")
        identity, workspace = _account(provider)
        native = record(provider.get("usageLimits"))
        http = self._http_reports(instance)
        reports = [*http, ("providerUsageLimits", native)] if native else http
        accounts = [
            (source, account)
            for source in self.sources
            for account in records(source.get("accounts"))
            if identity is not None
            and _identity(
                account.get("driver"),
                account.get("email"),
                record(account.get("usageLimits")),
            )
            == identity
        ]
        workspaces = {
            scope
            for other in self.providers
            if other.get("enabled") is True
            if (account := _account(other))[0] == identity and (scope := account[1])
        }
        workspaces.update(
            account["workspaceId"]
            for _, account in accounts
            if account.get("workspaceId")
        )
        auth = record(provider.get("auth"))
        hubs = [
            source
            for source in self.sources
            if source.get("kind") == "cliproxy"
            and auth.get("endpoint")
            and auth["endpoint"] in (source.get("origin"), source.get("endpoint"))
        ]
        # More than one hub path on the same origin is ambiguous unless the
        # instance also identifies the endpoint path.
        if len(hubs) > 1:
            hubs = [
                source
                for source in hubs
                if source.get("endpoint") == auth.get("endpoint")
            ]
        if len(hubs) == 1:
            return self._hub_quota(
                hubs[0], model, entry, provider, accounts, workspaces, http, now
            )
        for source, account in accounts:
            if (workspace != account.get("workspaceId") and len(workspaces) > 1) or (
                "models" in account and model not in account["models"]
            ):
                continue
            reports.append(_hub_report(source, account))
        return self._windows(reports, driver, model, entry.get("subProvider"), now)

    def _hub_quota(
        self, source, model, entry, provider, matching, workspaces, http, now
    ):
        driver = provider.get("driver")
        accounts = records(source.get("accounts"))
        model_id = model.removesuffix("[1m]")
        base_model = model_id.rsplit("(", 1)[0] if model_id.endswith(")") else model_id
        if any(base_model in account.get("models", ()) for account in accounts):
            model_id = base_model
        serving = {
            account.get("driver")
            for account in accounts
            if model_id in account.get("models", ())
        }
        pool = []
        for account in accounts:
            if serving:
                routes = (
                    model_id in account["models"]
                    if "models" in account
                    else account.get("driver") in serving | {driver}
                )
            else:
                routes = account.get("driver") == driver and account.get("models") != []
            if not routes:
                continue
            reports = [*http, _hub_report(source, account)]
            native = record(provider.get("usageLimits"))
            _, workspace = _account(provider)
            if (
                native
                and (source, account) in matching
                and (workspace == account.get("workspaceId") or len(workspaces) <= 1)
            ):
                reports.append(("providerUsageLimits", native))
            quota = self._windows(
                reports, account.get("driver"), model_id, entry.get("subProvider"), now
            )
            # Account ids can contain email addresses. Persist only the pool position.
            pool.append(
                Quota(
                    tuple(
                        {**item, "pool_member": len(pool) + 1} for item in quota.windows
                    )
                )
            )
        if source.get("unreadProviders") or not pool or source.get("error"):
            shared = self._windows(http, driver, model, entry.get("subProvider"), now)
            pool.append(
                Quota(
                    (
                        *shared.windows,
                        {
                            "source": "usageLimitSources:" + source["id"],
                            "checked_at": source.get("checkedAt"),
                            "unknown": "hub_account_unreadable",
                        },
                    )
                )
            )
        return Quota(
            tuple(window for account in pool for window in account.windows), tuple(pool)
        )

    def _windows(self, reports, driver, model, subprovider, now):
        windows = {}
        for source, limits in reports:
            checked = timestamp(limits.get("checkedAt"))
            usable = (
                checked is not None
                and timedelta(0) <= now - checked <= self.max_age
                and not limits.get("needsUsageAccess")
                and not limits.get("unavailable")
            )
            values = records(limits.get("windows"))
            plan = any(
                window.get("id") in ("primary", "secondary") for window in values
            )
            for window in values:
                window_id = window.get("id")
                if not isinstance(window_id, str) or not _applies(
                    window, driver, model, subprovider, plan
                ):
                    continue
                # Native and hub reports for this account may describe the same
                # meter. An independently mapped HTTP metering source is separate.
                key = (
                    source
                    if source.startswith("usageLimitSources:")
                    and "providerInstanceId" in limits
                    else "",
                    window_id,
                )
                reset = timestamp(window.get("resetsAt"))
                percent = window.get("usedPercent")
                receipt = {
                    "id": window_id,
                    "source": source,
                    "checked_at": limits.get("checkedAt"),
                    "kind": window.get("kind"),
                }
                if reset:
                    receipt["resets_at"] = reset.isoformat()
                if (
                    usable
                    and (not window.get("resetsAt") or reset and reset > now)
                    and type(percent) in (int, float)
                    and 0 <= percent <= 100
                ):
                    receipt["remaining"] = 100 - percent
                elif limits.get("needsUsageAccess"):
                    receipt["unknown"] = "needs_usage_access"
                elif not usable:
                    receipt["unknown"] = (
                        "unavailable" if limits.get("unavailable") else "stale"
                    )
                else:
                    receipt["unknown"] = "reset_elapsed_or_unreadable"
                rank = (
                    usable,
                    checked or datetime.min.replace(tzinfo=UTC),
                    source == "providerUsageLimits",
                )
                if key not in windows or rank > windows[key][0]:
                    windows[key] = (rank, receipt)
            if not values:
                windows[source, "unknown"] = (
                    (now, False),
                    {
                        "source": source,
                        "checked_at": limits.get("checkedAt"),
                        "unknown": "no_readable_window",
                    },
                )
        result = tuple(receipt for _, receipt in windows.values())
        if driver == "cursor" and model.startswith(
            ("auto", "default", "grok", "composer")
        ):
            # Cursor's Auto pool can use the API pool. Known exhaustion requires both.
            if not {"autoPercentUsed", "apiPercentUsed"} <= {
                window["id"] for window in result if window.get("remaining") == 0
            }:
                result = tuple(
                    {key: value for key, value in window.items() if key != "remaining"}
                    if window.get("remaining") == 0
                    and window.get("id") in ("apiPercentUsed", "autoPercentUsed")
                    else window
                    for window in result
                )
        return Quota(result)


def _hub_report(source, account):
    limits = record(account.get("usageLimits"))
    return "usageLimitSources:" + source["id"], {
        **limits,
        "unavailable": limits.get("unavailable") or bool(source.get("error")),
    }

"""Anti-burst guard: estimate spend from live usage, act before billing data lags.

Each run:
1. Load the resolved SKU prices (catalog.py: cached in Firestore, refreshed
   from the Cloud Billing Catalog every `catalog_refresh_hours`).
2. For each enabled window (billing month to date, last N hours), read the
   usage of every family from Cloud Monitoring and price each usage series
   with its most expensive matching SKU.
3. Trigger the kill switch as soon as one window's estimate reaches its limit.

The API call guard runs first when enabled: it counts every Google API request
made in the project over the last N hours (priced or not, from any caller) and
alerts, or triggers the kill switch, above a limit. It catches what the cost
estimate cannot see: a leaked API key on an unwatched API, a runaway loop.

Self-checks: Defuse itself reads Firestore and calls Google APIs on every run,
so over an hour both metrics must show at least its own usage. If one shows
nothing for an hour of runs, Defuse is blind (a metric renamed, a role lost):
it says so, instead of estimating 0 and looking healthy.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from defuse import log
from defuse.catalog import CatalogCache, SkuFetcher, fetch_catalog_skus, price
from defuse.config import Action, GuardAction, Settings
from defuse.families import FAMILIES, Family
from defuse.kill_switch import KillSwitch
from defuse.state import Catalog, State
from defuse.usage import BILLING_TZ, UsageReader, billing_month_start

# Cloud Monitoring keeps usage metrics for 6 weeks.
MAX_ROLLING_HOURS = 31 * 24
# Every run reads Firestore (at least the price cache): this family must see it.
CANARY_FAMILY = "firestore_reads"
# How long a self-check must see nothing before alerting: covers a fresh deploy,
# a paused guard that resumes, and the few minutes metrics take to arrive.
BLIND_AFTER = timedelta(hours=1)


def money(amount: float) -> str:
    """2 decimals, or 2 significant digits below a cent (a 0.001 limit is not 0.00)."""
    return f"{amount:.2f}" if amount == 0 or abs(amount) >= 0.01 else f"{amount:.2g}"


@dataclass(frozen=True, slots=True)
class Window:
    name: str  # "monthly" or "rolling"
    label: str  # for humans: "month to date", "last 24h"
    start: datetime
    limit: float
    # With action NONE, alert once per period: "2026-12" or "2026-12-04".
    period: str


class AntiBurst:
    def __init__(
        self,
        *,
        settings: Settings,
        state: State,
        usage: UsageReader,
        kill_switch: KillSwitch,
        fetch_skus: SkuFetcher = fetch_catalog_skus,
        families: Sequence[Family] = FAMILIES,
    ) -> None:
        self.settings = settings
        self.state = state
        self.usage = usage
        self.kill_switch = kill_switch
        self.families = families
        self.catalog = CatalogCache(
            currency=settings.currency,
            refresh_hours=settings.catalog_refresh_hours,
            state=state,
            fetch_skus=fetch_skus,
            families=families,
        )

    def run(self, now: datetime) -> dict[str, Any]:
        cur = self.settings.currency
        report: dict[str, Any] = {"currency": cur, "exceeded": False, "windows": []}
        windows = self._windows(now)
        self._check_permissions(now)
        if self.settings.api_calls_limit is not None:
            report["api_calls"] = calls = self._api_calls(now, required=not windows)
            if calls["exceeded"]:
                report["exceeded"] = True
                if calls["killed"]:
                    return report  # billing is cut: no need to estimate costs
        if not windows:
            return report
        catalog = self.catalog.get(now)
        unpriced: dict[str, dict[str, Any]] = {}
        for window in windows:
            total, lines = self._estimate(catalog, window, now, unpriced)
            exceeded = total >= window.limit
            report["windows"].append(
                {
                    "window": window.name,
                    "start": window.start.isoformat(),
                    "estimated_cost": round(total, 4),
                    "limit": window.limit,
                    "exceeded": exceeded,
                    "lines": lines,
                }
            )
            amounts = f"{money(total)} / {money(window.limit)} {cur}"
            log.info(
                f"Anti-burst estimate ({window.label}): {amounts}",
                window=window.name,
                estimated_cost=round(total, 4),
                limit=window.limit,
                lines=lines,
            )
            if exceeded:
                report["exceeded"] = True
                self._exceeded(window, total, now)
                if self.settings.action is not Action.NONE:
                    return report  # billing is cut: nothing else matters
        if unpriced:
            report["unpriced"] = list(unpriced.values())
            report["exceeded"] |= self._unpriced(list(unpriced.values()), now)
        self._canary(now)
        return report

    def _windows(self, now: datetime) -> list[Window]:
        s = self.settings
        # Checked here, not in Settings: a bad anti-burst setting must never
        # stop the budget kill switch, which reads the same configuration.
        if (
            s.anti_burst_monthly_limit is None
            and s.anti_burst_rolling_limit is None
            and s.api_calls_limit is None
        ):
            raise ValueError("nothing to watch: enable a cost window or the API call guard")
        for name, hours in (
            ("rolling window", s.anti_burst_rolling_hours),
            ("API call window", s.api_calls_window_hours),
        ):
            if not 1 <= hours <= MAX_ROLLING_HOURS:
                raise ValueError(f"anti-burst {name} must be 1 to {MAX_ROLLING_HOURS} hours")
        windows = []
        if (monthly := s.anti_burst_monthly_limit) is not None:
            start = billing_month_start(now)
            windows.append(Window("monthly", "month to date", start, monthly, f"{start:%Y-%m}"))
        if s.anti_burst_rolling_limit is not None:
            hours = s.anti_burst_rolling_hours
            windows.append(
                Window(
                    "rolling",
                    f"last {hours:g}h",
                    now - timedelta(hours=hours),
                    s.anti_burst_rolling_limit,
                    f"{now.astimezone(BILLING_TZ):%Y-%m-%d}",
                )
            )
        return windows

    def _check_permissions(self, now: datetime) -> None:
        """A revoked role would only show when the kill switch fires: check every run."""
        try:
            missing = self.kill_switch.missing_permissions()
        except Exception:
            log.warning("Cannot check Defuse's permissions.", exc_info=True)
            return
        if missing and self._first("permissions", f"{now.astimezone(BILLING_TZ):%Y-%m-%d}", now):
            s = self.settings
            log.alert(
                f"Defuse could not {s.action} {s.project_id} right now: its service account lacks"
                f" {', '.join(missing)}. Run `mise run deploy` to restore its roles.",
                missing=missing,
            )

    def _api_calls(self, now: datetime, *, required: bool) -> dict[str, Any]:
        s = self.settings
        assert s.api_calls_limit is not None
        limit, hours = s.api_calls_limit, s.api_calls_window_hours
        label, start = f"last {hours:g}h", now - timedelta(hours=hours)
        try:
            series = self.usage.api_calls(start, now)
        except Exception:
            if required:
                raise  # nothing else checked: fail the run
            log.error("Cannot read API calls from Cloud Monitoring.", exc_info=True)
            return {"window": label, "exceeded": False, "killed": False, "error": True}
        per_api: dict[str, float] = {}
        for item in series:
            api = item.labels.get("service", "unknown")
            per_api[api] = per_api.get(api, 0) + item.total
        total = sum(per_api.values())
        top = [
            {"api": api, "calls": int(calls)}
            for api, calls in sorted(per_api.items(), key=lambda kv: -kv[1])[:10]
        ]
        exceeded = total >= limit
        self._watch_blind(
            "api_calls",
            seen=total,
            now=now,
            what=f"Cloud Monitoring shows no Google API call at all over the {label}, not even"
            " Defuse's own (about 150 an hour): the API call guard is blind.",
        )
        log.info(
            f"API calls ({label}): {total:,.0f} / {limit:,.0f}",
            window="api_calls",
            calls=int(total),
            limit=limit,
            top=top,
        )
        killed = False
        if exceeded:
            busiest = ", ".join(f"{t['api']} ({t['calls']:,})" for t in top[:3])
            reason = f"{total:,.0f} API calls ({label}) >= limit {limit:,.0f}, busiest: {busiest}"
            killed = s.api_calls_action is GuardAction.KILL and s.action is not Action.NONE
            if killed:
                self.kill_switch.trigger(reason)
            elif self._first("api_calls", f"{now.astimezone(BILLING_TZ):%Y-%m-%d}", now):
                # Alert only: once a day is enough, the logs keep every run.
                log.alert(f"Too many Google API calls on {s.project_id}: {reason}", top=top)
        return {
            "window": label,
            "start": start.isoformat(),
            "calls": int(total),
            "limit": limit,
            "exceeded": exceeded,
            "killed": killed,
            "top": top,
        }

    def _estimate(
        self,
        catalog: Catalog,
        window: Window,
        now: datetime,
        unpriced: dict[str, dict[str, Any]],
    ) -> tuple[float, list[dict[str, Any]]]:
        """Estimated cost of the window. Usage without a price goes into `unpriced`."""
        total = 0.0
        lines: list[dict[str, Any]] = []
        failed = 0
        for family in self.families:
            try:
                series_list = self.usage.between(family, window.start, now)
            except Exception:
                # One broken family must not blind the others.
                log.error(f"Cannot read usage for {family.name}", exc_info=True, family=family.name)
                failed += 1
                continue
            for series in series_list:
                if series.total <= 0:
                    continue
                cost, sku = price(family, series.labels, series.total, catalog)
                if sku is None:
                    key = f"{family.name}:" + ",".join(
                        f"{k}={v}" for k, v in sorted(series.labels.items())
                    )
                    seen = unpriced.get(key, {}).get("usage", 0.0)
                    unpriced[key] = {
                        "family": family.name,
                        "labels": series.labels,
                        "usage": max(seen, series.total),  # windows overlap: keep the widest
                    }
                    continue
                total += cost
                lines.append(
                    {
                        "family": family.name,
                        "labels": series.labels,
                        "usage": series.total,
                        "cost": round(cost, 4),
                        "sku": sku.sku_id,
                        "sku_description": sku.description,
                    }
                )
        if self.families and failed == len(self.families):
            # An estimate of 0 would look healthy: fail the run instead.
            raise RuntimeError("cannot read usage for any watched service")
        return total, lines

    def _exceeded(self, window: Window, total: float, now: datetime) -> None:
        cur = self.settings.currency
        reason = (
            f"anti-burst estimate ({window.label}) {money(total)} {cur} "
            f">= limit {money(window.limit)} {cur}"
        )
        # With NONE the guard would alert every 5 minutes: once per period is enough.
        if self.settings.action is Action.NONE and not self._first(
            f"anti_burst:{window.name}", window.period, now
        ):
            return
        self.kill_switch.trigger(reason)

    def _unpriced(self, items: list[dict[str, Any]], now: datetime) -> bool:
        """Usage Defuse cannot price. Returns True if it ran the kill switch."""
        s = self.settings
        what = "; ".join(f"{i['family']} {i['labels']} ({i['usage']:g})" for i in items)
        if s.unpriced_action is GuardAction.KILL and s.action is not Action.NONE:
            self.kill_switch.trigger(f"usage Defuse cannot price (unpriced_action KILL): {what}")
            return True
        month = f"{billing_month_start(now):%Y-%m}"
        for item in items:
            labels = ",".join(f"{k}={v}" for k, v in sorted(item["labels"].items()))
            if self._first(f"unpriced:{item['family']}:{labels}", month, now):
                log.alert(
                    "Usage Defuse cannot price, NOT counted in the estimate:"
                    f" {item['family']} {item['labels']}",
                    **item,
                )
        return False

    def _canary(self, now: datetime) -> None:
        """Firestore reads over the last hour: at least Defuse's own, or it is blind."""
        family = next((f for f in self.families if f.name == CANARY_FAMILY), None)
        if family is None:
            return
        try:
            reads = sum(s.total for s in self.usage.between(family, now - BLIND_AFTER, now))
        except Exception:
            log.error("Cannot read the Firestore canary from Cloud Monitoring.", exc_info=True)
            return
        self._watch_blind(
            CANARY_FAMILY,
            seen=reads,
            now=now,
            what="Cloud Monitoring shows no Firestore read in the last hour, not even Defuse's"
            " own: usage is not reaching Defuse, so the cost estimate is blind (it reads 0).",
        )

    def _watch_blind(self, check: str, *, seen: float, now: datetime, what: str) -> None:
        """Alert (once a day) when `check` has seen no usage at all for BLIND_AFTER."""
        try:
            since = self.state.blind_since(check)
            if seen > 0:
                if since is not None:
                    self.state.set_blind(check, None)
                return
            if since is None:
                self.state.set_blind(check, now)
                return
        except Exception:
            log.error("Cannot read the self-check state from Firestore.", exc_info=True)
            return
        if now - since < BLIND_AFTER:
            return
        if self._first(f"blind:{check}", f"{now.astimezone(BILLING_TZ):%Y-%m-%d}", now):
            log.alert(
                f"Defuse is blind on {self.settings.project_id}: {what} A metric may have been"
                " renamed, or the service account lost roles/monitoring.viewer. Check the"
                " Defuse logs, and update Defuse.",
                check=check,
                blind_since=since.isoformat(),
            )

    def _first(self, key: str, period: str, now: datetime) -> bool:
        """True the first time `key` is seen in `period` (fails open)."""
        try:
            return self.state.should_alert(key, now, period)
        except Exception:
            log.error("Cannot read alert history from Firestore, alerting anyway.", exc_info=True)
            return True

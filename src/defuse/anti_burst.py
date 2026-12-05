"""Anti-burst guard: estimate spend from live usage, act before billing data lags.

Each run:
1. Load the resolved SKU prices (catalog.py: cached in Firestore, refreshed
   from the Cloud Billing Catalog every 6 hours).
2. For each enabled window (billing month to date, last N hours), read the
   usage of every family from Cloud Monitoring and price each usage series
   with its most expensive matching SKU.
3. Trigger the kill switch as soon as one window's estimate reaches its limit.

Below the limit, it also e-mails once a month when the month's pace would reach
the monthly limit before the month ends (the trend).

The API call guard runs first when enabled: it counts every successful Google
API request made in the project over the last N hours (priced or not, from any caller) and
alerts, or triggers the kill switch, above a limit. It catches what the cost
estimate cannot see: a leaked API key on an unwatched API, a runaway loop.

Each run also runs the self-checks (health.py): permissions, and blind metrics.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from defuse import log
from defuse.catalog import CatalogCache, SkuFetcher, fetch_catalog_skus, price
from defuse.config import Action, GuardAction, Settings
from defuse.families import FAMILIES, Family
from defuse.health import Health
from defuse.kill_switch import KillSwitch
from defuse.state import Catalog, State
from defuse.usage import BILLING_TZ, UsageReader, billing_day, billing_month_start

# 31 days, the longest billing month (Cloud Monitoring keeps these metrics 6 weeks).
MAX_WINDOW_HOURS = 31 * 24
# The trend needs a few days of the month: one busy hour on the 1st is not a pace.
TREND_AFTER = timedelta(days=3)


def money(amount: float) -> str:
    """2 decimals, or 2 significant digits below a cent (a 0.001 limit is not 0.00).

    Never in scientific notation: 0.0000087, not 8.7e-06.
    """
    if amount == 0 or abs(amount) >= 0.01:
        return f"{amount:.2f}"
    return format(Decimal(f"{amount:.2g}"), "f")


def _labels_key(labels: dict[str, str]) -> str:
    """'k1=v1,k2=v2': one usage series, in alert keys."""
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items()))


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
            state=state,
            fetch_skus=fetch_skus,
            families=families,
        )
        self.health = Health(
            settings=settings, state=state, usage=usage, kill_switch=kill_switch, families=families
        )

    def run(self, now: datetime) -> dict[str, Any]:
        report: dict[str, Any] = {
            "currency": self.settings.currency,
            "exceeded": False,
            "windows": [],
        }
        windows = self._windows(now)
        self.health.check_permissions(now)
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
            entry = self._window_report(window, total, lines)
            report["windows"].append(entry)
            if total >= window.limit:
                report["exceeded"] = True
                self._exceeded(window, total, now)
                if self.settings.action is not Action.NONE:
                    return report  # billing is cut: nothing else matters
            elif window.name == "monthly":
                entry["limit_reached_on"] = self._trend(window, total, now)
            self._fallbacks(lines, now)
        if unpriced:
            report["unpriced"] = items = list(unpriced.values())
            report["exceeded"] |= self._unpriced(items, catalog, now)
        self.health.canary(now)
        return report

    def _windows(self, now: datetime) -> list[Window]:
        s = self.settings
        # Checked here, not in Settings: a bad anti-burst setting must never
        # stop the budget kill switch, which reads the same configuration.
        if s.invalid:
            raise ValueError("invalid anti-burst settings: " + "; ".join(s.invalid))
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
            if not 1 <= hours <= MAX_WINDOW_HOURS:
                raise ValueError(f"the {name} must be 1 to {MAX_WINDOW_HOURS} hours")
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
                    billing_day(now),
                )
            )
        return windows

    def _window_report(
        self, window: Window, total: float, lines: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Logs the estimate of one window, and returns its part of the run report."""
        amounts = f"{money(total)} / {money(window.limit)} {self.settings.currency}"
        log.info(
            f"Anti-burst estimate ({window.label}): {amounts}",
            window=window.name,
            estimated_cost=round(total, 4),
            limit=window.limit,
            lines=lines,
        )
        return {
            "window": window.name,
            "start": window.start.isoformat(),
            "estimated_cost": round(total, 4),
            "limit": window.limit,
            "exceeded": total >= window.limit,
            "lines": lines,
        }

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
        self.health.watch_blind(
            "api_calls",
            seen=total,
            now=now,
            what=f"Cloud Monitoring shows no Google API call at all over the {label}, not even"
            " Defuse's own (about 100 an hour): the API call guard is blind.",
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
            # Short names: the e-mail subject stops at 255 bytes, and other alerts of
            # the run may follow in it. The logs keep the full names (top).
            busiest = ", ".join(
                f"{str(t['api']).removesuffix('.googleapis.com')} ({t['calls']:,})" for t in top[:3]
            )
            reason = f"{total:,.0f} API calls ({label}) >= limit {limit:,.0f}, busiest: {busiest}"
            killed = s.api_calls_action is GuardAction.KILL and s.action is not Action.NONE
            if killed:
                self.kill_switch.trigger(reason)
            elif self.state.alert_once("api_calls", now, billing_day(now)):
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
                    key = f"{family.name}:{_labels_key(series.labels)}"
                    seen = unpriced.get(key, {}).get("usage", 0.0)
                    unpriced[key] = {
                        "family": family.name,
                        "labels": series.labels,
                        "usage": max(seen, series.total),  # windows overlap: keep the widest
                    }
                    continue
                total += cost
                line = {
                    "family": family.name,
                    "labels": series.labels,
                    "usage": series.total,
                    "cost": round(cost, 4),
                    "sku": sku.sku_id,
                    "sku_description": sku.description,
                }
                if not family.recognised(series.labels, catalog.get(family.name, [])):
                    line["fallback"] = True  # no SKU of its own: the family's priciest
                lines.append(line)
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
        if self.settings.action is Action.NONE and not self.state.alert_once(
            f"anti_burst:{window.name}", now, window.period
        ):
            return
        self.kill_switch.trigger(reason)

    def _trend(self, window: Window, total: float, now: datetime) -> str | None:
        """The day the monthly limit is reached at this month's pace, if before the
        month ends. E-mailed once a month: advice, nothing is cut."""
        elapsed = now - window.start
        if total <= 0 or elapsed < TREND_AFTER:
            return None
        month = billing_month_start(window.start + timedelta(days=32)) - window.start
        needed = elapsed.total_seconds() * window.limit / total  # seconds to the limit
        if needed >= month.total_seconds():
            return None
        reached = window.start + timedelta(seconds=needed)
        day = f"{reached.astimezone(BILLING_TZ):%Y-%m-%d}"
        if self.state.alert_once("trend", now, window.period):
            cur = self.settings.currency
            log.alert(
                f"At this month's pace, {self.settings.project_id} reaches its anti-burst limit"
                f" around {day}: estimate {money(total)} / {money(window.limit)} {cur} so far."
                " Nothing was cut.",
                advice=True,
                limit_reached_on=day,
            )
        return day

    def _fallbacks(self, lines: list[dict[str, Any]], now: datetime) -> None:
        """Usage priced with a fallback SKU: counted, but its real price is unknown."""
        month = f"{billing_month_start(now):%Y-%m}"
        for line in lines:
            if line.get("fallback") and self.state.alert_once(
                f"fallback:{line['family']}:{_labels_key(line['labels'])}", now, month
            ):
                log.alert(
                    f"Defuse has no price for {line['family']} {line['labels']}: counted at the"
                    f" most expensive one it knows ({line['sku_description']}). If the real price"
                    " is higher, the estimate is too low: check it, and update Defuse.",
                    advice=True,
                    **line,
                )

    def _unpriced(self, items: list[dict[str, Any]], catalog: Catalog, now: datetime) -> bool:
        """Usage Defuse cannot price. Returns True if it ran the kill switch."""
        s = self.settings
        # A family with no SKU at all is Defuse's fault (its rule no longer matches
        # the catalog, already e-mailed as an error), not suspicious usage: never
        # cut billing for it. Defuse's own Firestore reads would be enough.
        suspicious = [i for i in items if catalog.get(i["family"])]
        if suspicious and s.unpriced_action is GuardAction.KILL and s.action is not Action.NONE:
            what = "; ".join(f"{i['family']} {i['labels']} ({i['usage']:g})" for i in suspicious)
            self.kill_switch.trigger(f"usage Defuse cannot price (unpriced_action KILL): {what}")
            return True
        month = f"{billing_month_start(now):%Y-%m}"
        for item in items:
            if self.state.alert_once(
                f"unpriced:{item['family']}:{_labels_key(item['labels'])}", now, month
            ):
                log.alert(
                    "Usage Defuse cannot price, NOT counted in the estimate:"
                    f" {item['family']} {item['labels']}",
                    **item,
                )
        return False

"""Anti-burst guard: estimate spend from live usage, act before billing data lags.

Each run:
1. Load the resolved SKU catalog from Firestore; refresh it from the Cloud
   Billing Catalog when it is older than `catalog_refresh_hours`, and report
   price changes and new/removed SKUs.
2. For each enabled window (billing month to date, last N hours), read the
   usage of every family from Cloud Monitoring and price each usage series
   with its most expensive matching SKU.
3. Trigger the kill switch as soon as one window's estimate reaches its limit.

The API call guard runs first when enabled: it counts every Google API request
made in the project over the last N hours (priced or not, from any caller) and
alerts, or triggers the kill switch, above a limit. It catches what the cost
estimate cannot see: a leaked API key on an unwatched API, a runaway loop.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from defuse import log
from defuse.config import Action, ApiCallsAction, Settings
from defuse.families import FAMILIES, Family
from defuse.kill_switch import KillSwitch
from defuse.pricing import Sku, max_cost
from defuse.state import Catalog, CatalogSnapshot, State
from defuse.usage import BILLING_TZ, UsageReader, billing_month_start

# Cloud Monitoring keeps usage metrics for 6 weeks.
MAX_ROLLING_HOURS = 31 * 24

SkuFetcher = Callable[[str, str], Iterable[Sku]]  # (service_id, currency) -> SKUs


def fetch_catalog_skus(service_id: str, currency: str) -> Iterable[Sku]:
    from google.cloud import billing_v1  # noqa: PLC0415 - keep cold starts light

    client = billing_v1.CloudCatalogClient()
    request = {"parent": f"services/{service_id}", "currency_code": currency, "page_size": 5000}
    for raw in client.list_skus(request=request):
        if sku := Sku.from_catalog(raw):
            yield sku


def money(amount: float) -> str:
    """2 decimals, or 2 significant digits below a cent (a 0.001 limit is not 0.00)."""
    return f"{amount:.2f}" if amount == 0 or abs(amount) >= 0.01 else f"{amount:.2g}"


def diff_catalogs(old: Catalog, new: Catalog) -> dict[str, list[Any]]:
    """New, removed and repriced SKUs between two snapshots."""
    old_by_id = {s.sku_id: s for skus in old.values() for s in skus}
    new_by_id = {s.sku_id: s for skus in new.values() for s in skus}
    return {
        "new": sorted(new_by_id.keys() - old_by_id.keys()),
        "removed": sorted(old_by_id.keys() - new_by_id.keys()),
        "repriced": [
            {
                "sku": sku_id,
                "description": sku.description,
                # Firestore rejects arrays nested in arrays: tiers as objects.
                "old": [{"start": t.start, "price": t.unit_price} for t in old_by_id[sku_id].tiers],
                "new": [{"start": t.start, "price": t.unit_price} for t in sku.tiers],
            }
            for sku_id, sku in sorted(new_by_id.items())
            if sku_id in old_by_id and old_by_id[sku_id].tiers != sku.tiers
        ],
    }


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
        self.fetch_skus = fetch_skus
        self.families = families

    def run(self, now: datetime) -> dict[str, Any]:
        cur = self.settings.currency
        report: dict[str, Any] = {"currency": cur, "exceeded": False, "windows": []}
        windows = self._windows(now)
        if self.settings.api_calls_limit is not None:
            report["api_calls"] = calls = self._api_calls(now, required=not windows)
            if calls["exceeded"]:
                report["exceeded"] = True
                if calls["killed"]:
                    return report  # billing is cut: no need to estimate costs
        if not windows:
            return report
        catalog = self.catalog(now)
        for window in windows:
            total, lines = self._estimate(catalog, window, now)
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
                    break  # billing is cut: the other window no longer matters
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
            killed = s.api_calls_action is ApiCallsAction.KILL and s.action is not Action.NONE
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
        self, catalog: Catalog, window: Window, now: datetime
    ) -> tuple[float, list[dict[str, Any]]]:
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
                cost, sku = max_cost(
                    family.candidates(series.labels, catalog.get(family.name, [])), series.total
                )
                if sku is None:
                    self._unpriced(family, series.labels, series.total, now)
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

    def _unpriced(
        self, family: Family, labels: dict[str, str], usage: float, now: datetime
    ) -> None:
        key = f"unpriced:{family.name}:" + ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        if self._first(key, f"{billing_month_start(now):%Y-%m}", now):
            log.alert(
                f"Usage Defuse cannot price, NOT counted in the estimate: {family.name} {labels}",
                family=family.name,
                labels=labels,
                usage=usage,
            )

    def _first(self, key: str, period: str, now: datetime) -> bool:
        """True the first time `key` is seen in `period` (fails open)."""
        try:
            return self.state.should_alert(key, now, period)
        except Exception:
            log.error("Cannot read alert history from Firestore, alerting anyway.", exc_info=True)
            return True

    # --- catalog --------------------------------------------------------------

    def catalog(self, now: datetime) -> Catalog:
        """Resolved SKUs per family, from the Firestore cache or a fresh catalog read."""
        cached = self._load_cached()
        if cached and cached.currency != self.settings.currency:
            cached = None  # prices in another currency are useless
        max_age = timedelta(hours=self.settings.catalog_refresh_hours)
        if cached and now - cached.refreshed_at < max_age:
            return cached.families
        try:
            fetched = self._fetch()
        except Exception:
            if not cached:
                raise
            log.error("Catalog refresh failed, using the cached one.", exc_info=True)
            return cached.families
        if cached:
            # A family whose rule matches nothing anymore (catalog wording
            # change, already reported by _fetch) keeps its last known prices.
            for name, skus in fetched.items():
                if not skus and cached.families.get(name):
                    fetched[name] = cached.families[name]
        fresh = CatalogSnapshot(now, self.settings.currency, fetched)
        if cached:
            self._report_changes(cached.families, fresh.families, now)
        try:
            self.state.save_catalog(fresh)
        except Exception:
            log.error("Cannot save the catalog to Firestore.", exc_info=True)
        return fresh.families

    def _load_cached(self) -> CatalogSnapshot | None:
        try:
            return self.state.load_catalog()
        except Exception:
            # Firestore is a cache here: the guard keeps working without it.
            log.error("Cannot load the catalog from Firestore, refreshing.", exc_info=True)
            return None

    def _fetch(self) -> Catalog:
        catalog: Catalog = {family.name: [] for family in self.families}
        for service_id in dict.fromkeys(f.service_id for f in self.families):
            members = [f for f in self.families if f.service_id == service_id]
            for sku in self.fetch_skus(service_id, self.settings.currency):
                for family in members:
                    if family.matches(sku.description):
                        catalog[family.name].append(sku)
        for name, skus in catalog.items():
            if not skus:
                # The catalog wording changed: this family is no longer watched.
                log.error(f"No SKU matches family {name}: its rule needs an update.", family=name)
        return catalog

    def _report_changes(self, old: Catalog, new: Catalog, now: datetime) -> None:
        changes = diff_catalogs(old, new)
        if not any(changes.values()):
            return
        log.info(
            f"Catalog changed: {len(changes['new'])} new, {len(changes['removed'])} removed, "
            f"{len(changes['repriced'])} repriced SKUs.",
            changes=changes,
        )
        if changes["repriced"]:
            log.alert(
                f"{len(changes['repriced'])} watched SKU prices changed.",
                repriced=changes["repriced"][:20],
            )
        try:
            self.state.record_changes(now, changes)
        except Exception:
            log.error("Cannot record catalog changes to Firestore.", exc_info=True)

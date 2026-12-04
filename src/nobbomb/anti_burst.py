"""Anti-burst guard: estimate spend from live usage, act before billing data lags.

Each run:
1. Load the resolved SKU catalog from Firestore; refresh it from the Cloud
   Billing Catalog when it is older than `catalog_refresh_hours`, and report
   price changes and new/removed SKUs.
2. For each enabled window (billing month to date, last N hours), read the
   usage of every family from Cloud Monitoring and price each usage series
   with its most expensive matching SKU.
3. Trigger the kill switch as soon as one window's estimate reaches its limit.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nobbomb import log
from nobbomb.config import Action, Settings
from nobbomb.families import FAMILIES, Family
from nobbomb.kill_switch import KillSwitch
from nobbomb.pricing import Sku, max_cost
from nobbomb.state import Catalog, CatalogSnapshot, State
from nobbomb.usage import BILLING_TZ, UsageReader, billing_month_start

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
        catalog = self._catalog(now)
        cur = self.settings.currency
        report: dict[str, Any] = {"currency": cur, "exceeded": False, "windows": []}
        for window in self._windows(now):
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
            log.info(
                f"Anti-burst estimate ({window.label}): {total:.2f} / {window.limit:.2f} {cur}",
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
        if s.anti_burst_monthly_limit is None and s.anti_burst_rolling_limit is None:
            raise ValueError("no anti-burst window enabled (monthly or rolling)")
        if not 1 <= s.anti_burst_rolling_hours <= MAX_ROLLING_HOURS:
            raise ValueError(f"anti-burst rolling window must be 1 to {MAX_ROLLING_HOURS} hours")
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
            f"anti-burst estimate ({window.label}) {total:.2f} {cur} "
            f">= limit {window.limit:.2f} {cur}"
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
                f"Usage NoBBomb cannot price, NOT counted in the estimate: {family.name} {labels}",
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

    def _catalog(self, now: datetime) -> Catalog:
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

"""Anti-burst guard: estimate month-to-date cost from live usage, act before billing data lags.

Each run:
1. Load the resolved SKU catalog from Firestore; refresh it from the Cloud
   Billing Catalog when it is older than `catalog_refresh_hours`, and report
   price changes and new/removed SKUs.
2. Read month-to-date usage of every family from Cloud Monitoring.
3. Price each usage series with its most expensive matching SKU.
4. Trigger the kill switch when the estimate reaches the configured limit.
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from nobbomb import log
from nobbomb.config import Action, Settings
from nobbomb.families import FAMILIES, Family
from nobbomb.kill_switch import KillSwitch
from nobbomb.pricing import Sku, max_cost
from nobbomb.state import Catalog, CatalogSnapshot, State
from nobbomb.usage import UsageReader, billing_month_start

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
        total = 0.0
        lines: list[dict[str, Any]] = []
        for family in self.families:
            try:
                series_list = self.usage.month_to_date(family, now)
            except Exception:
                # One broken family must not blind the others.
                log.error(f"Cannot read usage for {family.name}", exc_info=True, family=family.name)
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

        limit = self.settings.anti_burst_limit
        report = {
            "estimated_cost": round(total, 4),
            "limit": limit,
            "currency": self.settings.currency,
            "exceeded": total >= limit,
            "lines": lines,
        }
        log.info(
            f"Anti-burst estimate: {total:.2f} / {limit:.2f} {self.settings.currency}",
            report=report,
        )
        if report["exceeded"]:
            self._exceeded(total, limit, now)
        return report

    def _exceeded(self, total: float, limit: float, now: datetime) -> None:
        reason = (
            f"anti-burst estimate {total:.2f} {self.settings.currency} "
            f">= limit {limit:.2f} {self.settings.currency}"
        )
        # With NONE the guard would alert every 5 minutes: once a month is enough.
        if self.settings.action is Action.NONE and not self._first_this_month("anti_burst", now):
            return
        self.kill_switch.trigger(reason)

    def _unpriced(
        self, family: Family, labels: dict[str, str], usage: float, now: datetime
    ) -> None:
        key = f"unpriced:{family.name}:" + ",".join(f"{k}={v}" for k, v in sorted(labels.items()))
        if self._first_this_month(key, now):
            log.alert(
                f"Usage NoBBomb cannot price, NOT counted in the estimate: {family.name} {labels}",
                family=family.name,
                labels=labels,
                usage=usage,
            )

    def _first_this_month(self, key: str, now: datetime) -> bool:
        try:
            # Billing months follow Pacific time, like the usage they describe.
            return self.state.should_alert(key, now, f"{billing_month_start(now):%Y-%m}")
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
            fresh = CatalogSnapshot(now, self.settings.currency, self._fetch())
        except Exception:
            if not cached:
                raise
            log.error("Catalog refresh failed, using the cached one.", exc_info=True)
            return cached.families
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

"""Resolved SKU prices per family, cached in Firestore.

The Cloud Billing Catalog is read at most every `refresh_hours`: each refresh
resolves every family's SKUs again (new models, regions, prices) and reports
what changed. Between refreshes, a run costs a single Firestore read.
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any

from defuse import log
from defuse.families import FAMILIES, Family
from defuse.pricing import Sku, Tier, max_cost
from defuse.state import Catalog, CatalogSnapshot, State

SkuFetcher = Callable[[str, str], Iterable[Sku]]  # (service_id, currency) -> SKUs


def fetch_catalog_skus(service_id: str, currency: str) -> Iterable[Sku]:
    from google.cloud import billing_v1  # noqa: PLC0415 - keep cold starts light

    client = billing_v1.CloudCatalogClient()
    request = {"parent": f"services/{service_id}", "currency_code": currency, "page_size": 5000}
    for raw in client.list_skus(request=request):
        if sku := Sku.from_catalog(raw):
            yield sku


def _tiers(tiers: Iterable[Tier]) -> list[dict[str, float]]:
    # Firestore rejects arrays nested in arrays: tiers as objects.
    return [{"start": t.start, "price": t.unit_price} for t in tiers]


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
                "old": _tiers(old_by_id[sku_id].tiers),
                "new": _tiers(sku.tiers),
            }
            for sku_id, sku in sorted(new_by_id.items())
            if sku_id in old_by_id and old_by_id[sku_id].tiers != sku.tiers
        ],
    }


def price(
    family: Family, labels: dict[str, str], usage: float, catalog: Catalog
) -> tuple[float, Sku | None]:
    """Cost of one usage series: its most expensive candidate SKU (None: unpriceable)."""
    return max_cost(family.candidates(labels, catalog.get(family.name, [])), usage)


class CatalogCache:
    def __init__(
        self,
        *,
        currency: str,
        refresh_hours: float,
        state: State,
        fetch_skus: SkuFetcher = fetch_catalog_skus,
        families: Sequence[Family] = FAMILIES,
    ) -> None:
        self.currency = currency
        self.refresh_hours = refresh_hours
        self.state = state
        self.fetch_skus = fetch_skus
        self.families = families

    def get(self, now: datetime) -> Catalog:
        """Resolved SKUs per family, from the Firestore cache or a fresh catalog read."""
        cached = self._load_cached()
        if cached and cached.currency != self.currency:
            cached = None  # prices in another currency are useless
        max_age = timedelta(hours=self.refresh_hours)
        # A cache resolved for other families (a Defuse upgrade added or renamed
        # one) would leave that usage unpriced until the next refresh.
        same_families = cached and set(cached.families) == {f.name for f in self.families}
        if cached and same_families and now - cached.refreshed_at < max_age:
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
            self._report_changes(cached.families, fetched, now)
        fresh = CatalogSnapshot(now, self.currency, fetched)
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
            for sku in self.fetch_skus(service_id, self.currency):
                for family in members:
                    if family.matches(sku.description):
                        catalog[family.name].append(sku)
        for name, skus in catalog.items():
            if not skus:
                # The catalog wording changed: this family is no longer watched.
                log.error(f"No SKU matches family {name}: its rule needs an update.", family=name)
        return catalog

    def _report_changes(self, old: Catalog, new: Catalog, now: datetime) -> None:
        """Logs and records what changed. Never e-mailed: the estimate already uses the
        new prices, and routine catalog churn would train users to ignore alerts. A
        family left with no SKU at all is the case that breaks it: _fetch e-mails that.
        """
        changes = diff_catalogs(old, new)
        if not any(changes.values()):
            return
        # WARNING (still not e-mailed) when SKUs disappear: a model or a region may
        # have lost its own price and fall back to the family's most expensive SKU.
        report = log.warning if changes["removed"] else log.info
        report(
            f"Catalog changed: {len(changes['new'])} new, {len(changes['removed'])} removed, "
            f"{len(changes['repriced'])} repriced SKUs.",
            changes=changes,
        )
        try:
            self.state.record_changes(now, changes)
        except Exception:
            log.error("Cannot record catalog changes to Firestore.", exc_info=True)

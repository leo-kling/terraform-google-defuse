"""SKU prices from the Cloud Billing Catalog, and tiered cost computation."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class Tier:
    start: float  # in usage units (e.g. TiB), as the catalog expresses it
    unit_price: float  # per usage unit, in the billing account currency


@dataclass(frozen=True, slots=True)
class Sku:
    sku_id: str
    description: str
    regions: tuple[str, ...]
    usage_unit: str
    # How many base units (what Cloud Monitoring counts: bytes, tokens, ops)
    # make one usage unit (what the price is expressed in: TiB, ...).
    base_units_per_usage_unit: float
    tiers: tuple[Tier, ...] = field(default=())

    def cost(self, base_units: float) -> float:
        """Price of `base_units` of usage, walking the price tiers."""
        usage = base_units / self.base_units_per_usage_unit
        total = 0.0
        for i, tier in enumerate(self.tiers):
            end = self.tiers[i + 1].start if i + 1 < len(self.tiers) else float("inf")
            if usage <= tier.start:
                break
            total += (min(usage, end) - tier.start) * tier.unit_price
        return total

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.sku_id,
            "d": self.description,
            "r": list(self.regions),
            "u": self.usage_unit,
            "f": self.base_units_per_usage_unit,
            "t": [[t.start, t.unit_price] for t in self.tiers],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Sku:
        return cls(
            sku_id=data["id"],
            description=data["d"],
            regions=tuple(data["r"]),
            usage_unit=data["u"],
            base_units_per_usage_unit=float(data["f"]),
            tiers=tuple(Tier(float(s), float(p)) for s, p in data["t"]),
        )

    @classmethod
    def from_catalog(cls, sku: Any) -> Sku | None:
        """Build from a `google.cloud.billing_v1.Sku`. None if it has no usable price."""
        if not sku.pricing_info:
            return None
        expr = sku.pricing_info[0].pricing_expression
        if not expr.tiered_rates:
            return None
        tiers = tuple(
            Tier(
                float(rate.start_usage_amount), rate.unit_price.units + rate.unit_price.nanos / 1e9
            )
            for rate in sorted(expr.tiered_rates, key=lambda r: r.start_usage_amount)
        )
        return cls(
            sku_id=sku.sku_id,
            description=sku.description,
            regions=tuple(sku.service_regions),
            usage_unit=expr.usage_unit,
            base_units_per_usage_unit=float(expr.base_unit_conversion_factor or 1),
            tiers=tiers,
        )


def max_cost(skus: Iterable[Sku], base_units: float) -> tuple[float, Sku | None]:
    """Most expensive candidate for this usage: estimates are an upper bound on purpose."""
    best: tuple[float, Sku | None] = (0.0, None)
    for sku in skus:
        cost = sku.cost(base_units)
        if best[1] is None or cost > best[0]:
            best = (cost, sku)
    return best

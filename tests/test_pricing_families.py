import pytest

from defuse.families import FAMILIES, Family, gemini_model_key
from defuse.pricing import Sku, Tier, max_cost

TIB = 2**40
BY_NAME = {f.name: f for f in FAMILIES}


def family_skus(catalog: dict[str, list[Sku]], family: Family) -> list[Sku]:
    return [s for s in catalog[family.service_id] if family.matches(s.description)]


def price(
    catalog: dict[str, list[Sku]], name: str, labels: dict[str, str], usage: float
) -> tuple[float, str | None]:
    family = BY_NAME[name]
    cost, sku = max_cost(family.candidates(labels, family_skus(catalog, family)), usage)
    return round(cost, 6), sku.description if sku else None


# --- tiers -------------------------------------------------------------------


def test_free_tiers_are_ignored() -> None:
    """Free tiers are shared by the whole billing account: never count on them."""
    bq = Sku("x", "Analysis", ("us",), "TiBy", TIB, (Tier(0, 0.0), Tier(1, 6.25)))
    assert bq.cost(0) == 0
    assert bq.cost(TIB // 2) == pytest.approx(3.125)
    assert bq.cost(5 * TIB) == pytest.approx(31.25)


def test_flat_cost() -> None:
    sku = Sku("x", "Gemini", ("global",), "count", 1, (Tier(0, 3e-7),))
    assert sku.cost(1_000_000) == pytest.approx(0.3)


def test_roundtrip() -> None:
    sku = Sku("x", "d", ("a", "b"), "TiBy", TIB, (Tier(0, 0.0), Tier(1, 6.25)))
    assert Sku.from_dict(sku.to_dict()) == sku


def test_max_cost_empty() -> None:
    assert max_cost([], 10) == (0.0, None)


# --- families against the real catalog extract --------------------------------


def test_firestore_uses_most_expensive_location(catalog: dict[str, list[Sku]]) -> None:
    # Iowa is 0.30 USD / million reads, the priciest locations 0.60: upper bound wins.
    assert price(catalog, "firestore_reads", {}, 1_000_000) == (
        0.6,
        "Cloud Firestore Read Ops Europe 3 (with free tier)",
    )


def test_firestore_ignores_enterprise_and_small_ops(catalog: dict[str, list[Sku]]) -> None:
    descriptions = {s.description for s in family_skus(catalog, BY_NAME["firestore_reads"])}
    assert all(d.startswith("Cloud Firestore Read Ops") for d in descriptions)


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("US", (31.25, "Analysis")),
        ("EU", (31.25, "Analysis")),
        ("us-central1", (31.25, "Analysis (us-central1)")),
        ("europe-west9", (39.0625, "Analysis (europe-west9)")),
        # Unknown location: most expensive SKU (BigQuery Omni, no free tier).
        ("mars-north1", (52.7345, "Analysis (aws-ap-southeast-2)")),
    ],
)
def test_bigquery_by_location(
    catalog: dict[str, list[Sku]], location: str, expected: tuple[float, str]
) -> None:
    assert price(catalog, "bigquery_analysis", {"location": location}, 5 * TIB) == expected


def test_bigquery_ignores_slots(catalog: dict[str, list[Sku]]) -> None:
    assert "Analysis Slots Attribution" not in {
        s.description for s in family_skus(catalog, BY_NAME["bigquery_analysis"])
    }


@pytest.mark.parametrize(
    ("model_id", "key"),
    [
        ("gemini-2.5-flash", "2.5 flash"),
        ("gemini-2.5-flash-lite", "2.5 flash lite"),
        ("gemini-2.0-flash-001", "2 flash"),
        ("gemini-3-pro-preview", "3 pro"),
        ("gemini-3-pro-image-preview", "3 pro image"),
        ("gemini-2.5-flash-preview-09-2025", "2.5 flash"),
        ("publishers/google/models/gemini-1.5-pro-002", "1.5 pro"),
        ("claude-opus-4", None),
        ("", None),
    ],
)
def test_gemini_model_key(model_id: str, key: str | None) -> None:
    assert gemini_model_key(model_id) == key


@pytest.mark.parametrize(
    ("family", "model", "usd_per_million", "description"),
    [
        ("gemini_input_tokens", "gemini-2.5-flash", 0.3, "Gemini 2.5 Flash GA Text Input (Long) - Predictions"),
        ("gemini_output_tokens", "gemini-2.5-flash", 3.5, "Gemini 2.5 Flash Text Output (Thinking On) - Predictions"),
        ("gemini_output_tokens", "gemini-2.5-flash-lite", 0.4, "Gemini 2.5 Flash Lite Text Output - Predictions"),
        ("gemini_input_tokens", "gemini-2.5-pro", 2.5, "Gemini 2.5 Pro Text Input (Long) - Predictions"),
        ("gemini_output_tokens", "gemini-2.0-flash-001", 0.6, "Gemini 2.0 Flash Text Output (Long) - Predictions"),
        # One SKU line covers several models: "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - ...".
        ("gemini_output_tokens", "gemini-3-pro-preview", 18.0,
         "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Output (Long) - Predictions"),
        ("gemini_input_tokens", "gemini-3.1-pro-preview", 4.0,
         "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Input (Long) - Predictions"),
    ],
)  # fmt: skip
def test_gemini_prices(
    catalog: dict[str, list[Sku]], family: str, model: str, usd_per_million: float, description: str
) -> None:
    assert price(catalog, family, {"model_user_id": model}, 1_000_000) == (
        usd_per_million,
        description,
    )


def test_gemini_excludes_discounted_modes(catalog: dict[str, list[Sku]]) -> None:
    for name in ("gemini_input_tokens", "gemini_output_tokens"):
        for sku in family_skus(catalog, BY_NAME[name]):
            lowered = sku.description.lower()
            assert not any(w in lowered for w in ("batch", "caching", "priority", "flex"))


@pytest.mark.parametrize("model", ["gemini-4-ultra-preview", "gemini-99-ultra", "gemini-x"])
@pytest.mark.parametrize(
    ("family", "usd_per_million", "description"),
    [
        ("gemini_input_tokens", 4.0,
         "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Input (Long) - Predictions"),
        ("gemini_output_tokens", 18.0,
         "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Output (Long) - Predictions"),
    ],
)  # fmt: skip
def test_unknown_gemini_model_gets_the_highest_gemini_price(
    catalog: dict[str, list[Sku]], family: str, model: str, usd_per_million: float, description: str
) -> None:
    """A Gemini model Defuse does not recognise is priced high, never left out."""
    assert price(catalog, family, {"model_user_id": model}, 1_000_000) == (
        usd_per_million,
        description,
    )
    # The most expensive SKU of the whole family, whatever the catalog holds.
    highest, _ = max_cost(family_skus(catalog, BY_NAME[family]), 1_000_000)
    assert usd_per_million == round(highest, 6)


@pytest.mark.parametrize(
    "model",
    ["claude-opus-4", "publishers/anthropic/models/claude-opus-4-1", "llama-3.1-405b", ""],
)
@pytest.mark.parametrize("family", ["gemini_input_tokens", "gemini_output_tokens"])
def test_non_gemini_model_stays_unpriced(
    catalog: dict[str, list[Sku]], family: str, model: str
) -> None:
    """Claude, Llama... report the same metric, but a Gemini price could be too low
    for them: unpriced, so unpriced_action applies."""
    assert price(catalog, family, {"model_user_id": model}, 10) == (0.0, None)


def test_only_a_gemini_model_without_its_own_sku_is_a_fallback(
    catalog: dict[str, list[Sku]],
) -> None:
    """`recognised` is what makes the guard e-mail a fallback price."""
    family = BY_NAME["gemini_output_tokens"]
    skus = family_skus(catalog, family)
    assert family.recognised({"model_user_id": "gemini-2.5-flash"}, skus)
    assert not family.recognised({"model_user_id": "gemini-99-ultra"}, skus)
    # Not Gemini: unpriced, not a fallback.
    assert family.recognised({"model_user_id": "claude-opus-4"}, skus)
    assert BY_NAME["firestore_reads"].recognised({}, [])

"""Watched usage families: how to find their SKUs and how to measure their usage.

Google Cloud offers no link between a SKU and a Cloud Monitoring metric, so each family
states it once: a catalog service + a description rule on one side, a metric on
the other. Everything else (SKU ids, prices, new models, regions) is resolved
automatically from the catalog on every refresh.

When several SKUs could apply to the same usage (regions, Gemini variants...),
Defuse prices it with the most expensive one: estimates are an upper bound.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from defuse.pricing import Sku

Labels = Mapping[str, str]


@dataclass(frozen=True, slots=True)
class Family:
    name: str
    service_id: str  # Cloud Billing Catalog service, see https://cloud.google.com/skus
    matches: Callable[[str], bool]  # SKU description -> belongs to this family?
    metric: str
    metric_filter: str = ""
    group_by: tuple[str, ...] = ()
    # Labels of one usage series -> the SKUs that may price it. Empty = unpriceable.
    candidates: Callable[[Labels, Sequence[Sku]], Sequence[Sku]] = lambda _labels, skus: skus
    # False when `candidates` had no SKU of its own for this usage and fell back
    # to the family's most expensive one: the real price is then unknown.
    recognised: Callable[[Labels, Sequence[Sku]], bool] = lambda _labels, _skus: True


def _starts(prefix: str) -> Callable[[str], bool]:
    pattern = re.compile(rf"^{re.escape(prefix)}\b")
    return lambda description: bool(pattern.match(description))


# --- BigQuery ----------------------------------------------------------------

_BQ_ANALYSIS = re.compile(r"^Analysis(?: \([a-z0-9-]+\))?$")
_BQ_MULTI_REGIONS = {"us": "us", "eu": "europe"}


def _bigquery_candidates(labels: Labels, skus: Sequence[Sku]) -> Sequence[Sku]:
    location = labels.get("location", "").lower()
    region = _BQ_MULTI_REGIONS.get(location, location)
    return [s for s in skus if region in s.regions] or skus


# --- Gemini (Vertex AI) ------------------------------------------------------

# "Gemini 3.0 Pro / 3.1 Pro / 3 Pro Image - Text Output - Predictions"
# "Gemini 2.5 Flash GA Thinking Text Output (Long) - Predictions"
_GEMINI_SKU = re.compile(
    r"^gemini (?P<models>.+?)\s+(?:- )?(?:(?:ga|global|regional|thinking) )*"
    r"text (?P<direction>input|output)\b(?P<rest>.*)$"
)
# Discounted modes, opt-in Priority (about 1.8x, would inflate every estimate)
# and products measured by other metrics (tuning, Live API).
_GEMINI_EXCLUDED = re.compile(
    r"batch|cach|storage|off-?peak|flex|deferred|priority|tuning|tuned|live", re.IGNORECASE
)
_MODEL_SUFFIX = re.compile(r"^(preview|exp|experimental|latest|\d{2,4})$")


def _version(text: str) -> str:
    """'3.0 pro' and '3 pro' are the same model."""
    return re.sub(r"^(\d+)\.0\b", r"\1", text)


def gemini_model_key(model_id: str) -> str | None:
    """'gemini-2.5-flash-001' -> '2.5 flash'; None for non-Gemini models."""
    name = model_id.lower().rsplit("/", 1)[-1]
    if not name.startswith("gemini-"):
        return None
    words: list[str] = []
    for word in name.removeprefix("gemini-").split("-"):
        if words and _MODEL_SUFFIX.match(word):
            break
        words.append(word)
    return _version(" ".join(words)) or None


def _gemini_sku(description: str, direction: str) -> list[str] | None:
    """Model keys priced by this SKU, or None if it is not an on-demand text SKU."""
    match = _GEMINI_SKU.match(description.lower())
    if not match or match["direction"] != direction or "prediction" not in match["rest"]:
        return None
    if _GEMINI_EXCLUDED.search(match["models"] + match["rest"]):
        return None
    return [_version(" ".join(alias.split())) for alias in match["models"].split(" / ")]


def _gemini_family(direction: str) -> Family:
    def own(labels: Labels, skus: Sequence[Sku]) -> list[Sku] | None:
        """The SKUs naming this model. None: not a Gemini model."""
        key = gemini_model_key(labels.get("model_user_id", ""))
        if key is None:
            return None
        return [s for s in skus if key in (_gemini_sku(s.description, direction) or ())]

    def candidates(labels: Labels, skus: Sequence[Sku]) -> Sequence[Sku]:
        found = own(labels, skus)
        if found is None:
            # Not a Gemini model (Claude, Llama... report the same metric): the
            # priciest Gemini SKU could still be below its real price, so leave it
            # unpriced and let unpriced_action decide.
            return []
        # A Gemini model Defuse does not recognise (new name or naming scheme):
        # the most expensive Gemini SKU of this direction, as estimates err high.
        # `recognised` says so, and the guard e-mails it: a newer, pricier model
        # could still cost more than that.
        return found or skus

    def recognised(labels: Labels, skus: Sequence[Sku]) -> bool:
        return own(labels, skus) != []

    return Family(
        name=f"gemini_{direction}_tokens",
        service_id="C7E2-9256-1C43",
        matches=lambda description: _gemini_sku(description, direction) is not None,
        metric="aiplatform.googleapis.com/publisher/online_serving/token_count",
        metric_filter=(
            'resource.type = "aiplatform.googleapis.com/PublisherModel"'
            f' AND metric.label.type = "{direction}"'
        ),
        group_by=("resource.label.model_user_id",),
        candidates=candidates,
        recognised=recognised,
    )


FIRESTORE = "EE2C-7FAC-5E08"

FAMILIES: tuple[Family, ...] = (
    Family(
        name="firestore_reads",
        service_id=FIRESTORE,
        matches=_starts("Cloud Firestore Read Ops"),
        metric="firestore.googleapis.com/document/read_ops_count",
    ),
    Family(
        name="firestore_writes",
        service_id=FIRESTORE,
        matches=_starts("Cloud Firestore Entity Writes"),
        metric="firestore.googleapis.com/document/write_ops_count",
    ),
    Family(
        name="firestore_deletes",
        service_id=FIRESTORE,
        matches=_starts("Cloud Firestore Entity Deletes"),
        metric="firestore.googleapis.com/document/delete_ops_count",
    ),
    Family(
        name="firestore_ttl_deletes",
        service_id=FIRESTORE,
        matches=_starts("Cloud Firestore TTL Deletes"),
        metric="firestore.googleapis.com/document/ttl_deletion_count",
    ),
    Family(
        name="bigquery_analysis",
        service_id="24E6-581D-38E5",
        matches=lambda description: bool(_BQ_ANALYSIS.match(description)),
        metric="bigquery.googleapis.com/query/statement_scanned_bytes_billed",
        group_by=("resource.label.location",),
        candidates=_bigquery_candidates,
    ),
    _gemini_family("input"),
    _gemini_family("output"),
)

# Contributing

Thanks for helping! Come and discuss your idea on [Discord](https://discord.gg/SgXCAQpTxy) first: it saves everyone time.

## Setup

```bash
mise install      # Python, uv, OpenTofu, gcloud
uv sync           # dependencies
mise run check    # format, lint, types, tests, tofu fmt (same as CI)
```

Tests never call Google Cloud: clients are replaced with fakes, and catalog rules are checked against a real extract of the public catalog (`tests/fixtures/catalog_sample.json`).

## Layout

```
src/main.py              entry points of the two Cloud Run functions
src/nobbomb/             kill switch, anti-burst, pricing, Firestore state
tofu/                    the OpenTofu module (everything that gets deployed)
deploy/                  minimal config calling the module (`mise run deploy`)
tests/
```

## Watching a new service

Add a `Family` to [`src/nobbomb/families.py`](src/nobbomb/families.py):

1. **`service_id`**: the service in the [SKU catalog](https://cloud.google.com/skus).
2. **`matches`**: which SKU descriptions belong to the family. Keep it strict: discounted modes (batch, committed use...) must not match.
3. **`metric`** (+ `metric_filter`, `group_by`): the [Cloud Monitoring metric](https://cloud.google.com/monitoring/api/metrics_gcp) counting the same unit as the SKU's base unit.
4. **`candidates`** (optional): narrows the SKUs for one usage series using its labels (location, model...). By default every matching SKU is a candidate, and the most expensive one prices the usage.

Then add a test in `tests/test_pricing_families.py`. Extend the catalog fixture with the real SKUs you rely on.

## Dependencies

`mise run lock` upgrades `uv.lock` and regenerates `src/requirements.txt`, which is what Cloud Build installs.

## Testing on a real project

Deploying and generating usage costs money on your own project. Use a sandbox project with a small budget and `action = "NONE"` while you experiment.

## Pull requests

Branch from `main`, keep PRs focused, and make sure `mise run check` passes.

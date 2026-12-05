# Contributing

Thanks for helping! Come and discuss your idea on [Discord](https://discord.gg/SgXCAQpTxy) first: it saves everyone time.

## Setup

```bash
mise install      # Python, uv, OpenTofu and gcloud, at the versions the project uses
uv sync           # Python dependencies, including ruff, mypy and pytest
mise run check    # everything CI checks, in parallel
```

Your gcloud default project points elsewhere? Copy `.env.example` to `.env` (gitignored): mise loads it in this folder only, and gcloud then uses your test project without touching your global configuration.

## Tools

| Tool | What it does here |
|---|---|
| [mise](https://mise.jdx.dev) | Installs the tools and runs the project tasks (`mise run <task>`) |
| [uv](https://docs.astral.sh/uv/) | Python dependencies and virtual environment |
| [ruff](https://docs.astral.sh/ruff/) | Formatting and linting |
| [mypy](https://mypy-lang.org) | Type checking (strict) |
| [pytest](https://pytest.org) | Tests. They never call Google Cloud: clients are faked, and catalog rules run on a real catalog extract (`tests/fixtures/catalog_sample.json`) |
| [OpenTofu](https://opentofu.org) | Deploys Defuse (the repository root is the module, `deploy/` calls it). The module also works with Terraform |
| [gcloud](https://cloud.google.com/sdk) | Google Cloud login |

## Tasks

| Task | |
|---|---|
| `mise run install` | Guided install or update (`mise run install -- --help` lists the flags, to script it) |
| `mise run check` | Format, lint, types, tests, `src/requirements.txt` sync and OpenTofu checks (including the module tests in `tests/tofu`), in parallel. `--fix` formats the code |
| `mise run login` | Log in to Google Cloud (gcloud and OpenTofu) |
| `mise run deploy` / `destroy` | Deploy or remove Defuse, using `deploy/terraform.tfvars` |
| `mise run stress` | Generate real, small, paid usage on a test project (see below) |
| `mise run update` | Check out the latest release and deploy it (asks first) |
| `mise run lock` | Upgrade the Python dependencies and the OpenTofu providers (deploys never upgrade them on their own) |

## Layout

```
src/main.py      entry points of the two Cloud Run functions
src/defuse/      kill switch, anti-burst, self-checks (health.py), pricing, Firestore state
*.tf             the OpenTofu/Terraform module (everything that gets deployed)
deploy/          minimal config calling the module
tools/           install, update, check and stress scripts; gcp.py shared helpers, tfvars.py the
                 terraform.tfvars format (not deployed)
tests/           pytest; tests/tofu: module tests (mocked providers)
```

## Watching a new service

Add a `Family`, with a unique `name`, to [`src/defuse/families.py`](src/defuse/families.py):

1. **`service_id`**: the service in the [SKU catalog](https://cloud.google.com/skus).
2. **`matches`**: which SKU descriptions belong to it. Keep it strict: discounted modes (batch, committed use...) must not match.
3. **`metric`** (+ `metric_filter`, `group_by`): the [Cloud Monitoring metric](https://cloud.google.com/monitoring/api/metrics_gcp) counting the same unit as the SKU.
4. **`candidates`** (optional): narrows the SKUs for one usage series from its labels (location, model...). By default the most expensive matching SKU prices the usage.

Then add a test in `tests/test_pricing_families.py`, with the real SKUs you rely on added to the catalog fixture.

## Testing on a real project

Use a sandbox project with a small budget and `action = "NONE"`, then:

1. `mise run deploy`
2. `mise run stress` generates a little real usage (Firestore, BigQuery, Gemini) in parallel. It shows the estimated cost and asks you to confirm first.
3. A few minutes later, Defuse's estimate shows that usage in the `defuse-anti-burst` logs. Set a tiny `anti_burst_rolling_limit` to see it fire.

## Pull requests

Branch from `main`, keep PRs focused, update `CHANGELOG.md`, and make sure `mise run check` passes.

## Releasing

1. Set the version in `pyproject.toml` and `src/defuse/__init__.py` (a test checks they match), and date its `CHANGELOG.md` section.
2. Tag `main` with `vX.Y.Z` and publish a **GitHub Release** for it: installed copies read `releases/latest` for the update notice (a bare tag is not enough), and the OpenTofu and Terraform registries pick up the tag.
3. Semantic versioning, strictly: some users take every 1.x automatically (`version = "~> 1.0"`). A minor or patch release never changes a default or breaks a configuration; anything that does is a new major version.

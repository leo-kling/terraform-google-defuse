# AGENTS.md

Instructions for AI coding agents working in this repository. Humans: [README.md](README.md) and [CONTRIBUTING.md](CONTRIBUTING.md) say the same things at more length.

## What this project is

Defuse is a kill switch for one Google Cloud project. When spend reaches a budget, it unlinks the billing account (`DISABLE_BILLING`), unlinks billing and deletes the project (`SHUTDOWN`), or only alerts (`NONE`). Two Cloud Run functions, deployed by an OpenTofu module:

- `kill_switch` reacts to budget notifications (Pub/Sub). Exact, but hours late.
- `anti_burst` runs every 5 minutes: it estimates spend from Cloud Monitoring usage times Cloud Billing Catalog prices, and counts successful Google API calls (the API call guard). Fast, but an upper bound on a few services only.

## Safety rules (read first)

These actions cost money, cut billing or delete things. Never run them without the user's explicit approval for this specific run:

- `mise run install`, `mise run deploy`, `mise run update`, `tofu apply`: change real cloud resources.
- `mise run destroy`, `tofu destroy`: remove the protection.
- `mise run stress`: generates real, paid usage (cents, but real).
- Setting `action = "SHUTDOWN"`: Defuse will delete the project when it fires.
- `gcloud billing projects link`, or raising limits after the kill switch fired: billing restarts, and so does the spend that triggered it.

Never edit, commit or print `deploy/terraform.tfvars` (project id, e-mails) or `*.tfstate`.

## Helping a user run Defuse

- **Install or change settings:** `mise run install` (guided, asks before deploying). `mise run install -- --help` lists the flags to script it (without `--`, mise shows its own help).
- **Is it running?** Look at the logs of the `defuse-anti-burst` service: one run every 5 minutes.
  ```bash
  gcloud logging read 'jsonPayload.app="defuse"' --project PROJECT --freshness 1h --limit 20 \
    --format 'value(timestamp, severity, jsonPayload.message)'
  ```
- **What happened?** Alerts (what was e-mailed) have `jsonPayload.defuse_alert=true`; several alerts of one run are one line, detailed in `jsonPayload.alerts`. Errors (`severity>=ERROR`) are e-mailed too, at most once an hour. The kill switch logs `Kill switch triggered (...)` with the reason. Estimates are logged as `Anti-burst estimate (...)`, API calls as `API calls (...)`, with the per-SKU or per-API breakdown in `jsonPayload`.
- **Price history:** Firestore database `defuse`, collection `sku_changes`.
- **The kill switch fired:** follow [After the kill switch fired](README.md#after-the-kill-switch-fired) in order. Find the cause before suggesting to relink billing.
- **Limits:** see [Limits](README.md#limits) before claiming Defuse covers something.

## Changing the code

- `mise run check` must pass: format, lint, mypy strict, tests, `src/requirements.txt` sync, `tofu fmt`, `tofu validate` and the module tests (`tests/tofu`, mocked providers, also run with Terraform in CI), in parallel. After changing runtime dependencies, run `mise run lock`. `mise run check --fix` formats.
- Tests never call Google Cloud: clients are faked. Pricing rules run on a real catalog extract (`tests/fixtures/catalog_sample.json`).
- Layout: `src/main.py` (entry points), `src/defuse/` (logic), `*.tf` at the root (the module, published as `leo-kling/defuse/google`), `deploy/` (calls the module), `tools/` (install, update, check, stress; not deployed).
- Design rules:
  - Estimates must err high: most expensive matching SKU, highest tier, no free tier. Never hard-code a price or a SKU id.
  - Every kill action is idempotent, and errors are raised, not swallowed, so Pub/Sub retries.
  - A bad anti-burst setting must never stop the budget kill switch: it reads the same configuration.
  - Least privilege: the runtime service account gets only the roles the code needs.
  - No AI at runtime: no kill, no limit and no alert may depend on a model's answer. Defuse must never be able to spend (no role on a paid API).
- To watch a new service, add a `Family` (see [CONTRIBUTING.md](CONTRIBUTING.md#watching-a-new-service)).
- Every user-facing change updates [CHANGELOG.md](CHANGELOG.md) (the unreleased section at the top) and the README if it changes how Defuse is used.
- Google trademark rules: the product name is "Defuse". Never put "Google" or "GCP" in a name, except where the registries require it (repository `terraform-google-defuse`, module `leo-kling/defuse/google`). "Google Cloud" only in descriptive text.

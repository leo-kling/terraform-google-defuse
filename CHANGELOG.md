# Changelog

All notable changes to this project are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - Unreleased

A rewrite from scratch, and a new name.

### Renamed
- **NoBBomb is now Defuse** (repository `gcp-defuse`). As a French speaker, I had no idea that "NoBBomb" reads as... "nob bomb" in English. Well, apparently it does, and it's kind of bad, heh. 💀 The idea stays the same: defuse the billing bomb.

### Changed
- **Rewritten with an AI coding assistant** (Claude Code), with every change steered and reviewed. The billing reverse-engineering behind it (delays, SKUs, metrics) is the work of NoBBomb.
- **Deployed with OpenTofu** (or Terraform), as a reusable module. `mise run deploy` replaces the bash scripts.
- **Two Cloud Run functions** (Python 3.14) replace the FastAPI service: `kill_switch` for budget notifications, `anti_burst` every 5 minutes.
- **Prices are fully automatic.** Each watched service is one rule (catalog service + metric). SKUs, regions and new Gemini models are resolved from the Cloud Billing Catalog every 6 hours, in the billing account currency. Estimates are an upper bound: most expensive matching SKU, highest price tier, no free tier.
- **State in Firestore** (a dedicated `defuse` database): price snapshot, SKU change history, alert deduplication.
- **SHUTDOWN unlinks billing first**, as Google advises, then deletes the project.
- Least-privilege service accounts, internal-only ingress, and the kill switch ignores notifications from other budgets.

### Added
- **Anti-burst windows:** the calendar month, a rolling window (for example "no more than 5 € in any 24 hours"), or both.
- **API call guard** (`api_calls_limit`): counts every Google API request of the project over a window, priced or not, and alerts or triggers the kill switch above a limit, naming the busiest APIs. It covers what the cost estimate cannot see, such as the Gemini API with an AI Studio key. From the [metrics-based kill switch](https://github.com/leo-kling/gcp-metrics-based-kill-switch) proof of concept.
- **Gemini review** (`ai_review_enabled`, off by default): once a day, Gemini on Vertex AI reviews the last 8 days of cost estimates and API calls and e-mails a warning when something looks wrong, even below the limits. Advice only: it never triggers the kill switch.
- **E-mail alerts** when the kill switch acts, a watched price changes, some usage cannot be priced, Defuse fails, or Defuse stops running (no budget notification for a day, no anti-burst run for an hour).
- Watched services: Firestore (reads, writes, deletes, TTL deletes), BigQuery on-demand queries per location, Gemini on Vertex AI (input and output tokens, thinking tokens included, every model).
- Protect several projects with one module instance each (`for_each`).
- `mise run install`: a guided install. It logs you in, picks the project, enables the APIs OpenTofu needs, asks for the budget, action, e-mails and optional guards, writes `terraform.tfvars` and deploys. Run it again to change settings; every question also has a flag.
- `mise run login`: one browser login for gcloud and OpenTofu.
- `mise run check`: every check in parallel on a live board, in about a second (`--fix` formats).
- `mise run stress`: generates a little real paid usage on the watched services, in parallel, to test Defuse on a sandbox project. It asks for confirmation and shows the estimated cost first.
- CI: lint, types, tests, `tofu validate`.
- **Self-checks:** the anti-burst run checks every 5 minutes that Defuse can still unlink billing (or delete the project) and e-mails once a day if a role was removed. A failed kill is e-mailed right away as critical. With `NONE`, a budget overrun is e-mailed once a month instead of with every notification, and an exceeded month that just closed gets one e-mail.
- `AGENTS.md`: instructions for AI coding agents, to help a user run Defuse safely or to change the code.

### Fixed
Bugs from NoBBomb 0.1 that the rewrite removes:
- The kill switch ran twice per notification, and swallowed errors so Pub/Sub never retried a failed kill.
- Month boundaries used UTC instead of the billing month (Pacific time).
- Anyone allowed to publish on the topic could forge an overrun.
- Notifications about last month (sent for a few days into a new month) could cut billing on the 1st.

### Removed
- The bash deployment, the FastAPI service and hard-coded price files.
- Per-project kill targets (`KILL_TARGETS`, #8) are not carried over: use one module instance per project instead, which also gives each project its own anti-burst guard.

### Verified on a real project
Deployed end to end on a fresh project. The anti-burst guard really unlinked billing about 3 minutes after the deploy. The test also found and fixed: a missing `serviceusage` role (the budget trigger could not be created), a race between the two functions on a new project, an anti-burst window that could not be turned off again, a failed first anti-burst call (and error e-mail) right after each deploy, a scheduler setting that changed on every deploy, and recovery steps that could not work while billing is unlinked. A second round on four brand-new projects verified, for real: `SHUTDOWN` (billing unlinked, then the project deleted) fired by the API call guard; the guard in alert-only mode, e-mailing once a day; two projects from one `for_each` root, one without anti-burst; a budget notification unlinking billing, and a forged one from another budget ignored; a rolling-window trigger in `europe-west1` on a project installed from scratch with `mise run install`. It found two more problems: OpenTofu cannot start on a project where the Cloud Resource Manager API was never enabled (the installer now enables it), and Eventarc refuses the budget trigger for up to 8 minutes after its API is enabled, so the first deploy now waits for it (about 10 minutes in all). Turning the Gemini review on, on a live install, then showed that enabling one more API replaced the budget and failed the deploy; the project and billing lookups now depend only on the two APIs they use.

## NoBBomb, after 0.1 (never released)

Merged on `main` after 0.1. Superseded by 1.0.0.

### Added
- Route budget alerts to per-project kill targets (`KILL_TARGETS`), so one service can protect several projects. (#8, thanks @Mehdi-Leqsiouer)

### Fixed
- The kill switch no longer runs twice per budget alert, and a message without `costAmount` or `budgetAmount` is skipped instead of crashing. (#8, thanks @Mehdi-Leqsiouer)
- Turning anti-burst off and redeploying now deletes the Cloud Scheduler job. (#7, thanks @fvclaus)
- Scripts pass `--project` / `--billing-project` everywhere, so they work whatever the local gcloud default project. (#5, thanks @fvclaus)
- Removed `python.venv_auto_create` from `mise.toml`, which recent mise versions reject. (#4, thanks @fvclaus)

## [0.1] - 2026-02-09

NoBBomb 0.1 "stable": the proof of concept reworked into a stable application.

### Added
- Budget alert path: budget → Pub/Sub → Eventarc → kill switch.
- Three modes: `DISABLE_BILLING`, `SHUTDOWN` and `NONE`.
- Experimental anti-burst protection from Cloud Monitoring metrics and SKU catalog prices, in the billing account currency.
- `mise` tasks to deploy, destroy, run and test.
- Architecture and billing lag diagrams, README and CONTRIBUTING.

### Changed
- The Cloud Run job became a FastAPI Cloud Run service.
- The budget period is always the calendar month.
- `deploy.sh` and `config.sh` replace the `makefile`.

### Removed
- Hard-coded price files for BigQuery, Firestore and Vertex AI.

## Proof of concept - 2025-11-26

A Cloud Run job started every 30 minutes, estimating the cost of a few APIs from Cloud Monitoring with hard-coded prices.

[1.0.0]: https://github.com/leo-kling/gcp-defuse/compare/v0.1...v2-rewrite
[0.1]: https://github.com/leo-kling/gcp-defuse/releases/tag/v0.1

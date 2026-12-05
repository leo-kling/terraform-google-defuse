# Changelog

All notable changes to this project are documented here. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [1.0.0] - 2026-12-05

A rewrite from scratch, and a new name. Tested end to end on eleven new projects and a sandbox: the anti-burst guard (monthly and rolling windows), the API call guard and a budget notification each unlinked billing; `SHUTDOWN` deleted a project, which was then restored; a kill without its role failed, alerted, and succeeded on Pub/Sub's retry once the role was back; the recovery steps brought a project back; notifications from another budget, malformed or about last month were ignored; with `NONE`, limits were e-mailed once per period; two projects were protected from one `for_each`, and `mise run setup` set up projects from scratch. The bugs these runs found were fixed before release.

### Changed
- **NoBBomb is now Defuse** (repository `terraform-google-defuse`): the old name reads badly in English. Same idea: defuse the billing bomb.
- **Rewritten with an AI coding assistant** (Claude Code), with every change steered and reviewed. The billing reverse-engineering behind it (delays, SKUs, metrics) is the work of NoBBomb.
- **Deployed with OpenTofu** (or Terraform), as a reusable module, published on the OpenTofu and Terraform registries (`leo-kling/defuse/google`); pin its version and let Renovate or Dependabot propose updates. `mise run deploy` replaces the bash scripts. The first deploy on a new project takes about 12 minutes, mostly waiting for Google to set up the new APIs.
- **Two Cloud Run functions** (Python 3.14) replace the FastAPI service: `kill_switch` for budget notifications, `anti_burst` every 5 minutes.
- **Prices are fully automatic.** Each watched service is one rule (catalog service + metric). SKUs, regions and new Gemini models are resolved from the Cloud Billing Catalog every 6 hours, in the billing account currency. A Gemini model with no SKU of its own is counted as the most expensive Gemini, and e-mailed once a month. Estimates are an upper bound: most expensive matching SKU, highest price tier, no free tier.
- **State in Firestore** (a dedicated `defuse` database): price snapshot, SKU change history, alert deduplication. On a project with no Firestore database yet, it takes the project's free Firestore quota (see [Cost](README.md#cost)): the installer says so.
- **`SHUTDOWN` unlinks billing first**, as Google advises, then deletes the project.
- Least-privilege service accounts and internal-only ingress.

### Added
- **Anti-burst windows:** the calendar month, a rolling window (for example "no more than $5 in any 24 hours"), or both.
- **API call guard** (`api_calls_limit`): counts every successful Google API request of the project over a window, priced or not, and alerts (once a day) or triggers the kill switch above a limit, naming the busiest APIs. It covers what the cost estimate cannot see, such as the Gemini API with an AI Studio key. From the [metrics-based kill switch](https://github.com/leo-kling/gcp-metrics-based-kill-switch) proof of concept.
- **`unpriced_action`:** usage of a watched service that Defuse cannot price (Claude or Llama on Vertex AI, for example) is e-mailed once a month (`ALERT`, the default), or triggers the kill switch (`KILL`). `KILL` never fires for a service whose prices Defuse failed to find at all: that is a Defuse fault, e-mailed as an error.
- **`notification_channels`:** send Defuse alerts to Slack, Google Chat, PagerDuty or any Cloud Monitoring channel too, by kind of alert (`all`, `kill_switch`, `alerts`, `silence`). `mise run setup` lists the project's channels and recommends one dedicated to Defuse (`--notification-channel`).
- **Trend:** once a month, from the 4th day, an e-mail when the month's pace would reach the anti-burst limit before the month ends, with the expected day. Advice only: nothing is cut.
- **E-mail alerts** when the kill switch acts, some usage cannot be priced, Defuse fails, or Defuse stops running (no budget notification for a day, no anti-burst run for an hour). The subject says what happened (a crash or a scheduler failure, which leaves no message, gets a fixed subject instead of "(null)"), one run's alerts arrive as one e-mail, and a repeating failure is e-mailed at most once an hour (a failing kill: once every two hours), so that Cloud Monitoring's limit of 20 notifications a day per kind of alert is never reached. Price changes are logged and kept in Firestore, not e-mailed.
- **Self-checks:** every 5 minutes, the anti-burst run checks that Defuse can still unlink billing (or delete the project), and e-mails once a day if a role was removed. It also checks that it is not blind: Cloud Monitoring must show at least its own Firestore reads and API calls, or Defuse says so after one to two hours instead of estimating 0. A failed kill is e-mailed right away as critical, and says whether billing is already cut.
- **Fewer repeated e-mails:** with `NONE`, an overrun is e-mailed once per period (a month for the budget and the monthly window, a day for the rolling window) instead of every time. An exceeded month that just closed gets one e-mail.
- Watched services: Firestore (reads, writes, deletes, TTL deletes), BigQuery on-demand queries per location, Gemini on Vertex AI (input and output tokens, thinking tokens included, every Gemini model).
- Protect several projects with one module instance each (`for_each`).
- `mise run setup`: a guided install. It logs you in, enables the APIs OpenTofu needs, asks five questions (project, budget, action, e-mails, region), offers the advanced settings, writes `terraform.tfvars` and deploys. Run it again to change settings: what you skip keeps its value. Every question also has a flag (`mise run setup -- --help`).
- **Update notice and `mise run update`:** once a day, Defuse reads the latest release number on GitHub and e-mails when a newer one is out (then every 30 days), sending nothing (`update_check_enabled`). `mise run update` checks out the latest release and deploys it after confirmation; a new major version is never installed with `--yes`.
- `mise run login`: one browser login for gcloud and OpenTofu.
- `mise run check`: every check in parallel on a live board, in a few seconds (`--fix` formats).
- `mise run stress`: generates a little real paid usage on the watched services, in parallel, to test Defuse on a sandbox project. It shows the estimated cost and asks for confirmation first.
- CI: format, lint, types and tests, and the module formatted, validated and tested (`tests/tofu`, mocked providers) with both OpenTofu and Terraform.
- `AGENTS.md`: instructions for AI coding agents, to help a user run Defuse safely or to change the code.

### Fixed
- `mise run deploy` on a project whose billing the kill switch unlinked stops with a message pointing to "After the kill switch fired", instead of "Invalid template interpolation value" (Google returns no billing account at all). The README no longer suggests removing Defuse while billing is unlinked: Google refuses to delete its functions then (tested). Re-link billing first, or delete the project.
- A failed kill, or a failed run, is e-mailed on one line naming the missing permission (and how to restore it), instead of Google's 12-line error details.
- `mise run setup` applies again, every minute, while Google refuses the budget trigger of a new project ("Validation failed for trigger ... permission to use project"): the 10-minute wait was not always enough (13 to 15 minutes on four projects created together). It does the same while Google still holds the name of the Firestore database, when installing again right after `mise run destroy`.
- `mise run update` says what to do in a folder that is not a git clone of Defuse, or before any release is out, instead of "`git fetch --tags --quiet origin` failed (exit 128)".
- `mise run setup` right after `gcloud projects create` no longer stops on "Caller does not have required permission to use project": Google refuses a new project for about 2 minutes, and the installer now waits.
- The installer's summary shows the anti-burst's month window (what acts before the budget notification, and at what amount), the main protection, which it did not mention.
- `mise run setup` refuses an ambiguous amount such as `1,000` or `1.000` instead of reading it as 1 (a kill switch at 1 instead of 1000). `12,5` still means 12.5.
- `mise run setup` stops when `deploy/terraform.tfvars` holds a value it cannot use, naming it, instead of writing the file back without it (in a terminal, it warns and asks again).
- `monthly_budget` must be at least 0.01: below, the budget rounded to zero and never fired.
- A deploy now resumes the anti-burst check paused during the recovery steps, as the README says; it used to stay paused.

Bugs from NoBBomb 0.1 that the rewrite removes:
- The kill switch ran twice per notification, and swallowed errors so Pub/Sub never retried a failed kill.
- Month boundaries used UTC instead of the billing month (Pacific time).
- The kill switch acted on notifications from any budget. It now ignores other budgets (a guard against mistakes, not against forgery: see [Limits](README.md#limits)).
- Notifications about last month (sent for a few days into a new month) could cut billing on the 1st.

### Removed
- The bash deployment, the FastAPI service and hard-coded price files.
- Per-project kill targets (`KILL_TARGETS`, #8) are not carried over: use one module instance per project instead, which also gives each project its own anti-burst guard.

## NoBBomb, after 0.1 (never released)

Merged on `main` after 0.1. Superseded by 1.0.0.

### Added
- Route budget notifications to per-project kill targets (`KILL_TARGETS`), so one service can protect several projects. (#8, thanks @Mehdi-Leqsiouer)

### Fixed
- The kill switch no longer runs twice per budget notification, and a message without `costAmount` or `budgetAmount` is skipped instead of crashing. (#8, thanks @Mehdi-Leqsiouer)
- Turning anti-burst off and redeploying now deletes the Cloud Scheduler job. (#7, thanks @fvclaus)
- Scripts pass `--project` / `--billing-project` everywhere, so they work whatever the local gcloud default project. (#5, thanks @fvclaus)
- Removed `python.venv_auto_create` from `mise.toml`, which recent mise versions reject. (#4, thanks @fvclaus)

## [0.1] - 2026-02-09

NoBBomb 0.1 "stable": the proof of concept reworked into a stable application.

### Added
- Budget notification path: budget → Pub/Sub → Eventarc → kill switch.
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

[1.0.0]: https://github.com/leo-kling/terraform-google-defuse/compare/v0.1...v1.0.0
[0.1]: https://github.com/leo-kling/terraform-google-defuse/releases/tag/v0.1

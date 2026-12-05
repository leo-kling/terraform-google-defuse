# Defuse

![version](https://img.shields.io/badge/version-1.0-f7f57c)
![python](https://img.shields.io/badge/python-3.14-00c914)
![opentofu](https://img.shields.io/badge/opentofu-1.10%2B-00c914)
![terraform](https://img.shields.io/badge/terraform-1.10%2B-00c914)
![license](https://img.shields.io/badge/license-MIT-00c914)
[![Discord](https://img.shields.io/discord/1444015032252895275)](https://discord.gg/SgXCAQpTxy)

Defuse surprise Google Cloud bills before they explode: a kill switch for Google Cloud projects. When spend reaches your budget, Defuse cuts billing (or shuts the project down) on its own.

*Formerly NoBBomb: as a French speaker, I had no idea it reads as "nob bomb" in English. 💀*

*Unofficial, not affiliated with or endorsed by Google.*

> [!NOTE]
> **Rewritten with AI.** Defuse 1.0 was rebuilt from scratch with an AI coding assistant (Claude Code). I steered and reviewed every change, but to be honest, on this project the AI writes better code than I do, so I let it. The slow part was never the code anyway: it was the hundred or so hours spent working out how Google Cloud billing actually behaves (delays, SKUs, metrics), and this version stands on that work.
>
> If you'd rather not run AI-written code, that's completely fine, and I understand. [NoBBomb 0.1](https://github.com/leo-kling/terraform-google-defuse/tree/v0.1) was written by hand and stays available. It is rougher around the edges, but it is where all that billing groundwork was done.

## Why

A regular Google Cloud budget **does not cap spend**. Google says so itself:

> For alerts-only budgets, the budget doesn't automatically set a hard cap on spending. ([docs](https://cloud.google.com/billing/docs/how-to/budgets#budget-amount))

Billing data can also lag by a day, so a runaway loop on Firestore or Gemini can cost hundreds before the first budget e-mail. Defuse is meant for side projects, students, sandboxes and small businesses, where a surprise bill hurts more than downtime.

```mermaid
gantt
    title A bug reads Firestore in a loop ($30 every 5 minutes) on a $30 budget
    dateFormat YYYY-MM-DD HH:mm
    axisFormat %H:%M
    tickInterval 2hour

    section Your project
    Left alone, the loop runs 2 hours and costs $720 : crit, 2026-01-05 10:00, 2h

    section Defuse
    Metrics lag ~5 min, checks every 5 min : 2026-01-05 10:00, 10m
    Next check cuts billing after 10 min, about $60 spent : milestone, 2026-01-05 10:10, 0m

    section Budget notification
    No billing data yet : 2026-01-05 10:00, 14h
    Cost data trickles in : 2026-01-06 00:00, 10h
    First budget notification the next morning, $720 already spent : crit, milestone, 2026-01-06 10:05, 0m
```

Same bug, same budget: Defuse stops it at about $60. The budget notification alone arrives the next morning, with $720 already spent. The delays are typical ones, from the billing reverse-engineering behind this project.

## How it works

```mermaid
flowchart LR
  B["Budget"] -->|"hours late, all services"| T["Pub/Sub"] --> K["kill_switch"]
  S["Scheduler (every 5 min)"] --> A["anti_burst"]
  M["Cloud Monitoring usage"] --> A
  C["Billing Catalog prices"] --> A
  K --> X{{"DISABLE_BILLING / SHUTDOWN / NONE"}}
  A -->|"estimate or API calls ≥ limit"| X
```

Two complementary safety nets:

| | Budget notification | Anti-burst estimate |
|---|---|---|
| Delay | hours (sometimes more than a day) | about 5 to 10 minutes |
| Scope | every service | [watched services](#watched-services) |
| Precision | exact | upper bound |

Both trigger the same action:
- `DISABLE_BILLING` (default) unlinks the billing account: paid resources stop, data is usually kept ([details](https://cloud.google.com/billing/docs/how-to/modify-project#disable_billing_for_a_project)).
- `SHUTDOWN` unlinks billing, then shuts the whole project down. It can be restored for 30 days.
- `NONE` only sends an alert.

## Quick start

You need **Owner** on the project and **Billing Account Administrator** (or Costs Manager) on its billing account, plus [mise](https://mise.jdx.dev) (or `tofu` and `gcloud` installed by hand).

```bash
mise install     # the tools: OpenTofu, gcloud, Python
mise run setup   # asks five questions, then deploys Defuse
```

`mise run setup` logs you in, asks five questions (project, budget, action, e-mails, region), offers the advanced settings, writes `deploy/terraform.tfvars` and deploys. The first deploy takes about 12 minutes, mostly waiting for Google to set up the new APIs (sometimes more: `mise run setup` then tries again on its own). Run it again to change a setting. Prefer doing it by hand? Run `mise run login`, copy `deploy/terraform.tfvars.example` to `deploy/terraform.tfvars`, enable two APIs OpenTofu needs on a new project (`gcloud services enable cloudresourcemanager.googleapis.com cloudbilling.googleapis.com --project PROJECT`), then `mise run deploy`.

**Recommended:** give Defuse a channel of its own, such as a dedicated Slack channel. E-mails get filtered or lost, and some alerts must not be missed (the kill switch acted, Defuse went blind). The installer lists the project's channels; see [Slack and other channels](#slack-and-other-channels) to create one.

Remove it with `mise run destroy`. It leaves the `gcf-artifacts` repository and the `gcf-v2-sources-*` bucket, which Google creates for all Cloud Run functions of the project: delete them by hand if Defuse was your only function.

**Already using OpenTofu/Terraform?** Use the module from the [OpenTofu](https://search.opentofu.org/module/leo-kling/defuse/google) or [Terraform](https://registry.terraform.io/modules/leo-kling/defuse/google) registry. Pin the exact version and let [Renovate](https://docs.renovatebot.com/modules/manager/terraform/) or [Dependabot](https://docs.github.com/en/code-security/dependabot/working-with-dependabot/dependabot-options-reference#package-ecosystem-) open a pull request for each release: you stay up to date, and you read what changed before it touches the kill switch. (`version = "~> 1.0"` would take every 1.x on the next `init -upgrade`, unreviewed; minor versions never change a default or break a configuration.) Your `google` provider needs `user_project_override = true` and `billing_project` set, because the Budgets API requires a quota project. On a new project, enable `cloudresourcemanager.googleapis.com` and `cloudbilling.googleapis.com` first (on the `billing_project` too): OpenTofu needs them before it can enable the rest. If the first apply on a new project stops on "Validation failed for trigger ... permission to use project", Google is not done setting up Eventarc: apply again a few minutes later.

```hcl
module "defuse" {
  source         = "leo-kling/defuse/google"
  version        = "1.0.0"
  project_id     = "my-project"
  monthly_budget = 50
  alert_emails   = ["me@example.com"]
}
```

**Several projects?** Use one module instance per project. Each one gets its own budget, anti-burst and kill switch:

```hcl
module "defuse" {
  source         = "leo-kling/defuse/google"
  version        = "1.0.0"
  for_each       = { "project-a" = 50, "project-b" = 20 }
  project_id     = each.key
  monthly_budget = each.value
  alert_emails   = ["me@example.com"]
}
```

**Upgrading from NoBBomb 0.1?** Run `mise run destroy` from your NoBBomb checkout first, otherwise both versions would act on the project.

## Configuration

Main module variables, set in `deploy/terraform.tfvars` or as module arguments (all of them are in [`variables.tf`](variables.tf)):

| Variable | Default | |
|---|---|---|
| `project_id` | *required* | Project to protect |
| `monthly_budget` | *required* | In the billing account currency |
| `action` | `DISABLE_BILLING` | `DISABLE_BILLING`, `SHUTDOWN` or `NONE` |
| `alert_emails` | *required* | 1 to 5 addresses for Defuse alerts and budget e-mails |
| `anti_burst_enabled` | `true` | `false` keeps only the budget notifications (no API call guard, self-checks or update notice) |
| `anti_burst_monthly_percent` | `100` | Trigger when the month-to-date estimate reaches this % of the budget (`null` = off) |
| `anti_burst_rolling_limit` | `null` (off) | Also trigger when the estimate over the last `anti_burst_rolling_hours` reaches this amount |
| `anti_burst_rolling_hours` | `24` | Length of the rolling window (1 to 744) |
| `api_calls_limit` | `null` (off) | [API call guard](#api-call-guard): act from this many successful Google API requests over `api_calls_window_hours` |
| `api_calls_window_hours` | `1` | Length of the API call window (1 to 744) |
| `api_calls_action` | `ALERT` | `ALERT` (e-mail, once a day) or `KILL` (run `action`) |
| `unpriced_action` | `ALERT` | Usage of a watched service that Defuse cannot price (see [Limits](#limits)): `ALERT` (e-mail, once a month) or `KILL` (run `action`) |
| `update_check_enabled` | `true` | E-mail when a newer Defuse release is out ([Updating](#updating)); runs in the anti-burst function |
| `notification_channels` | `{}` | [Slack and other channels](#slack-and-other-channels), by kind of alert, on top of `alert_emails` |
| `region` | `us-central1` | Where the functions and the Firestore database run |

The anti-burst guard watches the calendar month, a rolling window (for example "no more than $5 in any 24 hours"), or both: the first limit reached triggers the action. A rolling window catches a burst early in the month, long before the monthly budget is in sight.

With `action = "NONE"`, nothing is ever cut: `api_calls_action` and `unpriced_action` set to `KILL` only alert.

## Watched services

The anti-burst guard estimates cost from usage metrics multiplied by live catalog prices, in your billing currency:

- **Firestore**: reads, writes, deletes, TTL deletes
- **BigQuery**: on-demand query bytes, priced per location
- **Gemini on Vertex AI**: input and output tokens, for every model. New models are priced automatically; a Gemini model the catalog does not name yet is counted as the most expensive Gemini, and e-mailed once a month.

Nothing is hard-coded per SKU. Each service is described once by a rule in [`families.py`](src/defuse/families.py), and SKUs and prices are re-read from the Cloud Billing Catalog every 6 hours. When several SKUs could apply (regions, Gemini variants), the **most expensive** one is used, at its highest price tier. Free tiers and credits are ignored. The estimate is meant to err high (see [Limits](#limits) for the exceptions).

## Alerts

You get an e-mail when:
- the kill switch acts, or fails to;
- with `NONE`, a limit is reached (once per period);
- the API call guard trips with `ALERT` (once a day);
- the month's pace would reach the anti-burst limit before the month ends (once a month, from the 4th day): advice, nothing is cut;
- some usage cannot be priced (for example Claude or Llama on Vertex AI), because that usage is then **not** counted (once a month per model);
- Defuse loses a role it needs to act (checked every 5 minutes, e-mailed once a day);
- Defuse goes blind: Cloud Monitoring no longer shows even its own Firestore reads or API calls (a metric renamed), so an estimate of 0 would look healthy. E-mailed after one to two hours (for the API call guard: its window plus an hour);
- Defuse itself fails, or stops running: no budget notification for a day, or no anti-burst run for an hour;
- a newer Defuse is out ([Updating](#updating)).

Google also e-mails at 50%, 90% and 100% of the budget, and when its forecast for the month reaches 100%.

The subject says what happened, except for a failure that left no message (a crash, a timeout, a scheduler call the function never received): its e-mail says where to look. Alerts raised by the same run arrive as one e-mail. A failure that repeats is e-mailed at most once an hour (a failing kill: once every two hours), because Cloud Monitoring sends at most 20 notifications a day per kind of alert. Price changes are not e-mailed: the estimate uses the new prices right away, and the changes are logged and kept in Firestore (`sku_changes`).

### Slack and other channels

Create the channel once in the console (*Monitoring > Alerting > Edit notification channels*: Slack, Google Chat, PagerDuty, SMS, webhook...), get its full name (`gcloud beta monitoring channels list --project PROJECT --format 'value(name, displayName)'`), and route Defuse alerts to it by kind: `all`, `kill_switch` (Defuse acted, or failed to), `alerts` (warnings and errors) or `silence` (Defuse stopped running). `alert_emails` still get everything, including Google's budget e-mails, which stay e-mail only.

```hcl
notification_channels = {
  all         = ["projects/my-project/notificationChannels/123"]  # Slack
  kill_switch = ["projects/my-project/notificationChannels/456"]  # PagerDuty
}
```

## API call guard

Google counts every API request a project makes, whatever the API. The optional API call guard reads the count of successful requests every 5 minutes and alerts (`ALERT`) or triggers the kill switch (`KILL`) from `api_calls_limit`. The alert names the busiest APIs.

It has no idea of cost, but it sees what the anti-burst estimate cannot: the Gemini API with an AI Studio key, Maps, Translate, any API called by a leaked key or by code stuck in a loop. Rejected requests (bad key, quota exceeded) are not counted: they cost nothing, and anyone could send them. Someone holding a valid public key (Firebase, Maps) can still make successful calls: restrict such keys before choosing `KILL`. It does not count requests made *to* your own services (Cloud Run, Cloud Run functions, App Engine) or downloads from a public bucket: those are not Google API calls. Pick the limit from your usual traffic (*APIs & Services* dashboard) with a good margin. Defuse itself makes about 100 to 120 calls an hour (measured), and a deploy a few hundred: start well above that.

```hcl
api_calls_limit  = 100000  # requests per hour
api_calls_action = "ALERT" # start with ALERT, switch to KILL once the limit is right
```

It started as a [standalone proof of concept](https://github.com/leo-kling/gcp-metrics-based-kill-switch).

## Native spend caps

Since October 2026, Google Cloud offers [spend cap budgets](https://cloud.google.com/billing/docs/how-to/budgets-spend-caps): they pause one service in one project once its estimated spend reaches a limit. Only Gemini API, Vertex AI, Cloud Run and Cloud Run functions are covered so far. Use them alongside Defuse, especially for the **Gemini API (AI Studio)**, which the anti-burst guard does not watch: they stop the faulty service only, while Defuse covers the other services and stops the whole project as a last resort. Do not put a cap on Cloud Run or Cloud Run functions low enough to be reached: Defuse runs there, and would be paused with the rest.

Defuse will create them once the `google` provider supports them ([in progress](https://github.com/hashicorp/terraform-provider-google/issues/28575)); until then, set them up in the console (Billing > Budgets & alerts).

## Updating

Once a day, Defuse reads the latest release number on GitHub and e-mails you when a newer one is out (then about every 30 days until you update). It sends nothing and installs nothing: you choose when to update. Installed with `mise run setup`? Run `mise run update`: it checks out the latest release, links to what changed, and deploys after you confirm. Using the module in your own code? Merge the Renovate or Dependabot pull request, or raise its `version` by hand. Turn the e-mail off with `update_check_enabled = false`.

## Cost

Usually nothing, or a few cents a month: two small functions, one scheduler job, about a thousand Firestore reads a day and the function images in Artifact Registry. Google plans to charge for alerting from September 2027 at the earliest; Defuse's two "stopped running" alerts would then cost about $0.80 a month.

One side effect: Google gives a project's free Firestore quota to the **first database created** in it. On a project with no Firestore database, that is Defuse's, and a database you create later is billed from its first read (at most $1 to $2 a month for usage within the free quota). Planning to use Firestore there? Create your `(default)` database before installing Defuse; the installer reminds you. To fix it afterwards ([Google's rule](https://cloud.google.com/firestore/quotas), tested): `mise run destroy`, wait five minutes, create your database, install again.

## Limits

- **Not instant.** Metrics lag about 5 minutes and the check runs every 5 minutes, so a burst can run for about 10 minutes before Defuse acts. A single long job, such as a huge BigQuery query, is only counted once it ends.
- **Watched services only** for the cost estimate. Everything else (Gemini API through AI Studio, VMs and GPUs, network egress, Maps or SMS APIs behind a leaked key...) is only caught by the budget notification, hours or a day later, or by the [API call guard](#api-call-guard) when it is a flood of API calls. VMs, GPUs and egress make few calls: restrict your API keys, cap what you can with quotas (for example BigQuery `QueryUsagePerDay`) and use [native spend caps](#native-spend-caps).
- **One project.** Other projects on the same billing account are not covered, including the ones AI Studio creates for you. Protect each of them ([`for_each`](#quick-start)).
- **Upper bound.** Usage is priced as its most expensive variant (long-context Gemini, the costliest region), so with cheaper usage the guard fires early. Raise `anti_burst_monthly_percent` or `anti_burst_rolling_limit` if needed.
- **Can err low.** Gemini is priced at standard text rates: images, audio, video and opt-in Priority requests cost more. Other token-based models on Vertex AI (Claude, Llama...) have no rule yet: their usage is e-mailed once a month per model but **not counted**. Set `unpriced_action = "KILL"` to act on it instead (it also cuts legitimate usage that is not priced yet). Image and video models (Imagen, Veo) are not seen at all.
- **End of the month.** The monthly window restarts on the 1st (Pacific time), and Defuse never acts on a month that is closed: an overrun whose billing data arrives after the month ended is only e-mailed. A rolling window (`anti_burst_rolling_limit`) has no such gap.
- **Cutting billing is not free of side effects.** Usage until then is still billed, Google warns that some resources may be deleted for good, and a project with committed use discounts cannot be unlinked at all. Neither can a project whose billing link is [locked](https://cloud.google.com/billing/docs/how-to/modify-project): unlock it, or Defuse will only report its failure.
- **Same billing account.** The budget lives on the billing account linked at deploy time. If you move the project to another account, run `mise run deploy` again, or the budget safety net watches the old account.
- **Not tamper-proof.** Defuse ignores notifications from other budgets, but that is a guard against mistakes, not authentication: anyone who can publish on its topic (Editor, Owner, Pub/Sub Publisher) can fake an overrun and trigger the action. Editors can also run code as Defuse's service account, or change and remove Defuse. It protects you against runaway spend, not against your own admins.
- **Budget only.** With `anti_burst_enabled = false`, nothing checks Defuse's roles in advance: a removed role only shows when the kill fails.
- With `SHUTDOWN`, Defuse's own alert may not get out: the alerting is shut down along with the project. Billing admins still receive the budget e-mails.

## After the kill switch fired

1. Find and fix the cause. The alert e-mail points to the logs.
2. In `deploy/terraform.tfvars`, raise the limit that fired (`monthly_budget`, an anti-burst limit or `api_calls_limit`) above the current usage, or set `unpriced_action = "ALERT"` if unpriced usage fired it. Otherwise Defuse cuts billing again within minutes.
3. With `SHUTDOWN`, first restore the project from [pending deletion](https://console.cloud.google.com/cloud-resource-manager?pendingDeletion=true).
4. Re-link billing, pause the check right away (it still runs with the old limits), then deploy the new ones, which also resumes the check:
   ```bash
   gcloud billing projects link PROJECT --billing-account=ACCOUNT
   gcloud scheduler jobs pause defuse-anti-burst --project=PROJECT --location=REGION
   mise run deploy
   ```
   If Google answers "Cloud billing quota exceeded", it limits how often an account links projects: try again a few minutes later (it took 5 in our tests). While billing is unlinked, Defuse is stopped too (Cloud Run and Cloud Scheduler need billing), and `mise run deploy` refuses to run. If you raised `monthly_budget`, a budget notification arriving before the deploy ends still carries the old amount and cuts billing again: if so, re-link it once the deploy is done.

To remove Defuse instead: Google refuses to delete its functions while billing is unlinked (tested), so re-link billing, pause the check as above, then run `mise run destroy` right away. Or delete the project, if you no longer need it.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). New watched services are the most welcome contribution. Using an AI agent? Point it to [AGENTS.md](AGENTS.md).

## Got a bill anyway?

Read [So you got a huge GCP bill by accident, eh?](https://www.reddit.com/r/googlecloud/comments/x4gi71/so_you_got_a_huge_gcp_bill_by_accident_eh/) and contact Google Cloud support. In my experience they are understanding with small projects, especially when safeguards like this one were in place.

## Disclaimer

Google Cloud billing is complex and changes often. Defuse reduces the risk of a surprise bill but cannot rule it out. **Use it at your own risk.** MIT licensed.

locals {
  kill_switch_name = "defuse-kill-switch"
  anti_burst_name  = "defuse-anti-burst"

  labels = merge({ app = "defuse" }, var.labels)

  firestore_location = coalesce(var.firestore_location, var.region)

  # Rounded to cents so nanos can never overflow to 1e9.
  budget_cents = floor(var.monthly_budget * 100 + 0.5)

  billing_account = var.billing_account != null ? var.billing_account : data.google_project.this.billing_account

  # Shared by both functions so they always see the same configuration.
  function_env = {
    DEFUSE_PROJECT_ID     = var.project_id
    DEFUSE_ACTION         = var.action
    DEFUSE_MONTHLY_BUDGET = tostring(var.monthly_budget)
    DEFUSE_CURRENCY       = data.google_billing_account.this.currency_code
    # "off", not "": the provider ignores a change to an empty value, so a
    # window could never be turned off again.
    DEFUSE_ANTI_BURST_MONTHLY_PERCENT = var.anti_burst_monthly_percent == null ? "off" : tostring(var.anti_burst_monthly_percent)
    DEFUSE_ANTI_BURST_ROLLING_LIMIT   = var.anti_burst_rolling_limit == null ? "off" : tostring(var.anti_burst_rolling_limit)
    DEFUSE_ANTI_BURST_ROLLING_HOURS   = tostring(var.anti_burst_rolling_hours)
    DEFUSE_API_CALLS_LIMIT            = var.api_calls_limit == null ? "off" : tostring(var.api_calls_limit)
    DEFUSE_API_CALLS_WINDOW_HOURS     = tostring(var.api_calls_window_hours)
    DEFUSE_API_CALLS_ACTION           = var.api_calls_action
    DEFUSE_UNPRICED_ACTION            = var.unpriced_action
    DEFUSE_UPDATE_CHECK               = var.update_check_enabled ? "on" : "off"
    DEFUSE_AI_REVIEW                  = local.ai_review ? "on" : "off"
    DEFUSE_AI_REVIEW_MODEL            = var.ai_review_model
    DEFUSE_FIRESTORE_DATABASE         = google_firestore_database.state.name
    # billingAccounts/A/budgets/B -> B. The kill switch ignores messages from
    # any other budget, so publishing to the topic is not enough to trigger it.
    DEFUSE_BUDGET_ID             = element(split("/", google_billing_budget.this.name), 3)
    DEFUSE_CATALOG_REFRESH_HOURS = tostring(var.catalog_refresh_hours)
    LOG_LEVEL                    = var.log_level
  }

  # The review runs in the anti-burst function.
  ai_review = var.ai_review_enabled && var.anti_burst_enabled

  # Needed by the project and billing account lookups below. Kept apart so
  # that enabling another API (say, aiplatform for the Gemini review) does not
  # defer those lookups to apply time, which would replace the budget.
  bootstrap_services = toset([
    "cloudbilling.googleapis.com",
    "cloudresourcemanager.googleapis.com",
  ])

  services = toset(concat(local.ai_review ? ["aiplatform.googleapis.com"] : [], [
    "artifactregistry.googleapis.com",
    "billingbudgets.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudscheduler.googleapis.com",
    "eventarc.googleapis.com",
    "firestore.googleapis.com",
    "iam.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "storage.googleapis.com",
  ]))
}

# --- APIs -------------------------------------------------------------------

resource "google_project_service" "bootstrap" {
  for_each = local.bootstrap_services

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

moved {
  from = google_project_service.this["cloudbilling.googleapis.com"]
  to   = google_project_service.bootstrap["cloudbilling.googleapis.com"]
}

moved {
  from = google_project_service.this["cloudresourcemanager.googleapis.com"]
  to   = google_project_service.bootstrap["cloudresourcemanager.googleapis.com"]
}

resource "google_project_service" "this" {
  for_each = local.services

  project = var.project_id
  service = each.value

  # Other workloads in the project may rely on these APIs: removing Defuse
  # must not break them.
  disable_on_destroy = false

  # Enabling an API goes through Cloud Resource Manager first.
  depends_on = [google_project_service.bootstrap]
}

# --- Project lookups --------------------------------------------------------

# Both lookups go through Cloud Resource Manager / Cloud Billing with the
# project as quota project, so on a fresh project they must wait for the APIs.
data "google_project" "this" {
  project_id = var.project_id

  depends_on = [google_project_service.bootstrap]
}

data "google_billing_account" "this" {
  billing_account = local.billing_account

  # Listing every project of the account needs extra permissions and is unused.
  lookup_projects = false

  depends_on = [google_project_service.bootstrap]

  lifecycle {
    precondition {
      condition     = local.billing_account != null && local.billing_account != ""
      error_message = "Project ${var.project_id} has no billing account linked — pass billing_account explicitly."
    }
    # A budget on another account would always report 0 and never fire.
    precondition {
      condition     = data.google_project.this.billing_account == "" || data.google_project.this.billing_account == local.billing_account
      error_message = "billing_account (${coalesce(local.billing_account, "unset")}) is not the account linked to ${var.project_id} (${data.google_project.this.billing_account})."
    }
  }
}

# --- State ------------------------------------------------------------------

# Dedicated database so Defuse never reads or writes the project's (default)
# database, and so its IAM grant can be scoped to this database only.
resource "google_firestore_database" "state" {
  project     = var.project_id
  name        = var.firestore_database
  location_id = local.firestore_location
  type        = "FIRESTORE_NATIVE"

  # Only caches and alert dedupe live here: `tofu destroy` must remove it.
  delete_protection_state = "DELETE_PROTECTION_DISABLED"
  deletion_policy         = "DELETE"

  depends_on = [google_project_service.this]
}

# --- Source -----------------------------------------------------------------

data "archive_file" "source" {
  type       = "zip"
  source_dir = "${path.module}/src"
  # One file per project: several module instances (for_each) build in parallel.
  output_path = "${path.root}/.terraform/tmp/defuse-src-${var.project_id}.zip"
  # Fixed mode so the hash (and therefore redeploys) does not depend on the
  # checkout's umask or OS.
  output_file_mode = "0644"

  excludes = [
    "**/__pycache__",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/.pytest_cache",
    "**/.pytest_cache/**",
  ]
}

resource "random_id" "source_bucket" {
  byte_length = 4
}

resource "google_storage_bucket" "source" {
  project                     = var.project_id
  name                        = "${var.project_id}-defuse-src-${random_id.source_bucket.hex}"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  # Holds only build artifacts derived from the repo: safe to wipe on destroy.
  force_destroy = true
  labels        = local.labels

  depends_on = [google_project_service.this]
}

# The content hash in the object name makes any source change roll out a new
# revision of both functions.
resource "google_storage_bucket_object" "source" {
  bucket = google_storage_bucket.source.name
  name   = "defuse-src-${data.archive_file.source.output_md5}.zip"
  source = data.archive_file.source.output_path
}

# --- Configuration ----------------------------------------------------------

locals {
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
}

# --- Kill switch ------------------------------------------------------------

resource "google_cloudfunctions2_function" "kill_switch" {
  project     = var.project_id
  location    = var.region
  name        = local.kill_switch_name
  description = "Disables billing or shuts down ${var.project_id} when the budget is reached."
  labels      = local.labels

  build_config {
    runtime         = "python314"
    entry_point     = "kill_switch"
    service_account = google_service_account.build.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.source.name
      }
    }
  }

  service_config {
    service_account_email = google_service_account.runtime.email
    # Only Eventarc (Pub/Sub push from this project) ever calls it.
    ingress_settings = "ALLOW_INTERNAL_ONLY"
    # A single instance serialises kill attempts.
    max_instance_count    = 1
    available_memory      = "256M"
    timeout_seconds       = 300
    environment_variables = local.function_env
  }

  event_trigger {
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.budget.id
    service_account_email = google_service_account.runtime.email
    # A failed kill must be retried, otherwise spend keeps running until the
    # next budget notification.
    retry_policy = "RETRY_POLICY_RETRY"
  }

  depends_on = [time_sleep.iam_propagation, time_sleep.eventarc_propagation]
}

# Lets the Eventarc trigger push budget events to the function.
resource "google_cloud_run_v2_service_iam_member" "kill_switch_invoker" {
  project  = var.project_id
  location = var.region
  name     = google_cloudfunctions2_function.kill_switch.service_config[0].service
  role     = "roles/run.invoker"
  member   = google_service_account.runtime.member
}

# --- Anti-burst -------------------------------------------------------------

locals {
  # Called by both scheduler jobs. null when the anti-burst is disabled.
  anti_burst_uri = one(google_cloudfunctions2_function.anti_burst[*].service_config[0].uri)
}

resource "google_cloudfunctions2_function" "anti_burst" {
  count = var.anti_burst_enabled ? 1 : 0

  project     = var.project_id
  location    = var.region
  name        = local.anti_burst_name
  description = "Estimates spend from usage metrics and triggers the kill switch early."
  labels      = local.labels

  build_config {
    runtime         = "python314"
    entry_point     = "anti_burst"
    service_account = google_service_account.build.id

    source {
      storage_source {
        bucket = google_storage_bucket.source.name
        object = google_storage_bucket_object.source.name
      }
    }
  }

  service_config {
    service_account_email = google_service_account.runtime.email
    # Cloud Scheduler in the same project counts as internal traffic for
    # Cloud Run ingress; authentication is required on top (OIDC, no allUsers).
    ingress_settings      = "ALLOW_INTERNAL_ONLY"
    max_instance_count    = 1
    available_memory      = "512M"
    timeout_seconds       = 300
    environment_variables = local.function_env
  }

  lifecycle {
    precondition {
      condition     = var.anti_burst_monthly_percent != null || var.anti_burst_rolling_limit != null || var.api_calls_limit != null
      error_message = "Enable something to watch (anti_burst_monthly_percent, anti_burst_rolling_limit or api_calls_limit), or set anti_burst_enabled = false."
    }
  }

  # After the kill switch: on a new project, the first function deployed
  # creates Cloud Functions' staging bucket, and two at once fail with a 409.
  depends_on = [time_sleep.iam_propagation, google_cloudfunctions2_function.kill_switch]
}

# Lets the scheduler job (OIDC token of the runtime SA) call the function.
resource "google_cloud_run_v2_service_iam_member" "anti_burst_invoker" {
  count = var.anti_burst_enabled ? 1 : 0

  project  = var.project_id
  location = var.region
  name     = google_cloudfunctions2_function.anti_burst[0].service_config[0].service
  role     = "roles/run.invoker"
  member   = google_service_account.runtime.member
}

resource "google_cloud_scheduler_job" "anti_burst" {
  count = var.anti_burst_enabled ? 1 : 0

  project          = var.project_id
  region           = var.region
  name             = local.anti_burst_name
  description      = "Triggers the Defuse anti-burst check."
  schedule         = var.anti_burst_schedule
  time_zone        = "Etc/UTC"
  attempt_deadline = "320s"
  # Explicit, so a deploy resumes a job paused by hand (After the kill switch
  # fired, step 4); otherwise OpenTofu would keep it paused and Defuse blind.
  paused = false

  # No retry_config: the default (no retries) is what we want, since the next
  # tick is a few minutes away. Declaring retry_count = 0 causes a perpetual
  # diff, because the API omits zero values.

  http_target {
    http_method = "POST"
    uri         = local.anti_burst_uri

    oidc_token {
      service_account_email = google_service_account.runtime.email
      audience              = local.anti_burst_uri
    }
  }

  depends_on = [time_sleep.anti_burst_invoker_propagation]
}

# Same function, once a day, with {"task": "review"}: the Gemini review.
resource "google_cloud_scheduler_job" "ai_review" {
  count = local.ai_review ? 1 : 0

  project          = var.project_id
  region           = var.region
  name             = "defuse-ai-review"
  description      = "Triggers the daily Defuse review by Gemini (advice only)."
  schedule         = var.ai_review_schedule
  time_zone        = "Etc/UTC"
  attempt_deadline = "320s"

  http_target {
    http_method = "POST"
    uri         = local.anti_burst_uri
    body        = base64encode(jsonencode({ task = "review" }))
    headers     = { "Content-Type" = "application/json" }

    oidc_token {
      service_account_email = google_service_account.runtime.email
      audience              = local.anti_burst_uri
    }
  }

  depends_on = [time_sleep.anti_burst_invoker_propagation]
}

# The invoker grant takes about a minute to apply: without this wait, the
# first scheduled call right after a deploy fails with a 403 and an error e-mail.
resource "time_sleep" "anti_burst_invoker_propagation" {
  count = var.anti_burst_enabled ? 1 : 0

  create_duration = "90s"
  depends_on      = [google_cloud_run_v2_service_iam_member.anti_burst_invoker]
}

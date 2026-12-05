# Plan-level tests of the module with its default settings.
#
# Run: tofu test -test-directory=tests/tofu (or terraform test, same flag).
# Every provider is mocked: nothing here talks to Google Cloud, and the
# archive provider never zips src/.
#
# Mock blocks are repeated in each file: OpenTofu does not support shared
# mock files (mock_provider "x" { source = ... } is Terraform only).

mock_provider "google" {
  mock_resource "google_service_account" {
    defaults = {
      email  = "defuse@defuse-test-project.iam.gserviceaccount.com"
      member = "serviceAccount:defuse@defuse-test-project.iam.gserviceaccount.com"
    }
  }
  mock_resource "google_billing_budget" {
    defaults = {
      name = "billingAccounts/012345-6789AB-CDEF01/budgets/budget-123"
    }
  }
  mock_data "google_project" {
    defaults = {
      number          = "123456789012"
      billing_account = "012345-6789AB-CDEF01"
    }
  }
  mock_data "google_billing_account" {
    defaults = {
      id            = "012345-6789AB-CDEF01"
      currency_code = "EUR"
    }
  }
}

mock_provider "archive" {}
mock_provider "random" {}
mock_provider "time" {}

variables {
  project_id     = "defuse-test-project"
  monthly_budget = 10
  alert_emails   = ["ops@example.com"]
}

# The project and billing account lookups depend on the bootstrap APIs: on a
# first plan they are deferred to apply time, so every value derived from
# them (currency, budget, preconditions) is unknown. This mocked apply
# (nothing leaves the machine) gives the next plans a state to start from,
# like a user changing a setting on an existing install. It also makes
# mocked computed values known to Terraform, which leaves them unknown
# during a plan where OpenTofu generates them.
run "setup" {
  command = apply
}

run "defaults" {
  command = plan

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.name == "defuse-kill-switch"
    error_message = "The kill switch function must always be deployed, as defuse-kill-switch."
  }

  assert {
    condition     = length(google_cloudfunctions2_function.anti_burst) == 1 && length(google_cloud_scheduler_job.anti_burst) == 1
    error_message = "By default the anti-burst function and its scheduler job must be deployed."
  }

  assert {
    condition     = google_cloud_scheduler_job.anti_burst[0].schedule == "*/5 * * * *"
    error_message = "The anti-burst job must run every 5 minutes by default."
  }

  # Defuse must never be able to spend: no Vertex AI API, no role on it.
  assert {
    condition     = !contains(keys(google_project_service.this), "aiplatform.googleapis.com")
    error_message = "Defuse must not enable the Vertex AI API."
  }

  assert {
    condition     = length(google_project_iam_member.runtime_monitoring_viewer) == 1
    error_message = "The anti-burst needs roles/monitoring.viewer to read usage."
  }

  assert {
    condition     = keys(google_monitoring_alert_policy.defuse) == ["alerts", "errors", "failures", "kill_switch"]
    error_message = "Four log-based alert policies are expected: kill_switch, alerts, errors and failures."
  }

  # Cloud Monitoring limits each log-based policy (20 notifications a day): a
  # repeating error must not use up the alerts' share.
  assert {
    condition = (
      google_monitoring_alert_policy.defuse["alerts"].alert_strategy[0].notification_rate_limit[0].period == "300s"
      && google_monitoring_alert_policy.defuse["errors"].alert_strategy[0].notification_rate_limit[0].period == "3600s"
      && google_monitoring_alert_policy.defuse["failures"].alert_strategy[0].notification_rate_limit[0].period == "3600s"
    )
    error_message = "Errors and failures must have their own hourly policies."
  }

  # A line without jsonPayload.message would put "(null)" in the subject:
  # those (crashes, timeouts, scheduler failures) go to the failures policy,
  # whose subject and labels do not need a message.
  assert {
    condition = (
      strcontains(google_monitoring_alert_policy.defuse["errors"].conditions[0].condition_matched_log[0].filter, "AND jsonPayload.message:*")
      && strcontains(google_monitoring_alert_policy.defuse["failures"].conditions[0].condition_matched_log[0].filter, "NOT jsonPayload.message:*")
      && strcontains(google_monitoring_alert_policy.defuse["failures"].conditions[0].condition_matched_log[0].filter, "cloud_scheduler_job")
      # A 500 is Defuse's own error, already e-mailed with its message.
      && strcontains(google_monitoring_alert_policy.defuse["failures"].conditions[0].condition_matched_log[0].filter, "NOT httpRequest.status=500")
      && strcontains(google_monitoring_alert_policy.defuse["failures"].conditions[0].condition_matched_log[0].filter, "NOT jsonPayload.status=\"INTERNAL\"")
      && !strcontains(google_monitoring_alert_policy.defuse["failures"].documentation[0].subject, "extracted_label")
      && !contains(keys(google_monitoring_alert_policy.defuse["failures"].conditions[0].condition_matched_log[0].label_extractors), "message")
    )
    error_message = "Errors with a message go to the errors policy; the others, scheduler failures included, to the failures policy, whose subject uses no label."
  }

  assert {
    condition     = keys(google_monitoring_alert_policy.silence) == ["anti_burst", "kill_switch"]
    error_message = "Two silence policies are expected (kill switch and anti-burst) when the anti-burst is enabled."
  }

  assert {
    condition     = google_billing_budget.this.budget_filter[0].projects == toset(["projects/123456789012"])
    error_message = "The budget must filter on the project number (the API rejects project ids)."
  }

  assert {
    condition     = google_billing_budget.this.amount[0].specified_amount[0].units == "10" && google_billing_budget.this.amount[0].specified_amount[0].nanos == 0
    error_message = "monthly_budget = 10 must give a budget of 10 units, 0 nanos."
  }

  assert {
    condition     = google_billing_budget.this.all_updates_rule[0].pubsub_topic == google_pubsub_topic.budget.id
    error_message = "The budget must publish to the topic that triggers the kill switch."
  }

  assert {
    condition     = length(google_project_iam_member.runtime_billing_project_manager) == 1 && length(google_project_iam_member.runtime_browser) == 1
    error_message = "DISABLE_BILLING needs roles/billing.projectManager and roles/browser."
  }

  assert {
    condition     = length(google_project_iam_member.runtime_project_deleter) == 0
    error_message = "roles/resourcemanager.projectDeleter must only be granted with action = SHUTDOWN."
  }
}

run "default_environment" {
  command = plan

  assert {
    condition     = google_cloudfunctions2_function.anti_burst[0].service_config[0].environment_variables == google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables
    error_message = "Both functions must get the same environment, so they always read the same configuration."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ACTION"] == "DISABLE_BILLING"
    error_message = "DEFUSE_ACTION must default to DISABLE_BILLING."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_PROJECT_ID"] == "defuse-test-project"
    error_message = "DEFUSE_PROJECT_ID must be the project_id variable."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_MONTHLY_BUDGET"] == "10"
    error_message = "DEFUSE_MONTHLY_BUDGET must be monthly_budget as a string."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_CURRENCY"] == "EUR"
    error_message = "DEFUSE_CURRENCY must come from the billing account (the budget uses its currency)."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_BUDGET_ID"] == "budget-123"
    error_message = "DEFUSE_BUDGET_ID must be the last segment of billingAccounts/A/budgets/B."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ANTI_BURST_MONTHLY_PERCENT"] == "100"
    error_message = "DEFUSE_ANTI_BURST_MONTHLY_PERCENT must default to 100."
  }

  # A past bug: "" instead of "off". The provider ignores a change to an empty
  # value, so a window, once on, could never be turned off again.
  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ANTI_BURST_ROLLING_LIMIT"] == "off"
    error_message = "A null anti_burst_rolling_limit must give DEFUSE_ANTI_BURST_ROLLING_LIMIT = \"off\" (never \"\")."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_API_CALLS_LIMIT"] == "off"
    error_message = "A null api_calls_limit must give DEFUSE_API_CALLS_LIMIT = \"off\" (never \"\")."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_API_CALLS_ACTION"] == "ALERT"
    error_message = "DEFUSE_API_CALLS_ACTION must default to ALERT."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_UNPRICED_ACTION"] == "ALERT"
    error_message = "DEFUSE_UNPRICED_ACTION must default to ALERT."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_FIRESTORE_DATABASE"] == "defuse"
    error_message = "DEFUSE_FIRESTORE_DATABASE must be the dedicated defuse database."
  }

  assert {
    condition     = alltrue([for v in values(google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables) : v != ""])
    error_message = "No environment variable may be empty: the provider ignores changes to \"\"."
  }
}

run "windows_and_actions_set" {
  command = plan

  variables {
    anti_burst_monthly_percent = null
    anti_burst_rolling_limit   = 50
    anti_burst_rolling_hours   = 6
    api_calls_limit            = 100000
    api_calls_action           = "KILL"
    unpriced_action            = "KILL"
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ANTI_BURST_MONTHLY_PERCENT"] == "off"
    error_message = "A null anti_burst_monthly_percent must give DEFUSE_ANTI_BURST_MONTHLY_PERCENT = \"off\"."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ANTI_BURST_ROLLING_LIMIT"] == "50"
    error_message = "DEFUSE_ANTI_BURST_ROLLING_LIMIT must carry anti_burst_rolling_limit."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ANTI_BURST_ROLLING_HOURS"] == "6"
    error_message = "DEFUSE_ANTI_BURST_ROLLING_HOURS must carry anti_burst_rolling_hours."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_API_CALLS_LIMIT"] == "100000"
    error_message = "DEFUSE_API_CALLS_LIMIT must carry api_calls_limit, without scientific notation."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_API_CALLS_ACTION"] == "KILL"
    error_message = "DEFUSE_API_CALLS_ACTION must carry api_calls_action."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_UNPRICED_ACTION"] == "KILL"
    error_message = "DEFUSE_UNPRICED_ACTION must carry unpriced_action."
  }
}

run "budget_rounded_to_cents" {
  command = plan

  variables {
    monthly_budget = 12.345
  }

  assert {
    condition     = google_billing_budget.this.amount[0].specified_amount[0].units == "12" && google_billing_budget.this.amount[0].specified_amount[0].nanos == 350000000
    error_message = "monthly_budget = 12.345 must round to 12.35 (12 units, 350000000 nanos)."
  }
}

run "nothing_to_watch_rejected" {
  command = plan

  variables {
    anti_burst_monthly_percent = null
    anti_burst_rolling_limit   = null
    api_calls_limit            = null
  }

  expect_failures = [google_cloudfunctions2_function.anti_burst]
}

# A budget on another account would always report 0 and never fire.
run "other_billing_account_rejected" {
  command = plan

  variables {
    billing_account = "AAAAAA-BBBBBB-CCCCCC"
  }

  expect_failures = [data.google_billing_account.this]
}

# After the kill switch fired, Google returns no billing account (null, not
# ""), and refuses to change or delete Defuse: say so before anything else.
run "unlinked_billing_stops_the_plan" {
  command = plan

  override_data {
    target = data.google_project.this
    values = {
      number          = "123456789012"
      billing_account = null
    }
  }

  expect_failures = [data.google_project.this]
}

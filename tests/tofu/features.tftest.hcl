# Plan-level tests of the optional features and of the action-dependent IAM.
# Mocks: see defaults.tftest.hcl (repeated here, OpenTofu has no shared mocks).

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

# Mocked apply of the defaults, so the plans below have known lookups (see
# defaults.tftest.hcl).
run "setup" {
  command = apply
}

run "anti_burst_disabled" {
  command = plan

  variables {
    anti_burst_enabled = false
  }

  assert {
    condition     = length(google_cloudfunctions2_function.anti_burst) == 0
    error_message = "anti_burst_enabled = false must not deploy the anti-burst function."
  }

  assert {
    condition     = length(google_cloud_scheduler_job.anti_burst) == 0 && length(google_cloud_run_v2_service_iam_member.anti_burst_invoker) == 0
    error_message = "anti_burst_enabled = false must not create the scheduler job nor its invoker grant."
  }

  assert {
    condition     = keys(google_monitoring_alert_policy.silence) == ["kill_switch"]
    error_message = "Without the anti-burst, only the kill switch silence policy may exist (an anti-burst one would always fire)."
  }

  assert {
    condition     = keys(google_monitoring_alert_policy.defuse) == ["alerts", "errors", "kill_switch"]
    error_message = "The log-based alert policies do not depend on the anti-burst."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.name == "defuse-kill-switch"
    error_message = "The kill switch must stay deployed without the anti-burst."
  }

  assert {
    condition     = output.anti_burst_function_name == null
    error_message = "anti_burst_function_name must be null when the anti-burst is disabled."
  }
}

# Turning the anti-burst off must not trip its "something to watch" check: the
# budget kill switch must deploy whatever the anti-burst settings are.
run "anti_burst_disabled_with_nothing_to_watch" {
  command = plan

  variables {
    anti_burst_enabled         = false
    anti_burst_monthly_percent = null
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.name == "defuse-kill-switch"
    error_message = "With anti_burst_enabled = false, empty anti-burst windows must not block the kill switch."
  }
}

run "ai_review_enabled" {
  command = plan

  variables {
    ai_review_enabled = true
  }

  assert {
    condition     = contains(keys(google_project_service.this), "aiplatform.googleapis.com")
    error_message = "The Gemini review needs the Vertex AI API (aiplatform.googleapis.com)."
  }

  assert {
    condition     = length(google_cloud_scheduler_job.ai_review) == 1
    error_message = "The Gemini review needs its daily scheduler job."
  }

  assert {
    condition     = google_cloud_scheduler_job.ai_review[0].schedule == "2 7 * * *"
    error_message = "The review job must default to 07:02 UTC (off the anti-burst 5-minute ticks)."
  }

  assert {
    condition     = jsondecode(base64decode(google_cloud_scheduler_job.ai_review[0].http_target[0].body)) == { task = "review" }
    error_message = "The review job must call the anti-burst function with {\"task\": \"review\"}."
  }

  assert {
    condition     = length(google_project_iam_member.runtime_ai_user) == 1 && google_project_iam_member.runtime_ai_user[0].role == "roles/aiplatform.user"
    error_message = "The Gemini review needs roles/aiplatform.user on the runtime service account."
  }

  assert {
    condition     = google_cloudfunctions2_function.anti_burst[0].service_config[0].environment_variables["DEFUSE_AI_REVIEW"] == "on"
    error_message = "DEFUSE_AI_REVIEW must be \"on\" when ai_review_enabled = true."
  }
}

# The review runs in the anti-burst function: without it, it would silently
# never run.
run "ai_review_needs_anti_burst" {
  command = plan

  variables {
    ai_review_enabled  = true
    anti_burst_enabled = false
  }

  expect_failures = [var.ai_review_enabled]
}

run "action_shutdown" {
  command = plan

  variables {
    action = "SHUTDOWN"
  }

  assert {
    condition     = length(google_project_iam_member.runtime_project_deleter) == 1 && google_project_iam_member.runtime_project_deleter[0].role == "roles/resourcemanager.projectDeleter"
    error_message = "SHUTDOWN needs roles/resourcemanager.projectDeleter."
  }

  assert {
    condition     = length(google_project_iam_member.runtime_billing_project_manager) == 1 && length(google_project_iam_member.runtime_browser) == 1
    error_message = "SHUTDOWN unlinks billing first: it also needs roles/billing.projectManager and roles/browser."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ACTION"] == "SHUTDOWN"
    error_message = "DEFUSE_ACTION must carry action = SHUTDOWN."
  }
}

run "action_none" {
  command = plan

  variables {
    action = "NONE"
  }

  assert {
    condition     = length(google_project_iam_member.runtime_billing_project_manager) == 0 && length(google_project_iam_member.runtime_browser) == 0 && length(google_project_iam_member.runtime_project_deleter) == 0
    error_message = "action = NONE only alerts: no billing, browser or project deleter role (least privilege)."
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.service_config[0].environment_variables["DEFUSE_ACTION"] == "NONE"
    error_message = "DEFUSE_ACTION must carry action = NONE."
  }
}

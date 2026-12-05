# Input checks worth pinning: a bad value must be rejected at plan time,
# before anything is deployed. Variable validation runs before any provider
# call, so these runs need no state.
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

run "unknown_action_rejected" {
  command = plan

  variables {
    action = "DELETE"
  }

  expect_failures = [var.action]
}

run "zero_budget_rejected" {
  command = plan

  variables {
    monthly_budget = 0
  }

  expect_failures = [var.monthly_budget]
}

# Below a cent, the budget rounds to zero and its notifications are ignored.
run "sub_cent_budget_rejected" {
  command = plan

  variables {
    monthly_budget = 0.004
  }

  expect_failures = [var.monthly_budget]
}

run "region_zone_rejected" {
  command = plan

  variables {
    region = "europe-west1-b"
  }

  expect_failures = [var.region]
}

run "region_multi_region_rejected" {
  command = plan

  variables {
    region = "EU"
  }

  expect_failures = [var.region]
}

run "project_id_rejected" {
  command = plan

  variables {
    project_id = "Defuse_Project"
  }

  expect_failures = [var.project_id]
}

run "billing_account_with_prefix_rejected" {
  command = plan

  variables {
    billing_account = "billingAccounts/012345-6789AB-CDEF01"
  }

  expect_failures = [var.billing_account]
}

run "no_alert_email_rejected" {
  command = plan

  variables {
    alert_emails = []
  }

  expect_failures = [var.alert_emails]
}

run "six_alert_emails_rejected" {
  command = plan

  variables {
    alert_emails = ["a@example.com", "b@example.com", "c@example.com", "d@example.com", "e@example.com", "f@example.com"]
  }

  expect_failures = [var.alert_emails]
}

run "rolling_hours_zero_rejected" {
  command = plan

  variables {
    anti_burst_rolling_hours = 0
  }

  expect_failures = [var.anti_burst_rolling_hours]
}

run "rolling_hours_above_744_rejected" {
  command = plan

  variables {
    anti_burst_rolling_hours = 745
  }

  expect_failures = [var.anti_burst_rolling_hours]
}

run "rolling_limit_zero_rejected" {
  command = plan

  variables {
    anti_burst_rolling_limit = 0
  }

  expect_failures = [var.anti_burst_rolling_limit]
}

run "api_calls_window_above_744_rejected" {
  command = plan

  variables {
    api_calls_window_hours = 745
  }

  expect_failures = [var.api_calls_window_hours]
}

run "api_calls_action_rejected" {
  command = plan

  variables {
    api_calls_action = "SHUTDOWN"
  }

  expect_failures = [var.api_calls_action]
}

run "unpriced_action_rejected" {
  command = plan

  variables {
    unpriced_action = "IGNORE"
  }

  expect_failures = [var.unpriced_action]
}

# The bounds themselves are accepted. Variable validation runs before the
# deferred lookups, so a plain plan is enough.
run "bounds_accepted" {
  command = plan

  variables {
    anti_burst_rolling_hours   = 744
    anti_burst_rolling_limit   = 0.01
    anti_burst_monthly_percent = 1000
    api_calls_window_hours     = 1
    region                     = "northamerica-northeast2"
  }

  assert {
    condition     = google_cloudfunctions2_function.kill_switch.location == "northamerica-northeast2"
    error_message = "A valid region must be used for the functions."
  }
}

# Plan-level tests of notification_channels: which extra channel gets which
# kind of alert, and the input checks.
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
  # Two addresses, to check that every one of them gets every alert.
  alert_emails = ["ops@example.com", "cfo@example.com"]
}

# Mocked apply of the defaults, so the plans below have known e-mail channel
# names (see defaults.tftest.hcl).
#
# The mock may give both e-mail channels the same name, so the checks compare
# against [for c in google_monitoring_notification_channel.email : c.name]
# rather than counting e-mails. (Per-instance override_resource would fix the
# names, but needs OpenTofu 1.13+; the module supports 1.10+.)
run "setup" {
  command = apply
}

run "emails_only_by_default" {
  command = plan

  assert {
    condition = alltrue([
      for p in concat(values(google_monitoring_alert_policy.defuse), values(google_monitoring_alert_policy.silence)) :
      toset(p.notification_channels) == toset([for c in google_monitoring_notification_channel.email : c.name])
    ])
    error_message = "Without notification_channels, every alert policy must notify exactly the alert_emails channels."
  }
}

run "routing_by_kind" {
  command = plan

  variables {
    notification_channels = {
      all         = ["projects/defuse-test-project/notificationChannels/slack"]
      kill_switch = ["projects/defuse-test-project/notificationChannels/pager"]
      alerts      = ["projects/defuse-test-project/notificationChannels/chat"]
      silence     = ["projects/defuse-test-project/notificationChannels/webhook"]
    }
  }

  assert {
    condition = toset(google_monitoring_alert_policy.defuse["kill_switch"].notification_channels) == toset(concat([for c in google_monitoring_notification_channel.email : c.name], [
      "projects/defuse-test-project/notificationChannels/slack",
      "projects/defuse-test-project/notificationChannels/pager",
    ]))
    error_message = "The kill_switch policy must notify the e-mails, the \"all\" channels and the kill_switch channels, nothing else."
  }

  assert {
    condition = alltrue([
      for k in ["alerts", "errors", "failures"] :
      toset(google_monitoring_alert_policy.defuse[k].notification_channels) == toset(concat([for c in google_monitoring_notification_channel.email : c.name], [
        "projects/defuse-test-project/notificationChannels/slack",
        "projects/defuse-test-project/notificationChannels/chat",
      ]))
    ])
    error_message = "The alerts, errors and failures policies must notify the e-mails, the \"all\" channels and the alerts channels, nothing else."
  }

  assert {
    condition = alltrue([
      for p in values(google_monitoring_alert_policy.silence) :
      toset(p.notification_channels) == toset(concat([for c in google_monitoring_notification_channel.email : c.name], [
        "projects/defuse-test-project/notificationChannels/slack",
        "projects/defuse-test-project/notificationChannels/webhook",
      ]))
    ])
    error_message = "Both silence policies must notify the e-mails, the \"all\" channels and the silence channels, nothing else."
  }

  # The budget takes at most 5 channels: it keeps the e-mails only.
  assert {
    condition     = toset(google_billing_budget.this.all_updates_rule[0].monitoring_notification_channels) == toset([for c in google_monitoring_notification_channel.email : c.name])
    error_message = "The budget must notify the alert_emails channels only, never the extra channels."
  }
}

run "kill_switch_only" {
  command = plan

  variables {
    notification_channels = {
      kill_switch = ["projects/defuse-test-project/notificationChannels/pager"]
    }
  }

  assert {
    condition     = contains(google_monitoring_alert_policy.defuse["kill_switch"].notification_channels, "projects/defuse-test-project/notificationChannels/pager")
    error_message = "A kill_switch channel must be notified by the kill_switch policy."
  }

  assert {
    condition     = !contains(google_monitoring_alert_policy.defuse["alerts"].notification_channels, "projects/defuse-test-project/notificationChannels/pager") && !contains(google_monitoring_alert_policy.defuse["errors"].notification_channels, "projects/defuse-test-project/notificationChannels/pager")
    error_message = "A kill_switch channel must not get the routine alerts or errors."
  }

  assert {
    condition = alltrue([
      for p in values(google_monitoring_alert_policy.silence) :
      !contains(p.notification_channels, "projects/defuse-test-project/notificationChannels/pager")
    ])
    error_message = "A kill_switch channel must not get the silence alerts."
  }
}

run "duplicates_collapse" {
  command = plan

  variables {
    notification_channels = {
      all         = ["projects/defuse-test-project/notificationChannels/slack"]
      kill_switch = ["projects/defuse-test-project/notificationChannels/slack"]
    }
  }

  assert {
    condition     = length(google_monitoring_alert_policy.defuse["kill_switch"].notification_channels) == length(distinct([for c in google_monitoring_notification_channel.email : c.name])) + 1
    error_message = "A channel listed under both all and kill_switch must appear once."
  }
}

run "invalid_key_rejected" {
  command = plan

  variables {
    notification_channels = {
      errors = ["projects/defuse-test-project/notificationChannels/slack"]
    }
  }

  expect_failures = [var.notification_channels]
}

run "short_channel_id_rejected" {
  command = plan

  variables {
    notification_channels = {
      all = ["1234567890"]
    }
  }

  expect_failures = [var.notification_channels]
}

locals {
  # Rounded to cents so nanos can never overflow to 1e9.
  budget_cents = floor(var.monthly_budget * 100 + 0.5)
}

resource "google_pubsub_topic" "budget" {
  project = var.project_id
  name    = "defuse-budget-alerts"
  labels  = local.labels

  depends_on = [google_project_service.this]
}

resource "google_billing_budget" "this" {
  billing_account = data.google_billing_account.this.id
  display_name    = "defuse-${var.project_id}"

  budget_filter {
    # The API only accepts project numbers here.
    projects        = ["projects/${data.google_project.this.number}"]
    calendar_period = "MONTH"
  }

  amount {
    specified_amount {
      # No currency_code: the budget must use the billing account currency,
      # which is also what DEFUSE_CURRENCY is set to.
      units = tostring(floor(local.budget_cents / 100))
      nanos = (local.budget_cents % 100) * 10000000
    }
  }

  # Early warnings for humans; the kill switch itself decides from the
  # cost/budget amounts in each notification, not from these thresholds.
  threshold_rules {
    threshold_percent = 0.5
    spend_basis       = "CURRENT_SPEND"
  }
  threshold_rules {
    threshold_percent = 0.9
    spend_basis       = "CURRENT_SPEND"
  }
  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "CURRENT_SPEND"
  }
  threshold_rules {
    threshold_percent = 1.0
    spend_basis       = "FORECASTED_SPEND"
  }

  all_updates_rule {
    pubsub_topic   = google_pubsub_topic.budget.id
    schema_version = "1.0"
    # Billing admins keep receiving the standard budget e-mails.
    disable_default_iam_recipients   = false
    monitoring_notification_channels = [for c in google_monitoring_notification_channel.email : c.name]
  }

  depends_on = [google_project_service.this]
}

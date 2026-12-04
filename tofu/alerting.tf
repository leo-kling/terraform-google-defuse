locals {
  alert_filter = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=(\"${local.kill_switch_name}\" OR \"${local.anti_burst_name}\")",
    "(jsonPayload.nobbomb_alert=true OR severity>=ERROR)",
  ])
}

resource "google_monitoring_notification_channel" "email" {
  for_each = toset(var.alert_emails)

  project      = var.project_id
  display_name = "NoBBomb - ${each.value}"
  type         = "email"
  labels = {
    email_address = each.value
  }
  user_labels = local.labels
  # Removing an address from alert_emails must not fail because the policy or
  # the budget still references the channel during the same apply.
  force_delete = true

  depends_on = [google_project_service.this]
}

# NoBBomb reports through structured logs; this policy turns them into e-mails.
resource "google_monitoring_alert_policy" "nobbomb" {
  count = length(var.alert_emails) > 0 ? 1 : 0

  project               = var.project_id
  display_name          = "NoBBomb alert"
  combiner              = "OR"
  severity              = "CRITICAL"
  notification_channels = [for c in google_monitoring_notification_channel.email : c.name]
  user_labels           = local.labels

  conditions {
    display_name = "NoBBomb alert or error log"

    condition_matched_log {
      filter = local.alert_filter
      label_extractors = {
        function = "EXTRACT(resource.labels.service_name)"
      }
    }
  }

  alert_strategy {
    # Log-match conditions require a rate limit; one mail per hour is enough
    # to get someone looking without flooding them during a burst.
    notification_rate_limit {
      period = "3600s"
    }
    auto_close = "1800s"
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "[NoBBomb] Alert on project ${var.project_id}"
    content   = <<-EOT
      NoBBomb emitted an alert or an error on project **${var.project_id}** (function: `$${log.extracted_label.function}`).

      What to check:
      1. Open Logs Explorer with the filter of this policy and read `jsonPayload.message` of the matching entries: it says what NoBBomb saw (cost, budget, estimate) and what it did.
      2. If the kill switch ran with action `${var.action}`, check the project's billing status (Billing > Account management) before re-enabling anything.
      3. If the entry is an error (severity ERROR or higher), the kill switch may NOT have run: check the function logs and the project's spend immediately, and act manually if needed.
    EOT
  }
}

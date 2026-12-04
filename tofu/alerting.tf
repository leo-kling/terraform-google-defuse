locals {
  functions_logs = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=(\"${local.kill_switch_name}\" OR \"${local.anti_burst_name}\")",
  ])

  # Two policies, because log-match alerts are rate limited per policy: a
  # routine error must never swallow the e-mail saying the kill switch acted.
  alert_policies = {
    kill_switch = {
      name     = "NoBBomb kill switch"
      severity = "CRITICAL"
      period   = "300s"
      filter   = "${local.functions_logs} AND jsonPayload.nobbomb_alert=true AND severity=CRITICAL"
    }
    alerts = {
      name     = "NoBBomb alert"
      severity = "WARNING"
      period   = "3600s"
      # NoBBomb alerts and errors, plus scheduler failures: if the anti-burst
      # function rejects or fails the call, only the scheduler logs it.
      filter = join(" OR ", [
        # Everything except what the kill_switch policy already sends.
        "(${local.functions_logs} AND (jsonPayload.nobbomb_alert=true OR severity>=ERROR) AND NOT (jsonPayload.nobbomb_alert=true AND severity=CRITICAL))",
        "(resource.type=\"cloud_scheduler_job\" AND resource.labels.job_id=\"${local.anti_burst_name}\" AND severity>=ERROR)",
      ])
    }
  }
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
  for_each = local.alert_policies

  project               = var.project_id
  display_name          = each.value.name
  combiner              = "OR"
  severity              = each.value.severity
  notification_channels = [for c in google_monitoring_notification_channel.email : c.name]
  user_labels           = local.labels

  conditions {
    display_name = each.value.name

    condition_matched_log {
      filter = each.value.filter
      label_extractors = {
        function = "EXTRACT(resource.labels.service_name)"
      }
    }
  }

  alert_strategy {
    # Log-match conditions require a rate limit (5 minutes minimum).
    notification_rate_limit {
      period = each.value.period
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

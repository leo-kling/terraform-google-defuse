locals {
  functions_logs = join(" AND ", [
    "resource.type=\"cloud_run_revision\"",
    "resource.labels.service_name=(\"${local.kill_switch_name}\" OR \"${local.anti_burst_name}\")",
  ])

  # Separate policies, because Cloud Monitoring limits each log-based policy:
  # 2 new alerts a minute, 20 notifications a day, and one notification per
  # `period` for the same label values. A routine error must never use up what
  # the e-mail saying the kill switch acted needs. One run's alerts arrive as
  # one log line (log.batched_alerts), so a run never opens more than one.
  # https://cloud.google.com/monitoring/quotas#log-based-alerting
  readable_labels = {
    function = "EXTRACT(resource.labels.service_name)"
    # What Defuse saw and did, in the e-mail itself. Each distinct message
    # is its own alert: `period` only spaces out repeats of the same one.
    message = "EXTRACT(jsonPayload.message)"
  }
  readable_headline = <<-EOT
    **$${log.extracted_label.message}**

    Project **${var.project_id}**, function `$${log.extracted_label.function}`.
  EOT

  alert_policies = {
    kill_switch = {
      name     = "Defuse kill switch"
      severity = "CRITICAL"
      period   = "300s"
      channels = "kill_switch"
      subject  = "[Defuse] $${log.extracted_label.message}"
      filter   = "${local.functions_logs} AND jsonPayload.defuse_alert=true AND severity=CRITICAL"
      labels   = local.readable_labels
      headline = local.readable_headline
    }
    alerts = {
      name     = "Defuse alert"
      severity = "WARNING"
      period   = "300s"
      channels = "alerts"
      subject  = "[Defuse] $${log.extracted_label.message}"
      filter   = "${local.functions_logs} AND jsonPayload.defuse_alert=true AND severity=WARNING"
      labels   = local.readable_labels
      headline = local.readable_headline
    }
    errors = {
      name     = "Defuse error"
      severity = "ERROR"
      # An error usually repeats every run until fixed: once an hour is enough.
      period   = "3600s"
      channels = "alerts"
      subject  = "[Defuse] Error on ${var.project_id}: $${log.extracted_label.message}"
      # Errors Defuse wrote itself: they have a message.
      filter   = "${local.functions_logs} AND severity>=ERROR AND jsonPayload.message:* AND NOT jsonPayload.defuse_alert=true"
      labels   = local.readable_labels
      headline = local.readable_headline
    }
    # Every other failure has no message for the subject (it would read
    # "(null)"): a function that cannot start, a timeout, out of memory, or a
    # scheduler call the function rejected or never received. The labels take
    # few values, so this sends about one e-mail an hour at most.
    #
    # Left out: HTTP 500, from the function (request log) or as seen by the
    # scheduler (INTERNAL). The entry points catch every exception and log it
    # with its message before answering 500, so the errors policy already
    # e-mails it. Python's traceback on stderr has no severity: never matched.
    failures = {
      name     = "Defuse failure"
      severity = "ERROR"
      period   = "3600s"
      channels = "alerts"
      subject  = "[Defuse] A function or its scheduler failed on ${var.project_id}"
      filter = join(" OR ", [
        "(${local.functions_logs} AND severity>=ERROR AND NOT jsonPayload.message:* AND NOT httpRequest.status=500)",
        "(resource.type=\"cloud_scheduler_job\" AND resource.labels.job_id=\"${local.anti_burst_name}\" AND severity>=ERROR AND NOT jsonPayload.status=\"INTERNAL\")",
      ])
      labels = {
        function = "EXTRACT(resource.labels.service_name)"
        status   = "EXTRACT(jsonPayload.status)"
      }
      headline = <<-EOT
        **A Defuse function, or the scheduler calling it, failed without a readable message**: a function that cannot start, a timeout, out of memory, or a call that never reached the function.

        Project **${var.project_id}**. Function: `$${log.extracted_label.function}`. Scheduler status: `$${log.extracted_label.status}` (null when the line does not come from the scheduler).
      EOT
    }
  }

  # alert_emails, plus the extra channels for each kind of alert.
  channels = {
    for kind in ["kill_switch", "alerts", "silence"] : kind => distinct(concat(
      [for c in google_monitoring_notification_channel.email : c.name],
      lookup(var.notification_channels, "all", []),
      lookup(var.notification_channels, kind, []),
    ))
  }
}

resource "google_monitoring_notification_channel" "email" {
  for_each = toset(var.alert_emails)

  project      = var.project_id
  display_name = "Defuse - ${each.value}"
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

# Defuse reports through structured logs; these policies turn them into e-mails.
resource "google_monitoring_alert_policy" "defuse" {
  for_each = local.alert_policies

  project               = var.project_id
  display_name          = each.value.name
  combiner              = "OR"
  severity              = each.value.severity
  notification_channels = local.channels[each.value.channels]
  user_labels           = local.labels

  conditions {
    display_name = each.value.name

    condition_matched_log {
      filter           = each.value.filter
      label_extractors = each.value.labels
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
    subject   = each.value.subject
    content   = <<-EOT
      ${trimspace(each.value.headline)}

      What to check:
      1. The details (per-SKU or per-API breakdown) are in the matching log entries: open Logs Explorer with the filter of this policy.
      2. If the kill switch ran with action `${var.action}`, check the project's billing status (Billing > Account management) before re-enabling anything.
      3. If the entry is an error (severity ERROR or higher), the kill switch may NOT have run: check the function logs and the project's spend immediately, and act manually if needed.
    EOT
  }
}

# --- Silence ------------------------------------------------------------------

# Errors are alerted above, but a guard that simply stops being called logs
# nothing: a paused or deleted scheduler job, or budget messages that never
# reach the function (topic or push misconfigured). Google does not report
# those either. These policies fire when the functions stop receiving calls.
locals {
  silence_policies = merge(
    {
      kill_switch = {
        name    = "Defuse budget notifications stopped"
        service = local.kill_switch_name
        # Google sends budget notifications several times a day, even with
        # no spend. 23.5 hours is the longest absence Monitoring supports.
        duration = "84600s"
        what     = "No budget notification reached the kill switch for about a day. The budget, its Pub/Sub topic or the Eventarc trigger may be broken: the budget safety net is not working."
      }
    },
    var.anti_burst_enabled ? {
      anti_burst = {
        name     = "Defuse anti-burst stopped"
        service  = local.anti_burst_name
        duration = "3600s"
        what     = "The anti-burst function was not called for an hour. Check the Cloud Scheduler job `${local.anti_burst_name}` (paused, deleted or failing to authenticate)."
      }
    } : {},
  )
}

resource "google_monitoring_alert_policy" "silence" {
  for_each = local.silence_policies

  project               = var.project_id
  display_name          = each.value.name
  combiner              = "OR"
  severity              = "WARNING"
  notification_channels = local.channels.silence
  user_labels           = local.labels

  conditions {
    display_name = each.value.name

    condition_absent {
      filter   = "resource.type = \"cloud_run_revision\" AND resource.label.service_name = \"${each.value.service}\" AND metric.type = \"run.googleapis.com/request_count\""
      duration = each.value.duration

      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  documentation {
    mime_type = "text/markdown"
    subject   = "[Defuse] Not running on project ${var.project_id}"
    content   = <<-EOT
      ${each.value.what}

      This is expected right after the kill switch acted (billing unlinked or project shut down).
    EOT
  }
}

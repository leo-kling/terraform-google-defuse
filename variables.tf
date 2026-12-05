variable "project_id" {
  description = "ID of the project to protect. Defuse is deployed into this project and watches its spend only."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid Google Cloud project ID (6-30 chars, lowercase letters, digits and hyphens)."
  }
}

variable "region" {
  description = "Region for the functions, the scheduler job and the source bucket."
  type        = string
  default     = "us-central1"

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must look like a Google Cloud region, e.g. us-central1 or europe-west1."
  }
}

variable "monthly_budget" {
  description = "Monthly budget for the project, in the billing account currency. Reaching it triggers the kill switch."
  type        = number

  validation {
    condition     = var.monthly_budget > 0
    error_message = "monthly_budget must be greater than 0."
  }
}

variable "action" {
  description = "What the kill switch does when the budget is reached: DISABLE_BILLING (unlink the billing account), SHUTDOWN (delete the project) or NONE (alert only)."
  type        = string
  default     = "DISABLE_BILLING"

  validation {
    condition     = contains(["DISABLE_BILLING", "SHUTDOWN", "NONE"], var.action)
    error_message = "action must be one of DISABLE_BILLING, SHUTDOWN or NONE."
  }
}

variable "billing_account" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX) that pays for the project. Defaults to the account currently linked to the project."
  type        = string
  default     = null

  validation {
    condition     = var.billing_account == null || can(regex("^[0-9A-F]{6}-[0-9A-F]{6}-[0-9A-F]{6}$", var.billing_account))
    error_message = "billing_account must be a billing account ID like 012345-6789AB-CDEF01 (without the billingAccounts/ prefix)."
  }
}

variable "alert_emails" {
  description = "E-mail addresses (1 to 5) notified of Defuse alerts, failures and budget thresholds. Billing admins also get the budget e-mails."
  type        = list(string)

  validation {
    condition     = alltrue([for e in var.alert_emails : can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", e))])
    error_message = "Every entry of alert_emails must be an e-mail address."
  }

  # At least one: without it, nobody hears about a kill switch that fails.
  # At most five: the Cloud Billing budget limit on notification channels.
  validation {
    condition     = length(var.alert_emails) >= 1 && length(var.alert_emails) <= 5
    error_message = "alert_emails must contain between 1 and 5 addresses."
  }
}

variable "anti_burst_enabled" {
  description = "Deploy the anti-burst function and its scheduler job, which estimate spend from usage metrics to react faster than budget notifications."
  type        = bool
  default     = true
}

variable "anti_burst_schedule" {
  description = "Cron schedule (UTC) of the anti-burst check. Run it at least every 30 minutes: an alert fires when it has not run for an hour."
  type        = string
  default     = "*/5 * * * *"

  validation {
    condition     = can(regex("^\\S+(\\s+\\S+){4}$", trimspace(var.anti_burst_schedule)))
    error_message = "anti_burst_schedule must be a 5-field cron expression, e.g. \"*/5 * * * *\"."
  }
}

variable "anti_burst_monthly_percent" {
  description = "Monthly window: trigger when the estimate for the billing month to date reaches this % of monthly_budget. null turns this window off."
  type        = number
  default     = 100

  validation {
    condition     = var.anti_burst_monthly_percent == null ? true : var.anti_burst_monthly_percent >= 1 && var.anti_burst_monthly_percent <= 1000
    error_message = "anti_burst_monthly_percent must be between 1 and 1000, or null."
  }
}

variable "anti_burst_rolling_limit" {
  description = "Rolling window: trigger when the estimate over the last anti_burst_rolling_hours reaches this amount (billing account currency). null (default) turns this window off."
  type        = number
  default     = null

  validation {
    condition     = var.anti_burst_rolling_limit == null ? true : var.anti_burst_rolling_limit > 0
    error_message = "anti_burst_rolling_limit must be > 0, or null."
  }
}

variable "anti_burst_rolling_hours" {
  description = "Length of the rolling window, in hours (1 to 744, usage metrics are kept 6 weeks)."
  type        = number
  default     = 24

  validation {
    condition     = var.anti_burst_rolling_hours >= 1 && var.anti_burst_rolling_hours <= 744
    error_message = "anti_burst_rolling_hours must be between 1 and 744."
  }
}

variable "api_calls_limit" {
  description = "API call guard: act when the project makes this many Google API requests over the last api_calls_window_hours, whatever the API (priced by Defuse or not, Defuse's own calls included). null (default) turns it off."
  type        = number
  default     = null

  validation {
    condition     = var.api_calls_limit == null ? true : var.api_calls_limit > 0
    error_message = "api_calls_limit must be > 0, or null."
  }
}

variable "api_calls_window_hours" {
  description = "Length of the API call guard window, in hours (1 to 744)."
  type        = number
  default     = 1

  validation {
    condition     = var.api_calls_window_hours >= 1 && var.api_calls_window_hours <= 744
    error_message = "api_calls_window_hours must be between 1 and 744."
  }
}

variable "api_calls_action" {
  description = "What the API call guard does above api_calls_limit: ALERT (e-mail, once a day) or KILL (run the configured action)."
  type        = string
  default     = "ALERT"

  validation {
    condition     = contains(["ALERT", "KILL"], var.api_calls_action)
    error_message = "api_calls_action must be ALERT or KILL."
  }
}

variable "unpriced_action" {
  description = "What the anti-burst does with usage it cannot price (a watched service, but no catalog SKU matches, so it is not in the estimate): ALERT (e-mail, once a month per kind of usage) or KILL (run the configured action, even for legitimate usage that is simply not priced yet)."
  type        = string
  default     = "ALERT"

  validation {
    condition     = contains(["ALERT", "KILL"], var.unpriced_action)
    error_message = "unpriced_action must be ALERT or KILL."
  }
}

variable "notification_channels" {
  description = "Extra Cloud Monitoring notification channels (Slack, Google Chat, PagerDuty, SMS, webhook...), created beforehand in the protected project, by full name (projects/P/notificationChannels/ID). Keys: all (every Defuse alert), kill_switch (Defuse acted or failed to act), alerts (warnings and errors), silence (Defuse stopped running). alert_emails still get everything."
  type        = map(list(string))
  default     = {}

  validation {
    condition     = alltrue([for k in keys(var.notification_channels) : contains(["all", "kill_switch", "alerts", "silence"], k)])
    error_message = "notification_channels keys must be all, kill_switch, alerts or silence."
  }

  validation {
    condition     = alltrue([for c in flatten(values(var.notification_channels)) : can(regex("^projects/[^/]+/notificationChannels/[^/]+$", c))])
    error_message = "notification_channels entries must be full channel names: projects/PROJECT/notificationChannels/ID."
  }
}

variable "update_check_enabled" {
  description = "Once a day, the anti-burst function reads the latest Defuse release number on GitHub and e-mails when a newer one is out (once, then every 30 days). Nothing is sent or installed. Needs anti_burst_enabled."
  type        = bool
  default     = true
}

variable "ai_review_enabled" {
  description = "Once a day, ask Gemini (Vertex AI, in the protected project) to review the last 8 days of usage and e-mail a warning if something looks wrong. Advice only: it never triggers the kill switch. About a cent per review. Needs anti_burst_enabled."
  type        = bool
  default     = false

  validation {
    # The review runs in the anti-burst function: without it, it would silently never run.
    condition     = !var.ai_review_enabled || var.anti_burst_enabled
    error_message = "ai_review_enabled needs anti_burst_enabled = true (the review runs in the anti-burst function)."
  }
}

variable "ai_review_model" {
  description = "Gemini model on Vertex AI used by the daily review."
  type        = string
  default     = "gemini-3.8-flash"
}

variable "ai_review_schedule" {
  description = "Cron schedule (UTC) of the Gemini review."
  type        = string
  # Not on a multiple of 5 minutes: it shares the anti-burst function, which
  # runs one request at a time.
  default = "2 7 * * *"

  validation {
    condition     = can(regex("^\\S+(\\s+\\S+){4}$", trimspace(var.ai_review_schedule)))
    error_message = "ai_review_schedule must be a 5-field cron expression, e.g. \"2 7 * * *\"."
  }
}

variable "catalog_refresh_hours" {
  description = "How often, in hours, the anti-burst function refreshes its Cloud Billing Catalog price snapshot."
  type        = number
  default     = 6

  validation {
    condition     = var.catalog_refresh_hours >= 1 && var.catalog_refresh_hours <= 168
    error_message = "catalog_refresh_hours must be between 1 and 168."
  }
}

variable "firestore_database" {
  description = "Name of the dedicated Firestore database created for Defuse state. The project's (default) database is never touched."
  type        = string
  default     = "defuse"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,61}[a-z0-9]$", var.firestore_database))
    error_message = "firestore_database must be 4-63 chars of lowercase letters, digits and hyphens, starting with a letter (and cannot be (default))."
  }
}

variable "firestore_location" {
  description = "Firestore location (https://cloud.google.com/firestore/docs/locations). Defaults to var.region, which must then be a Firestore location."
  type        = string
  default     = null

  validation {
    condition     = var.firestore_location == null || can(regex("^[a-z0-9-]+$", var.firestore_location))
    error_message = "firestore_location must be a Firestore location ID such as us-central1, europe-west1, nam5 or eur3."
  }
}

variable "log_level" {
  description = "Log level of the functions."
  type        = string
  default     = "INFO"

  validation {
    # Alerts are WARNING lines: a higher level would silence them.
    condition     = contains(["DEBUG", "INFO", "WARNING"], var.log_level)
    error_message = "log_level must be DEBUG, INFO or WARNING (alerts are WARNING lines)."
  }
}

variable "labels" {
  description = "Labels added to every Defuse resource that supports them."
  type        = map(string)
  default     = {}

  validation {
    condition = alltrue([
      for k, v in var.labels :
      can(regex("^[a-z][a-z0-9_-]{0,62}$", k)) && can(regex("^[a-z0-9_-]{0,63}$", v))
    ])
    error_message = "labels must follow Google Cloud label rules: lowercase keys starting with a letter, lowercase values, at most 63 chars."
  }
}

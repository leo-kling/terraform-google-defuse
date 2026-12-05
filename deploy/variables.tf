# Only the settings most users need. Every other knob of the module keeps its
# default; see ../variables.tf to expose more.

variable "project_id" {
  description = "ID of the project to protect."
  type        = string
}

variable "region" {
  description = "Region for the functions, scheduler job, source bucket and Firestore database."
  type        = string
  default     = "us-central1"
}

variable "monthly_budget" {
  description = "Monthly budget, in the billing account currency. Reaching it triggers the kill switch."
  type        = number
}

variable "action" {
  description = "DISABLE_BILLING (unlink the billing account), SHUTDOWN (delete the project) or NONE (alert only)."
  type        = string
  default     = "DISABLE_BILLING"
}

variable "alert_emails" {
  description = "E-mail addresses to notify (1 to 5)."
  type        = list(string)
}

variable "billing_account" {
  description = "Billing account ID. Defaults to the account linked to the project."
  type        = string
  default     = null
}

variable "anti_burst_monthly_percent" {
  description = "Trigger when the estimate for the billing month to date reaches this % of monthly_budget. null = off."
  type        = number
  default     = 100
}

variable "anti_burst_rolling_limit" {
  description = "Also trigger when the estimate over the last anti_burst_rolling_hours reaches this amount. null = off."
  type        = number
  default     = null
}

variable "anti_burst_rolling_hours" {
  description = "Length of the rolling window, in hours."
  type        = number
  default     = 24
}

variable "anti_burst_enabled" {
  description = "Also estimate spend every few minutes from usage metrics, to react before the (delayed) budget notifications."
  type        = bool
  default     = true
}

variable "api_calls_limit" {
  description = "Act when the project makes this many Google API requests over api_calls_window_hours, whatever the API. null = off."
  type        = number
  default     = null
}

variable "api_calls_window_hours" {
  description = "Length of the API call window, in hours."
  type        = number
  default     = 1
}

variable "api_calls_action" {
  description = "ALERT (e-mail only) or KILL (run the configured action) above api_calls_limit."
  type        = string
  default     = "ALERT"
}

variable "unpriced_action" {
  description = "ALERT (e-mail once a month) or KILL (run the configured action) when the anti-burst sees usage it cannot price."
  type        = string
  default     = "ALERT"
}

variable "notification_channels" {
  description = "Extra notification channels (Slack...) by kind of alert: all, kill_switch, alerts, silence. See ../variables.tf."
  type        = map(list(string))
  default     = {}
}

variable "update_check_enabled" {
  description = "E-mail when a newer Defuse release is out (reads GitHub once a day, sends nothing)."
  type        = bool
  default     = true
}

variable "ai_review_enabled" {
  description = "Once a day, Gemini reviews the last 8 days of usage and e-mails a warning if something looks wrong. Advice only, about a cent a day."
  type        = bool
  default     = false
}

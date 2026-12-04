# Only the settings most users need. Every other knob of the module keeps its
# default; see ../tofu/variables.tf to expose more.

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

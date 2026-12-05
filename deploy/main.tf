terraform {
  required_version = ">= 1.10"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }

  # State is local by default. To share it, store it in a GCS bucket you
  # create beforehand (not managed here):
  #
  # backend "gcs" {
  #   bucket = "my-tofu-state-bucket"
  #   prefix = "defuse"
  # }
}

provider "google" {
  project = var.project_id
  region  = var.region

  # The Budgets API (and a few others) reject user credentials without a
  # quota project: bill API quota to the protected project itself.
  user_project_override = true
  billing_project       = var.project_id
}

module "defuse" {
  source = "../"

  project_id         = var.project_id
  region             = var.region
  monthly_budget     = var.monthly_budget
  action             = var.action
  alert_emails       = var.alert_emails
  billing_account    = var.billing_account
  anti_burst_enabled = var.anti_burst_enabled

  anti_burst_monthly_percent = var.anti_burst_monthly_percent
  anti_burst_rolling_limit   = var.anti_burst_rolling_limit
  anti_burst_rolling_hours   = var.anti_burst_rolling_hours

  api_calls_limit        = var.api_calls_limit
  api_calls_window_hours = var.api_calls_window_hours
  api_calls_action       = var.api_calls_action

  unpriced_action = var.unpriced_action

  ai_review_enabled = var.ai_review_enabled

  notification_channels = var.notification_channels

  update_check_enabled = var.update_check_enabled
}

output "kill_switch_function_name" {
  description = "Name of the kill switch function."
  value       = google_cloudfunctions2_function.kill_switch.name
}

output "kill_switch_function_uri" {
  description = "URI of the kill switch function (internal ingress only)."
  value       = google_cloudfunctions2_function.kill_switch.service_config[0].uri
}

output "anti_burst_function_name" {
  description = "Name of the anti-burst function, or null when disabled."
  value       = one(google_cloudfunctions2_function.anti_burst[*].name)
}

output "anti_burst_function_uri" {
  description = "URI of the anti-burst function, or null when disabled."
  value       = one(google_cloudfunctions2_function.anti_burst[*].service_config[0].uri)
}

output "service_account_email" {
  description = "E-mail of the runtime service account used by the functions, the trigger and the scheduler."
  value       = google_service_account.runtime.email
}

output "build_service_account_email" {
  description = "E-mail of the service account that builds the functions."
  value       = google_service_account.build.email
}

output "budget_id" {
  description = "Resource name of the budget (billingAccounts/ID/budgets/ID)."
  value       = google_billing_budget.this.name
}

output "billing_account" {
  description = "Billing account the budget is attached to."
  value       = data.google_billing_account.this.id
}

output "currency_code" {
  description = "Currency of the billing account, used by the budget and the functions."
  value       = data.google_billing_account.this.currency_code
}

output "pubsub_topic_id" {
  description = "ID of the Pub/Sub topic receiving budget notifications."
  value       = google_pubsub_topic.budget.id
}

output "firestore_database" {
  description = "Name of the Firestore database holding NoBBomb state."
  value       = google_firestore_database.state.name
}

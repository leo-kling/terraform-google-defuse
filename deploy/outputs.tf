output "kill_switch_function_name" {
  description = "Name of the kill switch function."
  value       = module.nobbomb.kill_switch_function_name
}

output "anti_burst_function_uri" {
  description = "URI of the anti-burst function, or null when disabled."
  value       = module.nobbomb.anti_burst_function_uri
}

output "service_account_email" {
  description = "Runtime service account of NoBBomb."
  value       = module.nobbomb.service_account_email
}

output "budget_id" {
  description = "Resource name of the budget."
  value       = module.nobbomb.budget_id
}

output "currency_code" {
  description = "Currency of monthly_budget (the billing account currency)."
  value       = module.nobbomb.currency_code
}

output "pubsub_topic_id" {
  description = "Topic receiving budget notifications."
  value       = module.nobbomb.pubsub_topic_id
}

output "firestore_database" {
  description = "Firestore database holding NoBBomb state."
  value       = module.nobbomb.firestore_database
}

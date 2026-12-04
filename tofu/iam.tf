# Every grant below is the minimum the code needs. Defuse can unlink billing
# or delete the project, so its identity must not be able to do anything else.

# --- Runtime identity -------------------------------------------------------

# Used by both functions, the Eventarc trigger and the scheduler job.
resource "google_service_account" "runtime" {
  project      = var.project_id
  account_id   = "defuse"
  display_name = "Defuse runtime"
  description  = "Runs the Defuse functions; can unlink billing from (or delete) ${var.project_id}."

  depends_on = [google_project_service.this]
}

# Read usage metrics to estimate month-to-date cost (anti-burst).
resource "google_project_iam_member" "runtime_monitoring_viewer" {
  project = var.project_id
  role    = "roles/monitoring.viewer"
  member  = google_service_account.runtime.member
}

# Eventarc refuses to create the budget trigger ("Caller does not have
# required permission to use project") unless the trigger's identity has
# serviceusage.services.use.
resource "google_project_iam_member" "runtime_service_usage_consumer" {
  project = var.project_id
  role    = "roles/serviceusage.serviceUsageConsumer"
  member  = google_service_account.runtime.member
}

# Unlink the project's billing account (DISABLE_BILLING, and SHUTDOWN which
# unlinks first). Granted on the project, not the billing account, so it
# cannot touch other projects.
resource "google_project_iam_member" "runtime_billing_project_manager" {
  count = var.action == "NONE" ? 0 : 1

  project = var.project_id
  role    = "roles/billing.projectManager"
  member  = google_service_account.runtime.member
}

# Read the project and its billing status (resourcemanager.projects.get), to
# skip actions that are already done instead of repeating them and alerting.
resource "google_project_iam_member" "runtime_browser" {
  count = var.action == "NONE" ? 0 : 1

  project = var.project_id
  role    = "roles/browser"
  member  = google_service_account.runtime.member
}

# Delete the project. Only granted when the user explicitly chose SHUTDOWN.
resource "google_project_iam_member" "runtime_project_deleter" {
  count = var.action == "SHUTDOWN" ? 1 : 0

  project = var.project_id
  role    = "roles/resourcemanager.projectDeleter"
  member  = google_service_account.runtime.member
}

# Read/write Defuse state, restricted to the dedicated database so the
# project's other Firestore data stays out of reach.
resource "google_project_iam_member" "runtime_datastore_user" {
  project = var.project_id
  role    = "roles/datastore.user"
  member  = google_service_account.runtime.member

  condition {
    title       = "defuse-database-only"
    description = "Only the ${var.firestore_database} Firestore database."
    # Exact match plus a trailing "/" so a database named e.g. "defuse2" is
    # not covered by a plain prefix match.
    expression = join(" || ", [
      "resource.name == \"projects/${var.project_id}/databases/${var.firestore_database}\"",
      "resource.name.startsWith(\"projects/${var.project_id}/databases/${var.firestore_database}/\")",
    ])
  }
}

# Invocation rights are granted per Cloud Run service (in functions.tf), never
# project-wide, so the SA cannot call unrelated services.

# --- Build identity ---------------------------------------------------------

# New projects' default compute SA no longer has build rights, so the
# functions are built with a dedicated, minimal SA.
resource "google_service_account" "build" {
  project      = var.project_id
  account_id   = "defuse-build"
  display_name = "Defuse build"
  description  = "Builds the Defuse function images with Cloud Build."

  depends_on = [google_project_service.this]
}

# Write build logs.
resource "google_project_iam_member" "build_log_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = google_service_account.build.member
}

# Push the built image to the gcf-artifacts repository.
resource "google_project_iam_member" "build_artifact_writer" {
  project = var.project_id
  role    = "roles/artifactregistry.writer"
  member  = google_service_account.build.member
}

# Call Gemini on Vertex AI for the optional daily review.
resource "google_project_iam_member" "runtime_ai_user" {
  count = local.ai_review ? 1 : 0

  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = google_service_account.runtime.member
}

# Read the source archive. Project-level because Cloud Functions copies the
# source to its own staging bucket, whose name is not known in advance.
resource "google_project_iam_member" "build_object_viewer" {
  project = var.project_id
  role    = "roles/storage.objectViewer"
  member  = google_service_account.build.member
}

# --- Propagation delay ------------------------------------------------------

# On a brand-new project, Eventarc refuses to create the budget trigger for
# several minutes after its API is enabled ("Caller does not have required
# permission to use project", even for an Owner). Measured: still fails
# after 5 minutes, works after 7 to 8; Google documents "up to seven
# minutes". Runs alongside iam_propagation, and only on the first deploy.
resource "time_sleep" "eventarc_propagation" {
  create_duration = "8m"

  depends_on = [google_project_service.this]
}

# On a fresh project the Eventarc/Cloud Build service agents and the IAM
# grants above often take one to two minutes to become effective. Creating the functions
# immediately fails the first deploy with permission errors.
resource "time_sleep" "iam_propagation" {
  create_duration = "120s"

  depends_on = [
    google_project_service.this,
    google_project_iam_member.runtime_monitoring_viewer,
    google_project_iam_member.runtime_service_usage_consumer,
    google_project_iam_member.runtime_billing_project_manager,
    google_project_iam_member.runtime_browser,
    google_project_iam_member.runtime_project_deleter,
    google_project_iam_member.runtime_ai_user,
    google_project_iam_member.runtime_datastore_user,
    google_project_iam_member.build_log_writer,
    google_project_iam_member.build_artifact_writer,
    google_project_iam_member.build_object_viewer,
  ]
}

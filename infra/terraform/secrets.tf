# The bot's .env, stored as one Secret Manager secret that the VM reads itself.
#
# Terraform only creates the empty container. Never add the value here with
# google_secret_manager_secret_version: secret_data would end up in plaintext in
# the state. Upload versions with gcloud instead (see README.md, "Bot secrets").
resource "google_secret_manager_secret" "bot_env" {
  project   = var.project_id
  secret_id = "python-tg-bot-env"

  replication {
    auto {}
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.secretmanager]
}

# Only the VM's identity may read it, and only this one secret.
resource "google_secret_manager_secret_iam_member" "vm_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.bot_env.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.vm.email}"
}

# Fetched source files land here before the warehouse loads them. Soft delete stays off because
# soft-deleted bytes bill.
resource "google_storage_bucket" "landing" {
  name                        = "${var.project}-landing"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  soft_delete_policy {
    retention_duration_seconds = 0
  }
}

# The only grant on this bucket: object rights, never bucket or IAM admin.
resource "google_storage_bucket_iam_member" "agent_lands_objects" {
  bucket = google_storage_bucket.landing.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

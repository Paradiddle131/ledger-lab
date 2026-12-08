# Eval run folders, one object per run. Standard storage here is free; soft delete stays off
# because soft-deleted bytes bill.
resource "google_storage_bucket" "eval_runs" {
  name                        = "${var.project}-eval-runs"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  soft_delete_policy {
    retention_duration_seconds = 0
  }
}

# The only grant on this bucket: object rights, never bucket or IAM admin.
resource "google_storage_bucket_iam_member" "agent_keeps_eval_runs" {
  bucket = google_storage_bucket.eval_runs.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

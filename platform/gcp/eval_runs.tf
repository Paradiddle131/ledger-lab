# Where eval run folders are kept, so a run outlives the session that made it: one object per run,
# `<run id>.tar.gz` (agent/evals/keep.py). Settings as the landing bucket's, for the same reasons:
# standard storage in a free-tier region is inside the always-free allowance, and soft delete is
# off because soft-deleted bytes bill as storage.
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

# The only grant this configuration adds on the bucket: object rights for the agent, which writes
# and reads run folders and can change neither the bucket nor who may use it. Cloud Storage's
# default bindings still give the project's viewers, editors and owners their legacy bucket roles.
resource "google_storage_bucket_iam_member" "agent_keeps_eval_runs" {
  bucket = google_storage_bucket.eval_runs.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

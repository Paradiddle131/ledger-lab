# Audit log heads, one object per eval run (`agent/anchor.py`). The agent's two grants hold no
# delete, so it can neither overwrite nor remove a head. Retention stays unlocked: a lock can never
# be undone, and in a lab it would only stop the owner changing the policy.
resource "google_storage_bucket" "audit_heads" {
  name                        = "${var.project}-audit-heads"
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  soft_delete_policy {
    retention_duration_seconds = 0
  }

  retention_policy {
    retention_period = 31536000
    is_locked        = false
  }
}

resource "google_storage_bucket_iam_member" "agent_anchors_heads" {
  bucket = google_storage_bucket.audit_heads.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

resource "google_storage_bucket_iam_member" "agent_reads_heads" {
  bucket = google_storage_bucket.audit_heads.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

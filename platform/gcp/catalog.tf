# The Knowledge Catalog context set `semantics/catalog.py` pushes the OKF bundle to with kcmd.
# Catalog metadata bills only past 1 MiB a month.
resource "google_project_service" "catalog" {
  project            = var.project
  service            = "dataplex.googleapis.com"
  disable_on_destroy = false
}

# The owner creates the context set (an entry group of type `context-set`, which the provider
# cannot declare). Content Editor writes its entries and links; it holds no IAM write and cannot
# delete the group.
resource "google_dataplex_entry_group_iam_member" "agent_edits_catalog" {
  project        = var.project
  location       = var.region
  entry_group_id = "ledger-lab-okf"
  role           = "roles/dataplex.contentEditor"
  member         = "serviceAccount:${data.google_service_account.agent.email}"
  depends_on     = [google_project_service.catalog]
}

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

# kcmd waits on each push's operation, which lives on the project, not the group.
resource "google_project_iam_custom_role" "catalog_operation_reader" {
  role_id     = "labCatalogOperationReader"
  title       = "Reads catalog operations"
  description = "Reads any Dataplex operation in the project by name, so a push can wait on its own."
  permissions = ["dataplex.operations.get"]
}

resource "google_project_iam_member" "agent_reads_catalog_operations" {
  project = var.project
  role    = google_project_iam_custom_role.catalog_operation_reader.name
  member  = "serviceAccount:${data.google_service_account.agent.email}"
}

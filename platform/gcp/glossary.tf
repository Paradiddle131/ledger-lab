# The business glossary `semantics/catalog.py` publishes the metric context to. Catalog metadata
# bills only past 1 MiB a month.
resource "google_project_service" "catalog" {
  project            = var.project
  service            = "dataplex.googleapis.com"
  disable_on_destroy = false
}

resource "google_dataplex_glossary" "metrics" {
  project      = var.project
  location     = var.region
  glossary_id  = "ledger-lab-metrics"
  display_name = "ledger-lab metrics"
  depends_on   = [google_project_service.catalog]
}

# Only what `semantics/catalog.py` calls: list, create and update terms. No delete, no IAM.
resource "google_project_iam_custom_role" "glossary_publisher" {
  role_id = "labGlossaryPublisher"
  title   = "Publishes the lab's metric glossary"
  permissions = [
    "dataplex.glossaryTerms.create",
    "dataplex.glossaryTerms.list",
    "dataplex.glossaryTerms.update",
  ]
}

resource "google_dataplex_glossary_iam_member" "agent_publishes_glossary" {
  project     = var.project
  location    = google_dataplex_glossary.metrics.location
  glossary_id = google_dataplex_glossary.metrics.glossary_id
  role        = google_project_iam_custom_role.glossary_publisher.name
  member      = "serviceAccount:${data.google_service_account.agent.email}"
}

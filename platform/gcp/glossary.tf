# The business glossary `semantics/catalog.py` publishes the metric context to. Catalog metadata
# bills only past 1 MiB a month; the context is a few tens of KiB.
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

# Create, read and update inside the one glossary: no delete, no IAM.
resource "google_project_iam_custom_role" "glossary_publisher" {
  role_id = "labGlossaryPublisher"
  title   = "Publishes the lab's metric glossary"
  permissions = [
    "dataplex.glossaries.get",
    "dataplex.glossaryCategories.create",
    "dataplex.glossaryCategories.get",
    "dataplex.glossaryCategories.list",
    "dataplex.glossaryCategories.update",
    "dataplex.glossaryTerms.create",
    "dataplex.glossaryTerms.get",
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

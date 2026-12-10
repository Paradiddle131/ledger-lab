
locals {
  columns = { for t in yamldecode(file("${path.module}/../../access/columns.yaml")).tags : t.id => t }

  clear_readers = {
    for r in flatten([for t in local.columns : [for p in t.clear : { tag = t.id, persona = p }]]) :
    "${r.tag} ${r.persona}" => r
  }
}

resource "google_data_catalog_taxonomy" "sensitive" {
  region                 = var.region
  display_name           = "ledger-lab sensitive columns"
  description            = "Policy tags for the columns that hold bank details or stand for a person."
  activated_policy_types = ["FINE_GRAINED_ACCESS_CONTROL"]

  # Destroying a taxonomy leaves its columns unprotected: the owner removes it by hand.
  lifecycle {
    prevent_destroy = true
  }
}

resource "google_data_catalog_policy_tag" "sensitive" {
  for_each     = local.columns
  taxonomy     = google_data_catalog_taxonomy.sensitive.id
  display_name = each.key
  description  = each.value.marks

  # Renaming a tag is a delete and a create, so it stops here for the owner.
  lifecycle {
    prevent_destroy = true
  }
}

resource "google_data_catalog_policy_tag_iam_member" "persona_reads_in_clear" {
  for_each   = local.clear_readers
  policy_tag = google_data_catalog_policy_tag.sensitive[each.value.tag].name
  role       = "roles/datacatalog.categoryFineGrainedReader"
  member     = "serviceAccount:${google_service_account.persona[each.value.persona].email}"
}

# The agent copies tagged columns between layers; masked, it would store the mask.
resource "google_data_catalog_policy_tag_iam_member" "agent_reads_in_clear" {
  for_each   = google_data_catalog_policy_tag.sensitive
  policy_tag = each.value.name
  role       = "roles/datacatalog.categoryFineGrainedReader"
  member     = "serviceAccount:${data.google_service_account.agent.email}"
}

resource "google_data_catalog_taxonomy_iam_member" "agent_reads_taxonomy" {
  taxonomy = google_data_catalog_taxonomy.sensitive.name
  role     = "roles/datacatalog.viewer"
  member   = "serviceAccount:${data.google_service_account.agent.email}"
}

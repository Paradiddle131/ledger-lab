
locals {
  columns = { for t in yamldecode(file("${path.module}/../../access/columns.yaml")).tags : t.id => t }

  masking_expressions = {
    nullify     = "ALWAYS_NULL"
    hash        = "SHA256"
    "last-four" = "LAST_FOUR_CHARACTERS"
  }

  clear_readers = {
    for r in flatten([for t in local.columns : [for p in t.clear : { tag = t.id, persona = p }]]) :
    "${r.tag} ${r.persona}" => r
  }
  masked_readers = {
    for r in flatten([for t in local.columns : [for p in t.masked : { tag = t.id, persona = p }]]) :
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

resource "google_bigquery_datapolicy_data_policy" "masking" {
  for_each         = local.columns
  location         = var.region
  data_policy_id   = replace(each.key, "-", "_")
  policy_tag       = google_data_catalog_policy_tag.sensitive[each.key].name
  data_policy_type = "DATA_MASKING_POLICY"

  data_masking_policy {
    predefined_expression = local.masking_expressions[each.value.masking]
  }
}

resource "google_data_catalog_policy_tag_iam_member" "persona_reads_in_clear" {
  for_each   = local.clear_readers
  policy_tag = google_data_catalog_policy_tag.sensitive[each.value.tag].name
  role       = "roles/datacatalog.categoryFineGrainedReader"
  member     = "serviceAccount:${google_service_account.persona[each.value.persona].email}"
}

resource "google_bigquery_datapolicy_data_policy_iam_member" "persona_reads_masked" {
  for_each       = local.masked_readers
  location       = var.region
  data_policy_id = google_bigquery_datapolicy_data_policy.masking[each.value.tag].data_policy_id
  role           = "roles/bigquerydatapolicy.maskedReader"
  member         = "serviceAccount:${google_service_account.persona[each.value.persona].email}"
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

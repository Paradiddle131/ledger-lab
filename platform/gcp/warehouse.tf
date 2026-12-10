# The warehouse datasets and access rules, in the free-tier region. Tables and queries bill beyond
# their free allowances (quota.tf caps the query bytes per day).

locals {
  access     = yamldecode(file("${path.module}/../../access/personas.yaml"))
  aggregates = yamldecode(file("${path.module}/../../access/aggregates.yaml"))
  purposes   = yamldecode(file("${path.module}/../../access/purposes.yaml"))

  aggregate_datasets = {
    for p in keys(local.aggregates.products) : "${replace(p, "-", "_")}_aggregates" => p
  }

  purpose_datasets = { for u in local.purposes.purposes : replace(u.id, "-", "_") => u }

  datasets = merge(
    {
      landed       = "The landed files as loaded from the landing bucket, as the publishers' text."
      intermediate = "The model layers between the landed files and the data products."
    },
    { for p in local.access.data_products : replace(p.id, "-", "_") => p.holds },
    { for d, p in local.aggregate_datasets : d => "Aggregate views of ${p}: only groups of at least ${local.aggregates.minimum_group} payees." },
    { for d, u in local.purpose_datasets : d => "Views of the ${u.id} purpose's columns, under their sources' row and column rules." },
  )
  # Views are written by the owner, not the agent (they read their source as themselves).
  view_datasets = setunion(keys(local.aggregate_datasets), keys(local.purpose_datasets))
  built         = { for d, _ in local.datasets : d => d if !contains(local.view_datasets, d) }

  # The provider compares access lists in their basic form, so grants name READER or WRITER.
  basic_roles = {
    "roles/bigquery.dataViewer" = "READER"
    "roles/bigquery.dataEditor" = "WRITER"
  }

  dataset_roles = {
    read = "roles/bigquery.dataViewer"
    edit = "roles/bigquery.dataEditor"
  }
  purpose_products = toset([
    for p in local.access.data_products : p.id if length(try(p.tables, [])) > 0
  ])
  dataset_grants = {
    for g in distinct([
      for g in local.access.grants : {
        persona = g.persona
        dataset = replace(g.product, "-", "_")
        role    = local.dataset_roles[g.access]
      } if contains(keys(local.dataset_roles), g.access) && !contains(local.purpose_products, g.product)
    ]) : "${g.persona} ${g.dataset} ${g.role}" => g
  }
  purpose_grants = {
    for g in distinct(flatten([
      for d, u in local.purpose_datasets : [for p in u.personas : { persona = p, dataset = d }]
    ])) : "${g.persona} ${g.dataset}" => g
  }
  aggregate_grants = {
    for g in distinct([
      for g in local.access.grants : {
        persona = g.persona
        dataset = "${replace(g.product, "-", "_")}_aggregates"
      } if g.access == "aggregate" && contains(keys(local.aggregates.products), g.product)
    ]) : "${g.persona} ${g.dataset}" => g
  }
  warehouse_readers = toset(concat(
    [for g in local.dataset_grants : g.persona],
    [for g in local.aggregate_grants : g.persona],
    [for g in local.purpose_grants : g.persona],
  ))
  aggregate_sources = {
    for d, p in local.aggregate_datasets : d => (
      contains(local.governed, replace(p, "-", "_")) ? "intermediate" : replace(p, "-", "_")
    )
  }
  table_datasets = merge([
    for p in local.access.data_products : { for t in try(p.tables, []) : t => replace(p.id, "-", "_") }
  ]...)
  # Never `intermediate`: row policies on a governed copy must act on the querying persona.
  purpose_sources = {
    for s in distinct(flatten([
      for d, u in local.purpose_datasets : [
        for t in keys(u.tables) : { views = d, source = local.table_datasets[t] }
      ]
    ])) : "${s.views} ${s.source}" => s
  }
  governed = toset([
    for p in local.access.data_products : replace(p.id, "-", "_")
    if p.scope == "entity" && length(try(p.tables, [])) > 0
  ])
}

resource "google_bigquery_dataset" "warehouse" {
  for_each    = local.datasets
  dataset_id  = each.key
  location    = var.region
  description = each.value
}

# Builds the models in a dataset; not its IAM, which the data owner role could hand to allUsers.
resource "google_project_iam_custom_role" "warehouse_builder" {
  role_id     = "labWarehouseBuilder"
  title       = "Builds the warehouse models"
  description = "Granted per dataset: builds tables, their row access policies and policy tags."
  permissions = [
    "bigquery.datasets.get",
    "bigquery.rowAccessPolicies.create",
    "bigquery.rowAccessPolicies.delete",
    "bigquery.rowAccessPolicies.get",
    "bigquery.rowAccessPolicies.getIamPolicy",
    "bigquery.rowAccessPolicies.list",
    "bigquery.rowAccessPolicies.setIamPolicy",
    "bigquery.rowAccessPolicies.update",
    "bigquery.tables.create",
    "bigquery.tables.createSnapshot",
    "bigquery.tables.delete",
    "bigquery.tables.export",
    "bigquery.tables.get",
    "bigquery.tables.getData",
    "bigquery.tables.getIamPolicy",
    "bigquery.tables.list",
    "bigquery.tables.restoreSnapshot",
    "bigquery.tables.setCategory",
    "bigquery.tables.update",
    "bigquery.tables.updateData",
  ]
}

# Dataset grants are access-list entries (`google_bigquery_dataset_access`), never dataset IAM
# members: an IAM member rewrites the whole list and drops view authorizations.

resource "google_bigquery_dataset_access" "agent_builds_warehouse" {
  for_each      = local.built
  dataset_id    = google_bigquery_dataset.warehouse[each.key].dataset_id
  role          = google_project_iam_custom_role.warehouse_builder.name
  user_by_email = data.google_service_account.agent.email
}

# The metric-versions gate refuses a function anywhere else (semantics/versions.py).
resource "google_project_iam_custom_role" "function_builder" {
  role_id     = "labFunctionBuilder"
  title       = "Builds the warehouse functions"
  description = "Granted on the intermediate dataset only: builds the models' functions."
  permissions = [
    "bigquery.routines.create",
    "bigquery.routines.delete",
    "bigquery.routines.get",
    "bigquery.routines.list",
    "bigquery.routines.update",
  ]
}

resource "google_bigquery_dataset_access" "agent_builds_functions" {
  dataset_id    = google_bigquery_dataset.warehouse["intermediate"].dataset_id
  role          = google_project_iam_custom_role.function_builder.name
  user_by_email = data.google_service_account.agent.email
}

resource "google_bigquery_dataset_access" "persona_reads_product" {
  for_each      = local.dataset_grants
  dataset_id    = google_bigquery_dataset.warehouse[each.value.dataset].dataset_id
  role          = local.basic_roles[each.value.role]
  user_by_email = google_service_account.persona[each.value.persona].email
}

resource "google_bigquery_dataset_access" "persona_reads_aggregates" {
  for_each      = local.aggregate_grants
  dataset_id    = google_bigquery_dataset.warehouse[each.value.dataset].dataset_id
  role          = local.basic_roles["roles/bigquery.dataViewer"]
  user_by_email = google_service_account.persona[each.value.persona].email
}

resource "google_bigquery_dataset_access" "aggregates_read_source" {
  for_each   = local.aggregate_sources
  dataset_id = google_bigquery_dataset.warehouse[each.value].dataset_id
  dataset {
    dataset {
      project_id = var.project
      dataset_id = google_bigquery_dataset.warehouse[each.key].dataset_id
    }
    target_types = ["VIEWS"]
  }
}

resource "google_bigquery_dataset_access" "persona_reads_purposes" {
  for_each      = local.purpose_grants
  dataset_id    = google_bigquery_dataset.warehouse[each.value.dataset].dataset_id
  role          = local.basic_roles["roles/bigquery.dataViewer"]
  user_by_email = google_service_account.persona[each.value.persona].email
}

resource "google_bigquery_dataset_access" "purposes_read_sources" {
  for_each   = local.purpose_sources
  dataset_id = google_bigquery_dataset.warehouse[each.value.source].dataset_id
  dataset {
    dataset {
      project_id = var.project
      dataset_id = google_bigquery_dataset.warehouse[each.value.views].dataset_id
    }
    target_types = ["VIEWS"]
  }
}

# Job creation is project-level; the predefined job user role also opens Gemini and Dataform.
resource "google_project_iam_custom_role" "query_runner" {
  role_id     = "labQueryRunner"
  title       = "Runs BigQuery queries"
  description = "Creates BigQuery jobs in the lab project; what a job reads is granted per dataset."
  permissions = ["bigquery.config.get", "bigquery.jobs.create"]
}

resource "google_project_iam_member" "persona_runs_queries" {
  for_each = local.warehouse_readers
  project  = var.project
  role     = google_project_iam_custom_role.query_runner.name
  member   = "serviceAccount:${google_service_account.persona[each.key].email}"
}

resource "google_project_iam_custom_role" "row_publisher" {
  role_id     = "labRowPublisher"
  title       = "Publishes the governed copies"
  description = "Granted per governed dataset: replaces a table's rows, nothing else."
  permissions = ["bigquery.tables.get", "bigquery.tables.getData", "bigquery.tables.updateData"]
}

resource "google_bigquery_dataset_access" "publisher_writes_governed_copies" {
  for_each      = local.governed
  dataset_id    = google_bigquery_dataset.warehouse[each.key].dataset_id
  role          = google_project_iam_custom_role.row_publisher.name
  user_by_email = google_service_account.publisher.email
}

resource "google_bigquery_dataset_access" "publisher_reads_marts" {
  dataset_id    = google_bigquery_dataset.warehouse["intermediate"].dataset_id
  role          = local.basic_roles["roles/bigquery.dataViewer"]
  user_by_email = google_service_account.publisher.email
}

resource "google_project_iam_member" "publisher_runs_queries" {
  project = var.project
  role    = google_project_iam_custom_role.query_runner.name
  member  = "serviceAccount:${google_service_account.publisher.email}"
}

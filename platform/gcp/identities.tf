
locals {
  personas = { for p in yamldecode(file("${path.module}/../../access/personas.yaml")).personas : p.id => p.name }
}

data "google_service_account" "agent" {
  account_id = var.agent_account_id
}

resource "google_service_account" "persona" {
  for_each     = local.personas
  account_id   = each.key
  display_name = each.value
}

# Token creation on each account alone, never on the project: the agent acts as nobody else.
resource "google_service_account_iam_member" "agent_mints_persona_tokens" {
  for_each           = google_service_account.persona
  service_account_id = each.value.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

resource "google_service_account" "publisher" {
  account_id   = "publisher"
  display_name = "Publishes the governed copies"
}

resource "google_service_account_iam_member" "agent_mints_publisher_token" {
  service_account_id = google_service_account.publisher.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

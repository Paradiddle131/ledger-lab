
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

# The token creator role also signs blobs and JWTs and mints ID tokens; minting is all it needs.
resource "google_project_iam_custom_role" "token_minter" {
  role_id     = "labTokenMinter"
  title       = "Mints access tokens"
  description = "Granted per service account: mints its access tokens, nothing else."
  permissions = ["iam.serviceAccounts.getAccessToken"]
}

# Token creation on each account alone, never on the project: the agent acts as nobody else.
resource "google_service_account_iam_member" "agent_mints_persona_tokens" {
  for_each           = google_service_account.persona
  service_account_id = each.value.name
  role               = google_project_iam_custom_role.token_minter.name
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

resource "google_service_account" "publisher" {
  account_id   = "publisher"
  display_name = "Publishes the governed copies"
}

resource "google_service_account_iam_member" "agent_mints_publisher_token" {
  service_account_id = google_service_account.publisher.name
  role               = google_project_iam_custom_role.token_minter.name
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

# The measured passes' account: it holds no data role and reaches data only as a persona.
resource "google_service_account" "runner" {
  account_id   = "lab-runner"
  display_name = "Runs measured passes as the personas"
}

resource "google_project_iam_custom_role" "delegator" {
  role_id     = "labDelegator"
  title       = "Delegates through an account"
  description = "Granted per service account: names it as a delegate in a token request, nothing else."
  permissions = ["iam.serviceAccounts.implicitDelegation"]
}

resource "google_service_account_iam_member" "agent_delegates_through_runner" {
  service_account_id = google_service_account.runner.name
  role               = google_project_iam_custom_role.delegator.name
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

resource "google_service_account_iam_member" "runner_mints_persona_tokens" {
  for_each           = google_service_account.persona
  service_account_id = each.value.name
  role               = google_project_iam_custom_role.token_minter.name
  member             = "serviceAccount:${google_service_account.runner.email}"
}

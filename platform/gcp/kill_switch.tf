# The kill switch: past the kill threshold, the workflow unlinks billing, which stops every paid
# resource and may delete some. Eventarc and Workflows stay inside their free tiers.

resource "google_service_account" "kill_switch" {
  account_id   = "lab-kill-switch"
  display_name = "Unlinks billing when the lab's spend passes the kill threshold"
}

resource "google_project_iam_member" "kill_switch_billing" {
  project = var.project
  role    = "roles/billing.projectManager"
  member  = "serviceAccount:${google_service_account.kill_switch.email}"
}

resource "google_project_iam_member" "kill_switch_receives_events" {
  project = var.project
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.kill_switch.email}"
}

resource "google_project_iam_member" "kill_switch_invokes_workflows" {
  project = var.project
  role    = "roles/workflows.invoker"
  member  = "serviceAccount:${google_service_account.kill_switch.email}"
}

resource "google_workflows_workflow" "kill_switch" {
  name            = "lab-kill-switch"
  region          = var.region
  service_account = google_service_account.kill_switch.id
  source_contents = file("${path.module}/kill_switch.workflow.yaml")
  user_env_vars = {
    KILL_THRESHOLD = tostring(var.kill_threshold)
  }
}

resource "google_eventarc_trigger" "budget_to_kill_switch" {
  name            = "lab-budget-to-kill-switch"
  location        = var.region
  service_account = google_service_account.kill_switch.email

  matching_criteria {
    attribute = "type"
    value     = "google.cloud.pubsub.topic.v1.messagePublished"
  }

  transport {
    pubsub {
      topic = google_pubsub_topic.budget.id
    }
  }

  destination {
    workflow = google_workflows_workflow.kill_switch.id
  }
}

# The cost check (`make cost-check`) reads this account alone.
resource "google_project_iam_custom_role" "account_reader" {
  role_id     = "labAccountReader"
  title       = "Reads one service account"
  description = "Granted on one service account: reads it, never acts as it."
  permissions = ["iam.serviceAccounts.get"]
}

resource "google_service_account_iam_member" "agent_reads_kill_switch_account" {
  service_account_id = google_service_account.kill_switch.name
  role               = google_project_iam_custom_role.account_reader.name
  member             = "serviceAccount:${data.google_service_account.agent.email}"
}

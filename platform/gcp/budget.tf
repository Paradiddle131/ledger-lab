data "google_project" "lab" {
  project_id = var.project
}

# Pub/Sub stays inside its free tier.
resource "google_pubsub_topic" "budget" {
  name = "lab-budget-notifications"
}

# The Budgets API takes the billing currency only; the fences assume a unit worth about a dollar.
locals {
  dollar_like_currencies = ["USD", "EUR", "GBP", "CHF"]
}

data "google_billing_account" "lab" {
  provider        = google.billing
  billing_account = var.billing_account
}

resource "google_billing_budget" "lab" {
  provider        = google.billing
  billing_account = var.billing_account

  lifecycle {
    precondition {
      condition     = contains(local.dollar_like_currencies, data.google_billing_account.lab.currency_code)
      error_message = "The billing account bills in ${data.google_billing_account.lab.currency_code}: the budget and the kill threshold assume a unit worth about a dollar."
    }
  }

  display_name = "ledger-lab spend fence"

  budget_filter {
    projects               = ["projects/${data.google_project.lab.number}"]
    credit_types_treatment = "INCLUDE_ALL_CREDITS"
  }

  amount {
    specified_amount {
      currency_code = data.google_billing_account.lab.currency_code
      units         = "1"
    }
  }

  threshold_rules {
    threshold_percent = 0.01
  }
  threshold_rules {
    threshold_percent = 0.03
  }
  threshold_rules {
    threshold_percent = 0.05
  }
  threshold_rules {
    threshold_percent = 1.0
  }

  all_updates_rule {
    pubsub_topic   = google_pubsub_topic.budget.id
    schema_version = "1.0"
  }
}

# The cost check (`make cost-check`) reads this topic alone.
resource "google_project_iam_custom_role" "topic_reader" {
  role_id     = "labTopicReader"
  title       = "Reads one Pub/Sub topic"
  description = "Granted on one topic: reads its configuration, nothing else."
  permissions = ["pubsub.topics.get"]
}

resource "google_pubsub_topic_iam_member" "agent_reads_budget_topic" {
  topic  = google_pubsub_topic.budget.name
  role   = google_project_iam_custom_role.topic_reader.name
  member = "serviceAccount:${data.google_service_account.agent.email}"
}

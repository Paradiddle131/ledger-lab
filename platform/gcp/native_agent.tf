# The native data agent (agent/native.py): free through 2026-12-31, its queries bill as BigQuery.
# The owner applies this, with the month's cost read before and after.

resource "google_project_service" "native_agent" {
  for_each           = toset(["geminidataanalytics.googleapis.com", "cloudaicompanion.googleapis.com"])
  project            = var.project
  service            = each.value
  disable_on_destroy = false
}

locals {
  native_askers = toset(concat(
    [for g in local.purpose_grants : g.persona],
    [for g in local.aggregate_grants : g.persona],
  ))
}

# Custom on purpose: the predefined chat role also holds a permission billed per token.
resource "google_project_iam_custom_role" "native_chat" {
  role_id     = "labNativeChat"
  title       = "Asks the native data agent"
  description = "Stateless chat with the conversational analytics agent; what it reads is granted per dataset."
  permissions = ["geminidataanalytics.locations.chat"]
}

# IAM stops honouring this binding at the start of 2026-12-31 UTC, a day before billing starts.
resource "google_project_iam_member" "persona_asks_native_agent" {
  for_each = local.native_askers
  project  = var.project
  role     = google_project_iam_custom_role.native_chat.name
  member   = "serviceAccount:${google_service_account.persona[each.key].email}"
  condition {
    title       = "native-agent-free-window"
    description = "The native data agent's free window: no chat after the mode's last free day (UTC)."
    expression  = "request.time < timestamp(\"2026-12-31T00:00:00Z\")"
  }
}

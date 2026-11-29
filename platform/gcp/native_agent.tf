# The native data agent (agent/native.py): Google's Conversational Analytics API, asked as each
# persona that reads the warehouse, on the persona's own token. Its tokens are free through
# 2026-12-31 by the Data Agents pricing page; the mode stops calling in code a day before, and the
# grant itself ends with the window;
# its queries bill as BigQuery queries, each capped by the call. Enabling the two APIs and the
# role is the owner's apply, with the month's cost read before and after.

resource "google_project_service" "native_agent" {
  for_each = toset(["geminidataanalytics.googleapis.com", "cloudaicompanion.googleapis.com"])
  project  = var.project
  service  = each.value
  # Turning the API off is a separate owner decision, not a side effect of a destroy.
  disable_on_destroy = false
}

# The stateless chat permission (`geminidataanalytics.locations.chat`) alone, in a role of its own:
# the predefined stateless chat role also holds the Data Engineering Agent's permission, billed per
# token after the free window and used by nothing here, and the Gemini for Google Cloud user role
# lacks the chat permission. Only the personas that read a table the agent is shown: those with a
# purpose's views or an aggregate view (agent/bigquery.py's `relations`), not one whose grants
# reach only datasets without tables.
locals {
  native_askers = toset(concat(
    [for g in local.purpose_grants : g.persona],
    [for g in local.aggregate_grants : g.persona],
  ))
}

resource "google_project_iam_custom_role" "native_chat" {
  role_id     = "labNativeChat"
  title       = "Asks the native data agent"
  description = "Stateless chat with the conversational analytics agent; what it reads is granted per dataset."
  permissions = ["geminidataanalytics.locations.chat"]
}

# The grant itself ends with the free window, so after it no caller holding a persona's token
# can ask the agent, whatever code it runs: IAM stops honouring the binding at the start of the
# trial's last day, 2026-12-31 in UTC, the day after the mode's own last day (agent/native.py),
# a day before the pricing page's billing starts.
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

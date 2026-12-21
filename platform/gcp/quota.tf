# Caps query bytes at about 102 GiB a day (the value is in MiB), the owner's applied cap: one day
# stays far inside the free 1 TiB a month, a whole month at the cap would not, and the budget
# alert and kill switch bound that.
resource "google_service_usage_consumer_quota_override" "query_bytes_per_day" {
  provider       = google-beta
  project        = var.project
  service        = "bigquery.googleapis.com"
  metric         = urlencode("bigquery.googleapis.com/quota/query/usage")
  limit          = urlencode("/d/project")
  override_value = "104858"
  force          = true
}

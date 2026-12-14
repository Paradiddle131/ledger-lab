# Caps query bytes at 30 GiB a day, inside the free 1 TiB a month (the value is in MiB).
resource "google_service_usage_consumer_quota_override" "query_bytes_per_day" {
  provider       = google-beta
  project        = var.project
  service        = "bigquery.googleapis.com"
  metric         = urlencode("bigquery.googleapis.com/quota/query/usage")
  limit          = urlencode("/d/project")
  override_value = "30720"
  force          = true
}

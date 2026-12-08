# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

output "dashboard_url" {
  description = "Dashboard endpoint (opens directly in browser when iap_enabled = true; use proxy_command when iap_enabled = false)."
  value       = google_cloud_run_v2_service.dashboard.uri
}

output "proxy_command" {
  description = "Local identity-token tunnel for CLI access or when iap_enabled = false."
  value       = "gcloud run services proxy ${google_cloud_run_v2_service.dashboard.name} --region ${var.region} --project ${var.project_id}"
}

output "collector_job" {
  description = "Cloud Run job name, for manual execution."
  value       = google_cloud_run_v2_job.collector.name
}

output "build_command" {
  description = "Build and push a new image, scoped to the dedicated source bucket."
  value = join(" ", [
    "gcloud builds submit",
    "--region=${var.region}",
    "--config=cloudbuild.yaml",
    "--gcs-source-staging-dir=gs://${google_storage_bucket.build_source.name}/source",
    "--service-account=projects/${var.project_id}/serviceAccounts/${google_service_account.build.email}",
    "--project=${var.project_id}",
  ])
}

output "dataset" {
  description = "Fully-qualified dataset."
  value       = "${var.project_id}.${google_bigquery_dataset.quota.dataset_id}"
}

output "service_accounts" {
  description = "The four workload identities, for auditing."
  value = {
    collector = google_service_account.collector.email
    dashboard = google_service_account.dashboard.email
    build     = google_service_account.build.email
    scheduler = google_service_account.scheduler.email
  }
}

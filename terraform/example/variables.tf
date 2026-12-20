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

variable "project_id" {
  type        = string
  description = "Project hosting the deployment."
}

variable "organization_id" {
  type        = string
  description = "Organisation to scan."
}

variable "region" {
  type    = string
  default = "asia-south1"
}

variable "image" {
  type        = string
  description = "Image reference; must exist before the Cloud Run resources are created."
}

variable "dashboard_invokers" {
  type        = list(string)
  description = "Who may open the dashboard, e.g. [\"user:you@example.com\"]."
  default     = []
}

variable "dataset_id" {
  type    = string
  default = "quota_monitoring"
}

variable "collection_schedule" {
  type        = string
  description = "Cron for the daily collection, in schedule_time_zone."
  default     = "30 2 * * *"
}

variable "schedule_time_zone" {
  type    = string
  default = "Asia/Kolkata"
}

variable "enable_alert_creation" {
  type        = bool
  description = "Opt in to 1-click Cloud Monitoring alert policy creation from the dashboard."
  default     = false
}

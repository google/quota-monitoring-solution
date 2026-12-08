# QMS Terraform Module

## Overview

Reusable Terraform module (`terraform/modules/qms`) that provisions the
host-project infrastructure, least-privilege IAM bindings, storage resources,
Cloud Run workloads, and daily Cloud Scheduler trigger for the Quota Monitoring
Solution (QMS) v6.

## Interface

### Terraform & Provider Requirements

-   Terraform CLI `>= 1.5` (`[versions.tf:terraform.required_version]`).
-   Provider `hashicorp/google ~> 8.0`
    (`[versions.tf:terraform.required_providers.google]`).

### Input Variables

Variable                             | Type           | Required | Default              | Source
:----------------------------------- | :------------- | :------- | :------------------- | :-----
`project_id`                         | `string`       | Yes      | —                    | `[variables.tf:var.project_id]`
`organization_id`                    | `string`       | Yes      | —                    | `[variables.tf:var.organization_id]`
`image`                              | `string`       | Yes      | —                    | `[variables.tf:var.image]`
`region`                             | `string`       | No       | `"asia-south1"`      | `[variables.tf:var.region]`
`dataset_id`                         | `string`       | No       | `"quota_monitoring"` | `[variables.tf:var.dataset_id]`
`dashboard_invokers`                 | `list(string)` | No       | `[]`                 | `[variables.tf:var.dashboard_invokers]`
`collection_schedule`                | `string`       | No       | `"30 2 * * *"`       | `[variables.tf:var.collection_schedule]`
`schedule_time_zone`                 | `string`       | No       | `"Etc/UTC"`          | `[variables.tf:var.schedule_time_zone]`
`collector_memory`                   | `string`       | No       | `"1Gi"`              | `[variables.tf:var.collector_memory]`
`collector_timeout`                  | `string`       | No       | `"1800s"`            | `[variables.tf:var.collector_timeout]`
`dashboard_max_instances`            | `number`       | No       | `3`                  | `[variables.tf:var.dashboard_max_instances]`
`build_source_retention_days`        | `number`       | No       | `7`                  | `[variables.tf:var.build_source_retention_days]`
`delete_dataset_contents_on_destroy` | `bool`         | No       | `false`              | `[variables.tf:var.delete_dataset_contents_on_destroy]`
`iap_enabled`                        | `bool`         | No       | `true`               | `[variables.tf:var.iap_enabled]`
`enable_alert_creation`              | `bool`         | No       | `false`              | `[variables.tf:var.enable_alert_creation]`

### Outputs

-   `dashboard_url`: HTTPS URI of `qms-dashboard`
    (`[outputs.tf:output.dashboard_url]`).
-   `proxy_command`: Ready-to-run `gcloud run services proxy` command targeting
    `qms-dashboard` (`[outputs.tf:output.proxy_command]`).
-   `collector_job`: Cloud Run job name `"qms-collector"`
    (`[outputs.tf:output.collector_job]`).
-   `build_command`: Ready-to-run `gcloud builds submit` command scoped to
    `qms-build` and the dedicated source bucket
    (`[outputs.tf:output.build_command]`).
-   `dataset`: Fully-qualified BigQuery dataset identifier
    `"<var.project_id>.<dataset_id>"` (`[outputs.tf:output.dataset]`).
-   `service_accounts`: Object map `{ collector, dashboard, build, scheduler }`
    of the four workload service account emails
    (`[outputs.tf:output.service_accounts]`).

### Provisioned Workload & Storage Interfaces

-   Service accounts `qms-collector`, `qms-dashboard`, `qms-build`, and
    `qms-scheduler` (`[iam.tf:google_service_account.collector]`,
    `[iam.tf:google_service_account.dashboard]`,
    `[iam.tf:google_service_account.build]`,
    `[iam.tf:google_service_account.scheduler]`).
-   Cloud Run v2 Job `qms-collector` executing `python -m collector.cli collect`
    with environment variables `QMS_PROJECT`, `QMS_ORG`, `QMS_DATASET`, and
    `QMS_BQ_LOCATION` (`[run.tf:google_cloud_run_v2_job.collector]`).
-   Cloud Run v2 Service `qms-dashboard` listening on container port `8080` with
    HTTP `/healthz` probes and environment variables `QMS_PROJECT`,
    `QMS_DATASET`, `QMS_BQ_LOCATION`, `QMS_ORG`, `QMS_AUTHZ_MODE`
    (`"enforced"`), `QMS_IAP_AUDIENCE`
    (`"/projects/<project_number>/locations/<var.region>/services/qms-dashboard"`),
    and `QMS_ALERT_CREATION_ENABLED` (`tostring(var.enable_alert_creation)`)
    (`[run.tf:google_cloud_run_v2_service.dashboard]`); `QMS_DASHBOARD_URL` is
    optional and left unset by default unless configured out-of-band.
-   Cloud Scheduler job `qms-daily-collect` posting to the Cloud Run v1 Jobs API
    endpoint
    `https://<var.region>-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/<var.project_id>/jobs/qms-collector:run`
    (`[scheduler.tf:google_cloud_scheduler_job.daily_collect]`).
-   BigQuery dataset `var.dataset_id`
    (`[storage.tf:google_bigquery_dataset.quota]`), GCS bucket
    `<var.project_id>-qms-build-source`
    (`[storage.tf:google_storage_bucket.build_source]`), and Artifact Registry
    Docker repository `qms`
    (`[storage.tf:google_artifact_registry_repository.qms]`).

## Invariants

-   **Dataset ID Validation**: `var.dataset_id` must match `^[A-Za-z0-9_]+$` and
    have `length(var.dataset_id) <= 1024`; length is checked separately because
    RE2 rejects repetition counts above `1000`
    (`[variables.tf:var.dataset_id]`).
-   **No Public Dashboard Access**: `var.dashboard_invokers` validation rejects
    `"allUsers"` and `"allAuthenticatedUsers"`; defaults to `[]` so only project
    administrators can invoke until principals are allow-listed
    (`[variables.tf:var.dashboard_invokers]`).
-   **Single-Region Co-Location**: Artifact Registry, Cloud Run, Cloud
    Scheduler, and BigQuery share `var.region` to avoid cross-region reads;
    BigQuery cannot relocate a dataset after creation
    (`[variables.tf:var.region]`).
-   **Two-Phase Image Precondition & Single-Image Parity**: `var.image` must
    exist in Artifact Registry before creating Cloud Run resources
    (`[variables.tf:var.image]`), and both `qms-collector` and `qms-dashboard`
    consume the exact same `var.image` to prevent ratio/model drift
    (`[run.tf:google_cloud_run_v2_job.collector]`,
    `[run.tf:google_cloud_run_v2_service.dashboard]`).
-   **Non-Destructive API Lifecycle**: `disable_on_destroy = false` and
    `disable_dependent_services = false` prevent teardown from disabling
    project-wide APIs needed by unrelated workloads
    (`[apis.tf:google_project_service.this]`).
-   **Workload Identity Isolation & Additive Least-Privilege IAM**: Four
    separate service accounts (`collector`, `dashboard`, `build`, `scheduler`)
    receive additive `*_iam_member` bindings at the narrowest supported scope
    (`[iam.tf:google_service_account.collector]`):
    -   Collector org-level grants (`roles/monitoring.viewer`,
        `roles/cloudquotas.viewer`, `roles/recommender.serviceLimitViewer`,
        `roles/browser`) are strictly read-only
        (`[iam.tf:google_organization_iam_member.collector]`).
    -   Dashboard org-level grants (`roles/cloudasset.viewer`,
        `roles/iam.securityReviewer`) are strictly read-only for Option B
        per-user row-level authorization via Cloud Asset `analyzeIamPolicy`
        (`[iam.tf:google_organization_iam_member.dashboard_iam_analyzer]`).
    -   Opt-in dashboard alert-creation grants
        (`roles/monitoring.alertPolicyEditor`,
        `roles/monitoring.notificationChannelViewer`) are bound at
        `var.organization_id` ONLY when `var.enable_alert_creation` is `true`
        (`[iam.tf:google_organization_iam_member.dashboard_alert_creator]`,
        default `false` so read-only deployments hold zero org write IAM).
    -   Collector receives dataset-scoped `roles/bigquery.dataEditor` (not
        `dataOwner`) so it cannot delete the dataset
        (`[iam.tf:google_bigquery_dataset_iam_member.collector_writes]`);
        dashboard receives dataset-scoped `roles/bigquery.dataViewer` with no
        write access
        (`[iam.tf:google_bigquery_dataset_iam_member.dashboard_reads]`).
    -   Build SA is restricted to bucket-scoped `roles/storage.objectViewer` on
        `build_source`, repository-scoped `roles/artifactregistry.writer` on
        `qms`, and project-scoped `roles/logging.logWriter` required by
        `options.logging = CLOUD_LOGGING_ONLY`
        (`[iam.tf:google_storage_bucket_iam_member.build_reads_source]`,
        `[iam.tf:google_artifact_registry_repository_iam_member.build_pushes]`,
        `[iam.tf:google_project_iam_member.build_logs]`).
    -   Cloud Run's service agent
        (`service-<project_number>@serverless-robot-prod.iam.gserviceaccount.com`)
        is explicitly granted repository-scoped `roles/artifactregistry.reader`
        on `qms`
        (`[iam.tf:google_artifact_registry_repository_iam_member.run_pulls]`).
    -   Scheduler SA receives `roles/run.invoker` scoped solely to the
        `qms-collector` job
        (`[iam.tf:google_cloud_run_v2_job_iam_member.scheduler_runs_collector]`).
    -   IAP bindings (`iap_service_agent_invoker` and `dashboard_iap_accessors`)
        are created only when `var.iap_enabled` is `true` and depend on
        `google_cloud_run_v2_service.dashboard`
        (`[iam.tf:google_cloud_run_v2_service_iam_member.iap_service_agent_invoker]`,
        `[iam.tf:google_iap_web_cloud_run_service_iam_member.dashboard_iap_accessors]`).
    -   A `moved` block preserves state when migrating
        `google_organization_iam_member.dashboard_iam_analyzer` to
        `google_organization_iam_member.dashboard_iam_analyzer["roles/cloudasset.viewer"]`
        (`[iam.tf:moved]`).
-   **Cloud Run & Health Probe Constraints**: Both workloads set
    `deletion_protection = false` and
    `depends_on = [google_project_service.this]`. The collector fixes
    `cpu = "1"` and `max_retries = 1`
    (`[run.tf:google_cloud_run_v2_job.collector]`). The dashboard sets
    `iap_enabled = var.iap_enabled`, `ingress = "INGRESS_TRAFFIC_ALL"` (relying
    on IAM/IAP authorization so `gcloud run services proxy` can connect with an
    identity token), `min_instance_count = 0`,
    `max_instance_count = var.dashboard_max_instances`, `cpu = "1"`,
    `memory = "512Mi"`, `QMS_AUTHZ_MODE = "enforced"`, and startup/liveness
    probes on `/healthz` (`startup_probe`: `initial_delay_seconds = 5`,
    `period_seconds = 5`, `failure_threshold = 6`; `liveness_probe`:
    `period_seconds = 30`), which must never query BigQuery
    (`[run.tf:google_cloud_run_v2_service.dashboard]`).
-   **Scheduler Ordering & Retry Policy**: `qms-daily-collect` sets
    `retry_count = 1` (relying on collector partition-replacement idempotency)
    and enforces `depends_on = [google_project_service.this,
    google_cloud_run_v2_job_iam_member.scheduler_runs_collector]`
    (`[scheduler.tf:google_cloud_scheduler_job.daily_collect]`).
-   **Storage Ownership & Retention Guards**:
    -   Terraform owns only the BigQuery dataset; the collector idempotently
        manages table schema (`collector/sinks/bigquery.py`) and views
        (`collector/sinks/views.py`)
        (`[storage.tf:google_bigquery_dataset.quota]`).
    -   `default_partition_expiration_ms` is deliberately unset on the dataset
        so 400-day table retention managed by the collector is not overridden
        (`[storage.tf:google_bigquery_dataset.quota]`).
    -   `delete_contents_on_destroy` defaults to `false` so `terraform destroy`
        fails while tables exist (`[storage.tf:google_bigquery_dataset.quota]`,
        `[variables.tf:var.delete_dataset_contents_on_destroy]`).
    -   The build-source bucket enforces `uniform_bucket_level_access = true`,
        `public_access_prevention = "enforced"`, `versioning.enabled = true`,
        `force_destroy = true`, and deletes objects after
        `var.build_source_retention_days`
        (`[storage.tf:google_storage_bucket.build_source]`).
    -   The Artifact Registry repository sets
        `docker_config.immutable_tags = false`
        (`[storage.tf:google_artifact_registry_repository.qms]`).

## Side Effects

-   Enables 14 GCP APIs on `var.project_id`: `artifactregistry`, `bigquery`,
    `cloudasset`, `cloudbuild`, `cloudquotas`, `cloudresourcemanager`,
    `cloudscheduler`, `iam`, `iap`, `logging`, `monitoring`, `recommender`,
    `run`, and `storage` (`.googleapis.com`)
    (`[apis.tf:google_project_service.this]`).
-   Reads host project metadata (including project number) via GCP Resource
    Manager (`[iam.tf:data.google_project.this]`).
-   Creates 4 service accounts (`qms-collector`, `qms-dashboard`, `qms-build`,
    `qms-scheduler`) in `var.project_id`
    (`[iam.tf:google_service_account.collector]`,
    `[iam.tf:google_service_account.dashboard]`,
    `[iam.tf:google_service_account.build]`,
    `[iam.tf:google_service_account.scheduler]`).
-   Mutates IAM policies across 8 scopes:
    -   **Organization (`var.organization_id`)**: binds
        `roles/monitoring.viewer`, `roles/cloudquotas.viewer`,
        `roles/recommender.serviceLimitViewer`, and `roles/browser` to
        `qms-collector` (`[iam.tf:google_organization_iam_member.collector]`);
        binds `roles/cloudasset.viewer` and `roles/iam.securityReviewer` to
        `qms-dashboard`
        (`[iam.tf:google_organization_iam_member.dashboard_iam_analyzer]`) with
        a state `moved` block (`[iam.tf:moved]`); when
        `var.enable_alert_creation` is `true`, additionally binds
        `roles/monitoring.alertPolicyEditor` and
        `roles/monitoring.notificationChannelViewer` to `qms-dashboard`
        (`[iam.tf:google_organization_iam_member.dashboard_alert_creator]`).
    -   **Host project (`var.project_id`)**: binds `roles/bigquery.jobUser` to
        `qms-collector` and `qms-dashboard`
        (`[iam.tf:google_project_iam_member.collector_jobs]`,
        `[iam.tf:google_project_iam_member.dashboard_jobs]`); binds
        `roles/serviceusage.serviceUsageConsumer` to `qms-dashboard`
        (`[iam.tf:google_project_iam_member.dashboard_service_usage]`); binds
        `roles/logging.logWriter` to `qms-build`
        (`[iam.tf:google_project_iam_member.build_logs]`).
    -   **BigQuery dataset (`var.dataset_id`)**: binds
        `roles/bigquery.dataEditor` to `qms-collector`
        (`[iam.tf:google_bigquery_dataset_iam_member.collector_writes]`) and
        `roles/bigquery.dataViewer` to `qms-dashboard`
        (`[iam.tf:google_bigquery_dataset_iam_member.dashboard_reads]`).
    -   **GCS bucket (`<var.project_id>-qms-build-source`)**: binds
        `roles/storage.objectViewer` to `qms-build`
        (`[iam.tf:google_storage_bucket_iam_member.build_reads_source]`).
    -   **Artifact Registry repository (`qms`)**: binds
        `roles/artifactregistry.writer` to `qms-build`
        (`[iam.tf:google_artifact_registry_repository_iam_member.build_pushes]`)
        and `roles/artifactregistry.reader` to
        `service-<project_number>@serverless-robot-prod.iam.gserviceaccount.com`
        (`[iam.tf:google_artifact_registry_repository_iam_member.run_pulls]`).
    -   **Cloud Run v2 Job (`qms-collector`)**: binds `roles/run.invoker` to
        `qms-scheduler`
        (`[iam.tf:google_cloud_run_v2_job_iam_member.scheduler_runs_collector]`).
    -   **Cloud Run v2 Service (`qms-dashboard`)**: binds `roles/run.invoker` to
        each principal in `var.dashboard_invokers`
        (`[iam.tf:google_cloud_run_v2_service_iam_member.dashboard_invokers]`)
        and, when `var.iap_enabled` is `true`, binds `roles/run.invoker` to
        `service-<project_number>@gcp-sa-iap.iam.gserviceaccount.com`
        (`[iam.tf:google_cloud_run_v2_service_iam_member.iap_service_agent_invoker]`).
    -   **IAP Cloud Run Service (`qms-dashboard`)**: when `var.iap_enabled` is
        `true`, binds `roles/iap.httpsResourceAccessor` to each principal in
        `var.dashboard_invokers`
        (`[iam.tf:google_iap_web_cloud_run_service_iam_member.dashboard_iap_accessors]`).
-   Provisions BigQuery dataset `var.dataset_id`, GCS bucket
    `<var.project_id>-qms-build-source` (with lifecycle deletion rule), and
    Artifact Registry Docker repository `qms`
    (`[storage.tf:google_bigquery_dataset.quota]`,
    `[storage.tf:google_storage_bucket.build_source]`,
    `[storage.tf:google_artifact_registry_repository.qms]`).
-   Provisions Cloud Run v2 Job `qms-collector` and Cloud Run v2 Service
    `qms-dashboard` exposing an HTTPS endpoint
    (`[run.tf:google_cloud_run_v2_job.collector]`,
    `[run.tf:google_cloud_run_v2_service.dashboard]`).
-   Provisions Cloud Scheduler job `qms-daily-collect` issuing
    OAuth-authenticated HTTP POST requests (as `qms-scheduler`) to the Cloud Run
    v1 Jobs API (`[scheduler.tf:google_cloud_scheduler_job.daily_collect]`).

## Verification

-   Run: `pytest` (repository test suite configured in `pyproject.toml`;
    `.github/workflows/ci.yml` also scans Terraform configuration files via the
    `iac` Trivy config job).

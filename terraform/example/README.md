# QMS Terraform Example Root

## Overview

Single-project Terraform root module (`terraform/example`) that instantiates the
reusable [`../modules/qms`](../modules/qms/README.md) module for one GCP host
project, supplies a `terraform.tfvars.example` configuration template, pins the
Google provider lockfile, and includes declarative `import` blocks for adopting
an existing hand-built QMS deployment.

## Interface

### Terraform & Provider Configuration

-   Terraform CLI `>= 1.5` and provider `hashicorp/google ~> 8.0`
    (`[main.tf:terraform]`, locked to version `8.2.0` in
    `[.terraform.lock.hcl:provider."registry.terraform.io/hashicorp/google"]`).
-   Local Terraform state backend active by default, with a commented-out GCS
    `backend "gcs"` template (`bucket = "my-tfstate-bucket"`, `prefix = "qms"`)
    (`[main.tf:terraform]`).
-   `provider "google"` configured with `project = var.project_id` and
    `region = var.region` (`[main.tf:provider.google]`).

### Root Input Variables

Variable              | Type           | Required | Default              | Source
:-------------------- | :------------- | :------- | :------------------- | :-----
`project_id`          | `string`       | Yes      | —                    | `[variables.tf:var.project_id]`
`organization_id`     | `string`       | Yes      | —                    | `[variables.tf:var.organization_id]`
`image`               | `string`       | Yes      | —                    | `[variables.tf:var.image]`
`region`              | `string`       | No       | `"asia-south1"`      | `[variables.tf:var.region]`
`dashboard_invokers`  | `list(string)` | No       | `[]`                 | `[variables.tf:var.dashboard_invokers]`
`dataset_id`          | `string`       | No       | `"quota_monitoring"` | `[variables.tf:var.dataset_id]`
`collection_schedule`   | `string`       | No       | `"30 2 * * *"`       | `[variables.tf:var.collection_schedule]`
`schedule_time_zone`    | `string`       | No       | `"Asia/Kolkata"`     | `[variables.tf:var.schedule_time_zone]`
`enable_alert_creation` | `bool`         | No       | `false`              | `[variables.tf:var.enable_alert_creation]`

### Child Module & Root Outputs

-   Instantiates `module "qms"` with `source = "../modules/qms"` (see
    [QMS Terraform Module](../modules/qms/README.md)), forwarding `project_id`,
    `organization_id`, `region`, `image`, `dataset_id`, `dashboard_invokers`,
    `enable_alert_creation`, `collection_schedule`, and `schedule_time_zone`
    (`[main.tf:module.qms]`).
-   Re-exports four outputs from `module.qms`:
    -   `dashboard_url` (`[main.tf:output.dashboard_url]`)
    -   `proxy_command` (`[main.tf:output.proxy_command]`)
    -   `build_command` (`[main.tf:output.build_command]`)
    -   `service_accounts` (`[main.tf:output.service_accounts]`)
-   `terraform.tfvars.example` provides sample assignments for `project_id`,
    `organization_id`, `region`, `image`, `dashboard_invokers`,
    `collection_schedule`, and `schedule_time_zone` (omitting `dataset_id` and
    `enable_alert_creation`) (`[terraform.tfvars.example:project_id]`).

## Invariants

-   **Terraform & Provider Lock Constraints**: Requires Terraform `>= 1.5`
    (needed for declarative `import` blocks) and `hashicorp/google ~> 8.0`
    (`[main.tf:terraform]`); `.terraform.lock.hcl` locks
    `registry.terraform.io/hashicorp/google` to `8.2.0` with 13 recorded
    checksums (`1` `h1` hash and `12` `zh` hashes) and is maintained
    automatically by `terraform init`
    (`[.terraform.lock.hcl:provider."registry.terraform.io/hashicorp/google"]`).
-   **Required Inputs & Pre-Existing Image Precondition**: `var.project_id`,
    `var.organization_id`, and `var.image` have no defaults; `var.image` must
    already exist before Cloud Run resources are created
    (`[variables.tf:var.project_id]`, `[variables.tf:var.organization_id]`,
    `[variables.tf:var.image]`).
-   **Root Schedule Timezone Override**: `var.schedule_time_zone` defaults to
    `"Asia/Kolkata"` here (`[variables.tf:var.schedule_time_zone]`), overriding
    the child module default `"Etc/UTC"`.
-   **State & Variable File Hygiene**: Local state is used out of the box, but
    shared deployments must switch to a GCS backend so state files are never
    committed (`[main.tf:terraform]`). Callers must copy
    `terraform.tfvars.example` to gitignored `terraform.tfvars` rather than
    committing organization IDs or human principals
    (`[terraform.tfvars.example:project_id]`).
-   **No Public Dashboard Invokers**: `var.dashboard_invokers` defaults to `[]`
    (`[variables.tf:var.dashboard_invokers]`), and the child module rejects
    `"allUsers"` and `"allAuthenticatedUsers"`
    (`[terraform.tfvars.example:dashboard_invokers]`).
-   **Declarative Adoption Scope & Legacy IAM Exclusion**:
    -   `imports.tf` declares exactly **16** `import` blocks targeting
        `module.qms` across 9 resource types: 4 `google_service_account`
        (`collector`, `dashboard`, `build`, `scheduler`), 3
        `google_organization_iam_member` (`roles/monitoring.viewer`,
        `roles/cloudquotas.viewer`, `roles/browser` for `collector`), 3
        `google_project_iam_member` (`collector_jobs`, `dashboard_jobs`,
        `build_logs`), 1 `google_bigquery_dataset` (`quota`), 1
        `google_artifact_registry_repository` (`qms`), 1
        `google_cloud_run_v2_job` (`collector`), 1 `google_cloud_run_v2_service`
        (`dashboard`), 1 `google_cloud_scheduler_job` (`daily_collect`), and 1
        `google_cloud_run_v2_job_iam_member` (`scheduler_runs_collector`)
        (`[imports.tf:import]`).
    -   Import IDs hardcode pre-existing resource names: `qms-collector`,
        `qms-dashboard`, `qms-build`, `qms-scheduler`, dataset literal
        `quota_monitoring` (rather than `var.dataset_id`), repository `qms`, and
        scheduler job `qms-daily-collect` (`[imports.tf:import]`).
    -   Four legacy project-level IAM bindings (`qms-build`
        `roles/storage.objectAdmin`, `qms-build`
        `roles/artifactregistry.writer`, `qms-collector`
        `roles/bigquery.dataEditor`, and `qms-dashboard`
        `roles/bigquery.dataViewer`) are deliberately excluded from `imports.tf`
        so Terraform does not adopt and retain them; they must be revoked with
        `../../scripts/revoke-legacy-iam.sh` after `terraform apply`, and
        `imports.tf` should be deleted once `terraform plan` is clean
        (`[imports.tf:import]`).

## Side Effects

-   Reads and writes local Terraform state files on disk by default
    (`[main.tf:terraform]`).
-   Authenticates with GCP and issues API calls via `hashicorp/google` targeting
    `var.project_id` and `var.region` (`[main.tf:provider.google]`).
-   Delegates GCP resource creation, updates, and IAM mutations to
    `../modules/qms` (`[main.tf:module.qms]`).
-   Queries and imports 16 pre-existing GCP resources into `module.qms`
    Terraform state during `terraform plan`/`apply` while leaving the 4 excluded
    legacy project IAM bindings untouched (`[imports.tf:import]`).

## Verification

-   Run: `pytest` (repository test suite configured in `pyproject.toml`;
    `terraform -chdir=terraform/example init` and
    `terraform -chdir=terraform/example plan` are documented in
    [`../README.md`](../README.md), and `.github/workflows/ci.yml` scans
    Terraform configuration via the `iac` Trivy config job).

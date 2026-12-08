# Google Cloud Quota Monitoring Solution (QMS v6)

<p align="left">
  <img src="dashboard/static/logo.png" alt="Cloud Quota Monitoring" width="90">
</p>

> Organization-wide Google Cloud quota monitoring, 7-day and 30-day peak utilization tracking, Quota Adjuster visibility, and a self-hosted Cloud Console-style dashboard on Cloud Run protected by Direct Cloud Run IAP and per-user `cloudquotas.viewer` authorization.

## Contents

* [1. Overview & Features](#1-overview--features)
* [2. Architecture](#2-architecture)
* [3. Deployment Guide](#3-deployment-guide)
* [4. Repository Structure & Reference](#4-repository-structure--reference)
* [5. Cost & Scaling](#5-cost--scaling)
* [6. Local Development, Support & Contributing](#6-local-development-support--contributing)

---

## 1. Overview & Features

Google Cloud enforces [quotas](https://cloud.google.com/docs/quota) across projects, folders, and organizations. **Quota Monitoring Solution (QMS v6)** is a low-cost, serverless observability platform built on **Cloud Run**, **BigQuery**, the **Cloud Quotas API**, **Cloud Monitoring PromQL**, and the **Active Assist Service Limit Recommender**.

![QMS v6 Dashboard](img/qms-v6-dashboard.png)

### Key Features

* **Authoritative Limits & Interval Normalization**: Joins Cloud Monitoring usage against authoritative `QuotaInfo.quotaId` limits from the **Cloud Quotas API** and rescales rate usage to each quota's exact `refreshInterval` (per-second such as GCS `google_egress_bandwidth` / `internet_egress_bandwidth`, per-minute, per-100s, or per-day queried on UTC midnight windows and tagged with `window_boundary="US/Pacific"`).
* **Compute Engine Gen 1 & Gen 2 Custom-Dimension Family Quotas**: Monitors both dedicated family metrics on `consumer_quota` (`n2_cpus`, `c3_cpus`, `nvidia_l4_gpus`, `gpus_all_regions`) and custom-dimension family quotas on `compute.googleapis.com/Location` (`cpus_per_vm_family`, `gpus_per_gpu_family`, `local_ssd_total_storage_per_vm_family`, `tpus_per_tpu_family`) using 4-tier `dimensionsInfos` specificity (`location + family` > `family` > `location` > `global`).
* **Comparability Guardrails & Data Quality**: Automatically withholds non-comparable pairings (such as project-aggregate usage vs. per-user limits) and normalizes unlimited sentinels (`9223372036854775807` and `-1`), surfacing full telemetry in the **Data Quality & Guardrails** tab.
* **7-Day & 30-Day Peak History**: Stores daily current and peak utilization in a partitioned, clustered BigQuery table (`quota_daily`, 400-day retention, clustered on `(project_id, service, quota_metric, limit_name)`) backed by six partition-pruned views (`quota_latest`, `quota_peaks`, `quota_risk`, `quota_movers`, `quota_hierarchy`, `quota_quality`).
* **Active Assist Recommender & Quota Adjuster Visibility**: Ingests `google.resourcemanager.serviceLimit.Recommender` insights (`Active Assist` badge and quick filter), per-quota **Quota Adjuster eligibility** (`isAutoAdjustable`), and whether **Quota Increase Requests (QIR)** are allowed (`allowsQuotaIncreaseRequest`).
* **Self-Hosted IAP Dashboard with Per-User IAM Scoping**: Zero-dependency Cloud Console UI with cascading filters, 35-day trend charts, **7d Movers**, and **Org & Folder Hierarchy** rollups, authenticated via Direct Cloud Run IAP and filtered per user to scopes where they hold `roles/cloudquotas.viewer`.
* **Selective Per-Quota Alerting**: Read-only by default (`enable_alert_creation = false`). Every quota opens a detail drawer with threshold presets, guardrails, PromQL, and a GA `gcloud monitoring policies create` CLI command; opting in (`enable_alert_creation = true`) enables 1-click create-only Cloud Monitoring alert policies (gated per project on `monitoring.alertPolicies.create`), live **`Set Up` / `Exists ↗` / `Exists (Off) ↗`** status hydration (`/api/alerts/policies`, `/api/alerts/coverage`), an in-browser **Alerts Bell**, and structured Cloud Logging / optional webhook summaries (`QMS_ALERT_WEBHOOK_URL`).

---

## 2. Architecture

![QMS v6 Architecture](img/qms-v6-architecture.jpg)

A single container image (`Dockerfile`) powers two serverless Cloud Run workloads in one Host Project:

* **`qms-collector` (Cloud Run Job + Cloud Scheduler `qms-daily-collect`)**: Discovers active projects via `HierarchySource`, queries Cloud Monitoring PromQL (`MonitoringSource`) concurrently (`QMS_COLLECTOR_WORKERS=8`), fetches quota definitions/adjuster settings (`CloudQuotasSource`) and Active Assist insights (`RecommenderSource`) behind `14 RPS` token-bucket rate limiters with exponential backoff, and writes daily rollups to BigQuery (`quota_daily`) via free batch load jobs.
* **`qms-dashboard` (Cloud Run Service behind Direct Cloud Run IAP)**: Scale-to-zero (`min_instance_count = 0`, `512 MiB` RAM) FastAPI UI reading partition-pruned (`30–35` day) BigQuery views with an uncapped searchable facet catalog, bounded Stale-While-Revalidate (SWR) caching, and a single-RPC Org Cloud Asset Inventory (`analyzeIamPolicy`) fast path (with CRM/IAM fallback) for per-user project scoping.

> **Metric Modeling Highlights:** Compute Engine Gen 2 family quotas (`C4`, `N4`, `NVIDIA_H100`, `NVIDIA_B200`, etc.) are collected directly from `compute.googleapis.com/Location` metrics with `vm_family`/`gpu_family`/`tpu_family` labels and matched against multi-dimensional `QuotaInfo.dimensionsInfos` overrides. Per-second rate quotas (such as Cloud Storage egress bandwidth) are rescaled from 1-minute PromQL deltas onto the 1-second `refreshInterval` window (`scale_usage_to_interval` and `/ 60` in generated PromQL alerts) so reported utilization matches enforcement semantics.

---

## 3. Deployment Guide

Deploy QMS v6 from **Google Cloud Shell** (pre-installed with `git`, `gcloud`, and `terraform`) or a local workstation with `gcloud`, Terraform `>= 1.5`, and `git` — no local Docker daemon required. For detailed Terraform architecture and IAM bindings, see [`terraform/README.md`](terraform/README.md).

### 3.1 Prerequisites

* **Host Project (`PROJECT_ID`)**: A billing-enabled project where QMS deploys BigQuery, Artifact Registry, Cloud Run, and Cloud Scheduler. Required role: `roles/owner` (or `roles/editor` + `roles/resourcemanager.projectIamAdmin` + `roles/run.admin` + `roles/iam.serviceAccountAdmin`).
* **Organization (`ORG_ID`)**: Numeric Organization ID whose active projects are monitored. Required roles: `roles/resourcemanager.organizationAdmin` (to bind read-only viewer roles to QMS service accounts) and `roles/cloudquotas.viewer` (for your own dashboard view).
* **Monitored Projects**: Require only `monitoring.googleapis.com` (enabled by default). `cloudquotas.googleapis.com` and `recommender.googleapis.com` are only required on the **Host Project** via `x-goog-user-project`.

<details>
<summary><strong>Admin IAM setup commands &amp; list of 14 Host Project APIs auto-enabled by Terraform (click to expand)</strong></summary>

```bash
gcloud projects add-iam-policy-binding YOUR_HOST_PROJECT_ID \
  --member="user:YOUR_EMAIL@example.com" --role="roles/owner"

gcloud organizations add-iam-policy-binding YOUR_ORG_ID \
  --member="user:YOUR_EMAIL@example.com" --role="roles/resourcemanager.organizationAdmin"

gcloud organizations add-iam-policy-binding YOUR_ORG_ID \
  --member="user:YOUR_EMAIL@example.com" --role="roles/cloudquotas.viewer"
```

Terraform (`module.qms.google_project_service.this`) automatically enables 14 APIs on the Host Project: `artifactregistry`, `bigquery`, `cloudasset`, `cloudbuild`, `cloudquotas`, `cloudresourcemanager`, `cloudscheduler`, `iam` (for service accounts and custom-role resolution), `iap`, `logging`, `monitoring`, `recommender`, `run`, and `storage` (`.googleapis.com`).
</details>

### 3.2 Step-by-Step Deployment

1. **Authenticate and set environment variables** (run `gcloud organizations list` / `gcloud projects list` if needed):

   ```bash
   gcloud auth login
   gcloud auth application-default login

   export PROJECT_ID="your-host-project-id"
   export ORG_ID="123456789012"
   export REGION="asia-south1"                  # e.g., us-central1, europe-west1, asia-south1
   export ADMIN_EMAIL="you@example.com"
   gcloud config set project "$PROJECT_ID"
   ```

2. **Clone the repository and write `terraform/example/terraform.tfvars`**:

   ```bash
   git clone https://github.com/google/quota-monitoring-solution.git
   cd quota-monitoring-solution

   cat <<EOF > terraform/example/terraform.tfvars
   project_id          = "${PROJECT_ID}"
   organization_id     = "${ORG_ID}"
   region              = "${REGION}"
   image               = "${REGION}-docker.pkg.dev/${PROJECT_ID}/qms/qms:v6"
   dashboard_invokers  = ["user:${ADMIN_EMAIL}"]
   collection_schedule = "30 2 * * *"
   schedule_time_zone  = "Etc/UTC"
   EOF
   ```

3. **Bootstrap build infrastructure (Terraform Phase 1)**:

   ```bash
   terraform -chdir=terraform/example init

   terraform -chdir=terraform/example apply \
     -target=module.qms.google_project_service.this \
     -target=module.qms.google_artifact_registry_repository.qms \
     -target=module.qms.google_storage_bucket.build_source \
     -target=module.qms.google_service_account.build \
     -target=module.qms.google_artifact_registry_repository_iam_member.build_pushes \
     -target=module.qms.google_storage_bucket_iam_member.build_reads_source \
     -target=module.qms.google_project_iam_member.build_logs
   ```

4. **Build and push the container image in Cloud Build**:

   ```bash
   gcloud builds submit \
     --project="$PROJECT_ID" \
     --region="$REGION" \
     --config=cloudbuild.yaml \
     --substitutions="_REGION=${REGION}" \
     --gcs-source-staging-dir="gs://${PROJECT_ID}-qms-build-source/source" \
     --service-account="projects/${PROJECT_ID}/serviceAccounts/qms-build@${PROJECT_ID}.iam.gserviceaccount.com" \
     .
   ```

5. **Deploy BigQuery, Cloud Run workloads, IAP, and Scheduler (Terraform Phase 2)**:

   ```bash
   terraform -chdir=terraform/example apply
   ```

6. **Run the initial 30-day backfill and create BigQuery views**:

   ```bash
   gcloud run jobs execute qms-collector --project="$PROJECT_ID" --region="$REGION" \
     --args="-m,collector.cli,--days,30,backfill" --wait

   gcloud run jobs execute qms-collector --project="$PROJECT_ID" --region="$REGION" \
     --args="-m,collector.cli,views" --wait
   ```

   *(Cloud Scheduler then runs the default 2-day rolling `collect` window nightly at `02:30`.)*

7. **Open the dashboard**:

   ```bash
   terraform -chdir=terraform/example output -raw dashboard_url && echo
   ```

### 3.3 Granting Dashboard Access & Troubleshooting

QMS enforces two-layer access control:
1. **Dashboard URL access (IAP)**: Add `"user:alice@example.com"` or `"group:team@example.com"` to `dashboard_invokers` in `terraform/example/terraform.tfvars` and re-run `terraform -chdir=terraform/example apply`.
2. **Project visibility (Row-Level IAM)**: Grant `roles/cloudquotas.viewer` at the Organization, Folder, or Project scope (`gcloud organizations|resource-manager folders|projects add-iam-policy-binding ... --role="roles/cloudquotas.viewer"`).

| Symptom | Fix |
| --- | --- |
| **`403 Forbidden` / IAP screen** | Add the user/group to `dashboard_invokers`, re-apply Terraform, and wait ~1–2 minutes for IAM propagation. |
| **`0 projects in your scope`** | Grant `roles/cloudquotas.viewer` to the signed-in user on the target Org, Folder, or Project. |
| **`Error 403` on org IAM during `terraform apply`** | Ensure your deploying account holds `roles/resourcemanager.organizationAdmin` on `$ORG_ID`. |
| **Cloud Build `storage.objects.get` denied** | Complete Step 3 (Terraform Phase 1) and pass `--gcs-source-staging-dir="gs://${PROJECT_ID}-qms-build-source/source"`. |
| **Updating after `git pull`** | Re-run Step 4 (`gcloud builds submit`), then update `qms-dashboard` and `qms-collector` to `${REGION}-docker.pkg.dev/${PROJECT_ID}/qms/qms:v6`. |

---

## 4. Repository Structure & Reference

| Path | Description |
| --- | --- |
| [`collector/`](./collector/README.md) | Python collector CLI (`collect`, `backfill`, `verify`, `views`), normalization, rollup, alerting, [GCP sources](./collector/sources/README.md), and [BigQuery sinks/views](./collector/sinks/README.md). |
| [`dashboard/`](./dashboard/README.md) | Self-hosted FastAPI + Jinja2 Cloud Console UI, IAP/OIDC authz, SWR BigQuery view reader, CSRF guard, and opt-in Cloud Monitoring alert creation. |
| [`terraform/`](./terraform/README.md) | Least-privilege Terraform module (`terraform/modules/qms`, `hashicorp/google ~> 8.0`) and root example (`terraform/example/`). |
| [`scripts/`](./scripts/README.md) | Operational helper (`revoke-legacy-iam.sh`) for revoking broad project-level IAM bindings after Terraform adoption. |
| [`security/`](./security/README.md) | Security tooling and opt-in [CodeMender](./security/codemender/README.md) scan wrapper. |
| [`legacy/`](./legacy/README.md) | Preserved QMS v5.x implementation (Java Cloud Functions, Pub/Sub, Terraform, Looker Studio) kept for reference and existing deployments. |

---

## 5. Cost & Scaling

Scale-to-zero Cloud Run workloads, free BigQuery batch load jobs (`load_table_from_json`), partition-pruned views (`30–35` days over 400-day retention), `(container, service)` `QuotaInfo` caching, free Cloud Quotas / Recommender / CAI / CRM APIs, and Direct Cloud Run IAP (no External Load Balancer fee) keep monthly cost low:

| Monitored Projects | Daily Collector Runtime | Cloud Run | BigQuery | Monitoring, Scheduler & AR | **Est. Total / Month (Gross List)** |
| --- | --- | ---: | ---: | ---: | ---: |
| **100 Projects** | ~1.5 min / day | ~$1.45 – $2.00 | ~$0.20 – $1.10 | ~$0.20 – $0.25 | **~$1.85 – $3.35** |
| **500 Projects** | ~7 min / day | ~$2.10 – $2.80 | ~$0.95 – $2.50 | ~$0.50 – $0.65 | **~$3.55 – $5.95** |
| **1,000 Projects** | ~14 min / day | ~$3.00 – $3.90 | ~$1.90 – $4.50 | ~$0.90 – $1.10 | **~$5.80 – $9.50** |

*(With GCP monthly free tiers, net cost for ~100 projects is typically under $0.25/month. Costs are indicative estimates only.)*

---

## 6. Local Development, Support & Contributing

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest
uv run python -m collector.cli --billing-project <HOST_PROJECT_ID> --organization <ORG_ID> --days 7 verify --limit 20
```

* [Contributing guidelines](CONTRIBUTING.md) · [Code of conduct](code-of-conduct.md) · [Security policy](SECURITY.md)
* Quota Monitoring Solution is an open-source solution and is not officially covered by Google Cloud product support.

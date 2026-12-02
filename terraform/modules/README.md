# Terraform Modules

## Overview

Reusable Terraform module packages for deploying the Quota Monitoring Solution
(QMS) v6 infrastructure on Google Cloud.

## Subdirectories & Boundaries

-   [qms](./qms/README.md) - Core reusable Terraform module (`>= 1.5`,
    `hashicorp/google ~> 8.0`) that enables the 14 host-project APIs, creates
    the 4 isolated workload service accounts and least-privilege IAM/IAP
    bindings, and provisions BigQuery, GCS build staging, Artifact Registry,
    Cloud Run (`qms-collector` job and `qms-dashboard` service), and Cloud
    Scheduler (`qms-daily-collect`).

# scripts

## Overview

Operational helper scripts for QMS (`quota-monitoring`) deployments. Currently
contains a single standalone Bash utility,
[revoke-legacy-iam.sh](./revoke-legacy-iam.sh), used during migration from an
imperative `gcloud`-based setup to Terraform-managed least-privilege IAM
(`terraform/modules/qms/iam.tf`). Because Terraform can only remove bindings in
its state, `revoke-legacy-iam.sh` revokes four manually granted, project-level
legacy IAM bindings and verifies that none survive
`[revoke-legacy-iam.sh:L1-L18]`.

## Interface

-   [revoke-legacy-iam.sh](./revoke-legacy-iam.sh) (`#!/usr/bin/env bash`):
    Standalone executable Bash script with no shell functions, CLI flags, or
    environment variable inputs `[revoke-legacy-iam.sh:L1]`.
-   Invocation: `./scripts/revoke-legacy-iam.sh <PROJECT_ID>` — requires
    positional argument `$1` (`PROJECT`, target GCP project ID); prints
    `usage: $0 PROJECT_ID` to `stderr` and exits `2` when omitted or empty
    `[revoke-legacy-iam.sh:PROJECT]`.
-   `SA_SUFFIX`: Service account domain suffix
    `${PROJECT}.iam.gserviceaccount.com` `[revoke-legacy-iam.sh:SA_SUFFIX]`.
-   `LEGACY`: Hardcoded array of four `<service_account>:<role>` targets
    `[revoke-legacy-iam.sh:LEGACY]`:
    -   `qms-build@${SA_SUFFIX}:roles/storage.objectAdmin`
    -   `qms-build@${SA_SUFFIX}:roles/artifactregistry.writer`
    -   `qms-collector@${SA_SUFFIX}:roles/bigquery.dataEditor`
    -   `qms-dashboard@${SA_SUFFIX}:roles/bigquery.dataViewer`
-   External runtime CLI dependencies:
    -   `gcloud projects remove-iam-policy-binding` with `--member`, `--role`,
        `--condition=None`, and `--quiet`
        `[revoke-legacy-iam.sh:--condition=None]`.
    -   `gcloud projects get-iam-policy` with `--format=json`
        `[revoke-legacy-iam.sh:--format=json]`.
    -   `python3 -c` using stdlib `json` and `sys` to inspect policy JSON from
        `stdin` `[revoke-legacy-iam.sh:python3]`.
-   Exit codes:
    -   `0`: All four `LEGACY` bindings verified absent from the project IAM
        policy `[revoke-legacy-iam.sh:L90-L93]`.
    -   `1`: One or more `LEGACY` bindings remained present during post-removal
        verification (`failed != 0`) `[revoke-legacy-iam.sh:failed]`.
    -   `2`: Missing or empty positional argument `$1` (`PROJECT`)
        `[revoke-legacy-iam.sh:PROJECT]`.
    -   Non-zero (`gcloud` exit code): Unhandled failure of
        `gcloud projects get-iam-policy` under `set -euo pipefail`
        `[revoke-legacy-iam.sh:L20,L62]`.
-   Subdirectories: None.

## Invariants

-   Strict shell error handling (`set -euo pipefail`) is enabled globally
    `[revoke-legacy-iam.sh:L20]`.
-   Positional argument `$1` (`PROJECT`) must be non-empty before any `gcloud`
    command executes; otherwise the script prints usage to `stderr` and exits
    `2` `[revoke-legacy-iam.sh:PROJECT]`.
-   Failures from `gcloud projects remove-iam-policy-binding` are caught in an
    `if` branch with stdout/stderr suppressed (`>/dev/null 2>&1`) and reported
    as `not present`, keeping execution idempotent without aborting under
    `set -e` `[revoke-legacy-iam.sh:L47-L56]`.
-   Post-removal verification gate: after the removal loop, the script fetches
    the live project IAM policy via
    `gcloud projects get-iam-policy "${PROJECT}" --format=json` and checks every
    `LEGACY` entry via `python3`; if any binding survives (`failed=1`), it
    writes `STILL PRESENT: ${role} on ${sa}` and
    `Revocation incomplete. Do not consider the migration done.` to `stderr` and
    exits `1` so partial revocation cannot be mistaken for success
    `[revoke-legacy-iam.sh:L62-L88]`.
-   Removal vs. verification condition scope: removal passes `--condition=None`
    (targeting unconditional bindings), whereas verification matches any entry
    in `policy.get('bindings', [])` where `binding['role'] == role` and
    `'serviceAccount:' + sa in binding.get('members', [])` regardless of any
    `condition` field `[revoke-legacy-iam.sh:--condition=None,L74-L76]`.
-   Operational precondition (documented in comments, not enforced by code): run
    only after `terraform apply` has succeeded and narrower bucket-,
    repository-, or dataset-scoped replacement bindings are in place
    (`terraform/modules/qms/iam.tf`) `[revoke-legacy-iam.sh:L4-L5,L92-L93]`.

## Side Effects

-   Mutates remote GCP project-level IAM policy on `${PROJECT}` by calling
    `gcloud projects remove-iam-policy-binding "${PROJECT}"
    --member="serviceAccount:${sa}" --role="${role}" --condition=None --quiet`
    for all four `LEGACY` bindings (`qms-build`, `qms-collector`,
    `qms-dashboard`) `[revoke-legacy-iam.sh:LEGACY,L47-L51]`.
-   Issues a remote GCP IAM policy read via
    `gcloud projects get-iam-policy "${PROJECT}" --format=json`
    `[revoke-legacy-iam.sh:L62]`.
-   Spawns four `python3` subprocesses (one per `LEGACY` entry) to parse policy
    JSON from `stdin` `[revoke-legacy-iam.sh:L65-L78]`.
-   Writes progress and summary output to `stdout` and usage/error diagnostics
    to `stderr`; performs no local filesystem writes
    `[revoke-legacy-iam.sh:L24,L38-L93]`.

## Verification

-   Run: `pytest` (repository test suite configured in root `pyproject.toml`).
-   Run: `bash -n scripts/revoke-legacy-iam.sh` (Bash syntax validation for
    [revoke-legacy-iam.sh](./revoke-legacy-iam.sh)).

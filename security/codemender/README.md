# CodeMender integration

## Overview

[CodeMender](https://docs.cloud.google.com/gemini-enterprise-agent-platform/codemender)
is Google's AI code security agent. Unlike a conventional scanner it works in
three phases: it **scans** for vulnerabilities, **verifies** each one by
building and executing a real proof-of-concept exploit in a sandbox, and then
**remediates** by proposing a patch. The verification step is the interesting
part, because it is what removes false positives.

This component contains `scan.sh`, a non-interactive Bash wrapper that installs
the `cm` CLI if absent, writes `${HOME}/.codemender/config.yaml`, bounds the
target file list, runs `cm init` and `cm find`, and emits a SARIF 2.1.0 report
plus a tabular summary.

## Interface

-   `[scan.sh:#!/usr/bin/env bash]`: Executable Bash script invoked as
    `scan.sh <output.sarif> <path> [path...]` (positional arguments only;
    defines no CLI option flags).
-   `[scan.sh:$1]` (`OUTPUT`): Output path for the generated SARIF 2.1.0 JSON
    report (`<output.sarif>`).
-   `[scan.sh:$@]` (`TARGETS`): One or more target file or directory paths
    (`<path> [path...]`) captured after `shift`.
-   `[scan.sh:CM_VERSION]`: Optional environment variable (default `stable`)
    selecting the `cm` CLI package version downloaded from Artifact Registry
    when `cm` is not on `PATH`.
-   `[scan.sh:CM_MODEL]`: Optional environment variable (default
    `gemini-3.7-flash`) written to `${HOME}/.codemender/config.yaml` (`model:`)
    and passed to `cm find --model`.
-   `[scan.sh:CM_MAX_FILES]`: Optional environment variable (default `50`,
    assigned to `MAX_FILES`) limiting how many discovered files are passed to
    `cm find`.
-   `[scan.sh:HOME]` / `[scan.sh:PATH]`: Environment variables used to locate
    `${HOME}/.codemender/config.yaml`, check `command -v cm`, and prepend the
    downloaded `cm` binary directory to `PATH`.
-   `[scan.sh:CLOUDSDK_CORE_PROJECT]`: Runtime prerequisite documented in the
    script header (alongside `GOOGLE_CLOUD_PROJECT`, application default
    credentials, and an allowlisted GCP project); not directly read or validated
    by `scan.sh`.
-   `[scan.sh:log]`: Helper function printing ANSI-prefixed status messages
    (`==> ...`) to stdout.
-   `[scan.sh:exit 2]`: Exits `2` with usage text on stderr when fewer than 2
    positional arguments are provided (`$# -lt 2`).
-   `[scan.sh:exit 1]`: Exits `1` with an error on stderr during auto-install if
    `$(uname -s)-$(uname -m)` is not a supported platform.
-   `[scan.sh:exit 0]`: Exits `0` when zero scannable files are found (after
    writing an empty SARIF 2.1.0 file to `${OUTPUT}`) or after
    `cm report --format table || true` (`FIND_STATUS` from `cm find` is logged
    and not propagated).
-   `[scan.sh:OUTPUT]`: Primary output artifact at `$1` containing SARIF 2.1.0
    JSON from `cm report --format sarif`, or a fallback empty SARIF 2.1.0 JSON
    document (`tool.driver.name: CodeMender`, `rules: []`, `results: []`).
-   `[scan.sh:${HOME}/.codemender/config.yaml]`: Generated CodeMender YAML
    configuration file.
-   `[scan.sh:cm report --format table]`: Human-readable tabular summary printed
    to stdout at the end of a non-empty scan.
-   CI integration surface (documented in **Enabling it** and **Running it**
    below): GitHub repository variables `CODEMENDER_ENABLED`, `GCP_PROJECT_ID`,
    `GCP_SERVICE_ACCOUNT`, `GCP_WORKLOAD_IDENTITY_PROVIDER`, and the opt-in
    `codemender` pull-request label.

## Invariants

-   `[scan.sh:set -euo pipefail]`: Enforces strict Bash error handling globally
    (`-e`, `-u`, `-o pipefail`), temporarily suspended via `[scan.sh:set +e]`
    and restored via `[scan.sh:set -e]` around
    `cm find -y --model "${CM_MODEL}"` so a non-zero `FIND_STATUS` does not
    abort SARIF generation.
-   `[scan.sh:$# -lt 2]`: Requires at least `<output.sarif>` and one `<path>`
    argument; violates by exiting `2`.
-   `[scan.sh:CM_VERSION:-stable]`, `[scan.sh:CM_MODEL:-gemini-3.7-flash]`,
    `[scan.sh:CM_MAX_FILES:-50]`: Guarantee non-empty defaults for `CM_VERSION`,
    `CM_MODEL`, and `MAX_FILES`.
-   `[scan.sh:command -v cm]` / `[scan.sh:case "$(uname -s)-$(uname -m)"]`:
    Skips downloading `cm` if already on `PATH`; otherwise restricts
    auto-install to `Linux-x86_64` (`cm-linux-amd64.zip`), `Linux-aarch64`
    (`cm-linux-arm64.zip`), `Darwin-x86_64` (`cm-darwin-amd64.zip`), and
    `Darwin-arm64` (`cm-darwin-arm64.zip`), exiting `1` on any other platform.
-   `[scan.sh:${HOME}/.codemender/config.yaml]`: Explicitly enforces on every
    run `vcs.type: git`, `model: ${CM_MODEL}`, `scan.extensions.include` (`.py`,
    `.tf`, `.yaml`, `.yml`, `.json`, `.sh`, `.toml`, `Dockerfile`),
    `scan.max_file_size_kb: 500`, `sandbox.enabled: true`,
    `sandbox.network.profile: permissive-closed`,
    `tools.confirm_commands: false`, and `tools.confirm_writes: false`.
-   `[scan.sh:mapfile -t FILES]`: Recursively filters directory targets (`-d`)
    via `find` (pruning `legacy/`) to `*.py`, `*.tf`, `*.sh`, and `Dockerfile`
    only (`.yaml`, `.yml`, `.json`, and `.toml` are not matched by `find`);
    includes non-`legacy/` regular file targets (`-f`) verbatim; ignores paths
    that are neither `-d` nor `-f`;
    sorts and deduplicates with `sort -u`.
-   `[scan.sh:${#FILES[@]} -eq 0]`: When zero scannable files are discovered,
    writes an empty SARIF 2.1.0 JSON file to `${OUTPUT}` and exits `0` without
    invoking `cm init`, `cm find`, or `cm report`.
-   `[scan.sh:${#FILES[@]} -gt ${MAX_FILES}]`: Logs a warning and truncates
    `FILES` to the first `MAX_FILES` (`CM_MAX_FILES`) sorted entries when the
    discovered file count exceeds the cap.
-   `[scan.sh:cm report --format sarif || {...}]` /
    `[scan.sh:cm report --format table || true]`: Falls back to writing a valid
    empty SARIF 2.1.0 JSON document to `${OUTPUT}` if SARIF generation fails,
    and suppresses non-zero exit codes from the trailing table report.
-   Operational safety invariants (detailed below): execute only in a disposable
    sandbox or VM (never on a developer workstation, because `cm find -y`
    auto-approves exploit execution), do not make CodeMender a blocking
    per-commit check, and never commit service-account JSON keys (pin Workload
    Identity Federation OIDC `attribute-condition` to this repository).

## Side Effects

-   `[scan.sh:mktemp -d]` / `[scan.sh:gcloud artifacts generic download]` /
    `[scan.sh:unzip -q]` / `[scan.sh:chmod +x]` / `[scan.sh:export PATH]`: When
    `cm` is not on `PATH`, creates a temporary directory (with no cleanup trap),
    downloads the `cm` zip archive over the network from Artifact Registry
    (`--project=cmoc-prod`, `--location=us`,
    `--repository=codemender-cli-production`, `--package=cm`), extracts and
    marks `${TMP}/cm` executable, and prepends `${TMP}` to `PATH`.
-   `[scan.sh:mkdir -p]` / `[scan.sh:cat > "${HOME}/.codemender/config.yaml"]`:
    Creates `${HOME}/.codemender` and unconditionally creates or overwrites
    `${HOME}/.codemender/config.yaml`.
-   `[scan.sh:mapfile -t FILES]`: Spawns a process-substitution subshell that
    walks target directories on disk with `find` and `sort -u`.
-   `[scan.sh:cm init]` / `[scan.sh:cm find -y]`: Runs external `cm` binaries
    against the current working directory, incurring billed Vertex AI token
    usage and non-interactively building and executing proof-of-concept exploits
    inside CodeMender's `permissive-closed` sandbox.
-   `[scan.sh:cm report --format sarif]` / `[scan.sh:cat > "${OUTPUT}"]` /
    `[scan.sh:wc -c < "${OUTPUT}"]`: Creates or overwrites `${OUTPUT}` with
    SARIF 2.1.0 JSON (real or fallback empty SARIF) and reads back its byte
    count.
-   `[scan.sh:cm --version]` / `[scan.sh:log]` / `[scan.sh:printf]` /
    `[scan.sh:cm report --format table]` / `[scan.sh:echo ... >&2]`: Runs
    `cm --version 2>/dev/null || echo unknown` on every invocation (even when
    zero scannable files are found), writes ANSI-colored progress logs, scanned
    file lists, and tabular findings to stdout, and writes usage or platform
    errors to stderr.

## Verification

-   Run: `pytest`

## Why this is not a per-commit gate

The blog announcement says CodeMender "can integrate with existing CI/CD
workflows". In practice, as of 2026-09-15, that means: run the `cm` binary in
your own container and emit SARIF. There is **no GitHub Action, no GitHub App,
no Cloud Build integration and no customer-facing REST API**.

Four further constraints shaped the design here:

| Constraint | Consequence |
| --- | --- |
| Allowlist-gated Public Preview | Cannot be a required check — access can lapse |
| Billed per Vertex AI token | Running on every push would be costly and mostly redundant |
| Docs recommend 10–50 files per scan | Whole-repo scanning is discouraged |
| Executes real exploits | Needs a disposable sandbox, never a workstation |
| Terms permit evaluation only, not production use | Cannot be load-bearing |

So the **blocking** gate is CodeQL, OSV-Scanner, Ruff `S`, Trivy and zizmor.
CodeMender runs as a **deep scan**: weekly, on demand, or on a pull request
labelled `codemender` — where it scans only that PR's changed files, which fits
the 10–50 file guidance naturally.

## Enabling it

### 1. Get the GCP project allowlisted

The gate is the **project number**, not the repository or user. Request Public
Preview allowlisting for your GCP project number through the
[CodeMender documentation](https://docs.cloud.google.com/gemini-enterprise-agent-platform/codemender)
or your Google Cloud account team before enabling the workflow.

### 2. Prepare the project

```bash
gcloud services enable aiplatform.googleapis.com cloudresourcemanager.googleapis.com \
  --project YOUR_PROJECT_ID
```

Billing must be enabled — CodeMender bills as ordinary Vertex AI token usage
(\$0.75/1M input, \$3.75/1M output until 2026-12-31, doubling after). There is
no separate SKU or licence.

### 3. Set up Workload Identity Federation

There is deliberately **no service-account JSON key** in this repository; a key
in a public repo would be exposed to every fork PR.

```bash
PROJECT_ID=YOUR_PROJECT_ID
PROJECT_NUMBER=YOUR_PROJECT_NUMBER
REPO=google/quota-monitoring-solution

gcloud iam service-accounts create codemender-ci \
  --project "$PROJECT_ID" --display-name "CodeMender CI"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member "serviceAccount:codemender-ci@${PROJECT_ID}.iam.gserviceaccount.com" \
  --role roles/aiplatform.user

gcloud iam workload-identity-pools create github \
  --project "$PROJECT_ID" --location global --display-name "GitHub Actions"

gcloud iam workload-identity-pools providers create-oidc github \
  --project "$PROJECT_ID" --location global \
  --workload-identity-pool github \
  --display-name "GitHub" \
  --issuer-uri "https://token.actions.githubusercontent.com" \
  --attribute-mapping "google.subject=assertion.sub,attribute.repository=assertion.repository" \
  --attribute-condition "assertion.repository == '${REPO}'"

gcloud iam service-accounts add-iam-policy-binding \
  "codemender-ci@${PROJECT_ID}.iam.gserviceaccount.com" \
  --project "$PROJECT_ID" \
  --role roles/iam.workloadIdentityUser \
  --member "principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/github/attribute.repository/${REPO}"
```

> The `attribute-condition` pinning the provider to this exact repository is
> essential. Without it, any GitHub repository in the world could mint tokens
> for this service account.

### 4. Set the repository variables

These are **variables**, not secrets — none of them is sensitive, and keeping
them visible makes the configuration auditable.

```bash
gh variable set CODEMENDER_ENABLED --body "true"
gh variable set GCP_PROJECT_ID     --body "YOUR_PROJECT_ID"
gh variable set GCP_SERVICE_ACCOUNT --body "codemender-ci@YOUR_PROJECT_ID.iam.gserviceaccount.com"
gh variable set GCP_WORKLOAD_IDENTITY_PROVIDER \
  --body "projects/YOUR_PROJECT_NUMBER/locations/global/workloadIdentityPools/github/providers/github"
```

Until `CODEMENDER_ENABLED` is `true`, every job in the workflow no-ops with an
explanatory message rather than failing.

### 5. Create the opt-in label

```bash
gh label create codemender \
  --description "Run a CodeMender deep scan on this PR's changed files" \
  --color 1a73e8
```

## Running it

```bash
# On demand, against a specific path
gh workflow run codemender.yml -f paths="collector/sources" -f model="gemini-3.7-flash"

# On a pull request: add the label
gh pr edit <N> --add-label codemender
```

Findings appear under **Security → Code scanning** with the `codemender`
category, and the raw SARIF is retained as a build artifact for 30 days.

## Running it locally

Do **not** run this on your developer workstation — CodeMender builds and
launches working exploits. Use a disposable VM:

```bash
gcloud compute instances create codemender-sandbox \
  --project YOUR_PROJECT_ID --zone us-west1-a \
  --machine-type e2-highmem-4 \
  --image-family debian-12 --image-project debian-cloud \
  --no-address                              # egress via Cloud NAT only

gcloud compute ssh codemender-sandbox --tunnel-through-iap --zone us-west1-a
```

Then on the VM:

```bash
gcloud auth application-default login
git clone https://github.com/google/quota-monitoring-solution
cd quota-monitoring-solution
bash security/codemender/scan.sh findings.sarif collector
```

## Notes and gotchas

-   **`vcs.type` must be set** in `~/.codemender/config.yaml` or scans fail.
    `scan.sh` writes this for you.
-   **The default extension include list omits YAML, JSON, shell and IaC
    files.** They are skipped silently, which is indistinguishable from "no
    findings". `scan.sh` adds them back.
-   **Sandbox networking is all-or-nothing** (`permissive-closed` or
    `permissive-open`) — there is no domain allowlist. Pre-install dependencies
    before scanning, or `build.command` will fail.
-   `cm report --format sarif` is the only integration surface; everything else
    in this directory exists to feed it.
-   Sessions are retained at most 7 days. Source code is never used for training
    and never leaves the runner — the agent does not clone your repo
    server-side.

## Related

-   Sibling product, **no allowlist required**: the
    [SecureCoder IDE extension](https://open-vsx.org/extension/Google/securecoder),
    which works in VS Code–compatible and agentic IDEs.
-   Announcement:
    [Find and fix software vulnerabilities with CodeMender](https://cloud.google.com/blog/products/identity-security/find-and-fix-software-vulnerabilities-with-codemender)

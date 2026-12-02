# security

## Overview

Groups repository security tooling and deep-scan integration wrappers. This
directory contains no direct source files; it delegates execution and
configuration contracts to its child security integration packages.

## Subdirectories & Boundaries

-   `codemender`: [./codemender/README.md](./codemender/README.md) - CodeMender
    deep-scan integration wrapper (`[scan.sh:#!/usr/bin/env bash]`) that
    auto-installs the `cm` CLI if absent, writes
    `${HOME}/.codemender/config.yaml` with `vcs.type: git` and
    `sandbox.network.profile: permissive-closed`, bounds target files via
    `CM_MAX_FILES` (default `50`), runs `cm init` and `cm find -y`, emits a
    SARIF 2.1.0 report (`OUTPUT`) with an empty-SARIF fallback, and documents
    GCP allowlisting, Workload Identity Federation, and disposable-sandbox
    setup.

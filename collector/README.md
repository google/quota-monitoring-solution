# collector

## Overview

Core quota monitoring collector package (`qms` CLI entry point via
`collector.cli:main`). Defines the quota domain data model (`model.py`),
interval/scope/custom-dimension normalization rules (`normalise.py`), daily
usage-to-limit rollup engine (`rollup.py`), threshold breach evaluation and
webhook alerting (`alerts.py`), BigQuery identifier validation (`bqnames.py`),
and parallel collection/backfill/verification/view orchestration (`cli.py`).
Delegates GCP API reads to `./sources/README.md` and BigQuery persistence/views
to `./sinks/README.md`.

## Interface

### Child Subdirectories

-   [sinks](./sinks/README.md): BigQuery persistence and analytical view
    provisioning (`TABLE_ID`, `DEFAULT_LOCATION`, `SCHEMA`, `Placement`,
    `BigQuerySink` with `ensure_table`/`write`/`delete_days`, `ORDER`,
    `ensure_views`).
-   [sources](./sources/README.md): GCP API data-source clients
    (`CloudQuotasSource`, `HierarchySource`, `ProjectNode`, `MonitoringSource`,
    `RangePoint`, `RecommenderSource`, `QuotaRecommendation`,
    `enrich_rollups_with_recommendations`).

### Alerts (`alerts.py`)

-   `[alerts.py:DEFAULT_THRESHOLD]`: Float constant `0.80` default utilization
    alert threshold.
-   `[alerts.py:UNLIMITED_LIMIT_THRESHOLD]`: Float constant `1e18` shared
    unlimited quota sentinel across collector and dashboard.
-   `[alerts.py:ALLOWED_ALERT_THRESHOLDS]`: Tuple `(0.50, 0.70, 0.80, 0.90,
    0.95)` of supported alert threshold presets.
-   `[alerts.py:MAX_NOTIFICATION_CHANNELS]`: Integer constant `25` matching the
    Cloud Monitoring per-policy channel limit.
-   `[alerts.py:ALERT_POLICY_DURATION]`,
    `[alerts.py:ALERT_POLICY_EVALUATION_INTERVAL]`,
    `[alerts.py:ALERT_POLICY_AUTO_CLOSE]`: Cloud Monitoring AlertPolicy defaults
    (`"300s"`, `"60s"`, `"86400s"`).
-   `[alerts.py:QMS_LABEL_MANAGED_BY]`, `[alerts.py:QMS_LABEL_MANAGED_BY_VALUE]`,
    `[alerts.py:QMS_LABEL_QUOTA_KEY]`, `[alerts.py:QMS_LABEL_THRESHOLD_PCT]`,
    `[alerts.py:QMS_LABEL_LIMIT_VALUE]`: Canonical Cloud Monitoring `userLabels`
    keys and `"qms"` value.
-   `[alerts.py:ThresholdBreach]`: Frozen dataclass with fields `project_id`,
    `service`, `quota_metric`, `limit_name`, `location`, `quota_class`,
    `usage_date_utc`, `daily_peak_usage`, `limit_value`, `peak_ratio`.
-   `[alerts.py:normalize_quota_identity]`: Normalizes `(project_id, service,
    quota_metric, limit_name, location)` with blank `location` defaulting to
    `"global"`.
-   `[alerts.py:quota_alert_key]`: Deterministic 16-char lowercase hex SHA-256
    digest over the canonical JSON array of normalized identity fields.
-   `[alerts.py:finite_limit_int]`, `[alerts.py:is_unlimited_limit]`:
    Type-narrowing positive integer limit parser (returning `None` when
    `is_unlimited` is truthy or `limit_value` is `None`/bool/non-finite/
    `round(limit_value) <= 0`/`>= 1e18`) and boolean convenience wrapper.
-   `[alerts.py:normalize_alert_threshold]`: Validates threshold against
    `ALLOWED_ALERT_THRESHOLDS` (`TypeError` for `bool`, `ValueError` otherwise).
-   `[alerts.py:normalize_project_channel_name]`,
    `[alerts.py:validate_notification_channels]`: Validates, deduplicates,
    normalizes numeric `project_number` prefixes to `project_id`, and caps
    Cloud Monitoring Notification Channel resource names at 25.
-   `[alerts.py:evaluate_breaches]`: Function `evaluate_breaches(rows:
    list[DailyRollup], *, threshold: float = DEFAULT_THRESHOLD) ->
    list[ThresholdBreach]`.
-   `[alerts.py:emit_alert_summary]`: Function `emit_alert_summary(breaches:
    list[ThresholdBreach], *, threshold: float = DEFAULT_THRESHOLD, webhook_url:
    str = "", dashboard_url: str = "") -> dict`.
-   `[alerts.py:build_console_promql]`: Function `build_console_promql(*,
    project_id, quota_metric, location, quota_class, interval_seconds,
    limit_value, threshold=DEFAULT_THRESHOLD, include_comment=True) -> str`.
-   `[alerts.py:build_alert_policy_payload]`: Builds a validated Cloud
    Monitoring v3 `AlertPolicy` dict (`displayName`, `combiner="OR"`,
    `enabled=True`, `conditions[0].conditionPrometheusQueryLanguage`,
    `alertStrategy.autoClose`, `userLabels`, `documentation`, and optional
    `notificationChannels`).
-   `[alerts.py:gcloud_alert_command_prefix]`,
    `[alerts.py:build_gcloud_alert_command]`: Builds the validated GA
    `gcloud monitoring policies create --project="..." --policy-from-file=-`
    invocation prefix and full heredoc command for a `project_id` and
    `policy_payload`.

### BigQuery Identifier Validation (`bqnames.py`)

-   `[bqnames.py:validate_project]`: Function
    `validate_project(project: str) -> str` validating a GCP project ID.
-   `[bqnames.py:validate_name]`: Function `validate_name(name: str) -> str`
    validating a BigQuery dataset, table, or view identifier.
-   `[bqnames.py:qualified]`: Function
    `qualified(project: str, dataset: str, name: str) -> str` returning
    validated `"{project}.{dataset}.{name}"`.

### CLI & Pipeline Orchestration (`cli.py`)

-   `[cli.py:DEFAULT_COLLECTOR_WORKERS]`: Integer concurrency default
    initialized from env var `QMS_COLLECTOR_WORKERS` (default `8`).
-   `[cli.py:utc_midnight]`: Function
    `utc_midnight(offset_days: int = 0) -> dt.datetime`.
-   `[cli.py:gather]`: Function `gather(*, projects, billing_project, days,
    max_workers=None) -> tuple[UsageBundle, dict[tuple[str, str],
    list[QuotaDefinition]]]`.
-   `[cli.py:active_services]`: Function
    `active_services(bundle: UsageBundle) -> set[tuple[str, str]]`.
-   `[cli.py:active_locations]`: Function
    `active_locations(bundle: UsageBundle) -> set[tuple[str, str]]`.
-   `[cli.py:enrich_rollups]`: Function `enrich_rollups(rows, bundle, *,
    billing_project, max_workers=None) -> list[QuotaRecommendation]`.
-   `[cli.py:enrich_placements]`: Function `enrich_placements(projects,
    placements, *, billing_project, max_workers=None) -> dict[str, Placement]`.
-   `[cli.py:cmd_collect]`: Function
    `cmd_collect(args: argparse.Namespace) -> int`.
-   `[cli.py:cmd_verify]`: Function
    `cmd_verify(args: argparse.Namespace) -> int`.
-   `[cli.py:summarise]`: Function `summarise(rows: list[DailyRollup], *,
    placements: dict[str, Placement] | None = None) -> None`.
-   `[cli.py:cmd_views]`: Function `cmd_views(args: argparse.Namespace) -> int`.
-   `[cli.py:resolve_projects]`: Function `resolve_projects(args:
    argparse.Namespace) -> tuple[list[str], dict[str, Placement]]`.
-   `[cli.py:build_parser]`: Function
    `build_parser() -> argparse.ArgumentParser` for `prog="qms"` defining global
    flags `--billing-project` (`dest="host_project"`, `QMS_PROJECT`, default
    `""`), `--organization` (`QMS_ORG`, default `""`), `--projects`
    (`nargs="*"`, default `None`), `--dataset` (`QMS_DATASET`, default
    `"quota_monitoring"`), `--bq-location` (`QMS_BQ_LOCATION`, default `"US"`),
    `--days` (`int`, default `30`), `--alert-threshold` (`float`,
    `QMS_ALERT_THRESHOLD`, default `0.80`), `--alert-webhook-url`
    (`QMS_ALERT_WEBHOOK_URL`, default `""`), `-v`/`--verbose`, and required
    subcommands:
    -   `collect` (`--dry-run`; sets `days=2`, `func=cmd_collect` — note:
        `set_defaults(days=2)` overrides a leading top-level `--days <N>` flag;
        use `backfill` for custom `--days` windows)
    -   `backfill` (`--dry-run`; `func=cmd_collect`)
    -   `verify` (`--limit` int default `20`, `--filter` default `""`;
        `func=cmd_verify`)
    -   `views` (`func=cmd_views`)
-   `[cli.py:main]`: CLI entry point
    `main(argv: list[str] | None = None) -> int`.

### Domain Model (`model.py`)

-   `[model.py:INT64_MAX]`: Constant `9223372036854775807`.
-   `[model.py:UNLIMITED_THRESHOLD]`: Constant `9e18` (float64-tolerant
    unlimited limit threshold).
-   `[model.py:QuotaClass]`: Enum (`ALLOCATION="ALLOCATION"`, `RATE="RATE"`,
    `RATEV2="RATEV2"`, `CONCURRENT="CONCURRENT"`).
-   `[model.py:LimitScope]`: Enum (`PROJECT`, `REGION`, `ZONE`, `USER`,
    `ORGANIZATION`, `FOLDER`, `OTHER`) with property
    `comparable_to_project_usage -> bool` (`True` for `PROJECT`, `REGION`,
    `ZONE`, `ORGANIZATION`, `FOLDER`; `False` for `USER`, `OTHER`).
-   `[model.py:IntervalSource]`: Enum (`CLOUD_QUOTAS="cloud_quotas"`,
    `HEURISTIC="heuristic"`, `NOT_APPLICABLE="not_applicable"`,
    `UNKNOWN="unknown"`).
-   `[model.py:DataQualityFlag]`: Enum (`UNKNOWN_INTERVAL`,
    `HEURISTIC_INTERVAL`, `LIMIT_MISSING`, `LIMIT_NON_POSITIVE`,
    `LIMIT_UNLIMITED`, `LIMIT_SCOPE_NOT_COMPARABLE`, `LIMIT_NOT_PRECISE`,
    `RATIO_IMPLAUSIBLE`, `USAGE_WITHOUT_LIMIT`, `LIMIT_DISAGREES_WITH_METRIC`).
-   `[model.py:QuotaKey]`: Frozen dataclass (`project_id`, `service`,
    `quota_metric`, `limit_name`, `location`) with method
    `as_tuple() -> tuple[str, ...]`.
-   `[model.py:UsageKey]`: Frozen dataclass (`project_id`, `service`,
    `quota_metric`, `location`).
-   `[model.py:QuotaDefinition]`: Frozen dataclass (`service`, `quota_id`,
    `quota_metric`, `quota_class`, `interval_seconds`, `interval_source`,
    `scope`, `dimensions=()`, `is_precise=True`, `metric_unit=None`,
    `display_name=None`, `container_type="PROJECT"`, `values_by_location={}`)
    with method `value_for(location: str) -> int | None`.
-   `[model.py:UsageSample]`: Frozen dataclass (`key: UsageKey`,
    `observed_at: datetime`, `value: float`, `window_seconds: int | None`).
-   `[model.py:DailyRollup]`: Mutable dataclass (`key: QuotaKey`,
    `usage_date_utc: date`, `usage_date_local: date | None`,
    `window_boundary: str`, `quota_class: QuotaClass`,
    `interval_seconds: int | None`, `interval_source: IntervalSource`,
    `scope: LimitScope`, `current_usage: float | None`,
    `daily_peak_usage: float | None`, `limit_value: int | None`,
    `is_unlimited: bool`, `is_precise: bool`,
    `flags: list[DataQualityFlag] = []`,
    `has_active_recommendation: bool = False`,
    `is_auto_adjustable: bool | None = None`,
    `allows_quota_increase_request: bool | None = None`) with properties
    `comparable -> bool`, `current_ratio -> float | None`, and
    `peak_ratio -> float | None`.

### Normalization (`normalise.py`)

-   `[normalise.py:PLAUSIBILITY_CEILING]`: Constant `2.0`.
-   `[normalise.py:CUSTOM_DIMENSION_QUOTA_METRICS]`: Mapping of 4 Compute Engine
    base quota metrics (`compute.googleapis.com/cpus_per_vm_family`,
    `compute.googleapis.com/gpus_per_gpu_family`,
    `compute.googleapis.com/local_ssd_total_storage_per_vm_family`,
    `compute.googleapis.com/tpus_per_tpu_family`) to their hardware family
    dimension labels (`"vm_family"`, `"gpu_family"`, `"tpu_family"`).
-   `[normalise.py:CUSTOM_DIMENSION_LABELS]`: Tuple
    `("vm_family", "gpu_family", "tpu_family")`.
-   `[normalise.py:parse_refresh_interval]`: Function
    `parse_refresh_interval(raw: str | None) -> int | None`.
-   `[normalise.py:infer_interval_from_limit_name]`: Function
    `infer_interval_from_limit_name(limit_name: str | None) -> int | None`.
-   `[normalise.py:resolve_interval]`: Function `resolve_interval(*,
    quota_class: QuotaClass, refresh_interval: str | None, limit_name: str |
    None) -> tuple[int | None, IntervalSource]`.
-   `[normalise.py:classify_quota]`: Function `classify_quota(refresh_interval:
    str | None, is_precise: bool) -> QuotaClass`.
-   `[normalise.py:is_unlimited]`: Function
    `is_unlimited(limit: float | None) -> bool`.
-   `[normalise.py:infer_scope]`: Function `infer_scope(*, dimensions:
    tuple[str, ...] | list[str] | None, limit_name: str | None, container_type:
    str = "PROJECT") -> LimitScope`.
-   `[normalise.py:scale_usage_to_interval]`: Function
    `scale_usage_to_interval(usage: float, *, measured_over_seconds: int,
    limit_interval_seconds: int) -> float`.
-   `[normalise.py:classify_limit]`: Function `classify_limit(limit: float |
    None, *, scope: LimitScope, is_precise: bool = True) ->
    list[DataQualityFlag]`.
-   `[normalise.py:interval_flags]`: Function
    `interval_flags(source: IntervalSource) -> list[DataQualityFlag]`.
-   `[normalise.py:plausibility_flags]`: Function
    `plausibility_flags(ratio: float | None) -> list[DataQualityFlag]`.
-   `[normalise.py:format_custom_dimension_metric]`: Function
    `format_custom_dimension_metric(base_metric: str, family_value: str) -> str`.
-   `[normalise.py:format_custom_dimension_quota_id]`: Function
    `format_custom_dimension_quota_id(base_quota_id: str, family_value: str) ->
    str`.
-   `[normalise.py:split_custom_dimension_metric]`: Function
    `split_custom_dimension_metric(quota_metric: str) -> tuple[str, str, str] |
    None`.

### Rollup Engine (`rollup.py`)

-   `[rollup.py:PACIFIC]`: Constant `dt.timezone(dt.timedelta(hours=-8))`.
-   `[rollup.py:UsageBundle]`: Frozen dataclass (`allocation_peaks`,
    `rate_daily_totals`, `rate_minute_peaks`, each `list[UsageSample]`).
-   `[rollup.py:build_rollups]`: Function `build_rollups(usage: UsageBundle,
    definitions_by_service: dict[tuple[str, str], list[QuotaDefinition]]) ->
    list[DailyRollup]`.

## Invariants

-   `[alerts.py:evaluate_breaches]`, `[alerts.py:ThresholdBreach]`:
    `ThresholdBreach` is frozen; `evaluate_breaches` keeps only rows with
    `comparable=True`, non-`None` `peak_ratio`, and non-`None`/non-zero
    `limit_value`, deduplicates by `row.key.as_tuple()` keeping the latest
    `usage_date_utc`, emits breaches where `peak_ratio >= threshold` with
    `peak_ratio` rounded to 4 decimals, and sorts deterministically by
    `(-peak_ratio, project_id, quota_metric)`.
-   `[alerts.py:emit_alert_summary]`, `[alerts.py:_post_webhook_digest]`: Emits
    `event="QMS_QUOTA_THRESHOLD_SUMMARY"` with `severity="WARNING"` when
    breaches exist else `"INFO"`, caps serialized `breaches` at 50 items
    (reporting full `breach_count`), posts webhooks only when both `breaches`
    and `webhook_url` are non-empty, accepts only `http`/`https` webhook URLs
    with a non-empty netloc, caps webhook digests at 15 lines with overflow
    count, uses `timeout=10`, and returns `False` on
    `requests.RequestException`.
-   `[alerts.py:build_console_promql]`, `[alerts.py:build_alert_policy_payload]`,
    `[alerts.py:build_gcloud_alert_command]`: Defaults empty `location` to
    `"global"` and empty `quota_class` to `"RATE"`, escapes PromQL label
    literals, coerces `interval_seconds` to positive `int` (default `60` when
    missing or `<= 0`), selects PromQL in order: custom-dimension
    (`compute.googleapis.com/quota/{suffix}/usage` on
    `compute.googleapis.com/Location`), `ALLOCATION`
    (`serviceruntime.googleapis.com/quota/allocation/usage` on
    `consumer_quota`), else `RATE`
    (`serviceruntime.googleapis.com/quota/rate/net_usage` `increase` over
    `{n}d` for day multiples `>= 86400`, `{interval}s` for `60 < interval <
    86400` or non-day multiples `> 86400`, and `1m` for `<= 60` with
    `/ round(60 / interval, 4)` when `< 60`); appends threshold comparison only
    when `not is_unlimited_limit(limit_value)` using `round(float(limit_value))`
    and omits `# ...` comments when `include_comment=False`.
    `build_alert_policy_payload` rejects unlimited/non-positive limits, invalid
    thresholds, malformed `project_id`, and cross-project or `> 25` channels,
    and attaches `QMS_DASHBOARD_URL` links only when validated as `http(s)`.
-   `[bqnames.py:validate_project]`, `[bqnames.py:validate_name]`,
    `[bqnames.py:qualified]`: Enforces `fullmatch` against
    `[bqnames.py:_PROJECT]` (`[a-z][a-z0-9-]{4,28}[a-z0-9]`) for project IDs and
    `[bqnames.py:_NAME]` (`[A-Za-z0-9_]{1,1024}`) for dataset/table/view names,
    raising `ValueError` on invalid input before composing
    `project.dataset.name`.
-   `[cli.py:DEFAULT_COLLECTOR_WORKERS]`, `[cli.py:_parallel_map]`: Parses
    `QMS_COLLECTOR_WORKERS` as `int` at import time (no CLI `--workers` flag);
    `_parallel_map` clamps workers `>= 1`, runs sequentially when
    `len(items) <= 1` or `workers == 1`, caps pool size to
    `min(workers, len(items))`, and preserves input order.
-   `[cli.py:_collect_project_monitoring]`, `[cli.py:gather]`,
    `[cli.py:active_locations]`, `[cli.py:enrich_rollups]`,
    `[cli.py:enrich_placements]`: Per-project monitoring errors are caught
    broadly and return `([], [], [])` so one project cannot abort multi-project
    runs; `gather` queries `[utc_midnight(days), utc_midnight(0)]` (UTC-aware
    midnight) and fans Cloud Quotas calls strictly over sorted
    `active_services(bundle)`; `active_locations` normalizes blank locations to
    `"global"` and always adds `(project_id, "global")`; `enrich_rollups` skips
    API calls if `rows` or `active_locations(bundle)` is empty;
    `enrich_placements` returns a new dict with a `Placement` entry for every
    project in `projects`.
-   `[cli.py:_collect_enriched_rollups]`, `[cli.py:resolve_projects]`,
    `[cli.py:cmd_collect]`, `[cli.py:cmd_verify]`, `[cli.py:build_parser]`,
    `[cli.py:main]`: Pipeline stages run in strict order: `resolve_projects` ->
    `enrich_placements` -> `gather` -> `build_rollups` -> `enrich_rollups`.
    Project resolution precedence is `--projects` -> `--organization` ->
    `[args.host_project]`. `cmd_collect` executes `summarise`,
    `evaluate_breaches`, and `emit_alert_summary` before checking `--dry-run`,
    skipping only BigQuery writes (`ensure_table` -> `delete_days` -> `write`)
    on dry runs. `cmd_verify` deduplicates by `row.key.as_tuple()` keeping the
    latest `usage_date_utc`, sorts by
    `(peak_ratio is None, -(peak_ratio or 0))`, applies case-insensitive
    `--filter` on `quota_metric` or `limit_name`, and truncates to `--limit`.
    `main` requires a subcommand and non-empty `--billing-project`/`QMS_PROJECT`
    (else `parser.error` exits `2`); subcommands return `0`.
-   `[model.py:QuotaDefinition.value_for]`, `[model.py:DailyRollup.comparable]`,
    `[model.py:_ratio]`: `value_for` checks exact
    `location in values_by_location` first (returning `None` if explicitly
    mapped to `None`) and falls back to `values_by_location.get("global")` only
    on missing key. `comparable` is blocked strictly by `{LIMIT_MISSING,
    LIMIT_NON_POSITIVE, LIMIT_UNLIMITED, LIMIT_SCOPE_NOT_COMPARABLE,
    UNKNOWN_INTERVAL, USAGE_WITHOUT_LIMIT}` (not `HEURISTIC_INTERVAL`,
    `LIMIT_NOT_PRECISE`, `RATIO_IMPLAUSIBLE`, or `LIMIT_DISAGREES_WITH_METRIC`).
    `current_ratio` and `peak_ratio` return `None` when not comparable,
    `usage is None`, `limit_value is None`, `is_unlimited`, or
    `limit_value <= 0`.
-   `[normalise.py:parse_refresh_interval]`,
    `[normalise.py:infer_interval_from_limit_name]`,
    `[normalise.py:resolve_interval]`, `[normalise.py:classify_quota]`:
    `parse_refresh_interval` takes text after the last `"/"`, matches
    `_INTERVAL_RE` against `_UNIT_SECONDS` (`1`, `60`, `3600`, `86400`),
    defaults omitted count to `1`, and rejects `count <= 0`.
    `infer_interval_from_limit_name` strips `"_"`/`"-"` and applies
    `_LIMIT_NAME_HEURISTICS` in fixed precedence (`per(\d+)seconds?`,
    `perhalfminute=30`, `perminute=60`, `perhour=3600`, `perday=86400`,
    `persecond=1`, `perweek=604800`, `permonth=2592000`). `resolve_interval`
    resolves `ALLOCATION`/`CONCURRENT -> (None, NOT_APPLICABLE)`, else
    `CLOUD_QUOTAS` -> `HEURISTIC` -> `(None, UNKNOWN)`. `classify_quota` returns
    `RATE` iff `parse_refresh_interval(refresh_interval) is not None`, else
    `ALLOCATION` (ignoring `is_precise`).
-   `[normalise.py:is_unlimited]`, `[normalise.py:infer_scope]`,
    `[normalise.py:scale_usage_to_interval]`, `[normalise.py:classify_limit]`,
    `[normalise.py:interval_flags]`, `[normalise.py:plausibility_flags]`:
    `is_unlimited` is `True` iff `limit is not None` and (`limit < 0` or
    `float(limit) >= UNLIMITED_THRESHOLD`). `infer_scope` applies strict 6-step
    precedence: `dimensions` (`user` -> `USER`, `zone` -> `ZONE`,
    `region`/`regional_location` -> `REGION`) -> `limit_name` `_USER_TOKENS` ->
    `container_type` (`ORGANIZATION`, `FOLDER`) -> `limit_name`
    (`perzone`/`perregion`/`perproject`) -> any other non-empty `dimensions` ->
    `OTHER` -> default `PROJECT`. `scale_usage_to_interval` raises `ValueError`
    if either interval `<= 0`. `classify_limit` short-circuits to
    `[LIMIT_MISSING]` when `limit is None`, otherwise flags `LIMIT_UNLIMITED`
    (else `LIMIT_NON_POSITIVE` for `limit == 0`), `LIMIT_SCOPE_NOT_COMPARABLE`,
    and `LIMIT_NOT_PRECISE`. `plausibility_flags` flags `RATIO_IMPLAUSIBLE`
    strictly when `ratio > PLAUSIBILITY_CEILING` (`2.0`).
-   `[normalise.py:format_custom_dimension_metric]`,
    `[normalise.py:format_custom_dimension_quota_id]`,
    `[normalise.py:split_custom_dimension_metric]`: Trims and uppercases
    `family_value` to append `/{FAMILY}` (leaving base unchanged if empty);
    `split_custom_dimension_metric` matches `CUSTOM_DIMENSION_QUOTA_METRICS`
    prefixes and returns `(base_metric, dim_label, family)` iff `family` is
    non-empty and contains no `"/"`.
-   `[rollup.py:build_rollups]`, `[rollup.py:_index_definitions]`,
    `[rollup.py:_accumulate]`, `[rollup.py:_Accumulator.observe]`,
    `[rollup.py:_rescale]`, `[rollup.py:_record_unmatched]`,
    `[rollup.py:_finalise]`, `[rollup.py:_pacific_date]`: Runs three fixed
    passes ignoring `sample.window_seconds`: `allocation_peaks` -> `ALLOCATION`/
    `CONCURRENT` (`measured_over=None`), `rate_daily_totals` -> `RATE` with
    `interval_seconds >= 3600` (`measured_over=86400`), `rate_minute_peaks` ->
    `RATE` with `interval_seconds < 3600` (`measured_over=60`) (`RATEV2` and
    `RATE` with `interval_seconds is None` match none). On exact lookup miss,
    specializes matching custom-dimension base definitions via
    `split_custom_dimension_metric`; records unmatched rows (with
    `limit_name=""`, `quota_class=ALLOCATION`, `scope=OTHER`,
    `limit_value=None`) only when no candidates exist at all. Buckets by
    `(QuotaKey, utc_day)` tracking `peak = max(peak, value)` and latest
    `current` (`at >= current_at`), rescaling only when `measured_over` and
    `definition.interval_seconds` differ. `_finalise` orders flags
    (`USAGE_WITHOUT_LIMIT`, `interval_flags`, `classify_limit`, then
    `plausibility_flags(row.peak_ratio)`), sets `window_boundary="US/Pacific"`
    when `interval_seconds == 86400` else `"UTC"`, and `_pacific_date` returns
    the UTC `day` unchanged for daily quotas (without applying `PACIFIC`) or
    `None` otherwise.

## Side Effects

-   `[alerts.py:emit_alert_summary]`, `[alerts.py:_post_webhook_digest]`: Prints
    a single-line sorted-key JSON summary (`QMS_QUOTA_THRESHOLD_SUMMARY`) to
    stdout, sends HTTP POST JSON `{"text": ...}` to `webhook_url` (`timeout=10`)
    when breaches exist, and emits warnings to logger `qms.alerts`.
-   `[cli.py:DEFAULT_COLLECTOR_WORKERS]`, `[cli.py:build_parser]`,
    `[cli.py:cmd_collect]`: Reads environment variables `QMS_COLLECTOR_WORKERS`,
    `QMS_PROJECT`, `QMS_ORG`, `QMS_DATASET`, `QMS_BQ_LOCATION`,
    `QMS_ALERT_THRESHOLD`, `QMS_ALERT_WEBHOOK_URL`, and `QMS_DASHBOARD_URL`.
-   `[cli.py:main]`: Configures root Python logging via `logging.basicConfig`
    (`DEBUG` if `-v`/`--verbose` else `INFO`) and may exit via `parser.error()`
    or `sys.exit(main())`.
-   `[cli.py:resolve_projects]`, `[cli.py:gather]`,
    `[cli.py:enrich_placements]`, `[cli.py:enrich_rollups]`: Spawns
    `ThreadPoolExecutor` worker pools and calls external GCP APIs via
    `HierarchySource`, `MonitoringSource`, `CloudQuotasSource`, and
    `RecommenderSource`; mutates `DailyRollup` rows in place via
    `enrich_rollups_with_recommendations`; logs progress/errors to logger `qms`.
-   `[cli.py:cmd_collect]`, `[cli.py:cmd_verify]`, `[cli.py:summarise]`,
    `[cli.py:cmd_views]`: Prints summaries, verification tables, and view counts
    to stdout; unless `--dry-run`, `cmd_collect` mutates BigQuery
    (`ensure_table`, `delete_days`, `write` via `BigQuerySink`); `cmd_views`
    instantiates `google.cloud.bigquery.Client` and recreates all 6 BigQuery
    views via `ensure_views`.
-   `[rollup.py:_LOG]`: Calls `logging.getLogger(__name__)` at module import
    time (`model.py`, `normalise.py`, and `rollup.py` perform no I/O, network,
    or caller-input mutations).

## Verification

-   Run: `pytest`

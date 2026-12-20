# collector/sinks

## Overview

Persistence layer for writing normalized daily quota rollups into BigQuery and
provisioning downstream analytical views. Manages the `quota_daily`
day-partitioned, clustered BigQuery table (`bigquery.py`) and the six SQL views
built over it (`views.py`).

## Interface

-   `[bigquery.py:TABLE_ID]`: Target BigQuery table name constant
    (`"quota_daily"`).
-   `[bigquery.py:DEFAULT_LOCATION]`: Default BigQuery dataset/client location
    read from environment variable `QMS_BQ_LOCATION` at import time (default
    `"US"`).
-   `[bigquery.py:SCHEMA]`: List of 29 `google.cloud.bigquery.SchemaField`
    definitions for `quota_daily`: `usage_date_utc` (`DATE`, `REQUIRED`),
    `usage_date_local` (`DATE`), `window_boundary` (`STRING`), `collected_at`
    (`TIMESTAMP`, `REQUIRED`), `org_id` (`STRING`), `folder_id` (`STRING`),
    `project_id` (`STRING`, `REQUIRED`), `project_number` (`STRING`), `service`
    (`STRING`, `REQUIRED`), `quota_metric` (`STRING`, `REQUIRED`), `limit_name`
    (`STRING`), `location` (`STRING`), `quota_class` (`STRING`), `limit_scope`
    (`STRING`), `interval_seconds` (`INT64`), `interval_source` (`STRING`),
    `current_usage` (`FLOAT64`), `daily_peak_usage` (`FLOAT64`), `limit_value`
    (`NUMERIC`), `is_unlimited` (`BOOL`), `is_precise` (`BOOL`), `current_ratio`
    (`FLOAT64`), `peak_ratio` (`FLOAT64`), `is_comparable` (`BOOL`), `flags`
    (`STRING`, `REPEATED`), `quota_adjuster_enabled` (`BOOL`),
    `has_active_recommendation` (`BOOL`), `is_auto_adjustable` (`BOOL`), and
    `allows_quota_increase_request` (`BOOL`).
-   `[bigquery.py:Placement]`: Frozen dataclass holding project hierarchy and
    adjuster metadata (`org_id: str | None`, `folder_id: str | None`,
    `project_number: str | None`, `quota_adjuster_enabled: bool | None = None`).
-   `[bigquery.py:BigQuerySink]`: BigQuery writer class exposing attributes
    `project_id`, `dataset`, `location`, property `table_ref -> str`, and
    methods:
    -   `__init__(project_id: str, dataset: str, *, location: str =
        DEFAULT_LOCATION) -> None`
    -   `ensure_table(*, retention_days: int = 400) -> None`
    -   `write(rows: Iterable[DailyRollup], *, collected_at: dt.datetime,
        placements: dict[str, Placement] | None = None) -> int` (consumes
        `DailyRollup` from `collector.model`)
    -   `delete_days(days: list[dt.date]) -> None`
-   `[views.py:ORDER]`: Ordered list of the 6 BigQuery view names:
    `["quota_latest", "quota_peaks", "quota_risk", "quota_movers",
    "quota_hierarchy", "quota_quality"]`.
-   `[views.py:ensure_views]`: Function `ensure_views(client: bigquery.Client,
    project_id: str, dataset: str) -> list[str]` that creates or replaces all 6
    views over `quota_daily` (qualifying names via
    `collector.bqnames.qualified`) in `ORDER` and returns the created view
    names.

## Invariants

-   `[bigquery.py:DEFAULT_LOCATION]`: Evaluated once at module import time from
    `QMS_BQ_LOCATION` (fallback `"US"`).
-   `[bigquery.py:Placement]`: Immutable (`@dataclass(frozen=True)`).
-   `[bigquery.py:BigQuerySink.table_ref]`: Always resolves to
    `"{project_id}.{dataset}.quota_daily"` using `[bigquery.py:TABLE_ID]`.
-   `[bigquery.py:BigQuerySink.ensure_table]`: Partitions `quota_daily` daily
    (`TimePartitioningType.DAY`) on `usage_date_utc` with
    `expiration_ms = retention_days * 86_400_000` (default `retention_days=400`)
    and clusters on `["project_id", "service", "quota_metric", "limit_name"]`.
    Schema evolution on existing tables is additive-only: missing columns from
    `SCHEMA` are appended via `update_table(created, ["schema"])`.
-   `[bigquery.py:BigQuerySink.write]`: Loads rows via batch NDJSON load jobs
    (`SourceFormat.NEWLINE_DELIMITED_JSON`, `WriteDisposition.WRITE_APPEND`,
    explicit `schema=SCHEMA`) rather than streaming inserts; returns `0` without
    submitting a job when `rows` is empty. Re-run partition idempotency requires
    callers to invoke `delete_days` before `write`.
-   `[bigquery.py:BigQuerySink._validated_table_ref]`: Validates
    `self.table_ref` against `[bigquery.py:_IDENTIFIER_RE]`
    (`[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}`) via `fullmatch` before SQL
    interpolation in `delete_days`, raising `ValueError` on mismatch.
-   `[bigquery.py:BigQuerySink.delete_days]`: Returns immediately on an empty
    `days` list and passes dates strictly via
    `ArrayQueryParameter("days", "DATE", days)` in
    ``DELETE FROM `{table}` WHERE usage_date_utc IN UNNEST(@days)``.
-   `[bigquery.py:_to_json]`: Serializes `usage_date_utc` and `collected_at`
    with `.isoformat()` (`usage_date_local` only when truthy), maps falsy
    `row.key.limit_name` to `None`, stringifies non-`None` `limit_value` for
    BigQuery `NUMERIC` JSON ingestion, extracts `.value` from `quota_class`,
    `scope` (as `limit_scope`), `interval_source`, and `flags` entries, writes
    `row.comparable` as `is_comparable`, and populates placement fields as
    `None` when absent.
-   `[bigquery.py:BigQuerySink]`: Contains no custom retry loops or exception
    wrappers around BigQuery API calls beyond `exists_ok=True` in `ensure_table`
    and client library defaults.
-   `[views.py:_GRAIN]`: Enforces the 5-column quota identity grain
    `(project_id, service, quota_metric, limit_name, location)` across
    `quota_latest`, `quota_peaks`, `quota_risk`, `quota_movers`, and
    `quota_quality`.
-   `[views.py:ORDER]`: Enforces SQL view dependency order: `quota_latest` and
    `quota_peaks` must be created before `quota_risk` (which inner-joins them
    `USING` the 5-column grain), and `quota_risk` before `quota_hierarchy`
    (which aggregates `quota_risk` by `org_id, folder_id, project_id`).
-   `[views.py:_definitions]`: Bounds `usage_date_utc` for partition pruning
    (`>= DATE_SUB(CURRENT_DATE(), INTERVAL 35 DAY)` in `quota_latest` and
    `quota_peaks`; `>= DATE_SUB(CURRENT_DATE(), INTERVAL 30 DAY)` in
    `quota_movers` and `quota_quality`). Filters on `is_comparable` in
    `quota_peaks`, `quota_risk` (`WHERE l.is_comparable`), `quota_movers`, and
    transitively `quota_hierarchy`; `quota_latest` omits `is_comparable` and
    deduplicates with
    `ROW_NUMBER() OVER (PARTITION BY _GRAIN ORDER BY usage_date_utc DESC) = 1`;
    `quota_quality` omits `is_comparable` and maps empty `flags` arrays to
    `['OK']`.
-   `[views.py:_definitions]`: Calculation invariants: `quota_peaks` computes 7d
    and 30d `MAX(peak_ratio)` / `MAX(daily_peak_usage)` and `COUNT(*)` as
    `observed_days`; `quota_risk` aliases `usage_date_utc` as `last_seen`,
    coalesces `has_active_recommendation` to `FALSE`, and computes
    `headroom_30d` via
    `SAFE_SUBTRACT(CAST(l.limit_value AS INT64), p.peak_usage_30d)`;
    `quota_movers` compares recent (`>= -7d`) vs baseline (`>= -28d AND < -7d`)
    `MAX(peak_ratio)` requiring non-null recent and baseline with
    `recent >= 0.05` and `SAFE_DIVIDE(recent - baseline, baseline)` as
    `relative_change`; `quota_hierarchy` counts `quotas_tracked`,
    `recommended_quotas`, `critical_30d` (`peak_ratio_30d >= 0.9`),
    `warning_30d` (`peak_ratio_30d >= 0.8 AND peak_ratio_30d < 0.9`), and
    `MAX(peak_ratio_30d)` as `worst_30d`.
-   `[views.py:_definitions]`: Derives the dataset prefix for cross-view
    references in `quota_risk` and `quota_hierarchy` via
    `table.rsplit(".", 1)[0]`, requiring a dot-qualified `table` string.
-   `[views.py:ensure_views]`: Qualifies `quota_daily` and each view ID via
    `collector.bqnames.qualified` and replaces views non-atomically via
    `delete_table(view_id, not_found_ok=True)` followed by `create_table(view)`
    with no custom retry loop.

## Side Effects

-   `[bigquery.py:DEFAULT_LOCATION]`: Reads environment variable
    `QMS_BQ_LOCATION` at module import time.
-   `[bigquery.py:BigQuerySink.__init__]`: Instantiates
    `google.cloud.bigquery.Client(project=project_id, location=location)`.
-   `[bigquery.py:BigQuerySink.ensure_table]`: Issues BigQuery metadata
    mutations via `create_dataset(..., exists_ok=True)`,
    `create_table(..., exists_ok=True)`, and conditionally
    `update_table(created, ["schema"])`, logging added columns via `_LOG.info`.
-   `[bigquery.py:BigQuerySink.write]`: Submits a BigQuery NDJSON batch load job
    (`load_table_from_file`) appending to `quota_daily`, blocks on
    `job.result()`, and logs warnings/info via `_LOG`.
-   `[bigquery.py:BigQuerySink.delete_days]`: Executes a BigQuery DML `DELETE`
    statement via `client.query(...).result()`, deleting rows matching the
    specified `usage_date_utc` dates.
-   `[views.py:ensure_views]`: Deletes and recreates all 6 BigQuery views in
    `ORDER` via `client.delete_table` and `client.create_table`, logging each
    creation via `_LOG.info`.

## Verification

-   Run: `pytest`

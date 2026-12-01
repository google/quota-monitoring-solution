# collector/sources

## Overview

GCP API data-source clients for the quota monitoring collector. Reads quota
definitions and adjuster settings from Cloud Quotas (`cloud_quotas.py`), active
project hierarchies from Cloud Resource Manager (`hierarchy.py`), time-series
quota usage and limits from Cloud Monitoring PromQL (`monitoring.py`), and
active quota recommendations from Service Limit Recommender (`recommender.py`).

## Interface

-   `[cloud_quotas.py:RETRYABLE_STATUS_CODES]`: Constant
    `frozenset({429, 500, 502, 503, 504})` of retryable HTTP/API status codes.
-   `[cloud_quotas.py:DEFAULT_MAX_RPS]`: Float rate-limit constant read from env
    var `QMS_CLOUD_QUOTAS_MAX_RPS` at import time (default `14.0`).
-   `[cloud_quotas.py:CloudQuotasError]`: `RuntimeError` subclass raised on
    non-retryable Cloud Quotas API or payload errors.
-   `[cloud_quotas.py:CloudQuotasTransientError]`: `CloudQuotasError` subclass
    raised when retryable 429/5xx or `RESOURCE_EXHAUSTED` errors persist after
    backoff.
-   `[cloud_quotas.py:build_pooled_session]`: Function
    `build_pooled_session(pool_size: int = 16) -> requests.Session` returning a
    `requests.Session` with pooled `HTTPAdapter` mounted on `https://` and
    `http://`.
-   `[cloud_quotas.py:CloudQuotasSource]`: Cloud Quotas v1/v1beta client
    exposing attributes `billing_project`, `timeout`, `max_retries`, and
    methods:
    -   `__init__(*, billing_project: str, session: requests.Session | None =
        None, timeout: int = 60, max_rps: float | None = None, max_retries:
        int = 4) -> None`
    -   `list_quota_infos(container: str, service: str) ->
        list[QuotaDefinition]`
    -   `definitions_by_quota_id(container: str, service: str) -> dict[str,
        QuotaDefinition]`
    -   `iter_all(container: str, services: list[str]) ->
        Iterator[QuotaDefinition]`
    -   `get_quota_adjuster_enabled(container: str) -> bool | None`
-   `[cloud_quotas.py:parse_value]`: Function
    `parse_value(raw: object) -> int | None` parsing arbitrary-precision integer
    quota values from raw/string inputs.
-   `[hierarchy.py:ProjectNode]`: Frozen dataclass with fields
    `project_id: str`, `project_number: str`, `display_name: str`,
    `parent: str`, `folder_id: str | None`, `org_id: str | None`,
    `ancestry: tuple[str, ...]`.
-   `[hierarchy.py:HierarchySource]`: Cloud Resource Manager v3 client exposing
    attributes `billing_project`, `timeout`, and methods:
    -   `__init__(*, billing_project: str, session: requests.Session | None =
        None, timeout: int = 60) -> None`
    -   `walk(root: str) -> list[ProjectNode]`
-   `[monitoring.py:SERVICERUNTIME]`: Constant
    `"serviceruntime.googleapis.com"`.
-   `[monitoring.py:COMPUTE_SERVICE]`: Constant `"compute.googleapis.com"`.
-   `[monitoring.py:Q_ALLOCATION_PEAK]`: PromQL query string
    `max_over_time({__name__="serviceruntime.googleapis.com/quota/allocation/usage",monitored_resource="consumer_quota"}[1d])`.
-   `[monitoring.py:Q_COMPUTE_CUSTOM_ALLOCATION_PEAK]`: PromQL query joining
    `max_over_time({__name__="compute.googleapis.com/quota/<metric_suffix>/usage",monitored_resource="compute.googleapis.com/Location"}[1d])`
    clauses with `" or "` across
    `collector.normalise.CUSTOM_DIMENSION_QUOTA_METRICS`.
-   `[monitoring.py:Q_RATE_DAILY_TOTAL]`: PromQL query string `sum by
    (project_id,service,quota_metric,location)
    (increase({__name__="serviceruntime.googleapis.com/quota/rate/net_usage",monitored_resource="consumer_quota"}[1d]))`.
-   `[monitoring.py:Q_RATE_MINUTE_PEAK]`: PromQL query string `max_over_time(sum
    by (project_id,service,quota_metric,location)
    (increase({__name__="serviceruntime.googleapis.com/quota/rate/net_usage",monitored_resource="consumer_quota"}[1m]))[1d:1m])`.
-   `[monitoring.py:Q_LIMIT_DAILY_MIN]`: PromQL query string
    `min_over_time({__name__="serviceruntime.googleapis.com/quota/limit",monitored_resource="consumer_quota"}[1d])`.
-   `[monitoring.py:PromQLError]`: `RuntimeError` subclass raised on PromQL
    transport/response failures or retry exhaustion.
-   `[monitoring.py:RangePoint]`: Frozen dataclass with fields
    `at: dt.datetime`, `value: float`.
-   `[monitoring.py:MonitoringSource]`: Cloud Monitoring PromQL reader for a
    scoping project exposing attributes `project_id`, `timeout`, `max_retries`,
    and methods:
    -   `__init__(project_id: str, *, session: requests.Session | None = None,
        timeout: int = 120, max_retries: int = 3) -> None`
    -   `query_range_daily(query: str, *, start: dt.datetime, end: dt.datetime)
        -> Iterator[tuple[dict[str, str], list[RangePoint]]]`
    -   `query_instant(query: str, *, at: dt.datetime) -> Iterator[tuple[dict,
        float]]`
    -   `allocation_daily_peaks(*, start: dt.datetime, end: dt.datetime) ->
        list[UsageSample]`
    -   `custom_dimension_daily_peaks(*, start: dt.datetime, end: dt.datetime)
        -> list[UsageSample]`
    -   `rate_daily_totals(*, start: dt.datetime, end: dt.datetime) ->
        list[UsageSample]`
    -   `rate_minute_peaks(*, start: dt.datetime, end: dt.datetime) ->
        list[UsageSample]`
    -   `active_services(*, at: dt.datetime) -> set[tuple[str, str]]`
-   `[recommender.py:RECOMMENDER_ID]`: Constant
    `"google.resourcemanager.serviceLimit.Recommender"`.
-   `[recommender.py:DEFAULT_RECOMMENDER_MAX_RPS]`: Float rate-limit constant
    read from env var `QMS_RECOMMENDER_MAX_RPS` (falling back to
    `[cloud_quotas.py:DEFAULT_MAX_RPS]`).
-   `[recommender.py:RecommenderError]`: `RuntimeError` subclass raised on
    non-retryable Recommender API/payload errors.
-   `[recommender.py:RecommenderTransientError]`: `RecommenderError` subclass
    raised when retryable HTTP or `RESOURCE_EXHAUSTED` errors persist after
    backoff.
-   `[recommender.py:QuotaRecommendation]`: Frozen dataclass with fields
    `project_id: str`, `service: str`, `quota_metric: str`, `limit_name: str`,
    `location: str`, `has_active_recommendation: bool`,
    `current_limit: int | None = None`,
    `is_auto_adjustable: bool | None = None`,
    `allows_quota_increase_request: bool | None = None`,
    `recommendation_name: str = ""`, `recommender_subtype: str = ""`,
    `state: str = "ACTIVE"`.
-   `[recommender.py:RecommenderSource]`: Thread-safe, cached, rate-limited
    client for Service Limit Recommender v1 exposing attributes
    `billing_project`, `timeout`, `max_retries`, and methods:
    -   `__init__(*, billing_project: str, session: requests.Session | None =
        None, timeout: int = 60, max_rps: float | None = None, max_retries:
        int = 4) -> None`
    -   `list_recommendations(project_id: str, location: str = "global") ->
        list[QuotaRecommendation]`
-   `[recommender.py:enrich_rollups_with_recommendations]`: Function
    `enrich_rollups_with_recommendations(rows: list[DailyRollup],
    recommendations: Iterable[QuotaRecommendation]) -> int` joining
    recommendation metadata onto `DailyRollup` rows in place and returning the
    matched row count.

## Invariants

-   `[cloud_quotas.py:DEFAULT_MAX_RPS]`: Parses `QMS_CLOUD_QUOTAS_MAX_RPS` as
    `float` once at module import time (default `14.0`).
-   `[cloud_quotas.py:build_pooled_session]`: Mounts
    `HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)` (default
    `16`) on both `https://` and `http://`.
-   `[cloud_quotas.py:CloudQuotasSource.__init__]`: Acquires ADC with scope
    `https://www.googleapis.com/auth/cloud-platform`; uses `DEFAULT_MAX_RPS`
    when `max_rps is None`, disabling throttling when `resolved_rps <= 0`;
    serializes credential refresh (`_token`) and monotonic-clock pacing
    reservation (`_throttle`, sleeping outside the lock) under `self._lock`.
-   `[cloud_quotas.py:CloudQuotasSource._get]`: Sends
    `Authorization: Bearer <token>` and
    `x-goog-user-project: <billing_project>`; retries HTTP statuses in
    `RETRYABLE_STATUS_CODES` and JSON `error` payloads with retryable `code` or
    `"RESOURCE_EXHAUSTED"` up to `max_retries` (default `4`) with exponential
    backoff starting at `0.5s` (doubling each attempt); raises
    `CloudQuotasTransientError` on exhaustion and `CloudQuotasError` on
    invalid/non-dict JSON or non-retryable errors.
-   `[cloud_quotas.py:CloudQuotasSource.list_quota_infos]`: Paginates `GET
    https://cloudquotas.googleapis.com/v1/{container}/locations/global/services/{service}/quotaInfos`
    with `pageSize=200`; caches per `(container, service)` under `self._lock`;
    returns and caches `[]` on `CloudQuotasError`, returns `[]` without caching
    on `CloudQuotasTransientError`, and lets `requests.RequestException`
    propagate.
-   `[cloud_quotas.py:CloudQuotasSource.get_quota_adjuster_enabled]`: Calls `GET
    https://cloudquotas.googleapis.com/v1beta/{container}/locations/global/quotaAdjusterSettings`;
    maps uppercased `enablement` `"ENABLED" -> True`, `"DISABLED" -> False`,
    others `-> None`; caches per `container` except on
    `CloudQuotasTransientError` (catching `CloudQuotasError` and
    `requests.RequestException` to cache `None`).
-   `[cloud_quotas.py:_detect_family_dimension]`,
    `[cloud_quotas.py:_to_definitions]`,
    `[cloud_quotas.py:_values_by_family_and_location]`: Detects hardware family
    dimensions via `CUSTOM_DIMENSION_QUOTA_METRICS` then
    `CUSTOM_DIMENSION_LABELS` in `dimensions` / `dimensionsInfos`; normalizes
    family names via `.strip().upper()` and resolves per-location values using
    strict 4-tier specificity (rank 1 empty dimensions, rank 2 location-only,
    rank 3 family-only, rank 4 location + family) where families inherit ranks
    1-2 defaults before applying ranks 3-4; emits `[base]` plus sorted
    per-family specialized `QuotaDefinition` entries.
-   `[cloud_quotas.py:_extract_locations]`,
    `[cloud_quotas.py:_values_by_location]`, `[cloud_quotas.py:parse_value]`:
    Resolves locations from non-empty `applicableLocations`, else
    `region`/`zone`/`location` in `dimensions`, else `["global"]`; standard
    quotas flatten with first-writer-wins (`setdefault`); `parse_value` returns
    arbitrary-precision `int(str(raw))` or `None` on `None`/parse errors.
-   `[hierarchy.py:ProjectNode]`: Immutable (`@dataclass(frozen=True)`).
-   `[hierarchy.py:HierarchySource]`: Acquires ADC with scope
    `https://www.googleapis.com/auth/cloud-platform` (without thread locking on
    `_token`) and creates an unpooled `requests.Session()` when none is
    supplied; paginates
    `GET https://cloudresourcemanager.googleapis.com/v3/{projects|folders}` with
    `pageSize="500"` and `x-goog-user-project: <billing_project>` with no
    rate-limiting or retry logic, returning partial results on JSON `"error"`.
-   `[hierarchy.py:HierarchySource.walk]`: Derives `org_id` from
    `root.split("/")[1]` only when `root.startswith("organizations/")`; walks
    depth-first listing `projects` before `folders`, skipping non-`"ACTIVE"`
    nodes and assigning `folder_id` to the nearest `folders/...` ancestor in
    `ancestry`.
-   `[monitoring.py:_CONSUMER]`, `[monitoring.py:_COMPUTE_LOCATION]`,
    `[monitoring.py:Q_RATE_MINUTE_PEAK]`: Every
    `serviceruntime.googleapis.com/quota/*` PromQL query filters on
    `monitored_resource="consumer_quota"`; Compute custom-dimension queries
    filter on `monitored_resource="compute.googleapis.com/Location"`; rate
    minute peaks use a `1m` inner increase window and `[1d:1m]` subquery
    resolution.
-   `[monitoring.py:MonitoringSource]`: Targets
    `https://monitoring.googleapis.com/v1/projects/{project_id}/location/global/prometheus/api/v1/{query|query_range}`
    with ADC scope `https://www.googleapis.com/auth/monitoring.read`, pooled
    session (`pool_size=16`), lock-serialized `_token` refresh, UTC RFC3339
    timestamp formatting (treating naive datetimes as UTC via `_rfc3339`), and
    `step="86400s"` in `query_range_daily`. Retries HTTP
    `{429, 500, 502, 503, 504}` and non-`"success"` payloads containing `"429"`
    or `"RESOURCE_EXHAUSTED"` up to `max_retries` (default `3`) with exponential
    backoff from `0.5s`; raises `PromQLError` on invalid JSON, non-retryable
    errors, or exhaustion.
-   `[monitoring.py:MonitoringSource.allocation_daily_peaks]`,
    `[monitoring.py:MonitoringSource.rate_daily_totals]`,
    `[monitoring.py:MonitoringSource.rate_minute_peaks]`: Emit `UsageSample`
    records with `window_seconds=None`, `86400`, and `60`, respectively;
    `allocation_daily_peaks` degrades gracefully to `consumer_quota` results if
    `custom_dimension_daily_peaks` raises.
-   `[monitoring.py:_usage_key]`, `[monitoring.py:_custom_dimension_usage_key]`:
    Standard usage keys skip series missing `quota_metric` or `service` and
    default `project_id` to `self.project_id` and `location` to `"global"`;
    custom-dimension keys resolve `base_metric` (via
    `_CUSTOM_LIMIT_NAME_TO_METRIC`, `CUSTOM_DIMENSION_QUOTA_METRICS`, limit-name
    prefixes, or family labels) and uppercased family name, skipping series if
    either is empty and emitting `service="compute.googleapis.com"` with
    `format_custom_dimension_metric(...)`.
-   `[monitoring.py:RangePoint]`: Immutable (`@dataclass(frozen=True)`).
-   `[recommender.py:RecommenderSource]`: Acquires ADC with scope
    `https://www.googleapis.com/auth/cloud-platform`; queries paginated `GET
    https://recommender.googleapis.com/v1/projects/{project_id}/locations/{norm_loc}/recommenders/google.resourcemanager.serviceLimit.Recommender/recommendations`
    (`pageSize=200`) with `x-goog-user-project: <billing_project>`, thread-safe
    `_token` refresh and `_throttle` pacing (`QMS_RECOMMENDER_MAX_RPS`, fallback
    `DEFAULT_MAX_RPS`, disabled when `<= 0`), and up to `max_retries` (default
    `4`) exponential backoff from `0.5s` on retryable status codes or
    `RESOURCE_EXHAUSTED`. `list_recommendations` normalizes blank locations to
    `"global"`, caches per `(project_id, norm_loc)` under `self._lock`, returns
    `[]` on errors, and skips caching on `RecommenderTransientError`.
-   `[recommender.py:_parse_recommendation]`, `[recommender.py:_merge_rec]`,
    `[recommender.py:QuotaRecommendation]`: `QuotaRecommendation` is frozen;
    parser drops entries without dict `content`, dict `overview`, or non-empty
    `overview.metric`, formats custom-dimension metrics/limit names when a
    family is present, defaults `state` to `"ACTIVE"`, preserves tri-state
    `bool | None` for `is_auto_adjustable` and `allows_quota_increase_request`,
    and merges duplicates preferring `ACTIVE` entries while OR-ing
    `has_active_recommendation`.
-   `[recommender.py:enrich_rollups_with_recommendations]`: Matches each
    `DailyRollup` in strict priority order: (1) exact
    `(project_id, quota_metric, limit_name, location)` when `row.key.limit_name`
    is truthy, (2) unscoped recommendations matching
    `(project_id, quota_metric, location)`, (3) scoped recommendations by
    `(project_id, quota_metric, location)` only when `row.key.limit_name` is
    falsy and exactly one distinct `limit_name` exists; copies only
    `has_active_recommendation`, `is_auto_adjustable`, and
    `allows_quota_increase_request`.

## Side Effects

-   `[cloud_quotas.py:DEFAULT_MAX_RPS]`,
    `[recommender.py:DEFAULT_RECOMMENDER_MAX_RPS]`: Read environment variables
    `QMS_CLOUD_QUOTAS_MAX_RPS` and `QMS_RECOMMENDER_MAX_RPS` at import time.
-   `[cloud_quotas.py:CloudQuotasSource.__init__]`,
    `[hierarchy.py:HierarchySource.__init__]`,
    `[monitoring.py:MonitoringSource.__init__]`,
    `[recommender.py:RecommenderSource.__init__]`: Perform ADC discovery via
    `google.auth.default(...)` and allocate a `requests.Session` when none is
    injected.
-   `[cloud_quotas.py:CloudQuotasSource._token]`,
    `[hierarchy.py:HierarchySource._token]`,
    `[monitoring.py:MonitoringSource._token]`,
    `[recommender.py:RecommenderSource._token]`: Perform outbound OAuth token
    refreshes via `self._credentials.refresh(...)`, mutating credential state.
-   `[cloud_quotas.py:CloudQuotasSource._throttle]`,
    `[recommender.py:RecommenderSource._throttle]`: Mutate `_next_allowed_at`
    and block calling threads with `time.sleep(...)` to enforce RPS limits.
-   `[cloud_quotas.py:CloudQuotasSource._get]`,
    `[cloud_quotas.py:CloudQuotasSource.list_quota_infos]`,
    `[cloud_quotas.py:CloudQuotasSource.get_quota_adjuster_enabled]`: Issue HTTP
    GET requests to `cloudquotas.googleapis.com` (`v1`/`v1beta`) with
    `x-goog-user-project`, sleep during backoff, mutate `_cache` /
    `_adjuster_cache`, and emit `_LOG` debug/warning logs (`parse_value` also
    logs warnings on unparseable values).
-   `[hierarchy.py:HierarchySource._list]`: Issues HTTP GET requests to
    `cloudresourcemanager.googleapis.com/v3/{projects|folders}` with
    `x-goog-user-project` and emits `_LOG.warning` on payload errors.
-   `[monitoring.py:MonitoringSource._post]`,
    `[monitoring.py:MonitoringSource.allocation_daily_peaks]`,
    `[monitoring.py:MonitoringSource.custom_dimension_daily_peaks]`,
    `[monitoring.py:MonitoringSource._as_samples]`: Issue HTTP POST requests to
    `monitoring.googleapis.com/v1/.../prometheus/api/v1/{query|query_range}`,
    sleep during backoff, and emit `_LOG` debug/warning logs.
-   `[recommender.py:RecommenderSource._get]`,
    `[recommender.py:RecommenderSource.list_recommendations]`: Issue HTTP GET
    requests to `recommender.googleapis.com/v1/...`, sleep during backoff,
    mutate `self._cache` (except on `RecommenderTransientError`), and emit
    `_LOG` debug/warning logs.
-   `[recommender.py:enrich_rollups_with_recommendations]`: Mutates matched
    `DailyRollup` objects in `rows` in place (`has_active_recommendation`,
    `is_auto_adjustable`, `allows_quota_increase_request`).

## Verification

-   Run: `pytest`

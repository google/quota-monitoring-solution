# Dashboard

## Overview

The `dashboard` package implements the self-hosted FastAPI web console and JSON
API for GCP quota monitoring. It is read-only by default: it reads aggregated
quota views (`quota_risk`, `quota_movers`, `quota_hierarchy`, `quota_quality`)
and 35-day daily history (`quota_daily`) from BigQuery via
`[queries.py:Repository]`, verifies caller identities from Cloud IAP or Google
OIDC Bearer JWTs and resolves per-project GCP IAM access via
`[authz.py:Authorizer]`, and serves Jinja2-rendered HTML
([index.html](./templates/index.html) extending
[base.html](./templates/base.html)), static assets (including modular Alert
Builder assets [alerts.js](./static/alerts.js) and
[alerts.css](./static/alerts.css)), health probes, and JSON endpoints via
`[app.py:app]`. When `QMS_ALERT_CREATION_ENABLED=true` is opted in,
`[alert_routes.py:router]` and `[monitoring_alerts.py:MonitoringAlertsClient]`
add create-only GCP Cloud Monitoring alert policy creation and Notification
Channel listing gated per project on the caller holding
`monitoring.alertPolicies.create` with fail-closed CSRF protection
(`[csrf.py:verify_write_csrf]`), plus read-only QMS policy coverage lookups
scoped to the caller's authorized viewer projects.

## Interface

-   **Package & Application Entrypoints (`__init__.py`, `app.py`, `deps.py`, `gcp_http.py`)**
    -   `[__init__.py:<empty>]`: Empty package marker; defines or re-exports no
        symbols.
    -   `[app.py:app]`: `FastAPI(title="Quota Monitoring", docs_url=None,
        redoc_url=None, lifespan=_lifespan)` instance wrapped with
        `GZipMiddleware(minimum_size=500)`.
    -   `[app.py:BASE_DIR]`, `[app.py:STATIC_DIR]`, `[app.py:templates]`:
        Package and `static/` directory `Path` constants and `Jinja2Templates`
        configured for `dashboard/templates/` with filters `pct`
        (`[deps.py:pct]`) and `num` (`[deps.py:num]`), plus globals `severity`
        (from `[queries.py:severity]`), `row_quota_key`
        (`[deps.py:row_quota_key]` producing canonical 16-hex `qms_quota_key`
        values for SSR rows), and content-hashed `asset_version` (computed at
        startup via `[app.py:_static_asset_hash]` over `alerts.js` and
        `alerts.css`).
    -   `[deps.py:repo]`, `[deps.py:env_flag]`,
        `[deps.py:alert_creation_enabled]`,
        `[deps.py:default_alert_threshold]`, `[deps.py:require_caller]`,
        `[deps.py:require_write_csrf]`, `[deps.py:resolve_authz]`,
        `[deps.py:row_quota_key]`, `[deps.py:serialise_quota_metadata]`,
        `[deps.py:serialise_risk_row]`, `[deps.py:extract_alerts]`: Leaf module
        shared by `app.py` and
        `alert_routes.py` providing lazy `Repository` access, strict env-flag
        parsing, declarative FastAPI `Depends(...)` authentication and CSRF
        guards, and normalized quota serializers.
    -   `[gcp_http.py:build_authorized_session]`: Shared pure-Python factory
        constructing `google.auth.transport.requests.AuthorizedSession` with
        configurable `quota_project` and connection pool sizing for both
        `authz.py` and `monitoring_alerts.py`.
    -   `[app.py:main]`: CLI entrypoint accepting `--project`, `--dataset`,
        `--bq-location`, `--port`, and `--dev-user`, then starting
        `uvicorn.run(app, host="0.0.0.0", port=args.port, log_level=...)`.
-   **HTTP Routes (`app.py`, `alert_routes.py`)**
    -   `[app.py:favicon_ico]`, `[app.py:favicon_png]`,
        `[app.py:static_logo_png]`, `[app.py:static_alerts_js]`,
        `[app.py:static_alerts_css]`: `GET /favicon.ico`, `GET /favicon.png`,
        `GET /static/logo.png`, `GET /static/alerts.js`, and
        `GET /static/alerts.css` (`include_in_schema=False`) served with
        `Cache-Control: public, max-age=86400`.
    -   `[app.py:healthz]`: `GET /livez` and `GET /healthz` returning
        `{"status": "ok"}`.
    -   `[app.py:readyz]`: `GET /readyz` returning
        `JSONResponse({"status": "ok"}, 200)` on `repo().freshness()` success or
        `JSONResponse({"status": "degraded", "error": "warehouse_unavailable"}, 503)` on
        failure (logging exception details server-side).
    -   `[app.py:index]`: `GET /` (`HTMLResponse`, renders
        [index.html](./templates/index.html)) with query params `min_ratio`
        (`0.0..1.0`, default `0.0`), `project_id`, `service`, `quota_metric`,
        `recommended_only` (`bool`, default `False`), and `limit` (`1..2000`,
        default `500`); passes snapshot keys (`summary`, `facets`, `risk`,
        `movers`, `hierarchy`, `quality`, `freshness`), `alerts`,
        `alert_threshold`, `alert_creation_enabled`, `authz`, `min_ratio`,
        `recommended_only`, `host_project`, `dataset`, and `error`.
    -   `[app.py:api_risk]`: `GET /api/risk` returning
        `{"count": int, "rows": list[dict]}` with the same filter and limit
        query parameters as `/`; each row is serialized by
        `[app.py:_serialise_risk_row]`.
    -   `[app.py:api_alerts]`: `GET /api/alerts` returning `{"snapshot_time":
        str, "threshold": float, "count": int, "alerts": list[dict]}` with
        optional query param `threshold` (`0.0..1.0`, default
        `default_alert_threshold()`); alert entries are built by
        `[app.py:_extract_alerts]` sharing `[deps.py:serialise_quota_metadata]`.
    -   `[app.py:history]`: `GET /api/history` returning
        `{"series": list[dict]}` with required query params `project_id`,
        `service`, `quota_metric`, `location`, and optional `limit_name`
        (default `""`).
    -   `[app.py:quality_detail]`: `GET /api/quality/{flag}` returning
        `{"rows": list[dict]}` for path param `flag`.
    -   `[app.py:refresh]`: `POST /api/refresh` (CSRF-protected for browser
        sessions via `X-QMS-Requested-With: fetch`) clearing BigQuery, viewer
        and writer IAM, and Monitoring caches and returning
        `{"status": "cleared"}`.
    -   `[alert_routes.py:api_quota]`: `GET /api/quota` returning
        `{"quota": dict}` for one authorized quota (`400` invalid project,
        `403` unauthorized, `404` unknown), supporting Alerts Bell and 7d Movers
        drill-down beyond the 500-row DOM cap.
    -   `[alert_routes.py:api_alert_context]`: `GET /api/alerts/context`
        returning server-generated `promql`, `policy_payload`, GA
        `gcloud_command`, `gcloud_command_prefix`, `threshold_previews`,
        `advisories` (`is_unlimited`, `is_fixed_limit`,
        `is_quota_adjuster_auto`), `existing_policy` (with `limit_drifted`),
        and secret-redacted project `channels` (loaded strictly when
        `creation_enabled and can_create`).
    -   `[alert_routes.py:api_alerts_coverage]`: `GET /api/alerts/coverage`
        returning lazy live `managed_by=qms` alert coverage across up to 10
        distinct active-alert projects (`5s` timeout on shared 15-worker
        `_ALERT_POLICY_POOL` via `[alert_routes.py:_fetch_project_policies_batch]`
        with cache fast-path and pending-future cancellation, per-project
        alert-key filtering, accurate succeeded `checked_projects` and
        `attempted_projects` counts, and `truncated` flag).
    -   `[alert_routes.py:api_list_alert_policies]`: `GET /api/alerts/policies`
        accepting repeated `project_id` query parameters (capped at
        `MAX_REQUESTED_PROJECTS=100` raw inputs, `HTTP 400` on invalid syntax or
        excess, short-circuiting with `enabled: false` before `resolve_authz`
        when `QMS_ALERT_CREATION_ENABLED=false` for zero downstream RPCs,
        silently dropping unauthorized projects for fail-closed IDOR isolation,
        and fanning out across up to `MAX_ROW_POLICY_PROJECTS=15` authorized
        projects via `_fetch_project_policies_batch`). Returns
        `policies_by_project[project_id][qms_quota_key]` (preventing
        cross-project label spoofing without an additional `quota_risk` BigQuery
        scan beyond `resolve_authz`'s cached project discovery), along with
        `checked_projects`, `forbidden_projects`, `failed_projects`,
        `attempted_projects`, and unambiguous cap-only `truncated`.
    -   `[alert_routes.py:api_create_alert_policy]`: `POST /api/alerts/policies`
        (HTTP `201`, strict Pydantic `CreateAlertPolicyRequest(extra="forbid")`,
        create-only with HTTP `409` duplicate guard, declarative
        `Depends(require_write_csrf)` CSRF verification, per-project
        `monitoring.alertPolicies.create` authz, server-side PromQL/AlertPolicy
        construction from BigQuery metadata, and structured
        `QMS_ALERT_POLICY_CREATE_AUDIT` logging).
-   **Cloud Monitoring Adapter & CSRF Guard (`monitoring_alerts.py`, `csrf.py`)**
    -   `[monitoring_alerts.py:MonitoringAlertsClient]`: Injectable pure-Python
        REST adapter (zero FastAPI/Starlette imports) using shared
        `[gcp_http.py:build_authorized_session]`, epoch-guarded bounded LRU TTL
        cache (default `60s`, `256` entries), fail-closed `alertPolicies`
        pagination (`_MAX_POLICY_PAGES=25`, raising `MonitoringApiError`
        without caching on repeated tokens or cap exhaustion), non-caching
        incomplete channel pagination (`_MAX_CHANNEL_PAGES=10`), hostname-only
        webhook URL redaction (`[monitoring_alerts.py:mask_channel_summary]`),
        reference-counted per-`(project_id, quota_key)` duplicate-create locks,
        shared `[monitoring_alerts.py:index_policies_by_quota_key]` precedence
        helper, and typed exceptions (`MonitoringPermissionError`,
        `MonitoringBadRequestError`, `MonitoringApiError`,
        `DuplicateAlertPolicyError`). Exposes `list_notification_channels`,
        `get_cached_qms_alert_policies` (non-blocking cache fast-path for batch
        routes), `list_qms_alert_policies`, `find_qms_policy_for_quota`,
        `create_alert_policy`, and singleton helpers
        `[monitoring_alerts.py:monitoring_client]` and
        `[monitoring_alerts.py:clear_monitoring_cache]`.
    -   `[csrf.py:verify_write_csrf]`: Fail-closed CSRF verifier exempting only
        `caller.auth_source == "bearer"`; requires exact
        `X-QMS-Requested-With: fetch`, rejects `Sec-Fetch-Site !=
        "same-origin"`, rejects `Origin: null`, malformed URLs, non-root
        path/query/fragment components (permitting only `""` or `"/"`), and URL
        userinfo with HTTP 403, and compares normalized `Origin` against Cloud
        Run `Host` + first `X-Forwarded-Proto` token (ignoring spoofable
        `X-Forwarded-Host`).
-   **Authentication & Authorization (`authz.py`)**
    -   `[authz.py:UnauthenticatedError]`: Exception raised on missing or
        invalid caller credentials.
    -   `[authz.py:CallerIdentity]`, `[authz.py:ProjectTarget]`,
        `[authz.py:AuthzContext]`: Frozen dataclasses for verified caller
        identity (`email`, `auth_source`, `sub`), project hierarchy metadata
        (`project_id`, `project_number`, `folder_id`, `org_id`), and resolved
        caller permissions (`email`, `auth_source`, `permission`,
        `allowed_projects`, `total_projects`, `targets_by_id`, and property
        `allowed_count`).
    -   `[authz.py:verify_iap_jwt]`, `[authz.py:verify_bearer_jwt]`,
        `[authz.py:authenticate_request]`: Token verification and FastAPI
        `Request` authentication functions.
    -   `[authz.py:ExecutorProtocol]`: Structural protocol (`submit(fn, *args,
        **kwargs)`) for injectable SWR refresh and per-project fallback pools.
    -   `[authz.py:Authorizer]`: IAM project authorizer exposing attributes
        `permission`, `predefined_roles`, `quota_project`, `default_org_id`,
        `max_crm_fallback_projects` and methods:
        -   `[authz.py:Authorizer.__init__]`: `(permission=None,
            predefined_roles=None, quota_project=None, default_org_id=None,
            session=None, cache_ttl=None, max_stale_ttl=None,
            max_cache_entries=None, max_crm_fallback_projects=None,
            clock=time.monotonic, refresh_executor=None, project_executor=None)
            -> None` (validates `len(predefined_roles) + 1 <= 10` for CAI;
            injectable executors must not share a bounded pool).
        -   `[authz.py:Authorizer.allowed_projects]`: `(email, targets) ->
            frozenset[str]`.
        -   `[authz.py:Authorizer.clear_cache]`: `() -> None`.
    -   `[authz.py:authorizer]`, `[authz.py:alert_writer_authorizer]`,
        `[authz.py:clear_authz_cache]`: Lazy process-global viewer and
        fail-closed write (`monitoring.alertPolicies.create`,
        `max_stale_ttl=0`) `[authz.py:Authorizer]` accessors and shared cache
        invalidator.
    -   `[authz.py:IAP_CERTS_URL]`, `[authz.py:IAP_ISSUER]`,
        `[authz.py:OIDC_ISSUERS]`, `[authz.py:CLOUD_ASSET_BASE]`,
        `[authz.py:CRM_V3_BASE]`, `[authz.py:IAM_V1_BASE]`,
        `[authz.py:DEFAULT_PERMISSION]`, `[authz.py:ALERT_CREATE_PERMISSION]`,
        `[authz.py:AUTHZ_CACHE_TTL]`, `[authz.py:AUTHZ_MAX_STALE_TTL]`,
        `[authz.py:DEFAULT_WRITE_AUTHZ_CACHE_TTL]`,
        `[authz.py:MAX_AUTHZ_CACHE_ENTRIES]`,
        `[authz.py:MAX_CRM_FALLBACK_PROJECTS]`,
        `[authz.py:CAI_TIMEOUT_SECONDS]`, `[authz.py:CRM_TIMEOUT_SECONDS]`,
        `[authz.py:IAM_ROLE_TIMEOUT_SECONDS]`: API endpoints, JWT issuers,
        view/write permissions, TTL / staleness / LRU-cache bounds, fallback
        limits, and per-API HTTP timeouts (`25s` CAI, `15s` CRM, `10s` IAM v1).
-   **BigQuery Query Repository (`queries.py`)**
    -   `[queries.py:Repository]`: BigQuery read repository class exposing
        validated `project` and `dataset` attributes.
        -   `[queries.py:Repository.__init__]`:
            `(project=None, dataset=None, location=None) -> None`.
        -   `[queries.py:Repository.warm_caches]`,
            `[queries.py:Repository.warm_async]`: Synchronous and
            fire-and-forget pre-warming of the 5 shared caches (`_all_risk`,
            `_all_movers`, `_all_hierarchy`, `_all_quality_by_project`,
            `freshness`).
        -   `[queries.py:Repository.known_projects]`: Returns distinct sorted
            `list[ProjectTarget]` aggregated across `quota_risk`,
            `quota_hierarchy`, and `quota_quality`.
        -   `[queries.py:Repository.find_quota]`: Resolves one comparable quota
            from cached `_all_risk()` or cached parameterized BigQuery
            `quota_risk` fallback (beyond `RISK_CACHE_LIMIT`), raising
            `PermissionError` when `project_id` is excluded from
            `allowed_projects`.
        -   `[queries.py:Repository.facets]`, `[queries.py:Repository.risk]`,
            `[queries.py:Repository.movers]`,
            `[queries.py:Repository.hierarchy]`,
            `[queries.py:Repository.quality]`,
            `[queries.py:Repository.quality_rows]`,
            `[queries.py:Repository.summary]`,
            `[queries.py:Repository.snapshot]`: View-backed read and in-memory
            rollup methods supporting optional
            `allowed_projects: Iterable[str] | None` scoping.
        -   `[queries.py:Repository.history]`,
            `[queries.py:Repository.freshness]`: 35-day `quota_daily` base-table
            queries.
    -   `[queries.py:clear_cache]`: Clears all entries from process-global
        `[queries.py:_cache]`.
    -   `[queries.py:severity]`: Classifies utilization ratios into `"unknown"`,
        `"critical"`, `"warning"`, `"elevated"`, or `"ok"`.
    -   `[queries.py:PROJECT]`, `[queries.py:DATASET]`, `[queries.py:LOCATION]`,
        `[queries.py:CACHE_TTL]`, `[queries.py:RISK_CACHE_LIMIT]`,
        `[queries.py:CRITICAL]`, `[queries.py:WARNING]`: Module configuration
        and threshold constants (`CRITICAL = 0.9`, `WARNING = 0.8`).
-   **Environment Variables**
    -   BigQuery and server runtime: `QMS_PROJECT` (`queries.py`, `app.py`,
        `monitoring_alerts.py`, and `authz.py` quota project), `QMS_DATASET`
        (default `"quota_monitoring"`), `QMS_BQ_LOCATION` (default `"US"`),
        `QMS_CACHE_TTL` (import-time, default `300`), `QMS_RISK_CACHE_LIMIT`
        (import-time, default `15000`), `QMS_MAX_BQ_CACHE_ENTRIES`
        (import-time, default `1024`), `QMS_ALERT_THRESHOLD` (request-time,
        default `0.80`), `QMS_ALERT_CREATION_ENABLED` (request-time boolean,
        default `false`), `QMS_DASHBOARD_URL` (optional validated `http(s)` URL
        included in created Cloud Monitoring policy documentation), `PORT`
        (default `8080`), `QMS_LOG_LEVEL` (default `"info"`).
    -   Authentication and IAM: `QMS_IAP_AUDIENCE`, `QMS_AUTHZ_MODE` (default
        `"enforced"`), `QMS_DEV_USER_EMAIL`, `K_SERVICE`,
        `QMS_REQUIRED_PERMISSION` (default `"cloudquotas.quotaInfos.list"`),
        `QMS_ORG`, `QMS_AUTHZ_CACHE_TTL` (import-time, default `300`),
        `QMS_AUTHZ_MAX_STALE_TTL` (import-time, default `AUTHZ_CACHE_TTL`),
        `QMS_WRITE_AUTHZ_CACHE_TTL` (default `60`, with `max_stale_ttl=0`),
        `QMS_MAX_AUTHZ_CACHE_ENTRIES` (import-time, default `512`),
        `QMS_MAX_CRM_FALLBACK_PROJECTS` (import-time, default `60`).
-   **Templates & Static Assets (Pruned Non-Code Directories)**
    -   [base.html](./templates/base.html): Base HTML5 layout defining Jinja2
        macro `set_up_alert_button`, shared `<template id="qms-set-up-btn-tpl">`,
        block `title`, favicon links (`/favicon.png?v=6`, `/favicon.ico?v=6`),
        content-hashed Alert Builder stylesheet
        (`/static/alerts.css?v={{ asset_version }}`), Alerts Bell popover with
        `data-creation-enabled`, normalized `data-*` attributes, and lazy
        coverage slots (`Set Up` / `Exists ↗` / `Exists (Off) ↗`), and deferred
        Chart.js 4.4.1 / `/static/alerts.js?v={{ asset_version }}` / Google
        Fonts includes.
    -   [index.html](./templates/index.html): Extends `base.html`, defines
        macros `pct_meter`, `sev_pill`, and `alert_action_cell`, and binds KPI
        cards, 4 tabs (`risk`, `movers`, `hierarchy`, `quality`), filter
        controls, 10-column `#risk-table` (fixed `112px` `Alert` column
        rendering `Set Up` buttons that hydrate asynchronously on
        `DOMContentLoaded` / filter / sort / tab changes to `Exists ↗` or
        `Exists (Off) ↗` links pointing directly to Cloud Console policies),
        clickable `7d Movers` rows with identical semantic alert slots, and the
        race-guarded detail drawer delegating Alert Builder and cross-surface
        policy store state to `window.QmsAlerts`.
    -   Static assets: [alerts.js](./static/alerts.js),
        [alerts.css](./static/alerts.css), [favicon.ico](./static/favicon.ico),
        [favicon.png](./static/favicon.png), and [logo.png](./static/logo.png).

## Invariants

-   **Probe & Schema Boundaries**: OpenAPI docs and ReDoc are disabled
    (`[app.py:app]`). `/livez` and `/healthz` are unauthenticated and never
    touch BigQuery (`[app.py:healthz]`); `/readyz` is unauthenticated and
    returns HTTP 503 with static `{"status": "degraded", "error":
    "warehouse_unavailable"}` (logging exception details server-side) if
    `repo().freshness()` fails (`[app.py:readyz]`).
-   **Caller Authentication, CSRF & Data Scoping**: Every user-facing route
    (`/`, `/api/risk`, `/api/alerts`, `/api/quota`, `/api/alerts/context`,
    `/api/alerts/coverage`, `/api/alerts/policies`, `/api/history`,
    `/api/quality/{flag}`, `/api/refresh`) requires caller authentication via
    `[deps.py:require_caller]` / `[app.py:_require_caller]`, translating
    `[authz.py:UnauthenticatedError]` to HTTP 401. All view-backed routes
    resolve `[authz.py:AuthzContext]` via `[deps.py:resolve_authz]` (warming
    caches, retaining `targets_by_id`) and pass
    `allowed_projects=authz_ctx.allowed_projects` to `[queries.py:Repository]`
    (except `[app.py:history]`, which checks `project_id not in
    authz_ctx.allowed_projects` directly in the handler and raises HTTP 403
    before calling `r.history(...)`).
    Mutating routes (`POST /api/refresh`, `POST /api/alerts/policies`) enforce
    `[deps.py:require_write_csrf]` (`[csrf.py:verify_write_csrf]`) declaratively
    via FastAPI `Depends(...)` for all non-`bearer` callers (`iap`, `dev`, or
    unknown). `GET /api/alerts/context` and `POST /api/alerts/policies`
    additionally enforce per-project `monitoring.alertPolicies.create` via
    `[authz.py:alert_writer_authorizer]` (`max_stale_ttl=0`) before listing
    project Notification Channels or creating an AlertPolicy;
    `POST /api/alerts/policies` is strictly create-only with duplicate detection
    (HTTP 409) and server-side policy construction from BigQuery metadata (no
    client PromQL/policy fields accepted).
-   **Route Input Bounds & Error Translation**: `/` and `/api/risk` enforce
    `0.0 <= min_ratio <= 1.0` and `1 <= limit <= 2000`; `/api/alerts` enforces
    `0.0 <= threshold <= 1.0` (`[app.py:index]`, `[app.py:api_risk]`,
    `[app.py:api_alerts]`). Alerts on `/` and `/api/alerts` evaluate up to 2000
    authorized rows at `min_ratio=0.0`, selecting rows where `max(peak_ratio_30d
    or 0.0, peak_ratio_7d or 0.0, current_ratio or 0.0) >= threshold`, rounded
    to 4 decimals and sorted by `(-worst_ratio, project_id, quota_metric)`
    (`[deps.py:extract_alerts]`). Query/authz exceptions inside `index`'s `try`
    block render `index.html` with `error=str(exc)` and empty data collections
    instead of HTTP 500 (`[app.py:index]`), while `/api/risk`, `/api/alerts`,
    `/api/history`, and `/api/quality/{flag}` convert repository exceptions
    raised after `_resolve_authz` to HTTP 502 (BigQuery failures during
    `_resolve_authz` / `resolve_authz` itself propagate outside the route
    `try...except` block).
-   **Formatting & Template Contracts**: `[deps.py:pct]` formats `None` as `"—"`
    and ratios as `f"{value * 100:.1f}%"`; `[deps.py:num]` formats `None` as
    `"—"` and values `>= 1e18` as `"Unlimited"`. `[deps.py:serialise_quota_metadata]`
    and `[deps.py:serialise_risk_row]` compute canonical `qms_quota_key` and
    `is_unlimited` via `collector.alerts`, default missing `location` to
    `"global"`, `quota_class` to `"RATE"`, and `interval_seconds` to `60`,
    normalize tri-state metadata (`adjuster` to `"ENABLED"|"DISABLED"|"UNKNOWN"`,
    `is_auto_adjustable` and `allows_quota_increase_request` to
    `"TRUE"|"FALSE"|"UNKNOWN"`), coerce `has_active_recommendation` strictly via
    `is True`, and attach formatted display fields (`limit_fmt`, `peak7_fmt`,
    `pct7_fmt`, `sev7`, `pct30_fmt`, `sev30`). `[templates/index.html:pct_meter]`
    clamps bar widths to `[0, 100]` and omits the bar track when `ratio` is
    `None`.
-   **Authentication Precedence & JWT Validation**:
    `[authz.py:authenticate_request]` evaluates credentials in strict order: (1)
    `x-goog-iap-jwt-assertion` via `[authz.py:verify_iap_jwt]` (verifying
    against `IAP_CERTS_URL`, requiring `iss == "https://cloud.google.com/iap"`,
    non-empty normalized email, and audience matching `QMS_IAP_AUDIENCE` when
    set), (2) `x-forwarded-authorization` then `authorization` `Bearer <token>`
    via `[authz.py:verify_bearer_jwt]` (verifying OIDC token without audience
    and requiring `iss` in `OIDC_ISSUERS`), (3) local dev override
    (`x-qms-dev-user` or `QMS_DEV_USER_EMAIL`) ONLY when
    `QMS_AUTHZ_MODE == "dev"` and `K_SERVICE` is unset/falsy (likewise
    `--dev-user` in `[app.py:main]` is ignored when `K_SERVICE` is set).
    Unsigned `x-goog-authenticated-user-email` headers are never trusted. Emails
    are normalized by stripping any prefix through the first `:` and lowercasing
    (`[authz.py:_strip_account_prefix]`), and mapped to `serviceAccount:<email>`
    for `.gserviceaccount.com` or `user:<email>` otherwise
    (`[authz.py:_iam_member_for_email]`).
-   **IAM Scope Resolution & Fail-Closed Fallbacks**: `[authz.py:Authorizer]`
    queries Cloud Asset Inventory `analyzeIamPolicy` with `expandGroups=true`,
    `accessSelector.permissions` (`self.permission`), and predefined viewer
    roles (omitting `expandResources=true` to avoid unbounded non-CRM asset
    expansion timeouts; `CAI_TIMEOUT_SECONDS=25`). Only exact CRM hierarchy
    nodes (`organizations/`, `folders/`, `projects/`) are extracted (non-CRM
    sub-resources such as BigQuery datasets or IAM service accounts are
    ignored), conditional IAM bindings (`condition`, `_withcond_`, or any
    `conditionEvaluation` without explicit `evaluationValue == "TRUE"`) fail
    closed, and incomplete sweeps (missing explicit `fullyExplored: true`, any
    `fullyExplored: false`, or populated `nonCriticalErrors`) are treated as
    non-authoritative. Whenever CAI fails, times out, returns incomplete, or
    returns no matching monitored grants, `Authorizer` falls back to
    strongly-consistent CRM v3 `getIamPolicy` (`CRM_TIMEOUT_SECONDS=15`,
    `requestedPolicyVersion=3`), skipping conditional bindings fail-closed and
    verifying active, non-deleted, non-`DISABLED` custom roles via IAM v1
    (`IAM_ROLE_TIMEOUT_SECONDS=10`) before matching predefined viewer roles.
    Nested subfolder inheritance—including ancestor folders without direct
    projects during fallback or custom-role sweeps—is resolved via TTL-cached
    Folder-only `searchAllResources` (with cycle-safe transitive closure,
    repeating-token abort, and a 50-page pagination cap). Evaluation proceeds
    Org -> Folder -> Project: standalone targets with empty `org_id` never
    inherit `default_org_id` org grants; orgs where Org CAI succeeded and
    authorized at least one monitored target skip downstream RPCs; when Org CAI
    returns authoritative empty (or only unmonitored grants), remaining org,
    folder, and bounded per-project checks (`max_crm_fallback_projects`, default
    `60`, clamped `>= 0`, logging a `WARNING` on truncation) run CRM-only direct
    lookups, while project-scoped CAI fallback credits `target.project_id` on
    any non-empty unconditional CRM grant. Any API/JSON error, partial scope
    failure, failed ancestry lookup, or fallback truncation fails closed, logs
    at `WARNING`, and is never cached unless every target is already authorized.
-   **Authz Cache Keying, Epoch Invalidation & Bounded SWR**:
    `[authz.py:Authorizer.allowed_projects]` returns `frozenset()` immediately
    for empty target lists and keys results by `(email, permission,
    frozenset(targets))`. Fresh entries return immediately; entries within
    `[expires_at, expires_at + max_stale_ttl)` serve stale grants while
    scheduling at most one background refresh per `(key, epoch)` on a dedicated
    refresh thread pool (separate from the per-project fallback pool to prevent
    re-entrant thread-pool deadlocks). Past `expires_at + max_stale_ttl`,
    requests revalidate synchronously and evict hard-expired entries if
    revalidation fails closed without disturbing concurrently populated
    SWR-valid entries. Same-epoch cache writes enforce `fetched_at` ordering so
    slower pre-revocation lookups cannot overwrite newer entries, and
    `Authorizer.clear_cache()` invalidates both authorization and
    folder-ancestry caches and advances the invalidation epoch so pre-clear
    in-flight lookups cannot repopulate stale grants.
-   **BigQuery Identifier Safety, Parameterization & Row Caps**:
    `[queries.py:Repository.__init__]` raises
    `ValueError("QMS_PROJECT must be set")` if no project resolves, validates
    `project`, `dataset`, and `_view` names via imported
    `collector.bqnames.validate_project` and `collector.bqnames.validate_name`,
    and always initializes `bigquery.Client` with an explicit `location`.
    Queries only touch views `quota_risk`, `quota_movers`, `quota_hierarchy`,
    `quota_quality` and base table `quota_daily`
    (`[queries.py:Repository._view]`). All user filter values are bound as
    `ScalarQueryParameter(..., "STRING", ...)`; `quota_daily` queries are always
    bounded to `usage_date_utc >= DATE_SUB(CURRENT_DATE(), INTERVAL 35 DAY)`
    (`[queries.py:Repository.history]`, `[queries.py:Repository.freshness]`).
    SQL row caps apply: `RISK_CACHE_LIMIT` (default `15000`) on `_all_risk`,
    `2000` on `risk` overflow slices, `200` on `_all_movers`, and `500` on
    `quality_rows`.
-   **Query Overflow, Scoping & Process-Global Cache Concurrency**: Below
    `RISK_CACHE_LIMIT`, `_all_facets()` and `risk()` aggregate/filter
    `_all_risk()` in memory; at or above `RISK_CACHE_LIMIT`, `_all_facets()`
    runs a `GROUP BY` query and filtered `risk()` queries execute parameterized
    BigQuery slices (`[queries.py:Repository._all_facets]`,
    `[queries.py:Repository.risk]`). When `allowed_projects` is not `None`,
    `history()` raises `PermissionError` before querying if `project_id` is
    excluded, `risk()` overflow short-circuits to `[]` when a non-empty
    `project_id` is excluded (unscoped-project filters still query BigQuery and
    filter in memory), and view results are filtered in memory (`freshness()`
    and `known_projects()` remain unscoped).
    Process-global `[queries.py:_cache]` keys do not include `project`,
    `dataset`, `allowed_projects`, or `min_ratio`; SWR returns stale values
    while queuing at most one `_background_refresh` on `[queries.py:_POOL]`
    (`max_workers=6`), and cold misses use single-flight `threading.Event`
    deduplication with a 60-second waiter timeout before falling through
    (`[queries.py:_Cache.get_or_set]`). `[queries.py:_Cache.clear]` clears
    `_data` only without cancelling active inflight/refresh tasks.
-   **Normalization, Rollups & Severity Thresholds**:
    `[queries.py:_normalise_row]` converts integral `Decimal` values to `int`
    and others to `float`; `history()` converts `usage_date_utc` `dt.date`
    values to ISO strings; `facets()` rounds `max_ratio_30d` to 4 decimals or
    `-1.0` when `None`. `[queries.py:severity]` maps `None -> "unknown"`,
    `>= 0.9` (`CRITICAL`) `-> "critical"`, `>= 0.8` (`WARNING`) `-> "warning"`,
    `>= 0.5 -> "elevated"`, and `< 0.5 -> "ok"`.
    `[queries.py:Repository.known_projects]` merges project targets across
    `quota_risk`, `quota_hierarchy` (overriding non-empty
    `project_number`/`folder_id`/`org_id`), and `quota_quality`.

## Side Effects

-   **Import-Time State & Environment Reads**: Importing `queries.py`,
    `authz.py`, and `alert_routes.py` reads `os.environ` (`QMS_PROJECT`,
    `QMS_DATASET`, `QMS_BQ_LOCATION`, `QMS_CACHE_TTL`, `QMS_RISK_CACHE_LIMIT`,
    `QMS_MAX_BQ_CACHE_ENTRIES`, `QMS_AUTHZ_CACHE_TTL`,
    `QMS_AUTHZ_MAX_STALE_TTL`, `QMS_MAX_AUTHZ_CACHE_ENTRIES`,
    `QMS_MAX_CRM_FALLBACK_PROJECTS`), raising `ValueError` if integer variables
    are non-numeric, and allocates module-global thread pools (6 workers for
    BigQuery queries, 4 workers for authz SWR refreshes, 8 workers for
    per-project IAM fallback checks, and 15 workers for shared Alerts Bell
    coverage and table-row status lookups) and bounded LRU caches.
    `QMS_WRITE_AUTHZ_CACHE_TTL` is read lazily on first
    `alert_writer_authorizer()` initialization via `[authz.py:_env_int]`,
    falling back silently to `DEFAULT_WRITE_AUTHZ_CACHE_TTL` (`60`) on
    non-numeric values.
-   **Process Startup, Singleton & CLI Mutations**: `[app.py:_lifespan]` starts
    asynchronous BigQuery cache warm-up via `repo().warm_async()` on FastAPI
    startup when `QMS_PROJECT` is set. `[deps.py:repo]` initializes its
    module-level singleton without a lock, while `[authz.py:authorizer]`,
    `[authz.py:alert_writer_authorizer]`, `[authz.py:clear_authz_cache]`,
    `[monitoring_alerts.py:monitoring_client]`, and
    `[monitoring_alerts.py:clear_monitoring_cache]` guard their singletons with
    module locks. `[app.py:main]` mutates `os.environ` (`QMS_PROJECT`,
    `QMS_DATASET`, `QMS_BQ_LOCATION`, and in non-Cloud-Run `--dev-user` mode
    `QMS_AUTHZ_MODE` / `QMS_DEV_USER_EMAIL`), mutates
    `queries.PROJECT`/`DATASET`/`LOCATION`, and binds a Uvicorn HTTP listener on
    `0.0.0.0:<port>`.
-   **In-Memory Cache Mutations & Logging**: `[queries.py:_Cache.get_or_set]`,
    `[authz.py:Authorizer.allowed_projects]`, and
    `[monitoring_alerts.py:MonitoringAlertsClient]` mutate bounded LRU in-memory
    caches under thread locks. `[app.py:refresh]` clears all four cache layers
    (BigQuery `[queries.py:clear_cache]`, viewer & writer IAM
    `[authz.py:clear_authz_cache]`, and Monitoring
    `[monitoring_alerts.py:clear_monitoring_cache]`) process-wide and schedules
    `repo().warm_async()` when `QMS_PROJECT` is set.
    `[alert_routes.py:api_create_alert_policy]` emits structured
    `QMS_ALERT_POLICY_CREATE_AUDIT` JSON log lines on every outcome;
    `[app.py:index]` logs full tracebacks via `_LOG.exception` on query/authz
    errors.
-   **Outbound BigQuery & GCP Network Calls**:
    `[queries.py:Repository.__init__]` constructs
    `google.cloud.bigquery.Client` and executes read-only BigQuery SQL jobs
    against `quota_risk`, `quota_movers`, `quota_hierarchy`, `quota_quality`,
    and `quota_daily`. `[authz.py:verify_iap_jwt]` and
    `[authz.py:verify_bearer_jwt]` fetch Google public signing certs over HTTPS;
    `[authz.py:Authorizer]` acquires Application Default Credentials
    (`cloud-platform` scope, optional quota project, connection pool size 20)
    and issues outbound HTTPS calls to Cloud Asset Inventory (`analyzeIamPolicy`
    and Folder-only `searchAllResources`, 25s timeout), Cloud Resource Manager
    v3 (`getIamPolicy`, 15s timeout), and IAM v1 (`GET /v1/{role_name}`, 10s
    timeout). When `QMS_ALERT_CREATION_ENABLED=true`,
    `[monitoring_alerts.py:MonitoringAlertsClient]` acquires ADC via
    `AuthorizedSession` and calls Cloud Monitoring v3 (`GET
    /v3/projects/{id}/notificationChannels`, `GET
    /v3/projects/{id}/alertPolicies`, and `POST
    /v3/projects/{id}/alertPolicies`).
-   **Client-Side External Requests**: Rendered HTML from
    [base.html](./templates/base.html) instructs browsers to load external
    assets over HTTPS from `fonts.googleapis.com`, `fonts.gstatic.com`, and
    `cdn.jsdelivr.net` (`chart.js@4.4.1`).

## Verification

-   Run: `pytest`

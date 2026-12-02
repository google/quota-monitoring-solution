# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""FastAPI router for quota lookup, alert preview/coverage, and opt-in policy creation.

Routes live in a dedicated router wired declaratively via FastAPI ``Depends(...)``
providers from :mod:`dashboard.deps`, :mod:`dashboard.authz`, and
:mod:`dashboard.monitoring_alerts` (with zero back-imports from
:mod:`dashboard.app`).
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import urllib.parse
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Annotated, Any, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from collector.alerts import (
    ALLOWED_ALERT_THRESHOLDS,
    DEFAULT_THRESHOLD,
    build_alert_policy_payload,
    build_console_promql,
    build_gcloud_alert_command,
    finite_limit_int,
    gcloud_alert_command_prefix,
    normalize_alert_threshold,
    normalize_quota_identity,
    quota_alert_key,
    validate_notification_channels,
)
from collector.bqnames import validate_project

from .authz import (
    ALERT_CREATE_PERMISSION,
    Authorizer,
    AuthzContext,
    CallerIdentity,
    ProjectTarget,
    alert_writer_authorizer,
    authorizer,
)
from .deps import (
    alert_creation_enabled,
    default_alert_threshold,
    extract_alerts,
    repo,
    require_caller,
    require_write_csrf,
    resolve_authz,
    serialise_risk_row,
)
from .monitoring_alerts import (
    DuplicateAlertPolicyError,
    ExistingAlertPolicy,
    MonitoringAlertsClient,
    MonitoringApiError,
    MonitoringBadRequestError,
    MonitoringError,
    MonitoringPermissionError,
    index_policies_by_quota_key,
    monitoring_client,
)
from .queries import Repository

_LOG = logging.getLogger("qms.alert_routes")

MAX_COVERAGE_PROJECTS = 10
MAX_ROW_POLICY_PROJECTS = 15
MAX_REQUESTED_PROJECTS = 100
COVERAGE_TIMEOUT_SECONDS = 5.0

_QUOTA_LOOKUP_OUTCOMES: dict[int, str] = {
    400: "invalid_project",
    403: "forbidden_view",
    404: "not_found",
    502: "warehouse_error",
}

# Shared bounded executor for Alerts Bell coverage (/api/alerts/coverage) and
# table-row status hydration (/api/alerts/policies). Sized to
# MAX_ROW_POLICY_PROJECTS (15, aligned with MonitoringAlertsClient's HTTP
# pool_size=16) so a full batch completes in one wave under the 5s timeout
# without blocking per-request ThreadPoolExecutor teardown.
_ALERT_POLICY_POOL = ThreadPoolExecutor(
    max_workers=MAX_ROW_POLICY_PROJECTS,
    thread_name_prefix="qms-alert-pol",
)


@dataclass(frozen=True)
class _PolicyBatchResult:
    """Outcome of concurrent QMS alert-policy fetches across a bounded project batch."""

    policies_by_project: dict[str, list[ExistingAlertPolicy]]
    checked_projects: list[str]
    forbidden_projects: list[str]
    failed_projects: list[str]


def _policies_response(
    *,
    enabled: bool,
    checked_projects: list[str] | None = None,
    forbidden_projects: list[str] | None = None,
    failed_projects: list[str] | None = None,
    attempted_projects: int = 0,
    truncated: bool = False,
    policies_by_project: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build the canonical JSON response payload for ``GET /api/alerts/policies``."""
    return {
        "enabled": enabled,
        "checked_projects": checked_projects or [],
        "forbidden_projects": forbidden_projects or [],
        "failed_projects": failed_projects or [],
        "attempted_projects": attempted_projects,
        "truncated": truncated,
        "policies_by_project": policies_by_project or {},
    }


def _normalize_requested_projects(
    raw_projects: Sequence[str] | None,
    *,
    max_requested: int = MAX_REQUESTED_PROJECTS,
) -> list[str]:
    """Validate and order-preservingly deduplicate ``project_id`` query parameters."""
    if not raw_projects:
        return []
    if len(raw_projects) > max_requested:
        raise HTTPException(
            status_code=400,
            detail=f"At most {max_requested} project_id parameters are allowed per request.",
        )
    deduped: list[str] = []
    seen: set[str] = set()
    for raw in raw_projects:
        candidate = str(raw or "").strip()
        try:
            valid = validate_project(candidate)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if valid not in seen:
            seen.add(valid)
            deduped.append(valid)
    return deduped


def _log_safe(value: Any) -> str:
    """Strip CR/LF characters before logging to prevent log-forging injection."""
    return str(value).replace("\r", "").replace("\n", "")


def _fetch_project_policies_batch(
    client: MonitoringAlertsClient,
    project_ids: Sequence[str],
    *,
    timeout: float,
    executor: ThreadPoolExecutor = _ALERT_POLICY_POOL,
) -> _PolicyBatchResult:
    """Fetch QMS alert policies across ``project_ids`` with cache fast-path and timeout isolation.

    Warm projects are satisfied synchronously via ``get_cached_qms_alert_policies``
    so they never consume worker threads or starve behind slow uncached RPCs.
    Invalid project IDs (e.g. legacy domain-scoped BigQuery project IDs on
    ``/api/alerts/coverage``) are isolated into ``failed_projects``, and pending
    futures that exceed ``timeout`` are explicitly cancelled and recorded in
    ``failed_projects``.
    """
    policies_by_project: dict[str, list[ExistingAlertPolicy]] = {}
    checked_projects: list[str] = []
    forbidden_projects: list[str] = []
    failed_projects: list[str] = []
    uncached_projects: list[str] = []

    for pid in project_ids:
        try:
            cached = client.get_cached_qms_alert_policies(pid)
        except ValueError as exc:
            _LOG.warning(
                "invalid project id %s during alert policy cache lookup: %s",
                _log_safe(pid),
                _log_safe(exc),
            )
            failed_projects.append(pid)
            continue
        if cached is not None:
            policies_by_project[pid] = list(cached)
            checked_projects.append(pid)
        else:
            uncached_projects.append(pid)

    if uncached_projects:
        future_to_project = {
            executor.submit(
                client.list_qms_alert_policies,
                pid,
                timeout=timeout,
            ): pid
            for pid in uncached_projects
        }
        done, pending = concurrent.futures.wait(
            future_to_project.keys(),
            timeout=timeout,
        )
        for fut in pending:
            fut.cancel()
            pid = future_to_project[fut]
            _LOG.warning("alert policy lookup timed out for project %s", _log_safe(pid))
            failed_projects.append(pid)

        for fut in done:
            pid = future_to_project[fut]
            try:
                policies = fut.result()
            except MonitoringPermissionError as exc:
                _LOG.warning(
                    "alert policy lookup forbidden for project %s: %s",
                    _log_safe(pid),
                    _log_safe(exc),
                )
                forbidden_projects.append(pid)
                continue
            except MonitoringError as exc:
                _LOG.warning(
                    "alert policy lookup skipped for project %s: %s",
                    _log_safe(pid),
                    _log_safe(exc),
                )
                failed_projects.append(pid)
                continue
            except Exception as exc:  # noqa: BLE001
                _LOG.warning(
                    "unexpected alert policy lookup error for project %s: %s",
                    _log_safe(pid),
                    _log_safe(exc),
                )
                failed_projects.append(pid)
                continue
            policies_by_project[pid] = policies
            checked_projects.append(pid)

    # Preserve caller priority order across all outcome lists for deterministic responses.
    checked_set = set(checked_projects)
    forbidden_set = set(forbidden_projects)
    failed_set = set(failed_projects)
    return _PolicyBatchResult(
        policies_by_project=policies_by_project,
        checked_projects=[p for p in project_ids if p in checked_set],
        forbidden_projects=[p for p in project_ids if p in forbidden_set],
        failed_projects=[p for p in project_ids if p in failed_set],
    )


router = APIRouter()


class CreateAlertPolicyRequest(BaseModel):
    """Strict browser/API request contract; raw PromQL or policy fields are forbidden."""

    model_config = ConfigDict(extra="forbid")

    project_id: str = Field(..., min_length=1, max_length=128)
    service: str = Field(default="", max_length=256)
    quota_metric: str = Field(..., min_length=1, max_length=512)
    limit_name: str = Field(default="", max_length=256)
    location: str = Field(default="global", max_length=128)
    threshold: float = Field(default=DEFAULT_THRESHOLD)
    notification_channels: list[str] = Field(default_factory=list)


def _resolve_enriched_target(
    authz_ctx: AuthzContext,
    project_id: str,
    row: dict[str, Any] | None = None,
) -> ProjectTarget:
    """Return a hierarchy-enriched ``ProjectTarget`` so Org/Folder grants match cleanly."""
    target = authz_ctx.targets_by_id.get(project_id) if authz_ctx.targets_by_id else None

    org_id = str(
        (target.org_id if target else "") or (row.get("org_id") if row else "") or ""
    ).strip()
    folder_id = str(
        (target.folder_id if target else "") or (row.get("folder_id") if row else "") or ""
    ).strip()
    project_number = str(
        (target.project_number if target else "")
        or (row.get("project_number") if row else "")
        or ""
    ).strip()
    return ProjectTarget(
        project_id=project_id,
        project_number=project_number,
        folder_id=folder_id,
        org_id=org_id,
    )


def _check_can_create(
    caller: CallerIdentity,
    target: ProjectTarget,
    writer_authz: Authorizer,
) -> bool:
    allowed = writer_authz.allowed_projects(caller.email, [target])
    return target.project_id in allowed


def _emit_audit_log(
    *,
    caller_email: str,
    project_id: str,
    service: str,
    quota_metric: str,
    limit_name: str,
    location: str,
    quota_key: str,
    threshold_pct: int | None,
    channel_count: int,
    outcome: str,
    policy_name: str = "",
    detail: str = "",
) -> None:
    record = {
        "event": "QMS_ALERT_POLICY_CREATE_AUDIT",
        "caller_email": caller_email,
        "project_id": project_id,
        "service": service,
        "quota_metric": quota_metric,
        "limit_name": limit_name,
        "location": location,
        "quota_key": quota_key,
        "threshold_pct": threshold_pct,
        "channel_count": channel_count,
        "policy_name": policy_name,
        "outcome": outcome,
        "detail": detail,
    }
    _LOG.info("%s", _log_safe(json.dumps(record, sort_keys=True)))


def _build_threshold_previews(
    *,
    row: dict[str, Any],
    project_number: str,
    dashboard_url: str,
) -> dict[str, dict[str, Any]]:
    norm_proj, norm_svc, norm_metric, norm_limit, norm_loc = normalize_quota_identity(
        project_id=row.get("project_id"),
        service=row.get("service"),
        quota_metric=row.get("quota_metric"),
        limit_name=row.get("limit_name"),
        location=row.get("location"),
    )
    previews: dict[str, dict[str, Any]] = {}
    for thresh in ALLOWED_ALERT_THRESHOLDS:
        payload = build_alert_policy_payload(
            project_id=norm_proj,
            service=norm_svc,
            quota_metric=norm_metric,
            limit_name=norm_limit,
            location=norm_loc,
            quota_class=str(row.get("quota_class") or "RATE"),
            interval_seconds=row.get("interval_seconds"),
            limit_value=row.get("limit_value"),
            is_unlimited=bool(row.get("is_unlimited")),
            threshold=thresh,
            notification_channels=(),
            project_number=project_number,
            dashboard_url=dashboard_url,
        )
        promql = payload["conditions"][0]["conditionPrometheusQueryLanguage"]["query"]
        previews[f"{thresh:.2f}"] = {
            "threshold": thresh,
            "threshold_pct": round(thresh * 100),
            "promql": promql,
            "policy_payload": payload,
        }
    return previews


def _find_authorized_quota(
    caller: CallerIdentity,
    repo_inst: Repository,
    viewer_authz: Authorizer,
    *,
    project_id: str,
    service: str,
    quota_metric: str,
    limit_name: str,
    location: str,
) -> tuple[dict[str, Any], AuthzContext]:
    norm_proj = str(project_id or "").strip()
    try:
        validate_project(norm_proj)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    authz_ctx = resolve_authz(caller, repo_inst, auth=viewer_authz)
    if norm_proj not in authz_ctx.allowed_projects:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Principal {authz_ctx.email} lacks {authz_ctx.permission} on project {norm_proj}"
            ),
        )
    try:
        row = repo_inst.find_quota(
            project_id=norm_proj,
            service=service,
            quota_metric=quota_metric,
            limit_name=limit_name,
            location=location,
            allowed_projects=authz_ctx.allowed_projects,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    if row is None:
        raise HTTPException(status_code=404, detail="Quota not found in warehouse.")
    return row, authz_ctx


@router.get("/api/quota")
def api_quota(
    caller: Annotated[CallerIdentity, Depends(require_caller)],
    r: Annotated[Repository, Depends(repo)],
    viewer_authz: Annotated[Authorizer, Depends(authorizer)],
    project_id: Annotated[str, Query()],
    quota_metric: Annotated[str, Query()],
    service: Annotated[str, Query()] = "",
    limit_name: Annotated[str, Query()] = "",
    location: Annotated[str, Query()] = "global",
) -> dict[str, Any]:
    """Return full serialized risk metadata for one authorized quota (works beyond 500 DOM rows)."""
    row, _ = _find_authorized_quota(
        caller,
        r,
        viewer_authz,
        project_id=project_id,
        service=service,
        quota_metric=quota_metric,
        limit_name=limit_name,
        location=location,
    )
    return {"quota": serialise_risk_row(row)}


@router.get("/api/alerts/context")
def api_alert_context(
    caller: Annotated[CallerIdentity, Depends(require_caller)],
    r: Annotated[Repository, Depends(repo)],
    viewer_authz: Annotated[Authorizer, Depends(authorizer)],
    writer_authz: Annotated[Authorizer, Depends(alert_writer_authorizer)],
    client: Annotated[MonitoringAlertsClient, Depends(monitoring_client)],
    project_id: Annotated[str, Query()],
    quota_metric: Annotated[str, Query()],
    service: Annotated[str, Query()] = "",
    limit_name: Annotated[str, Query()] = "",
    location: Annotated[str, Query()] = "global",
    threshold: Annotated[float, Query()] = DEFAULT_THRESHOLD,
    refresh_channels: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Return server-generated alert preview, guardrails, existing policy, and eligible channels."""
    try:
        canonical_threshold = normalize_alert_threshold(threshold)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    row, authz_ctx = _find_authorized_quota(
        caller,
        r,
        viewer_authz,
        project_id=project_id,
        service=service,
        quota_metric=quota_metric,
        limit_name=limit_name,
        location=location,
    )

    norm_proj, norm_svc, norm_metric, norm_limit, norm_loc = normalize_quota_identity(
        project_id=row.get("project_id"),
        service=row.get("service"),
        quota_metric=row.get("quota_metric"),
        limit_name=row.get("limit_name"),
        location=row.get("location"),
    )
    qkey = quota_alert_key(
        project_id=norm_proj,
        service=norm_svc,
        quota_metric=norm_metric,
        limit_name=norm_limit,
        location=norm_loc,
    )
    target = _resolve_enriched_target(authz_ctx, norm_proj, row)

    current_limit_int = finite_limit_int(
        row.get("limit_value"),
        is_unlimited=bool(row.get("is_unlimited")),
    )
    is_unlimited = current_limit_int is None
    is_fixed_limit = row.get("allows_quota_increase_request") is False
    is_quota_adjuster_auto = (
        row.get("quota_adjuster_enabled") is True and row.get("is_auto_adjustable") is True
    )
    advisories = {
        "is_unlimited": is_unlimited,
        "is_fixed_limit": is_fixed_limit,
        "is_quota_adjuster_auto": is_quota_adjuster_auto,
    }

    creation_enabled = alert_creation_enabled()
    can_create = _check_can_create(caller, target, writer_authz) if creation_enabled else False

    existing_policy: ExistingAlertPolicy | None = None
    channels: list[dict[str, Any]] = []
    monitoring_error: str | None = None
    if creation_enabled:
        try:
            existing_policy = client.find_qms_policy_for_quota(norm_proj, qkey)
        except MonitoringError as exc:
            monitoring_error = str(exc)

        # Gate channel listing strictly on write authorization to avoid leaking
        # project notification metadata to read-only viewers.
        if can_create:
            try:
                raw_channels = client.list_notification_channels(
                    norm_proj,
                    force_refresh=bool(refresh_channels),
                )
                channels = [ch.as_dict() for ch in raw_channels]
            except MonitoringError as exc:
                monitoring_error = monitoring_error or str(exc)

    limit_drifted = bool(
        existing_policy is not None
        and current_limit_int is not None
        and existing_policy.limit_value is not None
        and existing_policy.limit_value != current_limit_int
    )

    encoded_proj = urllib.parse.quote(norm_proj, safe="")
    notifications_url = f"https://console.cloud.google.com/monitoring/alerting/notifications?project={encoded_proj}"
    alerting_url = f"https://console.cloud.google.com/monitoring/alerting/policies/create?project={encoded_proj}"
    dashboard_url = os.environ.get("QMS_DASHBOARD_URL", "")
    gcloud_prefix = gcloud_alert_command_prefix(norm_proj)

    base_response: dict[str, Any] = {
        "quota_key": qkey,
        "project_id": norm_proj,
        "threshold": canonical_threshold,
        "allowed_thresholds": list(ALLOWED_ALERT_THRESHOLDS),
        "creation_enabled": creation_enabled,
        "can_create": can_create,
        "required_permission": ALERT_CREATE_PERMISSION,
        "existing_policy": existing_policy.as_dict() if existing_policy else None,
        "channels": channels,
        "monitoring_error": monitoring_error,
        "advisories": advisories,
        "gcloud_command_prefix": gcloud_prefix,
        "notifications_console_url": notifications_url,
        "alerting_console_url": alerting_url,
    }

    if is_unlimited:
        raw_promql = build_console_promql(
            project_id=norm_proj,
            quota_metric=norm_metric,
            location=norm_loc,
            quota_class=str(row.get("quota_class") or "RATE"),
            interval_seconds=row.get("interval_seconds"),
            limit_value=None,
            threshold=canonical_threshold,
            include_comment=False,
        )
        return {
            **base_response,
            "creatable": False,
            "limit_drifted": False,
            "current_limit_value": None,
            "promql": raw_promql,
            "policy_payload": None,
            "gcloud_command": None,
            "threshold_previews": {},
        }

    previews = _build_threshold_previews(
        row=row,
        project_number=target.project_number,
        dashboard_url=dashboard_url,
    )
    active_preview = previews[f"{canonical_threshold:.2f}"]
    return {
        **base_response,
        "creatable": bool(creation_enabled and can_create and existing_policy is None),
        "limit_drifted": limit_drifted,
        "current_limit_value": current_limit_int,
        "promql": active_preview["promql"],
        "policy_payload": active_preview["policy_payload"],
        "gcloud_command": build_gcloud_alert_command(
            norm_proj, active_preview["policy_payload"]
        ),
        "threshold_previews": previews,
    }


@router.get("/api/alerts/coverage")
def api_alerts_coverage(
    caller: Annotated[CallerIdentity, Depends(require_caller)],
    r: Annotated[Repository, Depends(repo)],
    viewer_authz: Annotated[Authorizer, Depends(authorizer)],
    client: Annotated[MonitoringAlertsClient, Depends(monitoring_client)],
    threshold: Annotated[float | None, Query(ge=0.0, le=1.0)] = None,
) -> dict[str, Any]:
    """Lazily inspect QMS alert policy coverage for up to 10 active-alert projects."""
    if not alert_creation_enabled():
        return {
            "enabled": False,
            "checked_projects": 0,
            "attempted_projects": 0,
            "total_alert_projects": 0,
            "truncated": False,
            "policies_by_key": {},
        }

    authz_ctx = resolve_authz(caller, r, auth=viewer_authz)

    resolved_threshold = (
        float(threshold) if isinstance(threshold, (int, float)) else default_alert_threshold()
    )
    try:
        user_risk = r.risk(
            limit=2000,
            min_ratio=0.0,
            allowed_projects=authz_ctx.allowed_projects,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    alerts = extract_alerts(user_risk, resolved_threshold)
    alert_keys_by_project: dict[str, set[str]] = {}
    for alert in alerts:
        pid = alert.get("project_id")
        qkey = alert.get("qms_quota_key")
        if pid and qkey:
            alert_keys_by_project.setdefault(pid, set()).add(qkey)
    unique_projects = list(
        dict.fromkeys(a["project_id"] for a in alerts if a.get("project_id"))
    )
    total_projects = len(unique_projects)
    projects_to_check = unique_projects[:MAX_COVERAGE_PROJECTS]

    if not projects_to_check:
        return {
            "enabled": True,
            "checked_projects": 0,
            "attempted_projects": 0,
            "total_alert_projects": 0,
            "truncated": False,
            "policies_by_key": {},
        }

    batch = _fetch_project_policies_batch(
        client,
        projects_to_check,
        timeout=COVERAGE_TIMEOUT_SECONDS,
    )
    collected_policies: list[ExistingAlertPolicy] = []
    for pid in batch.checked_projects:
        expected_keys = alert_keys_by_project.get(pid, set())
        collected_policies.extend(
            p
            for p in batch.policies_by_project.get(pid, ())
            if p.qms_quota_key in expected_keys
        )

    succeeded_projects = len(batch.checked_projects)
    indexed = index_policies_by_quota_key(collected_policies)
    return {
        "enabled": True,
        "checked_projects": succeeded_projects,
        "attempted_projects": len(projects_to_check),
        "total_alert_projects": total_projects,
        "truncated": succeeded_projects < total_projects,
        "policies_by_key": {k: pol.as_dict() for k, pol in indexed.items()},
    }


@router.get("/api/alerts/policies")
def api_list_alert_policies(
    caller: Annotated[CallerIdentity, Depends(require_caller)],
    r: Annotated[Repository, Depends(repo)],
    viewer_authz: Annotated[Authorizer, Depends(authorizer)],
    client: Annotated[MonitoringAlertsClient, Depends(monitoring_client)],
    project_id: Annotated[list[str] | None, Query()] = None,
) -> dict[str, Any]:
    """Return project-scoped QMS alert policies for up to 15 authorized projects.

    Keying results under ``policies_by_project[pid][qms_quota_key]`` prevents
    cross-project label spoofing by construction without an additional
    ``quota_risk`` BigQuery scan beyond ``resolve_authz``'s cached project list.
    ``truncated`` strictly signals that authorized requested projects exceeded
    ``MAX_ROW_POLICY_PROJECTS`` (distinct from ``forbidden_projects`` and
    ``failed_projects``).
    """
    requested = _normalize_requested_projects(project_id)

    # Short-circuit read-only deployments before BigQuery/CAI authorization so
    # QMS_ALERT_CREATION_ENABLED=false triggers zero downstream RPCs.
    if not alert_creation_enabled():
        return _policies_response(enabled=False)

    if not requested:
        return _policies_response(enabled=True)

    authz_ctx = resolve_authz(caller, r, auth=viewer_authz)
    # Silently drop unauthorized projects (fail-closed IDOR isolation; never reveal
    # whether an unauthorized project exists or lacks Monitoring permissions).
    authorized = [pid for pid in requested if pid in authz_ctx.allowed_projects]
    if not authorized:
        return _policies_response(enabled=True)

    attempted = authorized[:MAX_ROW_POLICY_PROJECTS]
    batch = _fetch_project_policies_batch(
        client,
        attempted,
        timeout=COVERAGE_TIMEOUT_SECONDS,
    )
    policies_by_project: dict[str, dict[str, dict[str, Any]]] = {}
    for pid in batch.checked_projects:
        indexed = index_policies_by_quota_key(batch.policies_by_project.get(pid, ()))
        policies_by_project[pid] = {k: pol.as_dict() for k, pol in indexed.items()}

    return _policies_response(
        enabled=True,
        checked_projects=batch.checked_projects,
        forbidden_projects=batch.forbidden_projects,
        failed_projects=batch.failed_projects,
        attempted_projects=len(attempted),
        truncated=len(authorized) > MAX_ROW_POLICY_PROJECTS,
        policies_by_project=policies_by_project,
    )


@router.post("/api/alerts/policies", status_code=201)
def api_create_alert_policy(
    body: CreateAlertPolicyRequest,
    caller: Annotated[CallerIdentity, Depends(require_write_csrf)],
    r: Annotated[Repository, Depends(repo)],
    viewer_authz: Annotated[Authorizer, Depends(authorizer)],
    writer_authz: Annotated[Authorizer, Depends(alert_writer_authorizer)],
    client: Annotated[MonitoringAlertsClient, Depends(monitoring_client)],
) -> JSONResponse:
    """Create a QMS-managed Cloud Monitoring AlertPolicy strictly from BigQuery metadata."""
    norm_proj, norm_svc, norm_metric, norm_limit, norm_loc = normalize_quota_identity(
        project_id=body.project_id,
        service=body.service,
        quota_metric=body.quota_metric,
        limit_name=body.limit_name,
        location=body.location,
    )
    qkey = quota_alert_key(
        project_id=norm_proj,
        service=norm_svc,
        quota_metric=norm_metric,
        limit_name=norm_limit,
        location=norm_loc,
    )
    audit_state: dict[str, Any] = {
        "caller_email": caller.email,
        "project_id": norm_proj,
        "service": norm_svc,
        "quota_metric": norm_metric,
        "limit_name": norm_limit,
        "location": norm_loc,
        "quota_key": qkey,
        "threshold_pct": None,
        "channel_count": len(body.notification_channels),
    }

    def _audit(outcome: str, *, policy_name: str = "", detail: str = "") -> None:
        _emit_audit_log(
            **audit_state,
            outcome=outcome,
            policy_name=policy_name,
            detail=detail,
        )

    def _abort(status_code: int, detail: str, *, outcome: str) -> NoReturn:
        _audit(outcome, detail=detail)
        raise HTTPException(status_code=status_code, detail=detail)

    if not alert_creation_enabled():
        _abort(
            403,
            "Direct alert creation is disabled (QMS_ALERT_CREATION_ENABLED=false).",
            outcome="disabled",
        )

    try:
        canonical_threshold = normalize_alert_threshold(body.threshold)
    except (TypeError, ValueError) as exc:
        _abort(400, str(exc), outcome="invalid_threshold")
    audit_state["threshold_pct"] = round(canonical_threshold * 100)

    try:
        row, authz_ctx = _find_authorized_quota(
            caller,
            r,
            viewer_authz,
            project_id=norm_proj,
            service=norm_svc,
            quota_metric=norm_metric,
            limit_name=norm_limit,
            location=norm_loc,
        )
    except HTTPException as exc:
        outcome = _QUOTA_LOOKUP_OUTCOMES.get(exc.status_code, f"lookup_error_{exc.status_code}")
        _audit(outcome, detail=str(exc.detail))
        raise

    # Recompute canonical identity & key from the authoritative warehouse row.
    row_proj, row_svc, row_metric, row_limit, row_loc = normalize_quota_identity(
        project_id=row.get("project_id"),
        service=row.get("service"),
        quota_metric=row.get("quota_metric"),
        limit_name=row.get("limit_name"),
        location=row.get("location"),
    )
    qkey = quota_alert_key(
        project_id=row_proj,
        service=row_svc,
        quota_metric=row_metric,
        limit_name=row_limit,
        location=row_loc,
    )
    audit_state.update(
        project_id=row_proj,
        service=row_svc,
        quota_metric=row_metric,
        limit_name=row_limit,
        location=row_loc,
        quota_key=qkey,
    )
    target = _resolve_enriched_target(authz_ctx, row_proj, row)

    if not _check_can_create(caller, target, writer_authz):
        _abort(
            403,
            f"Principal {caller.email} lacks {ALERT_CREATE_PERMISSION} on project {row_proj}",
            outcome="forbidden_write",
        )

    if (
        finite_limit_int(row.get("limit_value"), is_unlimited=bool(row.get("is_unlimited")))
        is None
    ):
        _abort(
            400,
            "Cannot create a percentage-utilization alert for an unlimited quota.",
            outcome="unlimited_quota",
        )

    try:
        validated_channels = validate_notification_channels(
            body.notification_channels,
            project_id=row_proj,
            project_number=target.project_number,
        )
        policy_payload = build_alert_policy_payload(
            project_id=row_proj,
            service=row_svc,
            quota_metric=row_metric,
            limit_name=row_limit,
            location=row_loc,
            quota_class=str(row.get("quota_class") or "RATE"),
            interval_seconds=row.get("interval_seconds"),
            limit_value=row.get("limit_value"),
            is_unlimited=bool(row.get("is_unlimited")),
            threshold=canonical_threshold,
            notification_channels=validated_channels,
            project_number=target.project_number,
            created_by=caller.email,
            dashboard_url=os.environ.get("QMS_DASHBOARD_URL", ""),
        )
    except (TypeError, ValueError) as exc:
        _abort(400, str(exc), outcome="invalid_payload")
    audit_state["channel_count"] = len(validated_channels)

    try:
        created = client.create_alert_policy(row_proj, policy_payload, quota_key=qkey)
    except DuplicateAlertPolicyError as exc:
        _audit("duplicate", policy_name=exc.existing.name, detail=str(exc))
        return JSONResponse(
            status_code=409,
            content={
                "detail": "A QMS alert policy already exists for this quota.",
                "existing_policy": exc.existing.as_dict(),
            },
        )
    except MonitoringBadRequestError as exc:
        _abort(400, str(exc), outcome="upstream_bad_request")
    except MonitoringPermissionError as exc:
        _abort(403, str(exc), outcome="upstream_permission_denied")
    except MonitoringApiError as exc:
        _abort(502, str(exc), outcome="upstream_error")

    _audit("created", policy_name=created.name)
    return JSONResponse(status_code=201, content={"policy": created.as_dict()})

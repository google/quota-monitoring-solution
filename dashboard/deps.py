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

"""Shared request dependencies, configuration flags, and quota serializers.

Leaf module imported by both :mod:`dashboard.app` and :mod:`dashboard.alert_routes`
so the dashboard dependency graph stays strictly acyclic and FastAPI routes can
inject authentication, CSRF protection, and repository instances declaratively
via ``Depends(...)``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request

from collector.alerts import (
    DEFAULT_THRESHOLD,
    UNLIMITED_LIMIT_THRESHOLD,
    is_unlimited_limit,
    normalize_quota_identity,
    quota_alert_key,
)

from .authz import (
    Authorizer,
    AuthzContext,
    CallerIdentity,
    UnauthenticatedError,
    authenticate_request,
    authorizer,
)
from .csrf import verify_write_csrf
from .queries import Repository, severity

_repo: Repository | None = None


def repo() -> Repository:
    """Built lazily so the container starts even if BigQuery is unreachable.

    Cloud Run treats a failed startup as a failed revision. A dashboard that
    boots and shows an error is far easier to debug than a revision that never
    goes live.
    """
    global _repo
    if _repo is None:
        _repo = Repository()
    return _repo


def env_flag(name: str, *, default: bool = False) -> bool:
    """Parse a boolean environment variable strictly (``1``/``true``/``yes``)."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


def alert_creation_enabled() -> bool:
    """Return True only when opt-in Cloud Monitoring alert creation is explicitly enabled."""
    return env_flag("QMS_ALERT_CREATION_ENABLED", default=False)


def default_alert_threshold() -> float:
    """Resolve ``QMS_ALERT_THRESHOLD`` dynamically at request time."""
    raw = os.environ.get("QMS_ALERT_THRESHOLD")
    if raw is None or not raw.strip():
        return DEFAULT_THRESHOLD
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_THRESHOLD
    if 0.0 <= val <= 1.0:
        return val
    return DEFAULT_THRESHOLD


def require_caller(request: Request) -> CallerIdentity:
    """FastAPI dependency returning the cryptographically verified caller or HTTP 401."""
    try:
        return authenticate_request(request)
    except UnauthenticatedError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def require_write_csrf(
    request: Request,
    caller: Annotated[CallerIdentity, Depends(require_caller)],
) -> CallerIdentity:
    """FastAPI dependency enforcing caller authn + fail-closed browser write CSRF."""
    verify_write_csrf(request, caller)
    return caller


def resolve_authz(
    caller: CallerIdentity,
    r: Repository,
    *,
    auth: Authorizer | None = None,
) -> AuthzContext:
    """Resolve the caller's authorized project set and hierarchy targets."""
    r.warm_caches()
    targets = r.known_projects()
    active_auth = auth if auth is not None else authorizer()
    allowed = active_auth.allowed_projects(caller.email, targets)
    return AuthzContext(
        email=caller.email,
        auth_source=caller.auth_source,
        permission=active_auth.permission,
        allowed_projects=allowed,
        total_projects=len(targets),
        targets_by_id={t.project_id: t for t in targets},
    )


def pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:.1f}%"


def num(value: Any) -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number >= UNLIMITED_LIMIT_THRESHOLD:
        return "Unlimited"
    if number >= 1_000_000:
        return f"{number / 1_000_000:.1f}M"
    if number >= 1_000:
        return f"{number / 1_000:.1f}k"
    if number.is_integer():
        return f"{int(number):,}"
    return f"{number:.2f}"


def row_quota_key(row: Mapping[str, Any]) -> str:
    """Compute canonical 16-hex ``qms_quota_key`` for an SSR or JSON quota row."""
    return quota_alert_key(
        project_id=row.get("project_id"),
        service=row.get("service"),
        quota_metric=row.get("quota_metric"),
        limit_name=row.get("limit_name"),
        location=row.get("location"),
    )


def serialise_quota_metadata(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize shared quota identity and governance metadata across all API surfaces."""
    norm_proj, norm_svc, norm_metric, norm_limit, norm_loc = normalize_quota_identity(
        project_id=row.get("project_id"),
        service=row.get("service"),
        quota_metric=row.get("quota_metric"),
        limit_name=row.get("limit_name"),
        location=row.get("location"),
    )
    adj = row.get("quota_adjuster_enabled")
    has_rec = row.get("has_active_recommendation") is True
    auto_adj = row.get("is_auto_adjustable")
    allows_qir = row.get("allows_quota_increase_request")
    unlim = is_unlimited_limit(
        row.get("limit_value"),
        is_unlimited=bool(row.get("is_unlimited")),
    )
    return {
        "project_id": norm_proj,
        "service": norm_svc,
        "quota_metric": norm_metric,
        "limit_name": norm_limit,
        "location": norm_loc,
        "qms_quota_key": quota_alert_key(
            project_id=norm_proj,
            service=norm_svc,
            quota_metric=norm_metric,
            limit_name=norm_limit,
            location=norm_loc,
        ),
        "quota_class": row.get("quota_class") or "RATE",
        "interval_seconds": row.get("interval_seconds") or 60,
        "adjuster": ("ENABLED" if adj is True else ("DISABLED" if adj is False else "UNKNOWN")),
        "has_active_recommendation": has_rec,
        "is_auto_adjustable": (
            "TRUE" if auto_adj is True else ("FALSE" if auto_adj is False else "UNKNOWN")
        ),
        "allows_quota_increase_request": (
            "TRUE" if allows_qir is True else ("FALSE" if allows_qir is False else "UNKNOWN")
        ),
        "is_unlimited": unlim,
        "limit_value": row.get("limit_value"),
    }


def extract_alerts(risk_rows: list[dict[str, Any]], threshold: float) -> list[dict[str, Any]]:
    """Return comparable quotas whose 7d, 30d, or current ratio meets ``threshold``."""
    out: list[dict[str, Any]] = []
    for row in risk_rows:
        r30 = float(row.get("peak_ratio_30d") or 0.0)
        r7 = float(row.get("peak_ratio_7d") or 0.0)
        rcurr = float(row.get("current_ratio") or 0.0)
        worst = max(r30, r7, rcurr)
        if worst >= threshold:
            meta = serialise_quota_metadata(row)
            out.append(
                {
                    **meta,
                    "peak_ratio_7d": row.get("peak_ratio_7d"),
                    "peak_ratio_30d": row.get("peak_ratio_30d"),
                    "current_ratio": row.get("current_ratio"),
                    "worst_ratio": round(worst, 4),
                }
            )
    out.sort(key=lambda item: (-item["worst_ratio"], item["project_id"], item["quota_metric"]))
    return out


def serialise_risk_row(row: dict[str, Any]) -> dict[str, Any]:
    """Format a risk row for dynamic client-side table rendering via /api/risk & /api/quota."""
    meta = serialise_quota_metadata(row)
    r7 = row.get("peak_ratio_7d")
    r30 = row.get("peak_ratio_30d")
    is_unlim = meta["is_unlimited"]
    return {
        **meta,
        "limit_fmt": "Unlimited" if is_unlim else num(meta["limit_value"]),
        "peak_usage_7d": row.get("peak_usage_7d"),
        "peak7_fmt": num(row.get("peak_usage_7d")),
        "peak_ratio_7d": r7,
        "pct7_fmt": pct(r7),
        "sev7": severity(r7),
        "peak_ratio_30d": r30,
        "pct30_fmt": pct(r30),
        "sev30": severity(r30),
    }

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

"""Dashboard service.

Replaces the Looker Studio report the previous generation depended on. That
report had to be copied by hand, pointed at a data source by hand, and could
not express the one thing this data needs -- a filter on whether a ratio is
meaningful at all. Serving it ourselves costs one small Cloud Run service and
makes the data-quality view possible.

Read-only by default: it issues SELECTs against precomputed BigQuery views and
performs no GCP writes unless ``QMS_ALERT_CREATION_ENABLED=true`` is explicitly
opted in (which adds a create-only Cloud Monitoring alert policy endpoint gated
per project on the caller holding ``monitoring.alertPolicies.create``). Every
user-facing route enforces cryptographic caller authentication (Direct Cloud Run
IAP JWT or Google OIDC Bearer token) and per-user project authorization
(``cloudquotas.quotaInfos.list`` evaluated across Org / Folder / Project
hierarchy via Cloud Asset Inventory).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from . import alert_routes
from .authz import (
    AuthzContext,
    CallerIdentity,
    UnauthenticatedError,
    authenticate_request,
    authorizer,
    clear_authz_cache,
)
from .deps import (
    alert_creation_enabled,
    default_alert_threshold,
    repo,
    require_write_csrf,
    resolve_authz,
    row_quota_key,
)
from .deps import (
    extract_alerts as _extract_alerts,
)
from .deps import (
    num as _num,
)
from .deps import (
    pct as _pct,
)
from .deps import (
    serialise_risk_row as _serialise_risk_row,
)
from .monitoring_alerts import clear_monitoring_cache
from .queries import Repository, clear_cache, severity

_LOG = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent
STATIC_DIR = BASE_DIR / "static"
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _static_asset_hash(*filenames: str) -> str:
    """Compute a short content hash over bundled static assets for cache busting."""
    digest = hashlib.sha256()
    for name in filenames:
        path = STATIC_DIR / name
        if path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()[:8]


def _require_caller(request: Request) -> CallerIdentity:
    try:
        return authenticate_request(request)
    except UnauthenticatedError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _resolve_authz(caller: CallerIdentity, r: Repository) -> AuthzContext:
    return resolve_authz(caller, r, auth=authorizer())


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Warm the BigQuery cache in a background thread as soon as the worker starts."""
    if os.environ.get("QMS_PROJECT"):
        try:
            repo().warm_async()
        except Exception:  # noqa: BLE001
            _LOG.warning("could not schedule startup cache warm-up", exc_info=True)
    yield


app = FastAPI(
    title="Quota Monitoring",
    docs_url=None,
    redoc_url=None,
    lifespan=_lifespan,
)
app.add_middleware(GZipMiddleware, minimum_size=500)


templates.env.filters["pct"] = _pct
templates.env.filters["num"] = _num
templates.env.globals["severity"] = severity
templates.env.globals["row_quota_key"] = row_quota_key
templates.env.globals["asset_version"] = _static_asset_hash("alerts.js", "alerts.css")

_STATIC_CACHE_HEADERS = {"Cache-Control": "public, max-age=86400"}

app.include_router(alert_routes.router)


@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "favicon.ico",
        media_type="image/x-icon",
        headers=_STATIC_CACHE_HEADERS,
    )


@app.get("/favicon.png", include_in_schema=False)
def favicon_png() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "favicon.png",
        media_type="image/png",
        headers=_STATIC_CACHE_HEADERS,
    )


@app.get("/static/logo.png", include_in_schema=False)
def static_logo_png() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "logo.png",
        media_type="image/png",
        headers=_STATIC_CACHE_HEADERS,
    )


@app.get("/static/alerts.js", include_in_schema=False)
def static_alerts_js() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "alerts.js",
        media_type="application/javascript; charset=utf-8",
        headers=_STATIC_CACHE_HEADERS,
    )


@app.get("/static/alerts.css", include_in_schema=False)
def static_alerts_css() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "alerts.css",
        media_type="text/css; charset=utf-8",
        headers=_STATIC_CACHE_HEADERS,
    )


@app.get("/livez")
@app.get("/healthz")
def healthz() -> dict:
    """Liveness only -- deliberately does not touch BigQuery.

    Cloud Run's health check should answer "is the process serving?", not "is
    the warehouse up?". Conflating the two turns a BigQuery blip into a restart
    loop. ``/livez`` is the primary route because Google's ``*.run.app`` edge
    intercepts ``/healthz`` on external requests.
    """
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> JSONResponse:
    try:
        repo().freshness()
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("readiness check failed: %s", exc)
        return JSONResponse(
            {"status": "degraded", "error": "warehouse_unavailable"}, status_code=503
        )
    return JSONResponse({"status": "ok"})


@app.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    min_ratio: float = Query(0.0, ge=0.0, le=1.0),
    project_id: str = Query(""),
    service: str = Query(""),
    quota_metric: str = Query(""),
    recommended_only: bool = Query(False),
    limit: int = Query(500, ge=1, le=2000),
) -> HTMLResponse:
    caller = _require_caller(request)
    r = repo()
    alert_threshold = default_alert_threshold()
    creation_enabled = alert_creation_enabled()
    try:
        authz_ctx = _resolve_authz(caller, r)
        snap = r.snapshot(
            limit=limit,
            min_ratio=min_ratio,
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            recommended_only=recommended_only,
            allowed_projects=authz_ctx.allowed_projects,
        )
        all_user_risk = r.risk(
            limit=2000,
            min_ratio=0.0,
            allowed_projects=authz_ctx.allowed_projects,
        )
        alerts = _extract_alerts(all_user_risk, alert_threshold)
        context = {
            **snap,
            "alerts": alerts,
            "alert_threshold": alert_threshold,
            "alert_creation_enabled": creation_enabled,
            "authz": authz_ctx,
            "min_ratio": min_ratio,
            "recommended_only": recommended_only,
            "host_project": r.project,
            "dataset": r.dataset,
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001 - render the failure, don't 500
        _LOG.exception("dashboard query failed")
        context = {
            "summary": {},
            "facets": [],
            "risk": [],
            "movers": [],
            "hierarchy": [],
            "quality": [],
            "freshness": {},
            "alerts": [],
            "alert_threshold": alert_threshold,
            "alert_creation_enabled": creation_enabled,
            "authz": AuthzContext(
                email=caller.email,
                auth_source=caller.auth_source,
                permission=authorizer().permission,
                allowed_projects=frozenset(),
                total_projects=0,
            ),
            "min_ratio": min_ratio,
            "recommended_only": recommended_only,
            "host_project": os.environ.get("QMS_PROJECT", ""),
            "dataset": os.environ.get("QMS_DATASET", "quota_monitoring"),
            "error": str(exc),
        }
    return templates.TemplateResponse(request, "index.html", context)


@app.get("/api/risk")
def api_risk(
    request: Request,
    project_id: str = Query(""),
    service: str = Query(""),
    quota_metric: str = Query(""),
    min_ratio: float = Query(0.0, ge=0.0, le=1.0),
    recommended_only: bool = Query(False),
    limit: int = Query(500, ge=1, le=2000),
) -> dict:
    """Return filtered comparable quota rows for dynamic table lookup at 100-500+ project scale."""
    caller = _require_caller(request)
    r = repo()
    authz_ctx = _resolve_authz(caller, r)
    try:
        rows = r.risk(
            limit=limit,
            min_ratio=min_ratio,
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            recommended_only=recommended_only,
            allowed_projects=authz_ctx.allowed_projects,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    serialised = [_serialise_risk_row(row) for row in rows]
    return {
        "count": len(serialised),
        "rows": serialised,
    }


@app.get("/api/alerts")
def api_alerts(
    request: Request,
    threshold: float | None = Query(None, ge=0.0, le=1.0),
) -> dict:
    """Return active quota threshold breaches (>= QMS_ALERT_THRESHOLD) for the caller's projects."""
    caller = _require_caller(request)
    r = repo()
    authz_ctx = _resolve_authz(caller, r)
    resolved_threshold = (
        float(threshold) if isinstance(threshold, (int, float)) else default_alert_threshold()
    )
    try:
        snap = r.snapshot(
            limit=2000,
            min_ratio=0.0,
            allowed_projects=authz_ctx.allowed_projects,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    alerts = _extract_alerts(snap.get("risk", []), resolved_threshold)
    freshness = snap.get("freshness") or {}
    collected_at = freshness.get("collected_at")
    snapshot_iso = (
        collected_at.isoformat()
        if hasattr(collected_at, "isoformat")
        else str(collected_at or "")
    )
    return {
        "snapshot_time": snapshot_iso,
        "threshold": resolved_threshold,
        "count": len(alerts),
        "alerts": alerts,
    }


@app.get("/api/history")
def history(
    request: Request,
    project_id: str,
    service: str,
    quota_metric: str,
    location: str,
    limit_name: str = "",
) -> dict:
    caller = _require_caller(request)
    r = repo()
    authz_ctx = _resolve_authz(caller, r)
    if project_id not in authz_ctx.allowed_projects:
        raise HTTPException(
            status_code=403,
            detail=(
                f"Principal {caller.email} lacks {authz_ctx.permission} on project {project_id}"
            ),
        )
    try:
        rows = r.history(
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            limit_name=limit_name,
            location=location,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"series": rows}


@app.get("/api/quality/{flag}")
def quality_detail(request: Request, flag: str) -> dict:
    caller = _require_caller(request)
    r = repo()
    authz_ctx = _resolve_authz(caller, r)
    try:
        return {"rows": r.quality_rows(flag, allowed_projects=authz_ctx.allowed_projects)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/refresh")
def refresh(_caller: Annotated[CallerIdentity, Depends(require_write_csrf)]) -> dict:
    """Drop BigQuery, IAM authorization, and Monitoring caches and trigger a fresh snapshot."""
    clear_cache()
    clear_authz_cache()
    clear_monitoring_cache()
    if os.environ.get("QMS_PROJECT"):
        repo().warm_async()
    return {"status": "cleared"}


def main() -> None:
    import argparse

    import uvicorn

    from . import queries as qmod

    parser = argparse.ArgumentParser(description="Run the QMS dashboard service.")
    parser.add_argument("--project", default=os.environ.get("QMS_PROJECT", ""))
    parser.add_argument("--dataset", default=os.environ.get("QMS_DATASET", "quota_monitoring"))
    parser.add_argument("--bq-location", default=os.environ.get("QMS_BQ_LOCATION", "US"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    parser.add_argument(
        "--dev-user",
        default="",
        help="Local development only: set QMS_AUTHZ_MODE=dev and QMS_DEV_USER_EMAIL.",
    )
    args = parser.parse_args()

    if args.project:
        os.environ["QMS_PROJECT"] = args.project
        qmod.PROJECT = args.project
    if args.dataset:
        os.environ["QMS_DATASET"] = args.dataset
        qmod.DATASET = args.dataset
    if args.bq_location:
        os.environ["QMS_BQ_LOCATION"] = args.bq_location
        qmod.LOCATION = args.bq_location
    if args.dev_user and not os.environ.get("K_SERVICE"):
        os.environ["QMS_AUTHZ_MODE"] = "dev"
        os.environ["QMS_DEV_USER_EMAIL"] = args.dev_user

    uvicorn.run(
        app,
        host="0.0.0.0",  # noqa: S104 - Cloud Run requires binding all interfaces
        port=args.port,
        log_level=os.environ.get("QMS_LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()

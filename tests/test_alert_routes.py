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

"""End-to-end ASGI API integration & adversarial security tests for QMS v6 alert routes.

Covers quality plan scenarios IT-1 through IT-6 and SEC-1 through SEC-4 against the
real FastAPI application (routing, Pydantic validation, dependency overrides,
status codes, headers, audit logging, and Jinja SSR) without external HTTP clients.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import threading
import urllib.parse
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import MagicMock

import pytest

import dashboard.alert_routes as routes_mod
import dashboard.app as app_mod
import dashboard.authz as authz_mod
import dashboard.deps as deps_mod
import dashboard.monitoring_alerts as mon_mod
from collector.alerts import (
    QMS_LABEL_LIMIT_VALUE,
    QMS_LABEL_MANAGED_BY,
    QMS_LABEL_MANAGED_BY_VALUE,
    QMS_LABEL_QUOTA_KEY,
    QMS_LABEL_THRESHOLD_PCT,
    quota_alert_key,
)
from dashboard.authz import (
    ALERT_CREATE_PERMISSION,
    AuthzContext,
    CallerIdentity,
    ProjectTarget,
    UnauthenticatedError,
)
from dashboard.monitoring_alerts import (
    DuplicateAlertPolicyError,
    ExistingAlertPolicy,
    MonitoringAlertsClient,
    MonitoringApiError,
    MonitoringBadRequestError,
    MonitoringPermissionError,
    NotificationChannel,
)
from dashboard.queries import Repository, clear_cache


@dataclass
class _AsgiResponse:
    status_code: int
    headers: dict[str, str]
    body: bytes

    @property
    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        return json.loads(self.text)


class _AsgiClient:
    """Minimal hermetic ASGI runner executing the full FastAPI application."""

    def __init__(self, asgi_app: Any) -> None:
        self._app = asgi_app

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        scheme: str = "https",
        host: str = "dash.example.com",
    ) -> _AsgiResponse:
        query_bytes = (
            urllib.parse.urlencode(params, doseq=True).encode("utf-8") if params else b""
        )
        raw_body = b""
        hdrs: dict[str, str] = {"host": host}
        if json_body is not None:
            raw_body = json.dumps(json_body).encode("utf-8")
            hdrs["content-type"] = "application/json"
            hdrs["content-length"] = str(len(raw_body))
        for k, v in (headers or {}).items():
            hdrs[k.lower()] = v

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": scheme,
            "path": path,
            "raw_path": path.encode("utf-8"),
            "query_string": query_bytes,
            "headers": [(k.encode("latin-1"), v.encode("latin-1")) for k, v in hdrs.items()],
            "client": ("127.0.0.1", 50000),
            "server": (host, 443 if scheme == "https" else 80),
        }

        sent_body = False
        status_code = 500
        resp_headers: dict[str, str] = {}
        chunks: list[bytes] = []

        async def receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": raw_body, "more_body": False}
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                for hk, hv in message.get("headers", []):
                    resp_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))

        asyncio.run(self._app(scope, receive, send))
        return _AsgiResponse(
            status_code=status_code,
            headers=resp_headers,
            body=b"".join(chunks),
        )

    def get(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _AsgiResponse:
        return self.request("GET", path, params=params, headers=headers)

    def post(
        self,
        path: str,
        *,
        json_body: Any | None = None,
        headers: dict[str, str] | None = None,
        scheme: str = "https",
        host: str = "dash.example.com",
    ) -> _AsgiResponse:
        return self.request(
            "POST",
            path,
            json_body=json_body,
            headers=headers,
            scheme=scheme,
            host=host,
        )


def _sample_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "project_id": "proj-alpha",
        "project_number": "123456",
        "folder_id": "F1",
        "org_id": "900",
        "service": "compute.googleapis.com",
        "quota_metric": "compute.googleapis.com/cpus",
        "limit_name": "CPUS-per-project-region",
        "location": "us-central1",
        "quota_class": "ALLOCATION",
        "interval_seconds": None,
        "quota_adjuster_enabled": True,
        "has_active_recommendation": True,
        "is_auto_adjustable": True,
        "allows_quota_increase_request": True,
        "is_unlimited": False,
        "limit_value": 100,
        "peak_usage_7d": 85,
        "peak_ratio_7d": 0.85,
        "peak_ratio_30d": 0.88,
        "current_ratio": 0.82,
    }
    row.update(overrides)
    return row


def _iap_csrf_headers(origin: str = "https://dash.example.com") -> dict[str, str]:
    return {
        "x-qms-requested-with": "fetch",
        "origin": origin,
        "sec-fetch-site": "same-origin",
    }


def _valid_post_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "project_id": "proj-alpha",
        "service": "compute.googleapis.com",
        "quota_metric": "compute.googleapis.com/cpus",
        "limit_name": "CPUS-per-project-region",
        "location": "us-central1",
        "threshold": 0.80,
        "notification_channels": ["projects/proj-alpha/notificationChannels/101"],
    }
    body.update(overrides)
    return body


def _sample_policy(
    *,
    name: str = "projects/proj-alpha/alertPolicies/9001",
    enabled: bool = True,
    qkey: str = "",
    limit_value: int = 100,
) -> ExistingAlertPolicy:
    resolved_key = qkey or quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    policy_id = name.rsplit("/", 1)[-1]
    return ExistingAlertPolicy(
        name=name,
        display_name="[QMS] proj-alpha cpus",
        enabled=enabled,
        qms_quota_key=resolved_key,
        threshold_pct=80,
        limit_value=limit_value,
        notification_channels=("projects/proj-alpha/notificationChannels/101",),
        console_url=f"https://console.cloud.google.com/monitoring/alerting/policies/{policy_id}?project=proj-alpha",
    )


@pytest.fixture
def client() -> _AsgiClient:
    return _AsgiClient(app_mod.app)


@pytest.fixture(autouse=True)
def _clean_env_and_caches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Guarantee hermetic env, dependency overrides, and singleton isolation across tests."""
    for var in (
        "QMS_ALERT_CREATION_ENABLED",
        "QMS_ALERT_THRESHOLD",
        "QMS_DASHBOARD_URL",
        "QMS_WRITE_AUTHZ_CACHE_TTL",
        "QMS_AUTHZ_MODE",
        "QMS_PROJECT",
    ):
        monkeypatch.delenv(var, raising=False)
    clear_cache()
    monkeypatch.setattr(authz_mod, "_authorizer", None)
    monkeypatch.setattr(authz_mod, "_alert_writer_authorizer", None)
    monkeypatch.setattr(mon_mod, "_client", None)
    app_mod.app.dependency_overrides.clear()
    try:
        yield
    finally:
        app_mod.app.dependency_overrides.clear()


def _wire_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    caller: CallerIdentity | None = None,
    allowed_projects: frozenset[str] = frozenset({"proj-alpha"}),
    targets: list[ProjectTarget] | None = None,
    rows: list[dict[str, Any]] | None = None,
    writer_allowed: frozenset[str] = frozenset({"proj-alpha"}),
    monitoring_mock: Any | None = None,
) -> tuple[MagicMock, MagicMock, Any]:
    active_caller = caller or CallerIdentity(email="sre@example.com", auth_source="iap")

    all_targets = targets or [
        ProjectTarget(
            project_id="proj-alpha", project_number="123456", folder_id="F1", org_id="900"
        )
    ]
    all_rows = rows if rows is not None else [_sample_row()]
    fake_repo = MagicMock()
    fake_repo.project = "host-proj"
    fake_repo.dataset = "quota_monitoring"
    fake_repo.known_projects.return_value = all_targets

    def fake_find_quota(
        *,
        project_id: str,
        service: str,
        quota_metric: str,
        limit_name: str = "",
        location: str = "global",
        allowed_projects: Any = None,
    ) -> dict[str, Any] | None:
        if allowed_projects is not None and project_id not in set(allowed_projects):
            raise PermissionError(f"denied {project_id}")
        for r in all_rows:
            if (
                r["project_id"] == project_id
                and (not service or r.get("service") == service)
                and r["quota_metric"] == quota_metric
                and (r.get("limit_name") or "") == (limit_name or "")
                and ((r.get("location") or "").strip() or "global")
                == ((location or "").strip() or "global")
            ):
                return r
        return None

    fake_repo.find_quota.side_effect = fake_find_quota
    fake_repo.risk.return_value = list(all_rows)

    fake_viewer = MagicMock()
    fake_viewer.permission = "cloudquotas.quotaInfos.list"
    fake_viewer.allowed_projects.side_effect = lambda _email, tgts: frozenset(
        t.project_id for t in tgts if t.project_id in allowed_projects
    )

    fake_writer = MagicMock()
    fake_writer.permission = ALERT_CREATE_PERMISSION
    fake_writer.allowed_projects.side_effect = lambda _email, tgts: frozenset(
        t.project_id for t in tgts if t.project_id in writer_allowed
    )

    mon = (
        monitoring_mock
        if monitoring_mock is not None
        else MagicMock(spec=MonitoringAlertsClient)
    )
    if monitoring_mock is None:
        mon.get_cached_qms_alert_policies.return_value = None
        mon.find_qms_policy_for_quota.return_value = None
        mon.list_notification_channels.return_value = [
            NotificationChannel(
                name="projects/proj-alpha/notificationChannels/101",
                display_name="SRE Email",
                channel_type="email",
                target_summary="sre@example.com",
            )
        ]

    # FastAPI declarative dependency overrides for alert_routes & POST /api/refresh.
    app_mod.app.dependency_overrides[deps_mod.require_caller] = lambda: active_caller
    app_mod.app.dependency_overrides[deps_mod.repo] = lambda: fake_repo
    app_mod.app.dependency_overrides[authz_mod.authorizer] = lambda: fake_viewer
    app_mod.app.dependency_overrides[authz_mod.alert_writer_authorizer] = lambda: fake_writer
    app_mod.app.dependency_overrides[mon_mod.monitoring_client] = lambda: mon

    # Legacy direct-call SSR handler overrides in dashboard.app.
    monkeypatch.setattr(app_mod, "_require_caller", lambda _req: active_caller)
    monkeypatch.setattr(app_mod, "repo", lambda: fake_repo)
    ctx = AuthzContext(
        email=active_caller.email,
        auth_source=active_caller.auth_source,
        permission="cloudquotas.quotaInfos.list",
        allowed_projects=allowed_projects,
        total_projects=len(all_targets),
        targets_by_id={t.project_id: t for t in all_targets},
    )
    monkeypatch.setattr(app_mod, "_resolve_authz", lambda _c, _r: ctx)
    return fake_repo, fake_writer, mon


# ---------------------------------------------------------------------------
# IT-1: GET /api/quota
# ---------------------------------------------------------------------------


def test_api_quota_authorized_unknown_forbidden_invalid_and_unlimited_normalization(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-1: GET /api/quota covers 200, 404, 403, 400 and consistent is_unlimited normalization."""
    rows = [
        _sample_row(),
        _sample_row(
            quota_metric="compute.googleapis.com/zero_limit",
            limit_name="",
            location="global",
            is_unlimited=False,
            limit_value=0,
        ),
        _sample_row(
            quota_metric="compute.googleapis.com/huge_limit",
            limit_name="",
            location="global",
            is_unlimited=False,
            limit_value=1e18,
        ),
    ]
    _wire_app(monkeypatch, allowed_projects=frozenset({"proj-alpha"}), rows=rows)

    ok = client.get(
        "/api/quota",
        params={
            "project_id": "proj-alpha",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/cpus",
            "limit_name": "CPUS-per-project-region",
            "location": "us-central1",
        },
    )
    assert ok.status_code == 200
    quota = ok.json()["quota"]
    assert quota["project_id"] == "proj-alpha"
    assert quota["limit_fmt"] == "100"
    assert quota["is_unlimited"] is False
    assert quota["adjuster"] == "ENABLED"
    assert quota["qms_quota_key"] == quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )

    # Consistent is_unlimited_limit normalization even when raw BQ is_unlimited=False.
    for metric in ("compute.googleapis.com/zero_limit", "compute.googleapis.com/huge_limit"):
        r_unlim = client.get(
            "/api/quota",
            params={
                "project_id": "proj-alpha",
                "service": "compute.googleapis.com",
                "quota_metric": metric,
                "location": "global",
            },
        )
        assert r_unlim.status_code == 200
        q_unlim = r_unlim.json()["quota"]
        assert q_unlim["is_unlimited"] is True
        assert q_unlim["limit_fmt"] == "Unlimited"

    missing = client.get(
        "/api/quota",
        params={"project_id": "proj-alpha", "quota_metric": "compute.googleapis.com/missing"},
    )
    assert missing.status_code == 404

    forbidden = client.get(
        "/api/quota",
        params={"project_id": "proj-other", "quota_metric": "compute.googleapis.com/cpus"},
    )
    assert forbidden.status_code == 403

    bad_proj = client.get(
        "/api/quota",
        params={
            "project_id": "proj-a/../proj-b",
            "quota_metric": "compute.googleapis.com/cpus",
        },
    )
    assert bad_proj.status_code == 400


def test_api_quota_unauthenticated_returns_401(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-1: Missing or invalid caller credentials return HTTP 401 cleanly."""
    monkeypatch.setattr(
        deps_mod,
        "authenticate_request",
        lambda _req: (_ for _ in ()).throw(UnauthenticatedError("missing IAP JWT")),
    )
    unauth = client.get(
        "/api/quota",
        params={"project_id": "proj-alpha", "quota_metric": "compute.googleapis.com/cpus"},
    )
    assert unauth.status_code == 401


# ---------------------------------------------------------------------------
# IT-2 & SEC-1: GET /api/alerts/context
# ---------------------------------------------------------------------------


def test_api_alerts_context_feature_disabled_and_confused_deputy_channel_gating(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-2 / SEC-1: Disabled flag & viewer-only callers never trigger channel listing."""
    _, fake_writer, mon = _wire_app(monkeypatch, writer_allowed=frozenset())
    params = {
        "project_id": "proj-alpha",
        "service": "compute.googleapis.com",
        "quota_metric": "compute.googleapis.com/cpus",
        "limit_name": "CPUS-per-project-region",
        "location": "us-central1",
    }

    # 1. Explicit Terraform string "false" must evaluate falsy (never bool("false") == True).
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "false")
    res_off = client.get("/api/alerts/context", params=params)
    assert res_off.status_code == 200
    body_off = res_off.json()
    assert body_off["creation_enabled"] is False
    assert body_off["can_create"] is False
    assert body_off["creatable"] is False
    assert body_off["channels"] == []
    assert body_off["existing_policy"] is None
    assert (
        body_off["gcloud_command_prefix"]
        == 'gcloud monitoring policies create --project="proj-alpha" --policy-from-file=-'
    )
    assert "gcloud monitoring policies create" in body_off["gcloud_command"]
    assert len(body_off["threshold_previews"]) == 5
    # Redundant per-threshold gcloud_command strings are omitted; only top-level + prefix exist.
    assert all("gcloud_command" not in p for p in body_off["threshold_previews"].values())
    assert mon.find_qms_policy_for_quota.call_count == 0
    assert mon.list_notification_channels.call_count == 0
    assert fake_writer.allowed_projects.call_count == 0

    # 2. SEC-1: Feature enabled + viewer-only principal -> can_create=False, channels=[], 0 channel RPCs.
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    res_viewer = client.get("/api/alerts/context", params=params)
    assert res_viewer.status_code == 200
    body_viewer = res_viewer.json()
    assert body_viewer["creation_enabled"] is True
    assert body_viewer["can_create"] is False
    assert body_viewer["creatable"] is False
    assert body_viewer["channels"] == []
    assert mon.list_notification_channels.call_count == 0
    # Verify hierarchy-enriched ProjectTarget was passed to write authorizer.
    passed_targets = fake_writer.allowed_projects.call_args.args[1]
    assert passed_targets == [
        ProjectTarget(
            project_id="proj-alpha", project_number="123456", folder_id="F1", org_id="900"
        )
    ]

    # Invalid threshold returns HTTP 400.
    bad_thresh = client.get("/api/alerts/context", params={**params, "threshold": 0.85})
    assert bad_thresh.status_code == 400


def test_api_alerts_context_editor_existing_drift_unlimited_advisories_and_degradation(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-2: Covers editor channels, enabled/disabled drift, Monitoring errors, unlimited, advisories."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    rows = [
        _sample_row(
            quota_metric="compute.googleapis.com/cpus",
            limit_value=100,
            allows_quota_increase_request=False,
            quota_adjuster_enabled=False,
            is_auto_adjustable=True,
        ),
        _sample_row(
            quota_metric="compute.googleapis.com/unlimited_q",
            limit_name="",
            location="global",
            is_unlimited=True,
            limit_value=1e18,
            allows_quota_increase_request=None,
            quota_adjuster_enabled=True,
            is_auto_adjustable=True,
        ),
    ]
    _, _, mon = _wire_app(monkeypatch, rows=rows, writer_allowed=frozenset({"proj-alpha"}))

    # 1. Existing disabled policy with drifted limit (80 != 100) + strict advisory predicates.
    mon.find_qms_policy_for_quota.return_value = _sample_policy(
        name="projects/proj-alpha/alertPolicies/55",
        enabled=False,
        limit_value=80,
    )
    res = client.get(
        "/api/alerts/context",
        params={
            "project_id": "proj-alpha",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/cpus",
            "limit_name": "CPUS-per-project-region",
            "location": "us-central1",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["can_create"] is True
    assert data["creatable"] is False  # existing policy blocks duplicate create
    assert data["existing_policy"]["enabled"] is False
    assert data["limit_drifted"] is True
    assert data["advisories"] == {
        "is_unlimited": False,
        "is_fixed_limit": True,
        # quota_adjuster_enabled=False -> must NOT warn even though is_auto_adjustable=True
        "is_quota_adjuster_auto": False,
    }
    assert len(data["channels"]) == 1

    # 2. Monitoring API 403/502 degrades gracefully into monitoring_error (HTTP 200, never 500).
    mon.find_qms_policy_for_quota.side_effect = MonitoringPermissionError(
        "monitoring forbidden"
    )
    mon.list_notification_channels.side_effect = MonitoringApiError("upstream 502")
    res_deg = client.get(
        "/api/alerts/context",
        params={
            "project_id": "proj-alpha",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/cpus",
            "limit_name": "CPUS-per-project-region",
            "location": "us-central1",
        },
    )
    assert res_deg.status_code == 200
    deg = res_deg.json()
    assert "monitoring forbidden" in deg["monitoring_error"]
    assert deg["channels"] == []
    assert deg["gcloud_command"]

    # 3. Unlimited quota returns HTTP 200 with creatable=False, policy_payload=None, raw PromQL.
    mon.find_qms_policy_for_quota.side_effect = None
    mon.find_qms_policy_for_quota.return_value = None
    mon.list_notification_channels.side_effect = None
    res_unlim = client.get(
        "/api/alerts/context",
        params={
            "project_id": "proj-alpha",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/unlimited_q",
            "limit_name": "",
            "location": "global",
        },
    )
    assert res_unlim.status_code == 200
    unlim = res_unlim.json()
    assert unlim["creatable"] is False
    assert unlim["policy_payload"] is None
    assert unlim["gcloud_command"] is None
    assert unlim["threshold_previews"] == {}
    assert unlim["advisories"]["is_unlimited"] is True
    assert unlim["advisories"]["is_fixed_limit"] is False  # None != False
    assert unlim["advisories"]["is_quota_adjuster_auto"] is True
    assert ") >=" not in unlim["promql"]


# ---------------------------------------------------------------------------
# IT-3: GET /api/alerts/coverage
# ---------------------------------------------------------------------------


def test_api_alerts_coverage_disabled_cap_timeout_dynamic_threshold_and_precedence(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-3: Disabled short-circuit, 10-project cap, deterministic timeout, succeeded count, precedence."""
    many_rows = [
        _sample_row(
            project_id=f"proj-{i:02d}",
            quota_metric="compute.googleapis.com/cpus",
            peak_ratio_30d=0.92 if i < 2 else 0.85,
            peak_ratio_7d=0.85,
            current_ratio=0.85,
        )
        for i in range(13)
    ]
    targets = [
        ProjectTarget(project_id=f"proj-{i:02d}", project_number=str(i), org_id="900")
        for i in range(13)
    ]
    mon = MagicMock(spec=MonitoringAlertsClient)
    mon.get_cached_qms_alert_policies.return_value = None
    fake_repo, fake_viewer, _ = _wire_app(
        monkeypatch,
        allowed_projects=frozenset(t.project_id for t in targets),
        targets=targets,
        rows=many_rows,
        monitoring_mock=mon,
    )

    # 1. Disabled returns immediately with 0 downstream BigQuery/IAM/Monitoring calls.
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "false")
    off = client.get("/api/alerts/coverage")
    assert off.status_code == 200
    assert off.json() == {
        "enabled": False,
        "checked_projects": 0,
        "attempted_projects": 0,
        "total_alert_projects": 0,
        "truncated": False,
        "policies_by_key": {},
    }
    assert mon.list_qms_alert_policies.call_count == 0
    assert fake_viewer.allowed_projects.call_count == 0
    assert fake_repo.known_projects.call_count == 0

    # 2. Enabled with 13 projects -> capped at 10, deterministic Event gate for slow proj-02,
    # proj-01 raises MonitoringPermissionError -> checked_projects accurately reports 8 succeeded,
    # and cross-project qms_quota_key collisions on proj-00 are filtered out!
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    monkeypatch.setattr(routes_mod, "COVERAGE_TIMEOUT_SECONDS", 0.15)
    release_slow = threading.Event()
    slow_finished = threading.Event()
    qkey0 = quota_alert_key(
        project_id="proj-00",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    qkey3 = quota_alert_key(
        project_id="proj-03",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )

    def fake_list_policies(pid: str, timeout: float = 5.0) -> list[ExistingAlertPolicy]:
        del timeout
        if pid == "proj-01":
            raise MonitoringPermissionError("no monitoring read")
        if pid == "proj-02":
            release_slow.wait(timeout=5.0)
            slow_finished.set()
            return []
        if pid == "proj-00":
            return [
                ExistingAlertPolicy(
                    name="projects/proj-00/alertPolicies/disabled",
                    display_name="[QMS] Disabled",
                    enabled=False,
                    qms_quota_key=qkey0,
                    threshold_pct=80,
                    limit_value=100,
                    notification_channels=(),
                    console_url="https://console.cloud.google.com/monitoring/alerting/policies/disabled?project=proj-00",
                ),
                ExistingAlertPolicy(
                    name="projects/proj-00/alertPolicies/enabled",
                    display_name="[QMS] Enabled",
                    enabled=True,
                    qms_quota_key=qkey0,
                    threshold_pct=80,
                    limit_value=100,
                    notification_channels=(),
                    console_url="https://console.cloud.google.com/monitoring/alerting/policies/enabled?project=proj-00",
                ),
                # Cross-project cloned label targeting proj-03 must NOT spoof proj-03's Bell badge!
                ExistingAlertPolicy(
                    name="projects/proj-00/alertPolicies/spoof",
                    display_name="[QMS] Cloned From proj-03",
                    enabled=True,
                    qms_quota_key=qkey3,
                    threshold_pct=80,
                    limit_value=100,
                    notification_channels=(),
                    console_url="https://console.cloud.google.com/monitoring/alerting/policies/spoof?project=proj-00",
                ),
            ]
        return []

    mon.list_qms_alert_policies.side_effect = fake_list_policies
    try:
        res = client.get("/api/alerts/coverage")
        assert res.status_code == 200
        # Returned cleanly via timeout without waiting for blocked proj-02.
        assert not slow_finished.is_set()
    finally:
        release_slow.set()
        assert slow_finished.wait(timeout=5.0)
    cov = res.json()
    assert cov["enabled"] is True
    assert (
        cov["checked_projects"] == 8
    )  # 10 attempted - 1 error (proj-01) - 1 timeout (proj-02)
    assert cov["attempted_projects"] == 10
    assert cov["total_alert_projects"] == 13
    assert cov["truncated"] is True
    assert cov["policies_by_key"][qkey0]["name"] == "projects/proj-00/alertPolicies/enabled"
    assert cov["policies_by_key"][qkey0]["enabled"] is True
    assert qkey3 not in cov["policies_by_key"]

    # 3. Dynamic QMS_ALERT_THRESHOLD=0.90 filters to proj-00 & proj-01; proj-01 still fails ->
    # checked_projects=1 < attempted=2 -> truncated=True (surfaces partial failure).
    monkeypatch.setenv("QMS_ALERT_THRESHOLD", "0.90")
    res_partial = client.get("/api/alerts/coverage")
    assert res_partial.status_code == 200
    cov_partial = res_partial.json()
    assert cov_partial["total_alert_projects"] == 2
    assert cov_partial["attempted_projects"] == 2
    assert cov_partial["checked_projects"] == 1
    assert cov_partial["truncated"] is True

    # 4. When both proj-00 & proj-01 succeed -> checked_projects=2, truncated=False.
    mon.list_qms_alert_policies.side_effect = lambda _pid, timeout=5.0: []
    res_complete = client.get("/api/alerts/coverage")
    assert res_complete.status_code == 200
    cov_complete = res_complete.json()
    assert cov_complete["total_alert_projects"] == 2
    assert cov_complete["attempted_projects"] == 2
    assert cov_complete["checked_projects"] == 2
    assert cov_complete["truncated"] is False


# ---------------------------------------------------------------------------
# IT-4, SEC-1, SEC-2, SEC-3, SEC-4: POST /api/alerts/policies
# ---------------------------------------------------------------------------


def test_post_alert_policy_disabled_returns_403_and_audits(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """IT-4: Feature disabled returns 403 and emits structured disabled audit log."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "false")

    resp = client.post(
        "/api/alerts/policies", json_body=_valid_post_body(), headers=_iap_csrf_headers()
    )
    assert resp.status_code == 403
    assert '"outcome": "disabled"' in caplog.text
    assert mon.create_alert_policy.call_count == 0


def test_post_alert_policy_created_via_iap_and_bearer_with_audit_log(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """IT-4: Authorized IAP (with CSRF) and OIDC Bearer (no CSRF) create policies with audit logs."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    created_pol = _sample_policy()
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    mon.create_alert_policy.return_value = created_pol

    r_iap = client.post(
        "/api/alerts/policies", json_body=_valid_post_body(), headers=_iap_csrf_headers()
    )
    assert r_iap.status_code == 201
    assert r_iap.json()["policy"]["name"] == created_pol.name
    audit_records = [
        json.loads(rec.getMessage())
        for rec in caplog.records
        if "QMS_ALERT_POLICY_CREATE_AUDIT" in rec.getMessage()
    ]
    assert len(audit_records) == 1
    assert audit_records[0]["outcome"] == "created"
    assert audit_records[0]["caller_email"] == "sre@example.com"
    assert audit_records[0]["project_id"] == "proj-alpha"
    assert audit_records[0]["quota_key"] == created_pol.qms_quota_key
    assert audit_records[0]["threshold_pct"] == 80
    assert audit_records[0]["channel_count"] == 1

    # OIDC Bearer without browser CSRF headers -> 201
    _wire_app(
        monkeypatch,
        caller=CallerIdentity(email="ci@proj.iam.gserviceaccount.com", auth_source="bearer"),
        writer_allowed=frozenset({"proj-alpha"}),
        monitoring_mock=mon,
    )
    r_bearer = client.post("/api/alerts/policies", json_body=_valid_post_body())
    assert r_bearer.status_code == 201


def test_post_alert_policy_duplicate_returns_409_with_existing_policy(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """IT-4: Duplicate policy returns HTTP 409 with existing_policy payload and audit log."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    existing_pol = _sample_policy()
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    mon.create_alert_policy.side_effect = DuplicateAlertPolicyError(existing_pol)

    resp = client.post(
        "/api/alerts/policies", json_body=_valid_post_body(), headers=_iap_csrf_headers()
    )
    assert resp.status_code == 409
    assert resp.json()["existing_policy"]["console_url"] == existing_pol.console_url
    assert '"outcome": "duplicate"' in caplog.text


@pytest.mark.parametrize(
    ("body_overrides", "expected_outcome"),
    [
        ({"threshold": 0.77}, "invalid_threshold"),
        ({"quota_metric": "compute.googleapis.com/unlim"}, "unlimited_quota"),
        (
            {"notification_channels": ["projects/other-proj/notificationChannels/1"]},
            "invalid_payload",
        ),
        (
            {
                "notification_channels": [
                    f"projects/proj-alpha/notificationChannels/{i}" for i in range(26)
                ]
            },
            "invalid_payload",
        ),
    ],
)
def test_post_alert_policy_validation_errors_return_400_and_audit(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body_overrides: dict[str, Any],
    expected_outcome: str,
) -> None:
    """IT-4: Invalid thresholds, unlimited quotas, and bad channel lists return 400 and audit."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    rows = [
        _sample_row(),
        _sample_row(
            quota_metric="compute.googleapis.com/unlim", is_unlimited=True, limit_value=1e18
        ),
    ]
    _wire_app(monkeypatch, rows=rows, writer_allowed=frozenset({"proj-alpha"}))

    resp = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(**body_overrides),
        headers=_iap_csrf_headers(),
    )
    assert resp.status_code == 400
    assert f'"outcome": "{expected_outcome}"' in caplog.text


@pytest.mark.parametrize(
    ("body_overrides", "repo_error", "expected_status", "expected_outcome"),
    [
        ({"project_id": "proj-a/../proj-b"}, None, 400, "invalid_project"),
        ({"project_id": "proj-hidden"}, None, 403, "forbidden_view"),
        ({"quota_metric": "compute.googleapis.com/nonexistent"}, None, 404, "not_found"),
        ({}, RuntimeError("bq unavailable"), 502, "warehouse_error"),
    ],
)
def test_post_alert_policy_lookup_errors_return_status_and_audit(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    body_overrides: dict[str, Any],
    repo_error: Exception | None,
    expected_status: int,
    expected_outcome: str,
) -> None:
    """IT-4: Every quota lookup failure (400/403/404/502) emits a structured audit log."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    fake_repo, _, _ = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    if repo_error is not None:
        fake_repo.find_quota.side_effect = repo_error

    resp = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(**body_overrides),
        headers=_iap_csrf_headers(),
    )
    assert resp.status_code == expected_status
    assert f'"outcome": "{expected_outcome}"' in caplog.text


@pytest.mark.parametrize(
    ("upstream_exc", "expected_status", "expected_outcome"),
    [
        (MonitoringBadRequestError("invalid PromQL"), 400, "upstream_bad_request"),
        (MonitoringPermissionError("SA denied"), 403, "upstream_permission_denied"),
        (MonitoringApiError("backend 503"), 502, "upstream_error"),
    ],
)
def test_post_alert_policy_upstream_monitoring_error_mapping(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    upstream_exc: Exception,
    expected_status: int,
    expected_outcome: str,
) -> None:
    """IT-4: Cloud Monitoring 400/403/5xx map to 400/403/502 with structured audit logs."""
    caplog.set_level(logging.INFO, logger="qms.alert_routes")
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    mon.create_alert_policy.side_effect = upstream_exc

    resp = client.post(
        "/api/alerts/policies", json_body=_valid_post_body(), headers=_iap_csrf_headers()
    )
    assert resp.status_code == expected_status
    assert f'"outcome": "{expected_outcome}"' in caplog.text


def test_sec1_viewer_only_post_blocked_and_never_calls_monitoring(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-1: Principal with only cloudquotas.viewer gets 403 and never invokes Monitoring POST."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset())

    resp = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(),
        headers=_iap_csrf_headers(),
    )
    assert resp.status_code == 403
    assert ALERT_CREATE_PERMISSION in resp.json()["detail"]
    assert mon.create_alert_policy.call_count == 0


@pytest.mark.parametrize("auth_source", ["iap", "dev"])
def test_sec2_http_csrf_matrix_on_post_alert_policies(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
    auth_source: str,
) -> None:
    """SEC-2: End-to-end HTTP CSRF matrix across iap and dev sessions, including malformed URLs."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    _, _, mon = _wire_app(
        monkeypatch,
        caller=CallerIdentity(email="u@example.com", auth_source=auth_source),
        writer_allowed=frozenset({"proj-alpha"}),
    )
    mon.create_alert_policy.return_value = _sample_policy(
        name="projects/proj-alpha/alertPolicies/1"
    )

    bad_cases: list[tuple[dict[str, str], str]] = [
        (
            {"origin": "https://dash.example.com", "sec-fetch-site": "same-origin"},
            "dash.example.com",
        ),
        (
            {
                "x-qms-requested-with": "wrong",
                "origin": "https://dash.example.com",
                "sec-fetch-site": "same-origin",
            },
            "dash.example.com",
        ),
        (
            {
                "x-qms-requested-with": "fetch",
                "origin": "https://dash.example.com",
                "sec-fetch-site": "cross-site",
            },
            "dash.example.com",
        ),
        (
            {
                "x-qms-requested-with": "fetch",
                "origin": "null",
                "sec-fetch-site": "same-origin",
            },
            "dash.example.com",
        ),
        (
            {
                "x-qms-requested-with": "fetch",
                "origin": "https://evil.example.com",
                "x-forwarded-host": "evil.example.com",
                "sec-fetch-site": "same-origin",
            },
            "dash.example.com",
        ),
        # Malformed IPv6 Origin must fail closed with 403 (never HTTP 500).
        (
            {
                "x-qms-requested-with": "fetch",
                "origin": "https://[invalid",
                "sec-fetch-site": "same-origin",
            },
            "dash.example.com",
        ),
        # Malformed Host header must fail closed with 403 (never HTTP 500).
        (
            {
                "x-qms-requested-with": "fetch",
                "origin": "https://dash.example.com",
                "sec-fetch-site": "same-origin",
            },
            "[invalid",
        ),
    ]
    for hdrs, host in bad_cases:
        r = client.post(
            "/api/alerts/policies",
            json_body=_valid_post_body(),
            headers=hdrs,
            host=host,
        )
        assert r.status_code == 403
    assert mon.create_alert_policy.call_count == 0

    # Cloud Run multi-hop X-Forwarded-Proto + :443 passes cleanly.
    r_ok = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(),
        headers={
            "x-qms-requested-with": "fetch",
            "x-forwarded-proto": "https, http",
            "origin": "https://dash.example.com:443",
            "sec-fetch-site": "same-origin",
        },
        scheme="http",
        host="dash.example.com",
    )
    assert r_ok.status_code == 201


def test_sec3_payload_smuggling_path_traversal_and_header_injection_blocked(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-3: Extra body fields rejected (422), path traversal blocked (400), Host/Referer never injected."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    monkeypatch.setenv("QMS_DASHBOARD_URL", "https://trusted-qms.example.com")
    _, _, mon = _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}))
    captured_payload: list[dict[str, Any]] = []

    def capture_create(
        pid: str, payload: dict[str, Any], *, quota_key: str
    ) -> ExistingAlertPolicy:
        captured_payload.append(payload)
        return _sample_policy(name=f"projects/{pid}/alertPolicies/7", qkey=quota_key)

    mon.create_alert_policy.side_effect = capture_create

    # Extra smuggled keys rejected by Pydantic ConfigDict(extra="forbid") -> HTTP 422.
    for extra_field in (
        {"promql": "1 == 1"},
        {"policy": {"displayName": "pwn"}},
        {"displayName": "pwn"},
        {"userLabels": {"managed_by": "evil"}},
    ):
        r_extra = client.post(
            "/api/alerts/policies",
            json_body={**_valid_post_body(), **extra_field},
            headers=_iap_csrf_headers(),
        )
        assert r_extra.status_code == 422

    # Path-traversal project_id -> HTTP 400.
    r_trav = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(project_id="proj-a/../proj-b"),
        headers=_iap_csrf_headers(),
    )
    assert r_trav.status_code == 400

    # Spoofed Host & Referer headers never inject arbitrary URLs into policy documentation.
    r_ok = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(),
        headers={
            **_iap_csrf_headers(origin="https://evil.attacker.com"),
            "referer": "https://evil.attacker.com/phish",
        },
        host="evil.attacker.com",
    )
    assert r_ok.status_code == 201
    doc_content = captured_payload[0]["documentation"]["content"]
    assert "evil.attacker.com" not in doc_content
    assert "https://trusted-qms.example.com" in doc_content


def test_sec4_webhook_secret_redaction_and_xss_payload_passthrough_via_real_client(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-4: Real MonitoringAlertsClient redacts webhook credentials/tokens at API boundary."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    fake_session = MagicMock()

    def fake_get(url: str, **_kw: Any) -> MagicMock:
        resp = MagicMock(status_code=200)
        if url.endswith("/notificationChannels"):
            resp.json.return_value = {
                "notificationChannels": [
                    {
                        "name": "projects/123456/notificationChannels/500",
                        "type": "webhook_tokenauth",
                        "displayName": "<img src=x onerror=alert(1)>",
                        "labels": {
                            "url": "https://usr:s3cr3t@hooks.slack.com/services/T1/B2/TOKEN?key=abc",
                            "auth_token": "tok-secret-val",
                        },
                    }
                ]
            }
        else:
            resp.json.return_value = {
                "alertPolicies": [
                    {
                        "name": "projects/proj-alpha/alertPolicies/600",
                        "displayName": '"><script>evil()</script>',
                        "userLabels": {
                            QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
                            QMS_LABEL_QUOTA_KEY: qkey,
                            QMS_LABEL_THRESHOLD_PCT: "80",
                            QMS_LABEL_LIMIT_VALUE: "100",
                        },
                    }
                ]
            }
        return resp

    fake_session.get.side_effect = fake_get
    real_mon = MonitoringAlertsClient(session=fake_session)
    _wire_app(monkeypatch, writer_allowed=frozenset({"proj-alpha"}), monitoring_mock=real_mon)

    res = client.get(
        "/api/alerts/context",
        params={
            "project_id": "proj-alpha",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/cpus",
            "limit_name": "CPUS-per-project-region",
            "location": "us-central1",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert len(body["channels"]) == 1
    ch = body["channels"][0]
    assert ch["name"] == "projects/proj-alpha/notificationChannels/500"
    assert ch["target_summary"] == "https://hooks.slack.com"
    serialized = json.dumps(body)
    for leaked in ("s3cr3t", "T1/B2/TOKEN", "key=abc", "tok-secret-val"):
        assert leaked not in serialized


# ---------------------------------------------------------------------------
# IT-5: POST /api/refresh clears all 4 cache layers (behavioral assertions)
# ---------------------------------------------------------------------------


def test_post_api_refresh_clears_all_four_cache_layers_and_enforces_csrf(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-5: POST /api/refresh enforces CSRF and forces all 4 cache layers to re-fetch upstream."""
    app_mod.app.dependency_overrides[deps_mod.require_caller] = lambda: CallerIdentity(
        email="sre@example.com", auth_source="iap"
    )

    # Missing CSRF header rejected with 403 via declarative Depends(require_write_csrf).
    assert client.post("/api/refresh").status_code == 403

    # 1. BigQuery cache layer (behavioral via Repository.find_quota SQL fallback)
    monkeypatch.setattr("dashboard.queries.bigquery.Client", lambda **_kw: MagicMock())
    monkeypatch.setattr("dashboard.queries.RISK_CACHE_LIMIT", 1)
    repo_inst = Repository(project="host-proj", dataset="quota_monitoring", location="US")
    monkeypatch.setattr(repo_inst, "_all_risk", lambda: [_sample_row(project_id="proj-other")])
    bq_calls = [0]

    def fake_bq_rows(_sql: str, _params: Any = None) -> list[dict[str, Any]]:
        bq_calls[0] += 1
        return [_sample_row()]

    monkeypatch.setattr(repo_inst, "_rows", fake_bq_rows)
    assert (
        repo_inst.find_quota(
            project_id="proj-alpha",
            service="compute.googleapis.com",
            quota_metric="compute.googleapis.com/cpus",
            limit_name="CPUS-per-project-region",
            location="us-central1",
        )
        is not None
    )
    assert bq_calls[0] == 1

    # 2 & 3. Viewer and writer IAM authorizers
    def _cai_session() -> MagicMock:
        sess = MagicMock()
        resp = MagicMock(status_code=200)
        resp.json.return_value = {
            "mainAnalysis": {
                "fullyExplored": True,
                "analysisResults": [
                    {
                        "attachedResourceFullName": (
                            "//cloudresourcemanager.googleapis.com/projects/proj-alpha"
                        )
                    }
                ],
            }
        }
        sess.get.return_value = resp
        return sess

    viewer_sess = _cai_session()
    writer_sess = _cai_session()
    viewer = authz_mod.Authorizer(session=viewer_sess, cache_ttl=300)
    writer = authz_mod.Authorizer(
        permission=ALERT_CREATE_PERMISSION,
        predefined_roles=authz_mod._PREDEFINED_ALERT_EDITOR_ROLES,
        session=writer_sess,
        cache_ttl=300,
        max_stale_ttl=0,
    )
    target = ProjectTarget(project_id="proj-alpha", org_id="900")
    assert viewer.allowed_projects("sre@example.com", [target]) == frozenset({"proj-alpha"})
    assert writer.allowed_projects("sre@example.com", [target]) == frozenset({"proj-alpha"})
    assert viewer_sess.get.call_count == 1
    assert writer_sess.get.call_count == 1
    monkeypatch.setattr(authz_mod, "_authorizer", viewer)
    monkeypatch.setattr(authz_mod, "_alert_writer_authorizer", writer)

    # 4. Monitoring client cache
    mon_sess = MagicMock()
    mon_resp = MagicMock(status_code=200)
    mon_resp.json.return_value = {"notificationChannels": []}
    mon_sess.get.return_value = mon_resp
    mon_inst = MonitoringAlertsClient(session=mon_sess, cache_ttl=300)
    assert mon_inst.list_notification_channels("proj-alpha") == []
    assert mon_sess.get.call_count == 1
    monkeypatch.setattr(mon_mod, "_client", mon_inst)

    # Execute POST /api/refresh with valid CSRF headers
    r = client.post("/api/refresh", headers=_iap_csrf_headers())
    assert r.status_code == 200
    assert r.json() == {"status": "cleared"}

    # Every cache layer must re-query its upstream on the next read.
    repo_inst.find_quota(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    assert bq_calls[0] == 2
    assert viewer.allowed_projects("sre@example.com", [target]) == frozenset({"proj-alpha"})
    assert viewer_sess.get.call_count == 2
    assert writer.allowed_projects("sre@example.com", [target]) == frozenset({"proj-alpha"})
    assert writer_sess.get.call_count == 2
    assert mon_inst.list_notification_channels("proj-alpha") == []
    assert mon_sess.get.call_count == 2


# ---------------------------------------------------------------------------
# IT-6: SSR HTML & static assets contract
# ---------------------------------------------------------------------------


def test_ssr_index_html_alignment_normalized_data_attrs_and_static_assets(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-6: Normalized data-* attributes (no 'None'), 10-col Risk alignment, hashed assets."""
    row_null_meta = _sample_row(
        limit_name=None,
        location=None,
        peak_ratio_30d=0.91,
        peak_ratio_7d=0.88,
        current_ratio=0.85,
    )
    fake_repo, _, _ = _wire_app(monkeypatch, rows=[row_null_meta])
    fake_repo.snapshot.return_value = {
        "summary": {
            "tracked": 1,
            "recommended": 1,
            "critical": 1,
            "warning": 0,
            "projects": 1,
            "services": 1,
            "last_seen": dt.date(2026, 10, 3),
            "excluded": 0,
        },
        "facets": [],
        "risk": [row_null_meta],
        "movers": [
            {
                "project_id": "proj-alpha",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/cpus",
                "limit_name": None,
                "location": None,
                "baseline": 0.40,
                "recent": 0.85,
                "delta": 0.45,
            }
        ],
        "hierarchy": [],
        "quality": [],
        "freshness": {
            "collected_at": dt.datetime(2026, 10, 3, 9, 0, tzinfo=dt.UTC),
            "rows_total": 1,
        },
    }

    resp = client.get("/")
    assert resp.status_code == 200
    html = resp.text

    # Zero retired legacy patterns
    assert "gcloud alpha" not in html
    assert "jumpToAlertQuota(" not in html
    assert "CUSTOM_DIM_METRICS" not in html

    # Content-hashed static asset cache-busting (not hardcoded ?v=6)
    asset_ver = app_mod.templates.env.globals["asset_version"]
    assert re.fullmatch(r"[0-9a-f]{8}", asset_ver)
    assert f"/static/alerts.js?v={asset_ver}" in html
    assert f"/static/alerts.css?v={asset_ver}" in html

    # Alerts popover reflects alert_creation_enabled flag cleanly
    assert 'data-creation-enabled="false"' in html

    # Normalized data-* attributes with zero literal "None"
    assert 'data-location="None"' not in html
    assert 'data-limit="None"' not in html
    assert 'data-project="proj-alpha"' in html
    assert 'data-service="compute.googleapis.com"' in html
    assert 'data-location="global"' in html
    assert "data-quota-key=" in html

    # Alert action buttons present on Risk, Movers, and Alerts Bell via unified handler & label
    assert "QmsAlerts.openRowAlert(this, event)" in html
    assert ">Set Up</button>" in html
    assert ">Alert</button>" not in html
    assert ">Set alert</button>" not in html
    assert "QmsAlerts.openFromElement(this.closest('tr'), true)" not in html
    assert "QmsAlerts.openFromElement(this.closest('.alerts-pop-item'), true)" not in html
    assert "data-row-alert-slot" in html
    assert 'data-alert-state="none"' in html

    # Risk table column alignment: <colgroup> cols == <thead> ths == SSR <tbody> tds == 10
    risk_table_match = re.search(
        r'<table class="console-table" id="risk-table">(.*?)</table>', html, re.DOTALL
    )
    assert risk_table_match is not None
    risk_table = risk_table_match.group(1)
    colgroup_match = re.search(r"<colgroup>(.*?)</colgroup>", risk_table, re.DOTALL)
    thead_match = re.search(r"<thead>(.*?)</thead>", risk_table, re.DOTALL)
    tbody_match = re.search(r'<tbody id="risk-body">(.*?)</tbody>', risk_table, re.DOTALL)
    assert colgroup_match and thead_match and tbody_match
    assert len(re.findall(r"<col\b", colgroup_match.group(1))) == 10
    assert 'class="col-alert"' in colgroup_match.group(1)
    assert len(re.findall(r"<th\b", thead_match.group(1))) == 10
    first_tr_match = re.search(r"<tr\b(.*?)</tr>", tbody_match.group(1), re.DOTALL)
    assert first_tr_match is not None
    assert len(re.findall(r"<td\b", first_tr_match.group(1))) == 10

    # Static assets served cleanly with Cache-Control headers
    js_resp = client.get("/static/alerts.js")
    assert js_resp.status_code == 200
    assert "javascript" in js_resp.headers.get("content-type", "")
    assert "max-age=" in js_resp.headers.get("cache-control", "")

    css_resp = client.get("/static/alerts.css")
    assert css_resp.status_code == 200
    assert "text/css" in css_resp.headers.get("content-type", "")
    assert "max-age=" in css_resp.headers.get("cache-control", "")


# ---------------------------------------------------------------------------
# Semantic Alert Column: GET /api/alerts/policies & SSR Quota-Key Parity
# (Quality Plan IT-1 through IT-5)
# ---------------------------------------------------------------------------


def test_get_alert_policies_authn_disabled_fast_path_and_input_validation(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-1: 401 even when disabled, 0 RPCs when disabled/empty, 400 validation, order-preserving dedup."""
    # (a) Unauthenticated caller receives HTTP 401 even when QMS_ALERT_CREATION_ENABLED=false.
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "false")
    monkeypatch.setattr(
        deps_mod,
        "authenticate_request",
        lambda _req: (_ for _ in ()).throw(UnauthenticatedError("missing IAP JWT")),
    )
    unauth = client.get("/api/alerts/policies", params={"project_id": ["proj-alpha"]})
    assert unauth.status_code == 401

    # Wire authenticated caller with 14 authorized projects and strict Monitoring spec mock.
    project_ids = [f"proj-{i:02d}" for i in range(14)]
    targets = [
        ProjectTarget(project_id=pid, project_number=str(i), org_id="900")
        for i, pid in enumerate(project_ids)
    ]
    mon = MagicMock(spec=MonitoringAlertsClient)
    mon.get_cached_qms_alert_policies.return_value = None
    mon.list_qms_alert_policies.return_value = []
    fake_repo, _, _ = _wire_app(
        monkeypatch,
        allowed_projects=frozenset(project_ids),
        targets=targets,
        monitoring_mock=mon,
    )
    viewer_mock = app_mod.app.dependency_overrides[authz_mod.authorizer]()

    # (b) QMS_ALERT_CREATION_ENABLED="false" short-circuits BEFORE resolve_authz (0 BQ/CAI/Mon RPCs).
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "false")
    res_off = client.get("/api/alerts/policies", params={"project_id": ["proj-00", "proj-01"]})
    assert res_off.status_code == 200
    assert res_off.json() == {
        "enabled": False,
        "checked_projects": [],
        "forbidden_projects": [],
        "failed_projects": [],
        "attempted_projects": 0,
        "truncated": False,
        "policies_by_project": {},
    }
    assert fake_repo.known_projects.call_count == 0
    assert viewer_mock.allowed_projects.call_count == 0
    assert mon.get_cached_qms_alert_policies.call_count == 0
    assert mon.list_qms_alert_policies.call_count == 0
    # Input validation still runs before the disabled short-circuit.
    res_off_bad = client.get(
        "/api/alerts/policies", params={"project_id": ["proj-a/../proj-b"]}
    )
    assert res_off_bad.status_code == 400

    # (c) Omitted project_id when enabled returns 200 with empty collections and 0 RPCs.
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    res_empty = client.get("/api/alerts/policies")
    assert res_empty.status_code == 200
    assert res_empty.json() == {
        "enabled": True,
        "checked_projects": [],
        "forbidden_projects": [],
        "failed_projects": [],
        "attempted_projects": 0,
        "truncated": False,
        "policies_by_project": {},
    }
    assert fake_repo.known_projects.call_count == 0
    assert viewer_mock.allowed_projects.call_count == 0
    assert mon.list_qms_alert_policies.call_count == 0

    # (d) Blank, whitespace, path-traversal, or malformed project_id returns HTTP 400.
    for bad_pid in ("", "   ", "proj-a/../proj-b", "BAD_PROJ!", "proj?x=1"):
        res_bad = client.get("/api/alerts/policies", params={"project_id": [bad_pid]})
        assert res_bad.status_code == 400, (
            f"expected 400 for {bad_pid!r}, got {res_bad.status_code}"
        )

    # (e) Exceeding MAX_REQUESTED_PROJECTS (101 raw items) returns HTTP 400 before authz/RPCs,
    # while the exact cap (100 raw items) is accepted with HTTP 200.
    too_many = [f"proj-{i:03d}" for i in range(routes_mod.MAX_REQUESTED_PROJECTS + 1)]
    res_many = client.get("/api/alerts/policies", params={"project_id": too_many})
    assert res_many.status_code == 400
    assert fake_repo.known_projects.call_count == 0

    exact_100 = ["proj-00"] * routes_mod.MAX_REQUESTED_PROJECTS
    res_100 = client.get("/api/alerts/policies", params={"project_id": exact_100})
    assert res_100.status_code == 200
    assert res_100.json()["checked_projects"] == ["proj-00"]
    assert res_100.json()["truncated"] is False
    mon.list_qms_alert_policies.reset_mock()

    # (f) Whitespace-padded & duplicate params strip & dedup preserving caller priority order:
    # 16 raw params collapsing to 14 unique are NOT truncated.
    raw_16 = [
        "  proj-05 ",
        "proj-02",
        "proj-05",
        " proj-00 ",
        "proj-02",
        *[f"proj-{i:02d}" for i in range(14) if i not in (0, 2, 5)],
    ]
    assert len(raw_16) == 16
    res_dedup = client.get("/api/alerts/policies", params={"project_id": raw_16})
    assert res_dedup.status_code == 200
    body = res_dedup.json()
    expected_order = [
        "proj-05",
        "proj-02",
        "proj-00",
        *[f"proj-{i:02d}" for i in range(14) if i not in (0, 2, 5)],
    ]
    assert body["enabled"] is True
    assert body["truncated"] is False
    assert body["attempted_projects"] == 14
    assert body["checked_projects"] == expected_order
    assert body["forbidden_projects"] == []
    assert body["failed_projects"] == []
    assert mon.list_qms_alert_policies.call_count == 14


def test_get_alert_policies_idor_isolation_anti_spoofing_and_enabled_precedence(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-2: Fail-closed IDOR silent drop, cross-project anti-spoofing, enabled > disabled precedence."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    targets = [
        ProjectTarget(project_id="proj-a", project_number="1", org_id="900"),
        ProjectTarget(project_id="proj-b", project_number="2", org_id="900"),
        ProjectTarget(project_id="proj-secret", project_number="3", org_id="900"),
    ]
    qkey_a = quota_alert_key(
        project_id="proj-a",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    qkey_b = quota_alert_key(
        project_id="proj-b",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )

    pol_a_disabled = _sample_policy(
        name="projects/proj-a/alertPolicies/10", enabled=False, qkey=qkey_a
    )
    pol_a_enabled = _sample_policy(
        name="projects/proj-a/alertPolicies/11", enabled=True, qkey=qkey_a
    )
    pol_a_spoof_b = _sample_policy(
        name="projects/proj-a/alertPolicies/12", enabled=True, qkey=qkey_b
    )

    list_order_toggle = [False]
    queried_projects: list[str] = []

    def fake_list(pid: str, *, timeout: float = 5.0) -> list[ExistingAlertPolicy]:
        del timeout
        queried_projects.append(pid)
        if pid == "proj-a":
            if list_order_toggle[0]:
                return [pol_a_enabled, pol_a_disabled, pol_a_spoof_b]
            return [pol_a_disabled, pol_a_enabled, pol_a_spoof_b]
        if pid == "proj-b":
            return []
        raise AssertionError(f"unauthorized project queried: {pid}")

    mon = MagicMock(spec=MonitoringAlertsClient)
    mon.get_cached_qms_alert_policies.return_value = None
    mon.list_qms_alert_policies.side_effect = fake_list
    _wire_app(
        monkeypatch,
        allowed_projects=frozenset({"proj-a", "proj-b"}),
        targets=targets,
        monitoring_mock=mon,
    )

    # (a) Request mixes authorized (proj-a, proj-b) with unauthorized existing (proj-secret)
    # and nonexistent (proj-does-not-exist): both unauthorized silently dropped, 0 RPCs for them.
    for reversed_order in (False, True):
        list_order_toggle[0] = reversed_order
        queried_projects.clear()
        resp = client.get(
            "/api/alerts/policies",
            params={
                "project_id": [
                    "proj-secret",
                    "proj-a",
                    "proj-does-not-exist",
                    "proj-b",
                ]
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is True
        assert body["checked_projects"] == ["proj-a", "proj-b"]
        assert body["forbidden_projects"] == []
        assert body["failed_projects"] == []
        assert body["attempted_projects"] == 2
        assert body["truncated"] is False
        assert set(queried_projects) == {"proj-a", "proj-b"}
        assert "proj-secret" not in body["policies_by_project"]
        assert "proj-does-not-exist" not in body["policies_by_project"]

        # (b) Cross-project anti-spoofing: cloned qkey_b in proj-a NEVER appears under proj-b.
        assert qkey_b in body["policies_by_project"]["proj-a"]
        assert body["policies_by_project"]["proj-b"] == {}

        # (c) Enabled-over-disabled precedence regardless of upstream return order.
        assert body["policies_by_project"]["proj-a"][qkey_a]["name"] == pol_a_enabled.name
        assert body["policies_by_project"]["proj-a"][qkey_a]["enabled"] is True

    # All-unauthorized request returns 200 with empty collections and 0 Monitoring RPCs.
    queried_projects.clear()
    resp_none = client.get(
        "/api/alerts/policies",
        params={"project_id": ["proj-secret", "proj-does-not-exist"]},
    )
    assert resp_none.status_code == 200
    assert resp_none.json() == {
        "enabled": True,
        "checked_projects": [],
        "forbidden_projects": [],
        "failed_projects": [],
        "attempted_projects": 0,
        "truncated": False,
        "policies_by_project": {},
    }
    assert queried_projects == []


def test_get_alert_policies_cap_cached_fast_path_timeout_categorization_and_truncated_semantics(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-3: 15-project cap, cached non-starvation, mixed error/timeout partition, cap-only truncated."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    monkeypatch.setattr(routes_mod, "COVERAGE_TIMEOUT_SECONDS", 0.15)

    all_pids = [f"proj-{i:02d}" for i in range(18)]
    targets = [
        ProjectTarget(project_id=pid, project_number=str(i), org_id="900")
        for i, pid in enumerate(all_pids)
    ]

    qkey_cached = quota_alert_key(
        project_id="proj-00",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    qkey_live = quota_alert_key(
        project_id="proj-01",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    cached_pol = _sample_policy(
        name="projects/proj-00/alertPolicies/100", enabled=True, qkey=qkey_cached
    )
    live_pol = _sample_policy(
        name="projects/proj-01/alertPolicies/101", enabled=False, qkey=qkey_live
    )

    release_slow = threading.Event()
    slow_finished = threading.Event()
    list_calls: list[tuple[str, float]] = []
    list_lock = threading.Lock()

    def fake_get_cached(pid: str) -> list[ExistingAlertPolicy] | None:
        if pid == "proj-00":
            return [cached_pol]
        return None

    def fake_list_policies(pid: str, *, timeout: float = 5.0) -> list[ExistingAlertPolicy]:
        with list_lock:
            list_calls.append((pid, timeout))
        if pid == "proj-00":
            raise AssertionError("warm cached proj-00 must not hit list_qms_alert_policies")
        if pid == "proj-01":
            return [live_pol]
        if pid == "proj-02":
            return []
        if pid == "proj-03":
            raise MonitoringPermissionError("403 monitoring viewer denied")
        if pid == "proj-04":
            raise MonitoringApiError("503 upstream unavailable")
        if pid == "proj-05":
            raise RuntimeError("unexpected transport failure")
        if pid == "proj-06":
            release_slow.wait(timeout=5.0)
            slow_finished.set()
            return []
        return []

    mon = MagicMock(spec=MonitoringAlertsClient)
    mon.get_cached_qms_alert_policies.side_effect = fake_get_cached
    mon.list_qms_alert_policies.side_effect = fake_list_policies
    _wire_app(
        monkeypatch,
        allowed_projects=frozenset(all_pids),
        targets=targets,
        monitoring_mock=mon,
    )

    # (a) & (b) Request 18 authorized projects -> capped at first 15, warm proj-00 served
    # synchronously without starving behind slow proj-06, outcomes cleanly partitioned.
    try:
        resp = client.get("/api/alerts/policies", params={"project_id": all_pids})
        assert resp.status_code == 200
        assert not slow_finished.is_set()
    finally:
        release_slow.set()
        assert slow_finished.wait(timeout=5.0)

    body = resp.json()
    assert body["enabled"] is True
    assert body["attempted_projects"] == 15
    assert body["truncated"] is True

    expected_checked = [
        "proj-00",
        "proj-01",
        "proj-02",
        *[f"proj-{i:02d}" for i in range(7, 15)],
    ]
    assert body["checked_projects"] == expected_checked
    assert body["forbidden_projects"] == ["proj-03"]
    assert body["failed_projects"] == ["proj-04", "proj-05", "proj-06"]

    # Partition covers exactly the first 15 projects; projects 15..17 never queried.
    queried_pids = {pid for pid, _ in list_calls}
    assert "proj-00" not in queried_pids
    for dropped in ("proj-15", "proj-16", "proj-17"):
        assert dropped not in queried_pids
    assert all(t == pytest.approx(0.15) for _, t in list_calls)

    # Checked projects include warm policy, live disabled policy, and {} for zero-policy proj-02.
    assert body["policies_by_project"]["proj-00"][qkey_cached]["name"] == cached_pol.name
    assert body["policies_by_project"]["proj-01"][qkey_live]["enabled"] is False
    assert body["policies_by_project"]["proj-02"] == {}
    assert "proj-03" not in body["policies_by_project"]
    assert "proj-06" not in body["policies_by_project"]

    # (c) 2-project mixed-IAM request (1 success + 1 HTTP 403) reports truncated=False!
    resp_mixed = client.get(
        "/api/alerts/policies",
        params={"project_id": ["proj-02", "proj-03"]},
    )
    assert resp_mixed.status_code == 200
    mixed = resp_mixed.json()
    assert mixed["attempted_projects"] == 2
    assert mixed["checked_projects"] == ["proj-02"]
    assert mixed["forbidden_projects"] == ["proj-03"]
    assert mixed["failed_projects"] == []
    assert mixed["truncated"] is False

    # (d) Exact boundary: 15 authorized projects -> attempted=15 and truncated=False.
    exact_15_pids = [f"proj-{i:02d}" for i in range(routes_mod.MAX_ROW_POLICY_PROJECTS)]
    mon.get_cached_qms_alert_policies.side_effect = lambda _pid: None
    mon.list_qms_alert_policies.side_effect = lambda _pid, timeout=5.0: []
    resp_15 = client.get("/api/alerts/policies", params={"project_id": exact_15_pids})
    assert resp_15.status_code == 200
    body_15 = resp_15.json()
    assert body_15["attempted_projects"] == routes_mod.MAX_ROW_POLICY_PROJECTS
    assert body_15["truncated"] is False
    assert len(body_15["checked_projects"]) == routes_mod.MAX_ROW_POLICY_PROJECTS

    # (e) Unauthorized projects ahead of 15 authorized projects must neither consume
    # the MAX_ROW_POLICY_PROJECTS cap nor leak presence via truncated=True; adding a
    # 16th authorized project behind them flips truncated=True.
    unauth_prefix = [f"proj-unauth-{i:02d}" for i in range(5)]
    resp_unauth_15 = client.get(
        "/api/alerts/policies",
        params={"project_id": unauth_prefix + exact_15_pids},
    )
    assert resp_unauth_15.status_code == 200
    body_u15 = resp_unauth_15.json()
    assert body_u15["attempted_projects"] == routes_mod.MAX_ROW_POLICY_PROJECTS
    assert body_u15["checked_projects"] == exact_15_pids
    assert body_u15["truncated"] is False

    resp_unauth_16 = client.get(
        "/api/alerts/policies",
        params={
            "project_id": unauth_prefix + all_pids[: routes_mod.MAX_ROW_POLICY_PROJECTS + 1]
        },
    )
    assert resp_unauth_16.status_code == 200
    body_u16 = resp_unauth_16.json()
    assert body_u16["attempted_projects"] == routes_mod.MAX_ROW_POLICY_PROJECTS
    assert body_u16["checked_projects"] == exact_15_pids
    assert body_u16["truncated"] is True


def test_api_alerts_coverage_isolates_legacy_domain_scoped_project_ids(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: non-conforming BigQuery project ID in /api/alerts/coverage isolates failure (no HTTP 500)."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    valid_qkey = quota_alert_key(
        project_id="proj-valid",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    rows = [
        _sample_row(
            project_id="example.com:legacy-app",
            quota_metric="compute.googleapis.com/cpus",
            peak_ratio_30d=0.95,
            peak_ratio_7d=0.95,
            current_ratio=0.95,
        ),
        _sample_row(
            project_id="proj-valid",
            quota_metric="compute.googleapis.com/cpus",
            peak_ratio_30d=0.90,
            peak_ratio_7d=0.90,
            current_ratio=0.90,
        ),
    ]
    targets = [
        ProjectTarget(project_id="example.com:legacy-app", project_number="1", org_id="900"),
        ProjectTarget(project_id="proj-valid", project_number="2", org_id="900"),
    ]
    session = MagicMock()
    session.get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "alertPolicies": [
                {
                    "name": "projects/proj-valid/alertPolicies/ok1",
                    "displayName": "[QMS] Valid Policy",
                    "enabled": True,
                    "userLabels": {
                        "managed_by": "qms",
                        "qms_quota_key": valid_qkey,
                        "qms_threshold_pct": "80",
                    },
                }
            ]
        },
    )
    real_client = MonitoringAlertsClient(session=session, quota_project="host-proj")
    _wire_app(
        monkeypatch,
        allowed_projects=frozenset({"example.com:legacy-app", "proj-valid"}),
        targets=targets,
        rows=rows,
        monitoring_mock=real_client,
    )

    res = client.get("/api/alerts/coverage")
    assert res.status_code == 200
    body = res.json()
    assert body["enabled"] is True
    assert body["attempted_projects"] == 2
    assert body["checked_projects"] == 1
    assert body["truncated"] is True
    assert valid_qkey in body["policies_by_key"]


def test_cross_endpoint_monitoring_cache_coherency_and_coverage_compatibility(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-4: 60s LRU hit on repeat GET, POST create invalidation, /api/refresh clear, /coverage compat."""
    monkeypatch.setenv("QMS_ALERT_CREATION_ENABLED", "true")
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )

    upstream_policies: list[dict[str, Any]] = []
    get_calls = [0]

    def fake_get(url: str, **_kw: Any) -> MagicMock:
        get_calls[0] += 1
        resp = MagicMock(status_code=200)
        if url.endswith("/alertPolicies"):
            resp.json.return_value = {"alertPolicies": list(upstream_policies)}
        else:
            resp.json.return_value = {"notificationChannels": []}
        return resp

    def fake_post(url: str, json: dict[str, Any] | None = None, **_kw: Any) -> MagicMock:
        del url
        created_record = {
            "name": "projects/proj-alpha/alertPolicies/701",
            "displayName": (json or {}).get("displayName", "[QMS] Created"),
            "enabled": True,
            "userLabels": (json or {}).get("userLabels", {}),
            "notificationChannels": (json or {}).get("notificationChannels", []),
        }
        upstream_policies.append(created_record)
        resp = MagicMock(status_code=200)
        resp.json.return_value = created_record
        return resp

    fake_session = MagicMock()
    fake_session.get.side_effect = fake_get
    fake_session.post.side_effect = fake_post
    real_mon = MonitoringAlertsClient(session=fake_session, cache_ttl=60)
    monkeypatch.setattr(mon_mod, "_client", real_mon)

    _wire_app(
        monkeypatch,
        allowed_projects=frozenset({"proj-alpha"}),
        writer_allowed=frozenset({"proj-alpha"}),
        rows=[_sample_row(peak_ratio_30d=0.92, peak_ratio_7d=0.88, current_ratio=0.85)],
        monitoring_mock=real_mon,
    )

    # (a) First GET hits upstream once; second GET within TTL uses cache fast-path (0 extra GETs).
    r1 = client.get("/api/alerts/policies", params={"project_id": ["proj-alpha"]})
    assert r1.status_code == 200
    assert r1.json()["policies_by_project"] == {"proj-alpha": {}}
    assert get_calls[0] == 1

    r2 = client.get("/api/alerts/policies", params={"project_id": ["proj-alpha"]})
    assert r2.status_code == 200
    assert r2.json()["policies_by_project"] == {"proj-alpha": {}}
    assert get_calls[0] == 1

    # (b) POST /api/alerts/policies invalidates proj-alpha cache so next GET reflects new policy.
    r_create = client.post(
        "/api/alerts/policies",
        json_body=_valid_post_body(),
        headers=_iap_csrf_headers(),
    )
    assert r_create.status_code == 201
    calls_after_create = get_calls[0]

    r3 = client.get("/api/alerts/policies", params={"project_id": ["proj-alpha"]})
    assert r3.status_code == 200
    pol_map = r3.json()["policies_by_project"]["proj-alpha"]
    assert qkey in pol_map
    assert pol_map[qkey]["name"] == "projects/proj-alpha/alertPolicies/701"
    assert get_calls[0] == calls_after_create + 1

    # (d) GET /api/alerts/coverage remains 100% backward-compatible and benefits from warm cache.
    r_cov = client.get("/api/alerts/coverage")
    assert r_cov.status_code == 200
    cov = r_cov.json()
    assert cov["enabled"] is True
    assert cov["checked_projects"] == 1
    assert cov["attempted_projects"] == 1
    assert cov["total_alert_projects"] == 1
    assert cov["truncated"] is False
    assert cov["policies_by_key"][qkey]["name"] == "projects/proj-alpha/alertPolicies/701"
    assert get_calls[0] == calls_after_create + 1  # served from cache fast-path

    # (c) POST /api/refresh clears Monitoring cache -> next GET re-queries upstream.
    r_ref = client.post("/api/refresh", headers=_iap_csrf_headers())
    assert r_ref.status_code == 200
    upstream_policies.clear()
    r4 = client.get("/api/alerts/policies", params={"project_id": ["proj-alpha"]})
    assert r4.status_code == 200
    assert r4.json()["policies_by_project"] == {"proj-alpha": {}}
    assert get_calls[0] == calls_after_create + 2


def test_ssr_risk_and_movers_canonical_quota_key_parity_across_all_apis(
    client: _AsgiClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IT-5: SSR Risk & Movers rows (incl. NULL/empty limit/location) match /api/risk, /api/quota, /api/alerts/context."""
    row_null = _sample_row(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name=None,
        location=None,
        peak_ratio_30d=0.91,
        peak_ratio_7d=0.88,
        current_ratio=0.86,
    )
    row_full = _sample_row(
        project_id="proj-alpha",
        service="storage.googleapis.com",
        quota_metric="storage.googleapis.com/buckets",
        limit_name="BucketsPerProject",
        location="us-east1",
        peak_ratio_30d=0.85,
        peak_ratio_7d=0.82,
        current_ratio=0.80,
    )
    mover_null = {
        "project_id": "proj-alpha",
        "service": "compute.googleapis.com",
        "quota_metric": "compute.googleapis.com/cpus",
        "limit_name": None,
        "location": None,
        "baseline": 0.40,
        "recent": 0.88,
        "delta": 0.48,
    }
    mover_empty = {
        "project_id": "proj-alpha",
        "service": "storage.googleapis.com",
        "quota_metric": "storage.googleapis.com/buckets",
        "limit_name": "BucketsPerProject",
        "location": "us-east1",
        "baseline": 0.30,
        "recent": 0.82,
        "delta": 0.52,
    }

    fake_repo, _, _ = _wire_app(monkeypatch, rows=[row_null, row_full])
    fake_repo.snapshot.return_value = {
        "summary": {
            "tracked": 2,
            "recommended": 2,
            "critical": 1,
            "warning": 1,
            "projects": 1,
            "services": 2,
            "last_seen": dt.date(2026, 10, 3),
            "excluded": 0,
        },
        "facets": [],
        "risk": [row_null, row_full],
        "movers": [mover_null, mover_empty],
        "hierarchy": [],
        "quality": [],
        "freshness": {
            "collected_at": dt.datetime(2026, 10, 3, 9, 0, tzinfo=dt.UTC),
            "rows_total": 2,
        },
    }

    html = client.get("/").text
    assert ">Alert</button>" not in html
    assert ">Set alert</button>" not in html

    # Extract #risk-body and #tab-movers tbody sections independently.
    risk_tbody = re.search(r'<tbody id="risk-body">(.*?)</tbody>', html, re.DOTALL)
    movers_sec = re.search(r'<section id="tab-movers"[^>]*>(.*?)</section>', html, re.DOTALL)
    assert risk_tbody is not None and movers_sec is not None

    risk_keys = re.findall(r'data-quota-key="([0-9a-f]{16})"', risk_tbody.group(1))
    movers_keys = re.findall(r'data-quota-key="([0-9a-f]{16})"', movers_sec.group(1))
    assert len(risk_keys) == 2
    assert len(movers_keys) == 2
    assert risk_keys == movers_keys

    # Both Risk and Movers sections render semantic slots + 'Set Up' buttons.
    for section_html in (risk_tbody.group(1), movers_sec.group(1)):
        assert section_html.count("data-row-alert-slot") == 2
        assert section_html.count('data-alert-state="none"') == 2
        assert section_html.count(">Set Up</button>") == 2
        assert section_html.count("QmsAlerts.openRowAlert(this, event)") == 2

    # Cross-check against GET /api/risk, GET /api/quota, and GET /api/alerts/context.
    api_risk_rows = client.get("/api/risk").json()["rows"]
    assert [r["qms_quota_key"] for r in api_risk_rows] == risk_keys

    for idx, row in enumerate((row_null, row_full)):
        params = {
            "project_id": row["project_id"],
            "service": row["service"],
            "quota_metric": row["quota_metric"],
            "limit_name": row["limit_name"] or "",
            "location": row["location"] or "global",
        }
        q_resp = client.get("/api/quota", params=params)
        assert q_resp.status_code == 200
        assert q_resp.json()["quota"]["qms_quota_key"] == risk_keys[idx]

        ctx_resp = client.get("/api/alerts/context", params=params)
        assert ctx_resp.status_code == 200
        assert ctx_resp.json()["quota_key"] == risk_keys[idx]

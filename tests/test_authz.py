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

"""Unit tests for caller authentication and per-user project authorization."""

from __future__ import annotations

import datetime as dt
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from google.auth.exceptions import RefreshError
from starlette.requests import Request

from dashboard import authz
from dashboard.authz import (
    Authorizer,
    ProjectTarget,
    UnauthenticatedError,
    _iam_member_for_email,
    authenticate_request,
    verify_bearer_jwt,
    verify_iap_jwt,
)
from dashboard.queries import Repository, clear_cache

# ---------------------------------------------------------------------------
# Shared test helpers & fakes
# ---------------------------------------------------------------------------


def _make_request(headers: dict[str, str]) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()
    ]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": raw_headers,
    }
    return Request(scope)


def _json_resp(payload: Any, *, status_code: int = 200, text: str = "") -> MagicMock:
    resp = MagicMock(status_code=status_code, text=text)
    resp.json.return_value = payload
    return resp


def _invalid_json_resp() -> MagicMock:
    resp = MagicMock(status_code=200)
    resp.json.side_effect = ValueError("Expecting value")
    return resp


def _cai_grants_resp(
    *full_resource_names: str,
    fully_explored: bool = True,
) -> MagicMock:
    return _json_resp(
        {
            "mainAnalysis": {
                "fullyExplored": fully_explored,
                "analysisResults": [
                    {"attachedResourceFullName": name} for name in full_resource_names
                ],
            }
        }
    )


def _crm_bindings_resp(*bindings: dict[str, Any]) -> MagicMock:
    return _json_resp({"bindings": list(bindings)})


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _SyncExecutor:
    """Runs submitted jobs inline for deterministic behavioral tests."""

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> MagicMock:
        fut = MagicMock()
        fut.result.return_value = fn(*args, **kwargs)
        return fut


class _TrackingExecutor:
    """Wraps a real ThreadPoolExecutor and records submitted futures for deterministic waits."""

    def __init__(self, inner: ThreadPoolExecutor) -> None:
        self._inner = inner
        self.futures: list[Future[Any]] = []
        self._lock = threading.Lock()

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future[Any]:
        fut = self._inner.submit(fn, *args, **kwargs)
        with self._lock:
            self.futures.append(fut)
        return fut


def _make_authorizer(
    session: Any,
    *,
    clock: _FakeClock | None = None,
    **kwargs: Any,
) -> Authorizer:
    sync = _SyncExecutor()
    kwargs.setdefault("refresh_executor", sync)
    kwargs.setdefault("project_executor", sync)
    if clock is not None:
        kwargs.setdefault("clock", clock)
    return Authorizer(session=session, **kwargs)


def _assert_outage_does_not_poison_cache_or_swr(
    auth: Authorizer,
    clock: _FakeClock,
    email: str,
    targets: list[ProjectTarget],
    *,
    set_degraded: Callable[[bool], None],
    expected_degraded: frozenset[str],
    expected_healthy: frozenset[str],
) -> None:
    """Verify cold outage does not cache degraded grants and SWR outage preserves healthy grants."""
    set_degraded(True)
    assert auth.allowed_projects(email, targets) == expected_degraded

    # Immediate recovery succeeds without waiting for TTL (cache was not poisoned).
    set_degraded(False)
    assert auth.allowed_projects(email, targets) == expected_healthy

    # Expire into SWR window during outage: healthy grants must be preserved.
    clock.now += 70.0
    set_degraded(True)
    assert auth.allowed_projects(email, targets) == expected_healthy
    clock.now += 5.0
    assert auth.allowed_projects(email, targets) == expected_healthy


# ---------------------------------------------------------------------------
# Caller identity & JWT verification
# ---------------------------------------------------------------------------


def test_strip_prefix_and_iam_member_selector() -> None:
    assert _iam_member_for_email("accounts.google.com:Alice@Example.com") == (
        "user:alice@example.com"
    )
    assert _iam_member_for_email(
        "qms-collector@example-host-project.iam.gserviceaccount.com"
    ) == ("serviceAccount:qms-collector@example-host-project.iam.gserviceaccount.com")


def test_verify_iap_jwt_accepts_valid_assertion(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[tuple[str, str]] = []

    def fake_verify_token(
        jwt_str: str, req: Any, audience: Any = None, certs_url: str = ""
    ) -> dict[str, Any]:
        del req, audience
        captured.append((jwt_str, certs_url))
        return {
            "iss": "https://cloud.google.com/iap",
            "sub": "accounts.google.com:12345",
            "email": "accounts.google.com:Admin@Example.com",
        }

    monkeypatch.setattr(authz.id_token, "verify_token", fake_verify_token)
    caller = verify_iap_jwt("signed-iap-jwt")
    assert captured == [("signed-iap-jwt", authz.IAP_CERTS_URL)]
    assert caller.email == "admin@example.com"
    assert caller.auth_source == "iap"
    assert caller.sub == "accounts.google.com:12345"


def test_verify_iap_jwt_rejects_wrong_issuer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        authz.id_token,
        "verify_token",
        lambda *_a, **_kw: {"iss": "https://evil.example.com", "email": "a@b.com"},
    )
    with pytest.raises(UnauthenticatedError, match="Unexpected IAP JWT issuer"):
        verify_iap_jwt("bad-issuer-token")


def test_verify_bearer_jwt_accepts_google_oidc(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        authz.id_token,
        "verify_oauth2_token",
        lambda *_a, **_kw: {
            "iss": "https://accounts.google.com",
            "email": "viewer@example.com",
            "sub": "999",
        },
    )
    caller = verify_bearer_jwt("oidc-token")
    assert caller.email == "viewer@example.com"
    assert caller.auth_source == "bearer"


def test_unsigned_email_header_alone_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """An attacker sending X-Goog-Authenticated-User-Email without a signed JWT must fail."""
    monkeypatch.delenv("QMS_AUTHZ_MODE", raising=False)
    req = _make_request(
        {"x-goog-authenticated-user-email": "accounts.google.com:admin@corp.com"}
    )
    with pytest.raises(UnauthenticatedError):
        authenticate_request(req)


def test_dev_mode_blocked_when_k_service_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QMS_AUTHZ_MODE", "dev")
    monkeypatch.setenv("QMS_DEV_USER_EMAIL", "dev@example.com")
    monkeypatch.setenv("K_SERVICE", "qms-dashboard")
    req = _make_request({})
    with pytest.raises(UnauthenticatedError):
        authenticate_request(req)


def test_verify_iap_jwt_real_es256_cryptographic_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end ES256 signature verification using google-auth + cryptography (no pyjwt)."""
    import time

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from google.auth import crypt, jwt

    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("utf-8")
    )

    signer = crypt.ES256Signer.from_string(private_pem, key_id="iap-key-1")
    now = int(time.time())
    aud = "/projects/100200300400/locations/asia-south1/services/qms-dashboard"
    signed_jwt = jwt.encode(
        signer,
        {
            "iss": "https://cloud.google.com/iap",
            "aud": aud,
            "sub": "accounts.google.com:111222333",
            "email": "admin@example.com",
            "iat": now - 10,
            "exp": now + 300,
        },
    ).decode("utf-8")

    monkeypatch.setattr(
        authz.id_token,
        "_fetch_certs",
        lambda _req, certs_url: (
            {"iap-key-1": public_pem}
            if certs_url == "https://www.gstatic.com/iap/verify/public_key"
            else {}
        ),
    )

    caller = verify_iap_jwt(signed_jwt, audience=aud)
    assert caller.email == "admin@example.com"
    assert caller.auth_source == "iap"


# ---------------------------------------------------------------------------
# Repository scoping & dashboard assets
# ---------------------------------------------------------------------------


def test_repository_filters_all_views_and_kpis_by_allowed_projects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_cache()
    monkeypatch.setattr("dashboard.queries.bigquery.Client", lambda **_kw: MagicMock())
    r = Repository(project="host-proj", dataset="quota_monitoring", location="asia-south1")

    monkeypatch.setattr(
        r,
        "_all_risk",
        lambda: [
            {
                "org_id": "900",
                "folder_id": "",
                "project_id": "proj-a",
                "project_number": "101",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/cpus",
                "peak_ratio_30d": 0.95,
                "peak_ratio_7d": 0.90,
                "last_seen": dt.date(2026, 10, 1),
            },
            {
                "org_id": "900",
                "folder_id": "500",
                "project_id": "proj-b",
                "project_number": "102",
                "service": "iam.googleapis.com",
                "quota_metric": "iam.googleapis.com/service_accounts",
                "peak_ratio_30d": 0.85,
                "peak_ratio_7d": 0.80,
                "last_seen": dt.date(2026, 10, 2),
            },
        ],
    )
    monkeypatch.setattr(
        r,
        "_all_movers",
        lambda: [
            {"project_id": "proj-a", "delta": 0.25},
            {"project_id": "proj-b", "delta": 0.15},
        ],
    )
    monkeypatch.setattr(
        r,
        "_all_hierarchy",
        lambda: [
            {"org_id": "900", "folder_id": "", "project_id": "proj-a", "quotas_tracked": 1},
            {"org_id": "900", "folder_id": "500", "project_id": "proj-b", "quotas_tracked": 1},
        ],
    )
    monkeypatch.setattr(
        r,
        "_all_quality_by_project",
        lambda: [
            {
                "project_id": "proj-a",
                "flag": "LIMIT_SCOPE_NOT_COMPARABLE",
                "is_comparable": False,
                "row_count": 10,
                "quota_count": 2,
            },
            {
                "project_id": "proj-b",
                "flag": "LIMIT_SCOPE_NOT_COMPARABLE",
                "is_comparable": False,
                "row_count": 20,
                "quota_count": 5,
            },
        ],
    )
    monkeypatch.setattr(r, "freshness", lambda: {"rows_total": 30})

    snap_a = r.snapshot(allowed_projects={"proj-a"})
    assert [row["project_id"] for row in snap_a["risk"]] == ["proj-a"]
    assert [row["project_id"] for row in snap_a["movers"]] == ["proj-a"]
    assert [row["project_id"] for row in snap_a["hierarchy"]] == ["proj-a"]
    assert snap_a["quality"] == [
        {
            "flag": "LIMIT_SCOPE_NOT_COMPARABLE",
            "is_comparable": False,
            "row_count": 10,
            "quota_count": 2,
        }
    ]
    assert snap_a["summary"] == {
        "tracked": 1,
        "recommended": 0,
        "critical": 1,
        "warning": 0,
        "projects": 1,
        "services": 1,
        "last_seen": dt.date(2026, 10, 1),
        "excluded": 2,
    }

    snap_none = r.snapshot(allowed_projects=frozenset())
    assert snap_none["risk"] == []
    assert snap_none["movers"] == []
    assert snap_none["hierarchy"] == []
    assert snap_none["quality"] == []
    assert snap_none["summary"]["tracked"] == 0
    assert snap_none["summary"]["recommended"] == 0
    assert snap_none["summary"]["projects"] == 0
    assert snap_none["summary"]["excluded"] == 0


def test_favicon_and_logo_assets_served() -> None:
    """Verify the extracted transparent logo and favicons exist and are wired into base.html."""
    from dashboard.app import STATIC_DIR, favicon_ico, favicon_png, static_logo_png

    for asset in ("favicon.ico", "favicon.png", "logo.png"):
        path = STATIC_DIR / asset
        assert path.is_file()
        assert path.stat().st_size > 100

    assert favicon_ico().media_type == "image/x-icon"
    assert favicon_png().media_type == "image/png"
    assert static_logo_png().media_type == "image/png"

    base_html = (STATIC_DIR.parent / "templates" / "base.html").read_text()
    assert 'href="/favicon.png?v=6"' in base_html
    assert 'href="/favicon.ico?v=6"' in base_html
    assert 'src="/static/logo.png?v=6"' in base_html


# ---------------------------------------------------------------------------
# CAI grant parsing, IAM Conditions, and scoping
# ---------------------------------------------------------------------------


def test_cai_resource_grants_extract_org_folder_and_project() -> None:
    payload = {
        "mainAnalysis": {
            "fullyExplored": True,
            "analysisResults": [
                {
                    "attachedResourceFullName": (
                        "//cloudresourcemanager.googleapis.com/folders/456789012345"
                    ),
                    "resourceList": [
                        {
                            "fullResourceName": (
                                "//cloudresourcemanager.googleapis.com/folders/456789012345"
                            )
                        },
                        {
                            "fullResourceName": (
                                "//cloudresourcemanager.googleapis.com/projects/100200300400"
                            )
                        },
                    ],
                }
            ],
        }
    }
    targets = [
        ProjectTarget(
            project_id="proj-in-folder",
            project_number="999",
            folder_id="456789012345",
            org_id="900",
        ),
        ProjectTarget(
            project_id="proj-by-num",
            project_number="100200300400",
            folder_id="",
            org_id="900",
        ),
        ProjectTarget(
            project_id="proj-other", project_number="888", folder_id="", org_id="900"
        ),
    ]
    session = MagicMock()
    session.get.return_value = _json_resp(payload)
    session.post.return_value = _crm_bindings_resp()
    assert _make_authorizer(session).allowed_projects(
        "viewer@example.com", targets
    ) == frozenset({"proj-in-folder", "proj-by-num"})


def test_cai_resource_grants_reject_non_crm_subresources_and_hosts() -> None:
    """Non-CRM hosts (3-segment) and sub-resource bindings never grant project access."""
    payload = {
        "mainAnalysis": {
            "fullyExplored": True,
            "analysisResults": [
                {"attachedResourceFullName": ("//compute.googleapis.com/projects/secret-proj")},
                {
                    "attachedResourceFullName": (
                        "//bigquery.googleapis.com/projects/secret-proj/datasets/public_ds"
                    )
                },
                {
                    "attachedResourceFullName": (
                        "//iam.googleapis.com/projects/secret-proj/serviceAccounts/"
                        "bot@secret-proj.iam.gserviceaccount.com"
                    )
                },
                {
                    "attachedResourceFullName": (
                        "//storage.googleapis.com/projects/_/buckets/my-bucket"
                    )
                },
                {
                    "attachedResourceFullName": (
                        "//cloudresourcemanager.googleapis.com/projects/allowed-proj"
                    )
                },
            ],
        }
    }
    targets = [
        ProjectTarget(project_id="secret-proj", project_number="101", org_id="900"),
        ProjectTarget(project_id="allowed-proj", project_number="102", org_id="900"),
    ]
    session = MagicMock()
    session.get.return_value = _json_resp(payload)
    session.post.return_value = _crm_bindings_resp()
    auth = _make_authorizer(session)
    assert auth.allowed_projects("ds-viewer@example.com", targets) == frozenset(
        {"allowed-proj"}
    )


@pytest.mark.parametrize(
    ("result_item", "expected_allowed"),
    [
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "iamBinding": {
                    "role": "roles/viewer",
                    "members": ["user:contractor@example.com"],
                    "condition": {
                        "title": "expired",
                        "expression": "request.time < timestamp(...)",
                    },
                },
            },
            frozenset(),
            id="iam_binding_condition",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "iamBinding": {
                    "role": "roles/viewer",
                    "members": ["user:contractor@example.com"],
                    "condition": {},
                },
            },
            frozenset(),
            id="iam_binding_empty_condition_object",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "iamBinding": {
                    "role": "roles/viewer_withcond_abcd1234",
                    "members": ["user:contractor@example.com"],
                },
            },
            frozenset(),
            id="iam_binding_withcond_role",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "accessControlLists": [
                    {
                        "resources": [
                            {
                                "fullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/projects/prod-proj"
                                )
                            }
                        ],
                        "conditionEvaluation": {},
                    }
                ],
            },
            frozenset(),
            id="acl_condition_unspecified_proto3_empty_object",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "accessControlLists": [
                    {
                        "resources": [
                            {
                                "fullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/projects/prod-proj"
                                )
                            }
                        ],
                        "conditionEvaluation": {"evaluationValue": "CONDITIONAL"},
                    }
                ],
            },
            frozenset(),
            id="acl_condition_conditional",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "accessControlLists": [
                    {
                        "resources": [
                            {
                                "fullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/projects/prod-proj"
                                )
                            }
                        ],
                        "conditionEvaluation": {"evaluationValue": "FALSE"},
                    }
                ],
            },
            frozenset(),
            id="acl_condition_false",
        ),
        pytest.param(
            {
                "attachedResourceFullName": "//cloudresourcemanager.googleapis.com/organizations/900",
                "accessControlLists": [
                    {
                        "resources": [
                            {
                                "fullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/organizations/900"
                                )
                            }
                        ],
                        "conditionEvaluation": {"evaluationValue": "TRUE"},
                    }
                ],
            },
            frozenset({"prod-proj"}),
            id="acl_condition_true_unconditional_binding",
        ),
    ],
)
def test_cai_conditional_bindings_fail_closed(
    result_item: dict[str, Any],
    expected_allowed: frozenset[str],
) -> None:
    """Conditional CAI bindings (condition, _withcond_, {}, CONDITIONAL, FALSE) fail closed."""
    targets = [
        ProjectTarget(project_id="prod-proj", project_number="101", folder_id="", org_id="900")
    ]
    session = MagicMock()
    session.get.return_value = _json_resp(
        {"mainAnalysis": {"fullyExplored": True, "analysisResults": [result_item]}}
    )
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session)
    assert auth.allowed_projects("contractor@example.com", targets) == expected_allowed


def test_authorizer_org_folder_and_project_scoping() -> None:
    targets = [
        ProjectTarget(
            project_id="example-host-project",
            project_number="100200300400",
            folder_id="",
            org_id="123456789012",
        ),
        ProjectTarget(
            project_id="example-workload-project",
            project_number="222222222222",
            folder_id="456789012345",
            org_id="123456789012",
        ),
    ]

    session_folder = MagicMock()
    session_folder.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/folders/456789012345"
    )
    assert _make_authorizer(session_folder).allowed_projects(
        "folder-owner@example.com", targets
    ) == frozenset({"example-workload-project"})

    session_proj = MagicMock()
    session_proj.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/projects/100200300400"
    )
    assert _make_authorizer(session_proj).allowed_projects(
        "proj-owner@example.com", targets
    ) == frozenset({"example-host-project"})

    session_org = MagicMock()
    session_org.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/organizations/123456789012"
    )
    assert _make_authorizer(session_org).allowed_projects(
        "org-admin@example.com", targets
    ) == frozenset({"example-host-project", "example-workload-project"})


def test_authorizer_falls_back_when_org_scope_forbidden() -> None:
    """If the dashboard SA lacks org-level cloudasset.viewer, it falls back to folder/project."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="500", org_id="900"),
        ProjectTarget(project_id="proj-b", project_number="102", folder_id="", org_id="900"),
    ]
    unexpected_gets: list[str] = []

    def fake_get(url: str, params: Any = None, timeout: int = 25) -> MagicMock:
        del params, timeout
        if "organizations/900:analyzeIamPolicy" in url:
            return MagicMock(status_code=403, text="Permission denied on org")
        if "folders/500:analyzeIamPolicy" in url:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/500")
        if "projects/proj-b:analyzeIamPolicy" in url:
            return _cai_grants_resp()
        unexpected_gets.append(url)
        return MagicMock(status_code=500, text="unexpected")

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session)
    assert auth.allowed_projects("team-lead@example.com", targets) == frozenset({"proj-a"})
    assert unexpected_gets == []


def test_authorizer_crm_get_iam_policy_fallback_when_cloud_asset_forbidden() -> None:
    """When analyzeIamPolicy returns 403, CRM v3 getIamPolicy fallback resolves direct bindings."""
    targets = [
        ProjectTarget(
            project_id="example-host-project",
            project_number="100200300400",
            folder_id="",
            org_id="123456789012",
        ),
    ]
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=403, text="Permission denied")

    def fake_post(url: str, json: Any = None, timeout: int = 15) -> MagicMock:
        del json, timeout
        if "organizations/123456789012:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "roles/cloudquotas.viewer",
                    "members": ["user:admin@example.com"],
                }
            )
        return _crm_bindings_resp()

    session.post.side_effect = fake_post
    auth = _make_authorizer(session)
    assert auth.allowed_projects("admin@example.com", targets) == frozenset(
        {"example-host-project"}
    )
    assert auth.allowed_projects("other@example.com", targets) == frozenset()


def test_authorizer_crm_supplements_empty_200_from_cloud_asset_and_cascades_to_project() -> (
    None
):
    """When CAI returns HTTP 200 with empty analysisResults, CRM getIamPolicy supplements and cascades."""
    targets = [
        ProjectTarget(
            project_id="example-host-project",
            project_number="100200300400",
            folder_id="",
            org_id="123456789012",
        ),
        ProjectTarget(
            project_id="example-workload-project",
            project_number="964047330988",
            folder_id="456789012345",
            org_id="123456789012",
        ),
    ]
    session = MagicMock()
    session.get.return_value = _cai_grants_resp()

    def fake_post(url: str, json: Any = None, timeout: int = 15) -> MagicMock:
        del json, timeout
        if "projects/example-host-project:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "roles/cloudquotas.admin",
                    "members": ["user:workload-owner@example.com"],
                }
            )
        if "organizations/123456789012:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "roles/cloudquotas.viewer",
                    "members": ["user:admin@example.com"],
                }
            )
        return _crm_bindings_resp()

    session.post.side_effect = fake_post
    auth = _make_authorizer(session)
    assert auth.allowed_projects("admin@example.com", targets) == frozenset(
        {"example-host-project", "example-workload-project"}
    )
    assert auth.allowed_projects("workload-owner@example.com", targets) == frozenset(
        {"example-host-project"}
    )
    assert auth.allowed_projects("nobody@example.com", targets) == frozenset()


def test_analyze_iam_policy_parameters_and_timeout() -> None:
    """analyzeIamPolicy omits expandResources, passes expandGroups + permission + roles, uses CAI timeout."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    captured: list[tuple[str, Any, Any]] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        captured.append((url, params, timeout))
        return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")

    session = MagicMock()
    session.get.side_effect = fake_get
    auth = _make_authorizer(session)
    assert auth.allowed_projects("viewer@example.com", targets) == frozenset({"proj-a"})

    assert len(captured) == 1
    url, params, timeout = captured[0]
    assert url == f"{authz.CLOUD_ASSET_BASE}/organizations/900:analyzeIamPolicy"
    assert timeout == authz.CAI_TIMEOUT_SECONDS
    assert ("analysisQuery.options.expandGroups", "true") in params
    assert ("analysisQuery.identitySelector.identity", "user:viewer@example.com") in params
    role_params = [v for k, v in params if k == "analysisQuery.accessSelector.roles"]
    perm_params = [v for k, v in params if k == "analysisQuery.accessSelector.permissions"]
    assert set(role_params) == authz._PREDEFINED_VIEWER_ROLES
    assert perm_params == [authz.DEFAULT_PERMISSION]
    assert len(role_params) + len(perm_params) <= 10
    assert all("expandResources" not in key for key, _ in params)

    # Default Authorizer must wire distinct refresh and per-project thread pools.
    default_auth = Authorizer()
    assert default_auth._refresh_executor is not default_auth._project_executor


@pytest.mark.parametrize(
    "get_outcome",
    [
        pytest.param(requests.exceptions.ReadTimeout("timeout"), id="read_timeout"),
        pytest.param(requests.exceptions.ConnectionError("reset"), id="connection_error"),
        pytest.param(RefreshError("token refresh failed"), id="refresh_error"),
        pytest.param(MagicMock(status_code=503, text="down"), id="http_503"),
        pytest.param(MagicMock(status_code=400, text="bad request"), id="http_400"),
        pytest.param(MagicMock(status_code=401, text="unauthenticated"), id="http_401"),
        pytest.param(MagicMock(status_code=404, text="not found"), id="http_404"),
        pytest.param(_invalid_json_resp(), id="invalid_json"),
        pytest.param(_json_resp(None), id="json_null"),
        pytest.param(_json_resp(["unexpected-list"]), id="non_dict_json"),
        pytest.param(_json_resp({"mainAnalysis": ["bad"]}), id="malformed_main_analysis"),
        pytest.param(
            _json_resp({"mainAnalysis": {"analysisResults": 123}}),
            id="malformed_analysis_results",
        ),
        pytest.param(
            _json_resp(
                {"mainAnalysis": {"fullyExplored": True, "analysisResults": ["corrupt"]}}
            ),
            id="malformed_analysis_results_entry",
        ),
        pytest.param(
            _json_resp(
                {
                    "mainAnalysis": {
                        "fullyExplored": True,
                        "analysisResults": [
                            {
                                "attachedResourceFullName": (
                                    "//cloudresourcemanager.googleapis.com/projects/proj-a"
                                ),
                                "iamBinding": "malformed",
                            }
                        ],
                    }
                }
            ),
            id="malformed_iam_binding",
        ),
        pytest.param(
            _json_resp(
                {
                    "mainAnalysis": {
                        "fullyExplored": True,
                        "analysisResults": [
                            {
                                "attachedResourceFullName": (
                                    "//cloudresourcemanager.googleapis.com/projects/proj-a"
                                ),
                                "resourceList": 123,
                            }
                        ],
                    }
                }
            ),
            id="malformed_resource_list",
        ),
        pytest.param(
            _json_resp(
                {
                    "mainAnalysis": {
                        "fullyExplored": True,
                        "analysisResults": [
                            {
                                "attachedResourceFullName": (
                                    "//cloudresourcemanager.googleapis.com/projects/proj-a"
                                ),
                                "accessControlLists": ["corrupt"],
                            }
                        ],
                    }
                }
            ),
            id="malformed_acl_entry",
        ),
        pytest.param(
            _json_resp(
                {
                    "mainAnalysis": {
                        "fullyExplored": True,
                        "analysisResults": [
                            {
                                "attachedResourceFullName": (
                                    "//cloudresourcemanager.googleapis.com/projects/proj-a"
                                ),
                                "accessControlLists": [{"resources": 123}],
                            }
                        ],
                    }
                }
            ),
            id="malformed_acl_resources",
        ),
    ],
)
def test_cai_failures_fall_back_to_crm_v3(get_outcome: Any) -> None:
    """All CAI transport, auth-refresh, HTTP, and malformed-JSON errors fall back cleanly to CRM v3."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900"),
        ProjectTarget(project_id="proj-b", project_number="102", folder_id="", org_id="900"),
    ]
    session = MagicMock()
    if isinstance(get_outcome, BaseException):
        session.get.side_effect = get_outcome
    else:
        session.get.return_value = get_outcome

    crm_calls: list[tuple[str, Any, Any]] = []

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        crm_calls.append((url, json, timeout))
        if "organizations/900:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "roles/cloudquotas.viewer",
                    "members": ["user:org-admin@example.com"],
                }
            )
        return _crm_bindings_resp()

    session.post.side_effect = fake_post
    auth = _make_authorizer(session)
    assert auth.allowed_projects("org-admin@example.com", targets) == frozenset(
        {"proj-a", "proj-b"}
    )
    assert crm_calls == [
        (
            f"{authz.CRM_V3_BASE}/organizations/900:getIamPolicy",
            {"options": {"requestedPolicyVersion": 3}},
            authz.CRM_TIMEOUT_SECONDS,
        )
    ]


def test_raw_org_id_prevents_standalone_targets_inheriting_default_org_grant() -> None:
    """Targets with empty org_id (standalone or quality-only) never inherit default_org_id grants."""
    targets = [
        ProjectTarget(project_id="org-proj", project_number="101", org_id="900"),
        ProjectTarget(project_id="standalone-proj", project_number="", folder_id="", org_id=""),
    ]
    unexpected_gets: list[str] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if "organizations/900:analyzeIamPolicy" in url:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/organizations/900")
        if "projects/standalone-proj:analyzeIamPolicy" in url:
            return _cai_grants_resp()
        unexpected_gets.append(url)
        return MagicMock(status_code=500, text="unexpected")

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session, default_org_id="900")
    assert auth.allowed_projects("org-admin@example.com", targets) == frozenset({"org-proj"})
    assert unexpected_gets == []


@pytest.mark.parametrize(
    ("targets", "org_cai_status", "proj_cai_resource", "expected_allowed"),
    [
        pytest.param(
            [ProjectTarget(project_id="proj-q", project_number="", folder_id="", org_id="")],
            403,
            "//cloudresourcemanager.googleapis.com/projects/123456789",
            frozenset({"proj-q"}),
            id="quality_only_target_numeric_project_id",
        ),
        pytest.param(
            [
                ProjectTarget(
                    project_id="proj-f2", project_number="201", folder_id="F2", org_id="900"
                )
            ],
            403,
            "//cloudresourcemanager.googleapis.com/folders/F1",
            frozenset({"proj-f2"}),
            id="org_cai_403_inherited_ancestor_folder",
        ),
    ],
)
def test_project_scoped_cai_credits_target_on_numeric_or_ancestor_grant(
    targets: list[ProjectTarget],
    org_cai_status: int,
    proj_cai_resource: str,
    expected_allowed: frozenset[str],
) -> None:
    """Project-scoped CAI returning numeric project ID or ancestor folder authorizes target.project_id."""

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if "organizations/" in url or "folders/" in url:
            return MagicMock(status_code=org_cai_status, text="Forbidden")
        if "projects/" in url and ":analyzeIamPolicy" in url:
            return _cai_grants_resp(proj_cai_resource)
        return _cai_grants_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session)
    assert auth.allowed_projects("viewer@example.com", targets) == expected_allowed


def test_unmonitored_project_grant_from_org_cai_does_not_suppress_org_crm_fallback() -> None:
    """An Org CAI grant on an unmonitored project must still check Org CRM for fresh/custom org roles."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    session = MagicMock()
    # Org CAI returns only an unmonitored project (999) outside targets.
    session.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/projects/999"
    )

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del json, timeout
        if "organizations/900:getIamPolicy" in url:
            return _crm_bindings_resp(
                {"role": "roles/cloudquotas.viewer", "members": ["user:fresh-org@example.com"]}
            )
        return _crm_bindings_resp()

    session.post.side_effect = fake_post
    auth = _make_authorizer(session)
    assert auth.allowed_projects("fresh-org@example.com", targets) == frozenset({"proj-a"})


# ---------------------------------------------------------------------------
# Nested folder ancestry & inheritance
# ---------------------------------------------------------------------------


def test_nested_folder_inheritance_paginated_transitive_and_cached() -> None:
    """Ancestor folder F1 authorizes nested subfolders F2/F3 via paginated, TTL-cached searchAllResources."""
    targets = [
        ProjectTarget(project_id="proj-f2", project_number="201", folder_id="F2", org_id="900"),
        ProjectTarget(project_id="proj-f3", project_number="301", folder_id="F3", org_id="900"),
        ProjectTarget(
            project_id="proj-other", project_number="401", folder_id="F_OTHER", org_id="900"
        ),
    ]
    clock = _FakeClock(1000.0)
    search_calls: list[tuple[str, dict[str, str], Any]] = []
    unexpected_gets: list[str] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        if "organizations/900:analyzeIamPolicy" in url:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F1")
        if "organizations/900:searchAllResources" in url:
            param_dict = dict(params or [])
            search_calls.append((url, param_dict, timeout))
            if "pageToken" not in param_dict:
                return _json_resp(
                    {
                        "results": [
                            {
                                "name": "//cloudresourcemanager.googleapis.com/folders/F1",
                                "parentFullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/organizations/900"
                                ),
                            },
                            {
                                "name": "//cloudresourcemanager.googleapis.com/folders/F2",
                                "parentFullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/folders/F1"
                                ),
                            },
                        ],
                        "nextPageToken": "page-2",
                    }
                )
            if param_dict["pageToken"] == "page-2":
                return _json_resp(
                    {
                        "results": [
                            {
                                "name": "//cloudresourcemanager.googleapis.com/folders/F3",
                                "folders": ["folders/F2"],
                            },
                            {
                                "name": "//cloudresourcemanager.googleapis.com/folders/F_OTHER",
                                "parentFullResourceName": (
                                    "//cloudresourcemanager.googleapis.com/organizations/900"
                                ),
                            },
                        ]
                    }
                )
        unexpected_gets.append(url)
        return MagicMock(status_code=500, text="unexpected")

    session = MagicMock()
    session.get.side_effect = fake_get
    auth = _make_authorizer(session, cache_ttl=60, clock=clock)

    assert auth.allowed_projects("lead1@example.com", targets) == frozenset(
        {"proj-f2", "proj-f3"}
    )
    assert unexpected_gets == []
    assert len(search_calls) == 2
    assert all(
        p["assetTypes"] == "cloudresourcemanager.googleapis.com/Folder"
        and t == authz.CAI_TIMEOUT_SECONDS
        for _, p, t in search_calls
    )
    assert session.post.call_count == 0

    clock.now = 1059.0
    assert auth.allowed_projects("lead2@example.com", targets) == frozenset(
        {"proj-f2", "proj-f3"}
    )
    assert len(search_calls) == 2

    clock.now = 1061.0
    assert auth.allowed_projects("lead3@example.com", targets) == frozenset(
        {"proj-f2", "proj-f3"}
    )
    assert len(search_calls) == 4

    auth.clear_cache()
    assert auth.allowed_projects("lead1@example.com", targets) == frozenset(
        {"proj-f2", "proj-f3"}
    )
    assert len(search_calls) == 6


def test_compute_transitive_ancestors_cycle_safety_and_immutability() -> None:
    """Cyclic folder parent graphs terminate cleanly and return immutable frozensets."""
    ancestry = authz._compute_transitive_ancestors(
        {"F1": {"F2"}, "F2": {"F3"}, "F3": {"F2"}, "F4": {"F4"}}
    )
    assert ancestry == {
        "F1": frozenset({"F2", "F3"}),
        "F2": frozenset({"F3"}),
        "F3": frozenset({"F2"}),
        "F4": frozenset(),
    }
    assert all(isinstance(v, frozenset) for v in ancestry.values())


@pytest.mark.parametrize(
    ("org_cai_mode", "f1_role"),
    [
        pytest.param(
            "cai_timeout", "roles/cloudquotas.viewer", id="cai_timeout_predefined_role"
        ),
        pytest.param(
            "cai_200_empty",
            "organizations/900/roles/customQuotaViewer",
            id="cai_200_empty_custom_role",
        ),
    ],
)
def test_ancestor_folder_without_direct_projects_resolved_on_fallback_and_200_empty(
    org_cai_mode: str,
    f1_role: str,
) -> None:
    """Ancestor folder F1 (no direct projects) authorizes F2's project on CAI timeout and 200-empty."""
    targets = [
        ProjectTarget(project_id="proj-f2", project_number="201", folder_id="F2", org_id="900"),
    ]
    unexpected_gets: list[str] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if url.startswith(f"{authz.IAM_V1_BASE}/"):
            return _json_resp({"includedPermissions": [authz.DEFAULT_PERMISSION]})
        if ":analyzeIamPolicy" in url:
            if org_cai_mode == "cai_timeout":
                raise requests.exceptions.ReadTimeout("CAI analyzeIamPolicy timed out")
            return _cai_grants_resp()
        if "organizations/900:searchAllResources" in url:
            return _json_resp(
                {
                    "results": [
                        {
                            "name": "//cloudresourcemanager.googleapis.com/folders/F2",
                            "parentFullResourceName": (
                                "//cloudresourcemanager.googleapis.com/folders/F1"
                            ),
                        }
                    ]
                }
            )
        unexpected_gets.append(url)
        return MagicMock(status_code=500, text="unexpected")

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del json, timeout
        if "folders/F1:getIamPolicy" in url:
            return _crm_bindings_resp(
                {"role": f1_role, "members": ["user:div-lead@example.com"]}
            )
        return _crm_bindings_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post

    auth = _make_authorizer(session)
    assert auth.allowed_projects("div-lead@example.com", targets) == frozenset({"proj-f2"})
    assert unexpected_gets == []


def _search_page2_error_handler(params: Any, _calls: int) -> MagicMock:
    if "pageToken" not in dict(params or []):
        return _json_resp(
            {
                "results": [
                    {
                        "name": "//cloudresourcemanager.googleapis.com/folders/F2",
                        "parentFullResourceName": "//cloudresourcemanager.googleapis.com/folders/F1",
                    }
                ],
                "nextPageToken": "tok-2",
            }
        )
    return MagicMock(status_code=503, text="Service unavailable")


@pytest.mark.parametrize(
    "search_outcome",
    [
        pytest.param(requests.exceptions.ReadTimeout("timeout"), id="timeout"),
        pytest.param(RefreshError("ADC refresh failed"), id="refresh_error"),
        pytest.param(MagicMock(status_code=500, text="Internal error"), id="http_500"),
        pytest.param(_invalid_json_resp(), id="bad_json"),
        pytest.param(_json_resp(None), id="json_null"),
        pytest.param(_json_resp(["not-a-dict"]), id="non_dict_json"),
        pytest.param(_json_resp({"results": 123}), id="bad_results_field"),
        pytest.param(_json_resp({"results": ["corrupt-item"]}), id="non_dict_result_entry"),
        pytest.param(
            _json_resp(
                {
                    "results": [
                        {
                            "name": "//cloudresourcemanager.googleapis.com/folders/F3",
                            "folders": "not-a-list",
                        }
                    ]
                }
            ),
            id="non_list_folders_field",
        ),
        pytest.param(_search_page2_error_handler, id="page2_error"),
        pytest.param(
            _json_resp({"results": [], "nextPageToken": "stuck-token"}),
            id="repeating_page_token",
        ),
        pytest.param(
            lambda _p, c: _json_resp({"results": [], "nextPageToken": f"tok-{c}"}),
            id="max_pages_exceeded",
        ),
    ],
)
def test_search_all_resources_failure_does_not_cache_partial_grants_or_overwrite_swr(
    search_outcome: Any,
) -> None:
    """Partial grants during searchAllResources outages never poison cold cache or overwrite SWR."""
    targets = [
        ProjectTarget(project_id="proj-f1", project_number="101", folder_id="F1", org_id="900"),
        ProjectTarget(project_id="proj-f3", project_number="301", folder_id="F3", org_id="900"),
    ]
    degraded = [True]
    search_page_calls = [0]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del timeout
        if "organizations/900:analyzeIamPolicy" in url:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F1")
        if "organizations/900:searchAllResources" in url:
            if not degraded[0]:
                return _json_resp(
                    {
                        "results": [
                            {
                                "name": "//cloudresourcemanager.googleapis.com/folders/F3",
                                "folders": ["folders/F2", "folders/F1"],
                            }
                        ]
                    }
                )
            search_page_calls[0] += 1
            if isinstance(search_outcome, BaseException):
                raise search_outcome
            if callable(search_outcome) and not isinstance(search_outcome, MagicMock):
                return search_outcome(params, search_page_calls[0])
            return search_outcome
        return _cai_grants_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    clock = _FakeClock(100.0)
    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)
    _assert_outage_does_not_poison_cache_or_swr(
        auth,
        clock,
        "lead@example.com",
        targets,
        set_degraded=lambda v: degraded.__setitem__(0, v),
        expected_degraded=frozenset({"proj-f1"}),
        expected_healthy=frozenset({"proj-f1", "proj-f3"}),
    )


# ---------------------------------------------------------------------------
# Fail-closed non-poisoning: incomplete CAI, CRM/IAM failures, truncation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("incomplete_payload", "expected_degraded"),
    [
        pytest.param(
            {"fullyExplored": False, "mainAnalysis": {"analysisResults": []}},
            frozenset(),
            id="top_level_fully_explored_false",
        ),
        pytest.param(
            {"mainAnalysis": {"fullyExplored": False, "analysisResults": []}},
            frozenset(),
            id="main_analysis_fully_explored_false",
        ),
        pytest.param(
            {"mainAnalysis": {"analysisResults": []}},
            frozenset(),
            id="proto3_omitted_fully_explored",
        ),
        pytest.param(
            {
                "mainAnalysis": {
                    "fullyExplored": True,
                    "analysisResults": [
                        {
                            "attachedResourceFullName": (
                                "//cloudresourcemanager.googleapis.com/folders/F1"
                            ),
                            "fullyExplored": False,
                        }
                    ],
                }
            },
            frozenset({"proj-a"}),
            id="item_fully_explored_false",
        ),
        pytest.param(
            {
                "mainAnalysis": {
                    "fullyExplored": True,
                    "analysisResults": [],
                    "nonCriticalErrors": [{"code": "DEADLINE_EXCEEDED"}],
                }
            },
            frozenset(),
            id="main_analysis_non_critical_errors",
        ),
        pytest.param(
            {
                "fullyExplored": True,
                "mainAnalysis": {"fullyExplored": True, "analysisResults": []},
                "nonCriticalErrors": [{"code": "DEADLINE_EXCEEDED"}],
            },
            frozenset(),
            id="top_level_non_critical_errors",
        ),
    ],
)
def test_incomplete_cai_responses_trigger_crm_and_never_poison_cache_or_swr(
    incomplete_payload: dict[str, Any],
    expected_degraded: frozenset[str],
) -> None:
    """Incomplete CAI sweeps (omitted/false fullyExplored or nonCriticalErrors) fall back and never cache."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="F1", org_id="900"),
        ProjectTarget(project_id="proj-b", project_number="102", folder_id="F2", org_id="900"),
    ]
    degraded = [True]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if "organizations/900:searchAllResources" in url:
            return _json_resp({"results": []})
        if "organizations/900:analyzeIamPolicy" in url:
            if degraded[0]:
                return _json_resp(incomplete_payload)
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/organizations/900")
        return _cai_grants_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    clock = _FakeClock(100.0)
    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)
    _assert_outage_does_not_poison_cache_or_swr(
        auth,
        clock,
        "user@example.com",
        targets,
        set_degraded=lambda v: degraded.__setitem__(0, v),
        expected_degraded=expected_degraded,
        expected_healthy=frozenset({"proj-a", "proj-b"}),
    )
    assert session.post.call_count >= 1


def test_fully_explored_false_with_partial_grants_rescues_org_grant_via_crm() -> None:
    """fullyExplored=false with partial grants still runs CRM fallback so missing org grants are found."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="F1", org_id="900"),
        ProjectTarget(project_id="proj-b", project_number="102", folder_id="F2", org_id="900"),
    ]
    session = MagicMock()
    session.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/folders/F1",
        fully_explored=False,
    )
    session.post.return_value = _crm_bindings_resp(
        {"role": "roles/cloudquotas.viewer", "members": ["user:admin@example.com"]}
    )

    auth = _make_authorizer(session)
    assert auth.allowed_projects("admin@example.com", targets) == frozenset(
        {"proj-a", "proj-b"}
    )


@pytest.mark.parametrize(
    "failing_scope",
    [
        pytest.param("org_crm_503", id="org_crm_503_after_200_empty_cai"),
        pytest.param("folder_crm_503", id="folder_crm_503_after_200_empty_cai"),
        pytest.param("project_crm_503", id="project_crm_503_after_200_empty_cai"),
        pytest.param("custom_role_iam_503", id="custom_role_iam_503_after_200_empty_cai"),
        pytest.param("crm_non_list_bindings", id="crm_malformed_bindings_after_200_empty_cai"),
    ],
)
def test_crm_or_iam_failure_after_200_empty_cai_does_not_poison_cache_or_swr(
    failing_scope: str,
) -> None:
    """CRM v3 or IAM v1 failures after HTTP 200 empty CAI never cache denials or wipe SWR."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="500", org_id="900")
    ]
    degraded = [True]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if url.startswith(f"{authz.IAM_V1_BASE}/"):
            if degraded[0]:
                return MagicMock(status_code=503, text="IAM unavailable")
            return _json_resp({"includedPermissions": [authz.DEFAULT_PERMISSION]})
        if "organizations/900:searchAllResources" in url:
            return _json_resp({"results": []})
        return _cai_grants_resp()

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del json, timeout
        if failing_scope == "custom_role_iam_503" and "organizations/900:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "organizations/900/roles/customQuotaViewer",
                    "members": ["user:u@example.com"],
                }
            )
        if not degraded[0] and "projects/proj-a:getIamPolicy" in url:
            return _crm_bindings_resp(
                {"role": "roles/cloudquotas.viewer", "members": ["user:u@example.com"]}
            )
        if degraded[0]:
            if failing_scope == "org_crm_503" and "organizations/900:getIamPolicy" in url:
                return MagicMock(status_code=503, text="Org CRM 503")
            if failing_scope == "folder_crm_503" and "folders/500:getIamPolicy" in url:
                return MagicMock(status_code=503, text="Folder CRM 503")
            if failing_scope == "project_crm_503" and "projects/proj-a:getIamPolicy" in url:
                return MagicMock(status_code=503, text="Project CRM 503")
            if (
                failing_scope == "crm_non_list_bindings"
                and "projects/proj-a:getIamPolicy" in url
            ):
                return _json_resp({"bindings": "corrupt"})
        return _crm_bindings_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post

    clock = _FakeClock(100.0)
    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)
    _assert_outage_does_not_poison_cache_or_swr(
        auth,
        clock,
        "u@example.com",
        targets,
        set_degraded=lambda v: degraded.__setitem__(0, v),
        expected_degraded=frozenset(),
        expected_healthy=frozenset({"proj-a"}),
    )


@pytest.mark.parametrize(
    "cai_failure",
    [
        pytest.param(requests.exceptions.ReadTimeout("CAI timed out"), id="read_timeout"),
        pytest.param(MagicMock(status_code=400, text="Bad Request"), id="http_400"),
        pytest.param(MagicMock(status_code=401, text="Unauthorized"), id="http_401"),
        pytest.param(MagicMock(status_code=404, text="Not Found"), id="http_404"),
        pytest.param(
            _json_resp(
                {
                    "mainAnalysis": {
                        "fullyExplored": True,
                        "analysisResults": [
                            {
                                "attachedResourceFullName": (
                                    "//cloudresourcemanager.googleapis.com/organizations/900"
                                ),
                                "accessControlLists": ["corrupt"],
                            }
                        ],
                    }
                }
            ),
            id="corrupt_acl_entry",
        ),
    ],
)
def test_cai_only_errors_for_group_member_never_poison_cache_or_swr(
    cai_failure: Any,
) -> None:
    """CAI timeouts, HTTP 400/401/404, or corrupt payloads with 200-empty CRM never poison cache/SWR."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="500", org_id="900")
    ]
    cai_down = [True]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if "organizations/900:searchAllResources" in url:
            return _json_resp({"results": []})
        if cai_down[0]:
            if isinstance(cai_failure, BaseException):
                raise cai_failure
            return cai_failure
        return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    clock = _FakeClock(100.0)
    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)
    _assert_outage_does_not_poison_cache_or_swr(
        auth,
        clock,
        "group-member@example.com",
        targets,
        set_degraded=lambda v: cai_down.__setitem__(0, v),
        expected_degraded=frozenset(),
        expected_healthy=frozenset({"proj-a"}),
    )


def test_fallback_truncation_logs_warning_and_never_poisons_cache_or_swr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Exceeding max_crm_fallback_projects logs a WARNING and never caches truncated denials."""
    targets = [
        ProjectTarget(project_id="proj-1", project_number="1", org_id="900"),
        ProjectTarget(project_id="proj-2", project_number="2", org_id="900"),
        ProjectTarget(project_id="proj-3", project_number="3", org_id="900"),
    ]
    cai_down = [True]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del url, params, timeout
        if cai_down[0]:
            raise requests.exceptions.ReadTimeout("CAI timed out")
        return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-3")

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    clock = _FakeClock(100.0)
    auth = _make_authorizer(
        session,
        cache_ttl=60,
        max_stale_ttl=60,
        max_crm_fallback_projects=2,
        clock=clock,
    )
    with caplog.at_level("WARNING", logger=authz.__name__):
        _assert_outage_does_not_poison_cache_or_swr(
            auth,
            clock,
            "owner@example.com",
            targets,
            set_degraded=lambda v: cai_down.__setitem__(0, v),
            expected_degraded=frozenset(),
            expected_healthy=frozenset({"proj-3"}),
        )
    assert "CRM fallback truncated from 3 to 2 projects" in caplog.text


@pytest.mark.parametrize(
    "cai_status", [pytest.param(403, id="cai_403"), pytest.param(200, id="cai_200_empty")]
)
@pytest.mark.parametrize(
    ("binding", "iam_role_resp", "expected_granted", "expect_cached"),
    [
        pytest.param(
            {
                "role": "roles/cloudquotas.viewer",
                "members": ["user:u@e.com"],
                "condition": {"title": "temp", "expression": "request.time < timestamp(...)"},
            },
            None,
            False,
            True,
            id="crm_binding_condition",
        ),
        pytest.param(
            {
                "role": "roles/cloudquotas.viewer",
                "members": ["user:u@e.com"],
                "condition": {},
            },
            None,
            False,
            True,
            id="crm_binding_empty_condition_object",
        ),
        pytest.param(
            {
                "role": "roles/cloudquotas.viewer_withcond_1234abcd",
                "members": ["user:u@e.com"],
            },
            None,
            False,
            True,
            id="crm_withcond_role",
        ),
        pytest.param(
            {"role": "roles/cloudquotas.viewer", "members": "not-a-list"},
            None,
            False,
            True,
            id="crm_non_list_members",
        ),
        pytest.param(
            {
                "role": "projects/proj-a/roles/cloudquotas_no_list",
                "members": ["user:u@e.com"],
            },
            _json_resp({"includedPermissions": ["compute.instances.list"]}),
            False,
            True,
            id="custom_role_missing_permission",
        ),
        pytest.param(
            {
                "role": "organizations/900/roles/deletedViewer",
                "members": ["user:u@e.com"],
            },
            _json_resp({"deleted": True, "includedPermissions": [authz.DEFAULT_PERMISSION]}),
            False,
            True,
            id="soft_deleted_custom_role",
        ),
        pytest.param(
            {
                "role": "organizations/900/roles/disabledViewer",
                "members": ["user:u@e.com"],
            },
            _json_resp(
                {"stage": "DISABLED", "includedPermissions": [authz.DEFAULT_PERMISSION]}
            ),
            False,
            True,
            id="disabled_custom_role",
        ),
        pytest.param(
            {
                "role": "organizations/900/roles/customQuotaViewer",
                "members": ["user:u@e.com"],
            },
            _json_resp({"includedPermissions": [authz.DEFAULT_PERMISSION]}),
            True,
            True,
            id="active_custom_role_with_permission",
        ),
        pytest.param(
            {
                "role": "organizations/900/roles/customQuotaViewer",
                "members": ["user:u@e.com"],
            },
            MagicMock(status_code=503, text="IAM unavailable"),
            False,
            False,
            id="custom_role_iam_503",
        ),
        pytest.param(
            {
                "role": "organizations/900/roles/customQuotaViewer",
                "members": ["user:u@e.com"],
            },
            _json_resp({"includedPermissions": "not-a-list"}),
            False,
            False,
            id="custom_role_non_list_permissions",
        ),
    ],
)
def test_crm_conditional_bindings_deleted_disabled_and_custom_roles(
    cai_status: int,
    binding: dict[str, Any],
    iam_role_resp: Any,
    expected_granted: bool,
    expect_cached: bool,
) -> None:
    """CRM v3 skips conditional bindings, checks custom/deleted/disabled roles via IAM v1, and never caches IAM failures."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    iam_timeouts: list[Any] = []
    post_bodies: list[Any] = []

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params
        if url.startswith(f"{authz.IAM_V1_BASE}/"):
            iam_timeouts.append(timeout)
            return iam_role_resp
        if cai_status == 200:
            return _cai_grants_resp()
        return MagicMock(status_code=403, text="CAI forbidden")

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del timeout
        post_bodies.append(json)
        if "organizations/900:getIamPolicy" in url:
            return _crm_bindings_resp(binding)
        return _crm_bindings_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post

    auth = _make_authorizer(session)
    expected = frozenset({"proj-a"}) if expected_granted else frozenset()
    assert auth.allowed_projects("u@e.com", targets) == expected
    assert post_bodies
    assert all(body == {"options": {"requestedPolicyVersion": 3}} for body in post_bodies)
    if iam_role_resp is not None:
        assert iam_timeouts == [authz.IAM_ROLE_TIMEOUT_SECONDS]

    posts_after_first = session.post.call_count
    assert auth.allowed_projects("u@e.com", targets) == expected
    if expect_cached:
        assert session.post.call_count == posts_after_first
    else:
        assert session.post.call_count > posts_after_first


def test_genuinely_unauthorized_user_authoritative_empty_is_cached() -> None:
    """Authoritative 200 empty responses (from CAI or CRM fallback) ARE cached to avoid repeated RPCs."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]

    sess_cai = MagicMock()
    sess_cai.get.return_value = _cai_grants_resp()
    sess_cai.post.return_value = _crm_bindings_resp()

    auth_cai = _make_authorizer(sess_cai)
    assert auth_cai.allowed_projects("nobody@example.com", targets) == frozenset()
    gets_after_first = sess_cai.get.call_count
    posts_after_first = sess_cai.post.call_count

    assert auth_cai.allowed_projects("nobody@example.com", targets) == frozenset()
    assert sess_cai.get.call_count == gets_after_first
    assert sess_cai.post.call_count == posts_after_first

    sess_crm = MagicMock()
    sess_crm.get.return_value = MagicMock(status_code=403, text="Forbidden")
    sess_crm.post.return_value = _crm_bindings_resp()

    auth_crm = _make_authorizer(sess_crm)
    assert auth_crm.allowed_projects("nobody@example.com", targets) == frozenset()
    gets_crm = sess_crm.get.call_count
    posts_crm = sess_crm.post.call_count

    assert auth_crm.allowed_projects("nobody@example.com", targets) == frozenset()
    assert sess_crm.get.call_count == gets_crm
    assert sess_crm.post.call_count == posts_crm


# ---------------------------------------------------------------------------
# Concurrency, bounded SWR boundaries, ordering, and epoch invalidation
# ---------------------------------------------------------------------------


def test_concurrent_swr_refreshes_with_multiple_fallback_projects_do_not_deadlock() -> None:
    """Separate refresh and project executors prevent re-entrant thread-pool starvation deadlocks."""
    targets = [
        ProjectTarget(project_id=f"proj-{i}", project_number=str(i), org_id="900")
        for i in range(1, 4)
    ]
    refresh_barrier = threading.Barrier(2, timeout=5)
    phase = ["cold"]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if phase[0] == "cold":
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/organizations/900")
        if "organizations/900:analyzeIamPolicy" in url:
            refresh_barrier.wait()
            return _cai_grants_resp()
        return _cai_grants_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    clock = _FakeClock(100.0)
    with (
        ThreadPoolExecutor(max_workers=2) as refresh_pool,
        ThreadPoolExecutor(max_workers=2) as project_pool,
    ):
        tracking_refresh = _TrackingExecutor(refresh_pool)
        auth = Authorizer(
            session=session,
            cache_ttl=60,
            max_stale_ttl=60,
            clock=clock,
            refresh_executor=tracking_refresh,
            project_executor=project_pool,
        )
        assert auth.allowed_projects("u1@example.com", targets) == frozenset(
            {"proj-1", "proj-2", "proj-3"}
        )
        assert auth.allowed_projects("u2@example.com", targets) == frozenset(
            {"proj-1", "proj-2", "proj-3"}
        )

        phase[0] = "swr"
        clock.now = 170.0
        assert auth.allowed_projects("u1@example.com", targets) == frozenset(
            {"proj-1", "proj-2", "proj-3"}
        )
        assert auth.allowed_projects("u2@example.com", targets) == frozenset(
            {"proj-1", "proj-2", "proj-3"}
        )
        assert len(tracking_refresh.futures) == 2
        for fut in tracking_refresh.futures:
            fut.result(timeout=5)

        assert auth.allowed_projects("u1@example.com", targets) == frozenset()
        assert auth.allowed_projects("u2@example.com", targets) == frozenset()


def test_swr_exact_boundaries_revocation_and_behavioral_hard_expiry_eviction() -> None:
    """Exact SWR boundaries (t=160 enters SWR, t=220 revalidates synchronously and evicts)."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    clock = _FakeClock(100.0)
    mode = ["granted"]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del url, params, timeout
        if mode[0] == "granted":
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")
        if mode[0] == "outage":
            raise requests.exceptions.ReadTimeout("CAI down")
        return _cai_grants_resp()

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del url, json, timeout
        if mode[0] == "outage":
            raise requests.exceptions.ReadTimeout("CRM down")
        return _crm_bindings_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post

    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)

    # 1. Populate fresh entry at t=100 (expires_at=160, hard ceiling=220).
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    gets_after_cold = session.get.call_count

    # 2. Still fresh at t=159.9: 0 network calls.
    clock.now = 159.9
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    assert session.get.call_count == gets_after_cold

    # 3. Exact soft boundary t=160.0 enters SWR during outage: serves stale and triggers refresh.
    clock.now = 160.0
    mode[0] = "outage"
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    assert session.get.call_count > gets_after_cold

    # 4. Exact hard boundary t=220.0 revalidates synchronously, fails closed, and evicts entry.
    clock.now = 220.0
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()
    # Behavioral eviction proof: rewinding clock into prior SWR window [160, 220) still fails
    # closed because the hard-expired entry was actually removed from cache.
    clock.now = 170.0
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()

    # 5. Re-populate, then authoritatively revoke inside SWR window -> cache updates to empty.
    mode[0] = "granted"
    clock.now = 300.0
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    mode[0] = "revoked"
    clock.now = 360.0
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()


def test_failed_sync_revalidation_preserves_concurrently_populated_swr_entry() -> None:
    """A slow failing sync call must not evict a newer SWR-valid entry written by another request."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    clock = _FakeClock(0.0)
    calls = [0]
    nested_results: list[frozenset[str]] = []
    session = MagicMock()
    session.post.side_effect = requests.exceptions.ReadTimeout("CRM slow")

    auth = _make_authorizer(session, cache_ttl=10, max_stale_ttl=60, clock=clock)

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del url, params, timeout
        calls[0] += 1
        if calls[0] == 1:
            # While Thread A is blocked, simulate Thread B populating a valid entry at t=2
            # (expires_at=12, SWR-valid until t=72), then advance clock to t=25 when A fails.
            clock.now = 2.0
            nested_results.append(auth.allowed_projects("owner@example.com", targets))
            clock.now = 25.0
            raise requests.exceptions.ReadTimeout("Thread A timed out")
        if calls[0] == 2:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")
        raise requests.exceptions.ReadTimeout("outage")

    session.get.side_effect = fake_get

    assert auth.allowed_projects("owner@example.com", targets) == frozenset()
    assert nested_results == [frozenset({"proj-a"})]
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})


def test_same_epoch_fetched_at_ordering_prevents_stale_overwrite() -> None:
    """A slower pre-revocation lookup must not overwrite a newer post-revocation entry in same epoch."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    clock = _FakeClock(0.0)
    calls = [0]
    nested_results: list[frozenset[str]] = []
    session = MagicMock()
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del url, params, timeout
        calls[0] += 1
        if calls[0] == 1:
            # Thread A started at t=0; before A returns, Thread B starts at t=5 and caches revocation.
            clock.now = 5.0
            nested_results.append(auth.allowed_projects("owner@example.com", targets))
            clock.now = 8.0
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")
        return _cai_grants_resp()

    session.get.side_effect = fake_get

    # Thread A returns its own pre-revocation response, but MUST NOT overwrite Thread B's newer entry.
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    assert nested_results == [frozenset()]
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()


def test_refresh_executor_submit_failure_cleans_up_refreshing_state() -> None:
    """If refresh_executor.submit raises, subsequent SWR calls can still schedule a refresh."""
    targets = [
        ProjectTarget(project_id="proj-a", project_number="101", folder_id="", org_id="900")
    ]
    clock = _FakeClock(100.0)
    fail_submit = [True]

    class _FlakyExecutor:
        def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> MagicMock:
            if fail_submit[0]:
                raise RuntimeError("executor temporarily unavailable")
            fut = MagicMock()
            fut.result.return_value = fn(*args, **kwargs)
            return fut

    mode = ["granted"]

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del url, params, timeout
        if mode[0] == "granted":
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/projects/proj-a")
        return _cai_grants_resp()

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.return_value = _crm_bindings_resp()

    auth = Authorizer(
        session=session,
        cache_ttl=60,
        max_stale_ttl=60,
        clock=clock,
        refresh_executor=_FlakyExecutor(),
        project_executor=_SyncExecutor(),
    )
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})

    # First SWR attempt raises from submit(); token must be discarded in cleanup.
    clock.now = 170.0
    mode[0] = "revoked"
    with pytest.raises(RuntimeError, match="executor temporarily unavailable"):
        auth.allowed_projects("owner@example.com", targets)

    # Next SWR attempt succeeds in scheduling the refresh and updates cache to empty.
    fail_submit[0] = False
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-a"})
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()


def test_clear_cache_epoch_prevents_inflight_stale_repopulation() -> None:
    """In-flight cold, SWR, and folder-ancestry lookups started before clear_cache() never repopulate."""
    targets = [
        ProjectTarget(project_id="proj-f2", project_number="201", folder_id="F2", org_id="900")
    ]
    clock = _FakeClock(100.0)
    stage = ["cold_pre_clear"]
    search_calls = [0]
    session = MagicMock()
    session.post.return_value = _crm_bindings_resp()

    auth = _make_authorizer(session, cache_ttl=60, max_stale_ttl=60, clock=clock)

    def fake_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del params, timeout
        if "organizations/900:searchAllResources" in url:
            search_calls[0] += 1
            if stage[0] == "cold_pre_clear":
                auth.clear_cache()
            return _json_resp(
                {
                    "results": [
                        {
                            "name": "//cloudresourcemanager.googleapis.com/folders/F2",
                            "parentFullResourceName": (
                                "//cloudresourcemanager.googleapis.com/folders/F1"
                            ),
                        }
                    ]
                }
            )
        if stage[0] == "cold_pre_clear":
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F1")
        if stage[0] == "swr_pre_clear":
            auth.clear_cache()
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F1")
        if stage[0] == "populated":
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F1")
        return _cai_grants_resp()

    session.get.side_effect = fake_get

    # 1. Cold call with mid-flight clear_cache(): neither authz nor ancestry cache is populated.
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-f2"})
    stage[0] = "revoked"
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()
    assert search_calls[0] == 2

    # 2. SWR call with mid-flight clear_cache(): post-clear sees revocation immediately.
    stage[0] = "populated"
    auth.clear_cache()
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-f2"})
    stage[0] = "swr_pre_clear"
    clock.now = 170.0
    assert auth.allowed_projects("owner@example.com", targets) == frozenset({"proj-f2"})
    stage[0] = "revoked"
    assert auth.allowed_projects("owner@example.com", targets) == frozenset()


def test_crm_folder_grant_after_empty_org_cai_still_checks_remaining_projects() -> None:
    """A CRM folder grant after empty Org CAI must not skip CRM checks on other projects."""
    targets = [
        ProjectTarget(project_id="proj-f1", project_number="101", folder_id="F1", org_id="900"),
        ProjectTarget(project_id="proj-f2", project_number="102", folder_id="F2", org_id="900"),
    ]
    session = MagicMock()
    session.get.return_value = _cai_grants_resp()

    def fake_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del json, timeout
        if "folders/F1:getIamPolicy" in url or "projects/proj-f2:getIamPolicy" in url:
            return _crm_bindings_resp(
                {"role": "roles/cloudquotas.viewer", "members": ["user:fresh@example.com"]}
            )
        return _crm_bindings_resp()

    session.post.side_effect = fake_post
    auth = _make_authorizer(session)
    assert auth.allowed_projects("fresh@example.com", targets) == frozenset(
        {"proj-f1", "proj-f2"}
    )


def test_authorizer_init_clamps_negative_limits_and_explicit_cache_ttl_behavior(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Explicit cache_ttl defaults max_stale_ttl to cache_ttl, and negative limits clamp cleanly to 0."""
    monkeypatch.setattr(authz, "AUTHZ_CACHE_TTL", 60)
    monkeypatch.setattr(authz, "AUTHZ_MAX_STALE_TTL", 300)

    targets = [
        ProjectTarget(project_id="proj-1", project_number="1", org_id="900"),
        ProjectTarget(project_id="proj-2", project_number="2", org_id="900"),
    ]
    clock = _FakeClock(0.0)
    session = MagicMock()
    session.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/projects/proj-1"
    )
    session.post.return_value = _crm_bindings_resp()

    # Behavioral check: explicit cache_ttl=60 defaults max_stale_ttl to 60 (hard ceiling=120),
    # NOT AUTHZ_MAX_STALE_TTL=300; at t=121 during outage, it revalidates synchronously and fails closed.
    auth_explicit = _make_authorizer(session, cache_ttl=60, clock=clock)
    assert auth_explicit.allowed_projects("u@example.com", targets) == frozenset({"proj-1"})
    clock.now = 121.0
    session.get.side_effect = requests.exceptions.ReadTimeout("CAI down")
    assert auth_explicit.allowed_projects("u@example.com", targets) == frozenset()

    # Negative max_crm_fallback_projects clamps to 0 (checks 0 projects rather than targets[:-1])
    # and negative cache_ttl clamps to 0 (never serves stale/cached values).
    session_zero = MagicMock()
    session_zero.get.side_effect = requests.exceptions.ReadTimeout("CAI down")
    session_zero.post.return_value = _crm_bindings_resp()
    auth_zero = _make_authorizer(
        session_zero, cache_ttl=-10, max_crm_fallback_projects=-1, clock=_FakeClock(0.0)
    )
    assert auth_zero.max_crm_fallback_projects == 0
    assert auth_zero.allowed_projects("u@example.com", targets) == frozenset()
    project_posts = [
        c.args[0] for c in session_zero.post.call_args_list if "/projects/" in c.args[0]
    ]
    assert project_posts == []


def test_duplicate_targets_are_deduplicated_and_cached_consistently() -> None:
    """Duplicate ProjectTarget entries do not inflate fallback counts or suppress caching."""
    t = ProjectTarget(project_id="proj-a", project_number="101", org_id="900")
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=503, text="CAI down")
    session.post.return_value = _crm_bindings_resp(
        {"role": "roles/cloudquotas.viewer", "members": ["user:owner@example.com"]}
    )

    auth = _make_authorizer(session, max_crm_fallback_projects=1)
    assert auth.allowed_projects("owner@example.com", [t, t]) == frozenset({"proj-a"})
    posts_after_first = session.post.call_count
    assert auth.allowed_projects("owner@example.com", [t]) == frozenset({"proj-a"})
    assert session.post.call_count == posts_after_first


# ---------------------------------------------------------------------------
# UT-6: Alert-policy write authorizer (monitoring.alertPolicies.create)
# ---------------------------------------------------------------------------


def test_authorizer_validates_cai_10_selector_limit_at_construction() -> None:
    """UT-6: >9 predefined roles + 1 permission exceeds CAI's 10-selector limit."""
    nine_roles = [f"roles/test.role{i}" for i in range(9)]
    ten_roles = [f"roles/test.role{i}" for i in range(10)]

    auth_ok = Authorizer(predefined_roles=nine_roles, session=MagicMock())
    assert len(auth_ok.predefined_roles) == 9

    with pytest.raises(ValueError, match="10-selector limit"):
        Authorizer(predefined_roles=ten_roles, session=MagicMock())


def test_alert_writer_authorizer_cai_and_crm_roles_custom_roles_and_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-6: Write authorizer uses alert editor roles in CAI & CRM, denies viewers, honors hierarchy."""
    monkeypatch.setattr(authz, "_authorizer", None)
    monkeypatch.setattr(authz, "_alert_writer_authorizer", None)

    writer_singleton = authz.alert_writer_authorizer()
    assert writer_singleton.permission == authz.ALERT_CREATE_PERMISSION
    assert writer_singleton.predefined_roles == authz._PREDEFINED_ALERT_EDITOR_ROLES
    assert writer_singleton._max_stale_ttl == 0

    # 1. CAI query uses ALERT_CREATE_PERMISSION and _PREDEFINED_ALERT_EDITOR_ROLES (not viewer roles).
    target_org = ProjectTarget(
        project_id="proj-org", project_number="101", folder_id="F1", org_id="900"
    )
    target_folder = ProjectTarget(
        project_id="proj-folder", project_number="102", folder_id="F2", org_id="900"
    )
    session_cai = MagicMock()

    def fake_cai_get(url: str, params: Any = None, timeout: Any = None) -> MagicMock:
        del timeout
        if "organizations/900:searchAllResources" in url:
            return _json_resp({"results": []})
        param_list = list(params or [])
        perms = [v for k, v in param_list if k == "analysisQuery.accessSelector.permissions"]
        roles = {v for k, v in param_list if k == "analysisQuery.accessSelector.roles"}
        assert perms == [authz.ALERT_CREATE_PERMISSION]
        assert roles == authz._PREDEFINED_ALERT_EDITOR_ROLES
        assert "roles/cloudquotas.viewer" not in roles
        if "organizations/900:analyzeIamPolicy" in url:
            return _cai_grants_resp("//cloudresourcemanager.googleapis.com/folders/F2")
        return _cai_grants_resp()

    session_cai.get.side_effect = fake_cai_get
    session_cai.post.return_value = _crm_bindings_resp()
    writer_cai = Authorizer(
        permission=authz.ALERT_CREATE_PERMISSION,
        predefined_roles=authz._PREDEFINED_ALERT_EDITOR_ROLES,
        session=session_cai,
        cache_ttl=60,
        max_stale_ttl=0,
    )
    # Hierarchy-enriched ProjectTarget allows folder-inherited grant to match proj-folder.
    assert writer_cai.allowed_projects("editor@example.com", [target_folder]) == frozenset(
        {"proj-folder"}
    )
    # Target missing folder_id fails closed on folder-inherited grant.
    bare_target = ProjectTarget(project_id="proj-folder", org_id="900")
    assert writer_cai.allowed_projects("editor@example.com", [bare_target]) == frozenset()

    # 2. CRM fallback denies cloudquotas.viewer-only, grants alertPolicyEditor and custom alert role.
    session_crm = MagicMock()
    session_crm.get.side_effect = lambda url, **_kw: (
        _json_resp({"includedPermissions": ["monitoring.alertPolicies.create"]})
        if "roles/customAlertCreator" in url
        else MagicMock(status_code=503, text="CAI unavailable")
    )

    def fake_crm_post(url: str, json: Any = None, timeout: Any = None) -> MagicMock:
        del json, timeout
        if "organizations/900:getIamPolicy" in url:
            return _crm_bindings_resp(
                {"role": "roles/cloudquotas.viewer", "members": ["user:viewer@example.com"]},
                {
                    "role": "roles/monitoring.alertPolicyEditor",
                    "members": ["user:org-editor@example.com"],
                },
            )
        if "projects/proj-org:getIamPolicy" in url:
            return _crm_bindings_resp(
                {
                    "role": "projects/proj-org/roles/customAlertCreator",
                    "members": ["user:custom@example.com"],
                }
            )
        return _crm_bindings_resp()

    session_crm.post.side_effect = fake_crm_post
    writer_crm = Authorizer(
        permission=authz.ALERT_CREATE_PERMISSION,
        predefined_roles=authz._PREDEFINED_ALERT_EDITOR_ROLES,
        session=session_crm,
        cache_ttl=60,
        max_stale_ttl=0,
    )
    assert writer_crm.allowed_projects("viewer@example.com", [target_org]) == frozenset()
    assert writer_crm.allowed_projects("org-editor@example.com", [target_org]) == frozenset(
        {"proj-org"}
    )
    assert writer_crm.allowed_projects("custom@example.com", [target_org]) == frozenset(
        {"proj-org"}
    )


def test_alert_writer_authorizer_max_stale_ttl_zero_lru_and_clear_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-6: max_stale_ttl=0 never serves revoked grants stale; LRU caps cache; clear_authz_cache clears both."""
    clock = _FakeClock(0.0)
    target = ProjectTarget(project_id="proj-1", project_number="1", org_id="900")
    session = MagicMock()
    session.get.return_value = _cai_grants_resp(
        "//cloudresourcemanager.googleapis.com/projects/proj-1"
    )
    session.post.return_value = _crm_bindings_resp()

    writer = Authorizer(
        permission=authz.ALERT_CREATE_PERMISSION,
        predefined_roles=authz._PREDEFINED_ALERT_EDITOR_ROLES,
        session=session,
        cache_ttl=60,
        max_stale_ttl=0,
        max_cache_entries=2,
        clock=clock,
    )
    assert writer.allowed_projects("sre@example.com", [target]) == frozenset({"proj-1"})

    # Immediately at t=60.0 (expired), CAI/CRM outage must fail closed and evict (never serve stale!).
    clock.now = 60.0
    session.get.side_effect = requests.exceptions.ReadTimeout("CAI down")
    assert writer.allowed_projects("sre@example.com", [target]) == frozenset()
    assert len(writer._cache) == 0

    # LRU cache eviction caps stored entries at max_cache_entries=2.
    session.get.side_effect = None
    for idx in range(3):
        t_i = ProjectTarget(project_id=f"proj-{idx}", project_number=str(idx), org_id="900")
        session.get.return_value = _cai_grants_resp(
            f"//cloudresourcemanager.googleapis.com/projects/proj-{idx}"
        )
        assert writer.allowed_projects("sre@example.com", [t_i]) == frozenset({f"proj-{idx}"})
    assert len(writer._cache) == 2

    # clear_authz_cache() invalidates BOTH viewer and writer singletons.
    viewer = _make_authorizer(MagicMock(), clock=_FakeClock(0.0))
    viewer._cache[("u@example.com", viewer.permission, frozenset([target]))] = (
        authz._CacheEntry(value=frozenset({"proj-1"}), expires_at=999.0, fetched_at=0.0)
    )
    monkeypatch.setattr(authz, "_authorizer", viewer)
    monkeypatch.setattr(authz, "_alert_writer_authorizer", writer)
    authz.clear_authz_cache()
    assert len(viewer._cache) == 0
    assert len(writer._cache) == 0


# ---------------------------------------------------------------------------
# SEC-2 (unit): Fail-closed CSRF verification in dashboard.csrf
# ---------------------------------------------------------------------------


def _csrf_request(
    headers: dict[str, str],
    *,
    scheme: str = "https",
    host: str = "dash.example.com",
) -> Request:
    merged = {"host": host, **{k.lower(): v for k, v in headers.items()}}
    raw_headers = [(k.encode("latin-1"), v.encode("latin-1")) for k, v in merged.items()]
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": scheme,
            "path": "/api/alerts/policies",
            "headers": raw_headers,
            "query_string": b"",
        }
    )


@pytest.mark.parametrize("auth_source", ["iap", "dev", "unknown"])
def test_verify_write_csrf_rejects_cross_site_and_missing_headers(auth_source: str) -> None:
    """SEC-2: IAP, dev, and unrecognized auth sources enforce strict fail-closed CSRF checks."""
    from fastapi import HTTPException

    from dashboard.csrf import verify_write_csrf

    caller = authz.CallerIdentity(email="u@example.com", auth_source=auth_source)

    bad_cases = [
        # (a) missing X-QMS-Requested-With
        {"origin": "https://dash.example.com", "sec-fetch-site": "same-origin"},
        # (b) wrong X-QMS-Requested-With value
        {
            "x-qms-requested-with": "XMLHttpRequest",
            "origin": "https://dash.example.com",
            "sec-fetch-site": "same-origin",
        },
        # (c) Sec-Fetch-Site: cross-site
        {
            "x-qms-requested-with": "fetch",
            "origin": "https://dash.example.com",
            "sec-fetch-site": "cross-site",
        },
        # (d) Origin: null
        {
            "x-qms-requested-with": "fetch",
            "origin": "null",
            "sec-fetch-site": "same-origin",
        },
        # (e) mismatched Origin host & spoofed X-Forwarded-Host
        {
            "x-qms-requested-with": "fetch",
            "origin": "https://evil.example.com",
            "x-forwarded-host": "evil.example.com",
            "sec-fetch-site": "same-origin",
        },
        # userinfo smuggling in Origin
        {
            "x-qms-requested-with": "fetch",
            "origin": "https://evil@dash.example.com",
            "sec-fetch-site": "same-origin",
        },
    ]
    for hdrs in bad_cases:
        with pytest.raises(HTTPException) as exc_info:
            verify_write_csrf(_csrf_request(hdrs), caller)
        assert exc_info.value.status_code == 403

    # (f) Cloud Run multi-hop X-Forwarded-Proto with default :443 port passes cleanly.
    verify_write_csrf(
        _csrf_request(
            {
                "x-qms-requested-with": "fetch",
                "x-forwarded-proto": "https, http",
                "origin": "https://dash.example.com:443",
                "sec-fetch-site": "same-origin",
            },
            scheme="http",
            host="dash.example.com",
        ),
        caller,
    )


def test_verify_write_csrf_exempts_only_oidc_bearer() -> None:
    """SEC-2: Explicit OIDC Bearer token requests are exempt from browser CSRF headers."""
    from dashboard.csrf import verify_write_csrf

    bearer = authz.CallerIdentity(email="sa@proj.iam.gserviceaccount.com", auth_source="bearer")
    verify_write_csrf(_csrf_request({}), bearer)

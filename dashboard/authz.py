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

"""Caller authentication and per-user project authorization (Option B).

Two-layer defence for the dashboard:

1. **Authentication (Who are you?)**:
   - **Direct Cloud Run IAP** (primary browser path): verifies the ES256-signed
     ``x-goog-iap-jwt-assertion`` header against Google's IAP certs
     (``https://www.gstatic.com/iap/verify/public_key``) and checks
     ``iss == "https://cloud.google.com/iap"``.
   - **Cloud Run IAM + OIDC Bearer token** (CLI / ``gcloud run services proxy``
     path): verifies the RS256 OIDC ID token in ``Authorization: Bearer ...``
     (or ``X-Forwarded-Authorization``) against Google's OAuth2 certs and
     checks ``iss in ("https://accounts.google.com", "accounts.google.com")``.
   - Raw unsigned headers such as ``x-goog-authenticated-user-email`` are never
     trusted on their own.

2. **Per-User Project Authorization (What may you see and write?)**:
   Customers cannot be expected to grant every workload owner org-wide quota
   viewer access just to use the dashboard. Instead, once the caller's email is
   verified, the dashboard queries Cloud Asset Inventory's ``analyzeIamPolicy``
   API (with ``expandGroups=true``, ``accessSelector.permissions``, predefined
   roles, and without unbounded non-CRM ``expandResources=true``), resolves
   nested subfolder inheritance via Folder-only ``searchAllResources``, and
   falls back to strongly-consistent Cloud Resource Manager v3 ``getIamPolicy``
   (plus IAM v1 role lookups for active custom roles) whenever CAI returns
   empty, errors, is incomplete, or times out. View routes filter in memory via
   :func:`authorizer` (``cloudquotas.quotaInfos.list`` with bounded SWR); opt-in
   Cloud Monitoring alert-creation and channel-listing paths separately enforce
   per-project ``monitoring.alertPolicies.create`` via
   :func:`alert_writer_authorizer` (``max_stale_ttl=0`` so revoked write grants
   never serve stale).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Generic, Literal, Protocol, TypeVar

import requests
from fastapi import Request
from google.auth.exceptions import GoogleAuthError
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token

from .gcp_http import build_authorized_session

_LOG = logging.getLogger(__name__)
_K = TypeVar("_K")
_V = TypeVar("_V")
_CrmResourceKind = Literal["organizations", "folders", "projects"]

IAP_CERTS_URL = "https://www.gstatic.com/iap/verify/public_key"
IAP_ISSUER = "https://cloud.google.com/iap"
OIDC_ISSUERS = frozenset({"https://accounts.google.com", "accounts.google.com"})
CLOUD_ASSET_BASE = "https://cloudasset.googleapis.com/v1"
CRM_V3_BASE = "https://cloudresourcemanager.googleapis.com/v3"
IAM_V1_BASE = "https://iam.googleapis.com/v1"
DEFAULT_PERMISSION = "cloudquotas.quotaInfos.list"
ALERT_CREATE_PERMISSION = "monitoring.alertPolicies.create"
_MAX_CAI_ACCESS_SELECTORS = 10
# 8 predefined roles + 1 permission (self.permission) = 9 selectors (CAI limit is 10).
_PREDEFINED_VIEWER_ROLES = frozenset(
    {
        "roles/cloudquotas.viewer",
        "roles/cloudquotas.admin",
        "roles/monitoring.viewer",
        "roles/monitoring.editor",
        "roles/monitoring.admin",
        "roles/viewer",
        "roles/editor",
        "roles/owner",
    }
)
# 5 predefined roles + 1 permission (monitoring.alertPolicies.create) = 6 selectors (<= 10).
_PREDEFINED_ALERT_EDITOR_ROLES = frozenset(
    {
        "roles/monitoring.alertPolicyEditor",
        "roles/monitoring.editor",
        "roles/monitoring.admin",
        "roles/editor",
        "roles/owner",
    }
)
AUTHZ_CACHE_TTL = int(os.environ.get("QMS_AUTHZ_CACHE_TTL", "300"))
AUTHZ_MAX_STALE_TTL = int(os.environ.get("QMS_AUTHZ_MAX_STALE_TTL", str(AUTHZ_CACHE_TTL)))
DEFAULT_WRITE_AUTHZ_CACHE_TTL = 60
MAX_AUTHZ_CACHE_ENTRIES = int(os.environ.get("QMS_MAX_AUTHZ_CACHE_ENTRIES", "512"))
MAX_CRM_FALLBACK_PROJECTS = int(os.environ.get("QMS_MAX_CRM_FALLBACK_PROJECTS", "60"))
CAI_TIMEOUT_SECONDS = 25
CRM_TIMEOUT_SECONDS = 15
IAM_ROLE_TIMEOUT_SECONDS = 10
_MAX_ANCESTRY_PAGES = 50

# Separate executors prevent re-entrant thread-pool starvation deadlocks when
# concurrent SWR background refreshes fan out leaf per-project fallback RPCs.
_REFRESH_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="qms-authz-refresh")
_PROJECT_CHECK_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="qms-authz-proj")


class UnauthenticatedError(Exception):
    """Raised when a request carries no valid IAP JWT or OIDC Bearer token."""


class _FutureProtocol(Protocol):
    def result(self) -> Any: ...


class ExecutorProtocol(Protocol):
    """Minimal executor contract for injectable SWR and per-project pools."""

    def submit(
        self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> _FutureProtocol: ...


@dataclass(frozen=True)
class CallerIdentity:
    """Cryptographically verified caller identity."""

    email: str
    auth_source: str  # "iap", "bearer", or "dev"
    sub: str = ""


@dataclass(frozen=True)
class ProjectTarget:
    """A project tracked in the warehouse along with its hierarchy ancestry."""

    project_id: str
    project_number: str = ""
    folder_id: str = ""
    org_id: str = ""


@dataclass(frozen=True)
class AuthzContext:
    """Resolved per-request authorization context passed to templates & APIs."""

    email: str
    auth_source: str
    permission: str
    allowed_projects: frozenset[str]
    total_projects: int
    targets_by_id: Mapping[str, ProjectTarget] = field(default_factory=dict)

    @property
    def allowed_count(self) -> int:
        return len(self.allowed_projects)


class _CaiOutcome(Enum):
    NOT_RUN = "not_run"
    OK = "ok"
    FORBIDDEN = "forbidden"
    FAILED = "failed"  # transport/HTTP/JSON error or incomplete sweep


class _CrmOutcome(Enum):
    NOT_RUN = "not_run"
    OK = "ok"
    FAILED = "failed"


@dataclass(frozen=True)
class _CacheEntry(Generic[_V]):
    value: _V
    expires_at: float
    fetched_at: float


@dataclass(frozen=True)
class _JsonResponse:
    payload: dict[str, Any] | None
    status_code: int | None


@dataclass(frozen=True)
class _PolicyCheckResult:
    granted: bool
    ok: bool


@dataclass
class _GrantState:
    """Mutable accumulator unifying CRM grant storage, matching, and propagation."""

    orgs: set[str] = field(default_factory=set)
    folders: set[str] = field(default_factory=set)
    projects: set[str] = field(default_factory=set)

    @property
    def has_any(self) -> bool:
        return bool(self.orgs or self.folders or self.projects)

    def add_resource(self, resource_name: str) -> None:
        parsed = _parse_crm_resource(resource_name)
        if parsed is None:
            return
        kind, target_id = parsed
        if kind == "organizations":
            self.orgs.add(target_id)
        elif kind == "folders":
            self.folders.add(target_id)
        elif kind == "projects":
            self.projects.add(target_id)

    def merge(self, other: _GrantState) -> None:
        self.orgs |= other.orgs
        self.folders |= other.folders
        self.projects |= other.projects

    def propagate_descendants(self, ancestry_map: dict[str, frozenset[str]]) -> None:
        if not self.folders:
            return
        self.folders.update(
            fid for fid, ancestors in ancestry_map.items() if ancestors & self.folders
        )

    def authorizes(self, target: ProjectTarget) -> bool:
        # Deliberately check raw target.org_id (never substitute default_org_id) so
        # standalone or quality-only targets with org_id="" remain fail-closed.
        return bool(
            (target.org_id and target.org_id in self.orgs)
            or (target.folder_id and target.folder_id in self.folders)
            or (target.project_id in self.projects)
            or (target.project_number and str(target.project_number) in self.projects)
        )

    def unauthorized(self, targets: Sequence[ProjectTarget]) -> list[ProjectTarget]:
        return [t for t in targets if not self.authorizes(t)]


@dataclass(frozen=True)
class _ScopeAnalysisResult:
    grants: _GrantState = field(default_factory=_GrantState)
    cai: _CaiOutcome = _CaiOutcome.NOT_RUN
    crm: _CrmOutcome = _CrmOutcome.NOT_RUN

    @property
    def any_check_succeeded(self) -> bool:
        return self.cai is _CaiOutcome.OK or self.crm is _CrmOutcome.OK


@dataclass(frozen=True)
class _AuthzResult:
    allowed_projects: frozenset[str]
    authoritative: bool


@dataclass
class _EvaluationState:
    """Per-request authorization state carrier across Org, Folder, and Project stages."""

    grants: _GrantState = field(default_factory=_GrantState)
    cai_explored_orgs: set[str] = field(default_factory=set)
    cai_forbidden_orgs: set[str] = field(default_factory=set)
    orgs_needing_crm_fallback: set[str] = field(default_factory=set)
    failed_ancestry_orgs: set[str] = field(default_factory=set)
    ancestry_by_org: dict[str, dict[str, frozenset[str]]] = field(default_factory=dict)
    had_authoritative_check: bool = False
    had_scope_failure: bool = False
    fallback_truncated: bool = False

    def record_scope_outcome(
        self,
        res: _ScopeAnalysisResult,
        *,
        is_leaf_project: bool,
    ) -> None:
        self.grants.merge(res.grants)
        # Direct CRM getIamPolicy on an Org/Folder only inspects that node and cannot
        # prove descendant projects lack direct bindings; only CAI (or leaf Project
        # CRM) establishes an authoritative check for negative caching.
        if res.cai is _CaiOutcome.OK or (is_leaf_project and res.crm is _CrmOutcome.OK):
            self.had_authoritative_check = True
        if (
            res.cai is _CaiOutcome.FAILED
            or res.crm is _CrmOutcome.FAILED
            or not res.any_check_succeeded
        ):
            self.had_scope_failure = True

    def to_result(self, targets: Sequence[ProjectTarget]) -> _AuthzResult:
        authorized = frozenset(t.project_id for t in targets if self.grants.authorizes(t))
        all_targets_authorized = all(t.project_id in authorized for t in targets)
        authoritative = all_targets_authorized or (
            self.had_authoritative_check
            and not self.had_scope_failure
            and not self.failed_ancestry_orgs
            and not self.fallback_truncated
        )
        return _AuthzResult(allowed_projects=authorized, authoritative=authoritative)


_AuthzCacheKey = tuple[str, str, frozenset[ProjectTarget]]


def _strip_account_prefix(raw_email: str) -> str:
    """Normalise ``accounts.google.com:user@example.com`` to ``user@example.com``."""
    value = raw_email.strip()
    if ":" in value:
        value = value.split(":", 1)[1]
    return value.lower()


def _iam_member_for_email(email: str) -> str:
    """Return the IAM member selector (`user:` or `serviceAccount:`) for an email."""
    clean = _strip_account_prefix(email)
    if clean.endswith(".gserviceaccount.com"):
        return f"serviceAccount:{clean}"
    return f"user:{clean}"


def _is_conditional_role(role: str) -> bool:
    """Return True for GCP synthetic IAM condition role names (``*_withcond_*``)."""
    return "_withcond_" in role.lower()


_http_session_lock = threading.Lock()
_transport_req: google_requests.Request | None = None


def _get_transport_request() -> google_requests.Request:
    global _transport_req
    with _http_session_lock:
        if _transport_req is None:
            session = requests.Session()
            _transport_req = google_requests.Request(session=session)
        return _transport_req


def verify_iap_jwt(
    token: str,
    *,
    audience: str | None = None,
    transport_request: Any = None,
) -> CallerIdentity:
    """Verify an ``x-goog-iap-jwt-assertion`` ES256 JWT from Google IAP."""
    req = transport_request or _get_transport_request()
    expected_aud = (
        audience if audience is not None else (os.environ.get("QMS_IAP_AUDIENCE") or None)
    )
    try:
        claims = id_token.verify_token(
            token,
            req,
            audience=expected_aud,
            certs_url=IAP_CERTS_URL,
        )
    except Exception as exc:
        raise UnauthenticatedError(f"Invalid IAP JWT assertion: {exc}") from exc

    issuer = claims.get("iss", "")
    if issuer != IAP_ISSUER:
        raise UnauthenticatedError(f"Unexpected IAP JWT issuer: {issuer!r}")

    email = _strip_account_prefix(str(claims.get("email") or ""))
    if not email:
        raise UnauthenticatedError("IAP JWT assertion does not contain an email claim")

    return CallerIdentity(
        email=email,
        auth_source="iap",
        sub=str(claims.get("sub") or ""),
    )


def verify_bearer_jwt(
    token: str,
    *,
    transport_request: Any = None,
) -> CallerIdentity:
    """Verify a Google OIDC Bearer ID token (e.g. from ``gcloud run services proxy``)."""
    req = transport_request or _get_transport_request()
    try:
        claims = id_token.verify_oauth2_token(token, req)
    except Exception as exc:
        raise UnauthenticatedError(f"Invalid OIDC bearer token: {exc}") from exc

    issuer = claims.get("iss", "")
    if issuer not in OIDC_ISSUERS:
        raise UnauthenticatedError(f"Unexpected OIDC issuer: {issuer!r}")

    email = _strip_account_prefix(str(claims.get("email") or ""))
    if not email:
        raise UnauthenticatedError("OIDC bearer token does not contain an email claim")

    return CallerIdentity(
        email=email,
        auth_source="bearer",
        sub=str(claims.get("sub") or ""),
    )


def authenticate_request(request: Request) -> CallerIdentity:
    """Extract and verify the caller's identity from IAP or OIDC headers."""
    # 1. Direct Cloud Run IAP / External LB IAP signed assertion header.
    iap_jwt = (request.headers.get("x-goog-iap-jwt-assertion") or "").strip()
    if iap_jwt:
        return verify_iap_jwt(iap_jwt)

    # 2. OIDC Bearer token (gcloud run services proxy or direct CLI call).
    for header_name in ("x-forwarded-authorization", "authorization"):
        raw_auth = (request.headers.get(header_name) or "").strip()
        if raw_auth.lower().startswith("bearer "):
            bearer_token = raw_auth[7:].strip()
            if bearer_token:
                return verify_bearer_jwt(bearer_token)

    # 3. Local developer mode (strictly blocked on Cloud Run where K_SERVICE is set).
    mode = os.environ.get("QMS_AUTHZ_MODE", "enforced").strip().lower()
    if mode == "dev" and not os.environ.get("K_SERVICE"):
        dev_email = _strip_account_prefix(
            request.headers.get("x-qms-dev-user") or os.environ.get("QMS_DEV_USER_EMAIL", "")
        )
        if dev_email:
            return CallerIdentity(email=dev_email, auth_source="dev")

    raise UnauthenticatedError(
        "Authentication required. Access the dashboard through Cloud Run IAP or "
        "attach a valid Google OIDC Bearer token."
    )


def _parse_crm_resource(resource_name: str) -> tuple[_CrmResourceKind, str] | None:
    """Return ``(kind, id)`` strictly for exact CRM org/folder/project nodes.

    Rejects non-CRM sub-resources (such as BigQuery datasets or IAM service
    accounts) so child-resource bindings cannot grant project-wide visibility.
    """
    if not resource_name:
        return None
    parts = [p for p in resource_name.strip("/").split("/") if p]
    if len(parts) == 3 and parts[0] == "cloudresourcemanager.googleapis.com":
        segment, target_id = parts[1], parts[2]
    elif len(parts) == 2:
        segment, target_id = parts[0], parts[1]
    else:
        return None
    if segment == "organizations":
        return "organizations", target_id
    if segment == "folders":
        return "folders", target_id
    if segment == "projects":
        return "projects", target_id
    return None


def _parse_folder_id(raw_name: Any) -> str | None:
    parsed = _parse_crm_resource(str(raw_name or ""))
    return parsed[1] if parsed is not None and parsed[0] == "folders" else None


def _merge_folder_parents(
    results: Sequence[Any],
    direct_parents: dict[str, set[str]],
) -> bool:
    """Extract direct folder parent edges from a ``searchAllResources`` page.

    Returns ``False`` if any item or its ``folders`` field is structurally malformed.
    """
    for item in results:
        if not isinstance(item, dict):
            return False
        raw_folders = item.get("folders")
        if raw_folders is not None and not isinstance(raw_folders, list):
            return False
        folder_id = _parse_folder_id(item.get("name"))
        if folder_id is None:
            continue
        ancestors = direct_parents.setdefault(folder_id, set())
        raw_parents: list[Any] = [item.get("parentFullResourceName")]
        if raw_folders is not None:
            raw_parents.extend(raw_folders)
        for raw in raw_parents:
            anc_id = _parse_folder_id(raw)
            if anc_id is not None and anc_id != folder_id:
                ancestors.add(anc_id)
    return True


def _compute_transitive_ancestors(
    direct_parents: dict[str, set[str]],
) -> dict[str, frozenset[str]]:
    """Compute cycle-safe transitive ancestor closure for a folder parent graph."""
    resolved: dict[str, frozenset[str]] = {}
    for folder_id, parents in direct_parents.items():
        seen: set[str] = set()
        stack = list(parents)
        while stack:
            curr = stack.pop()
            if curr in seen or curr == folder_id:
                continue
            seen.add(curr)
            stack.extend(direct_parents.get(curr, ()))
        resolved[folder_id] = frozenset(seen)
    return resolved


def _is_conditional_cai_item(item: dict[str, Any]) -> bool:
    """Return True if a schema-validated ``analyzeIamPolicy`` item is conditional."""
    binding = item.get("iamBinding")
    if isinstance(binding, dict) and (
        binding.get("condition") is not None
        or _is_conditional_role(str(binding.get("role") or ""))
    ):
        return True
    for acl in item.get("accessControlLists") or ():
        cond_eval = acl.get("conditionEvaluation")
        if cond_eval is None:
            continue
        # Proto3 omits EVALUATION_VALUE_UNSPECIFIED (= 0) as `{}`; require explicit "TRUE".
        if not isinstance(cond_eval, dict) or cond_eval.get("evaluationValue") != "TRUE":
            return True
    return False


def _collect_item_grants(item: dict[str, Any], grants: _GrantState) -> None:
    """Extract CRM resource grants from a validated, unconditional CAI analysis item."""
    grants.add_resource(str(item.get("attachedResourceFullName") or ""))
    for res in item.get("resourceList") or ():
        grants.add_resource(str(res.get("fullResourceName") or ""))
    for acl in item.get("accessControlLists") or ():
        for res in acl.get("resources") or ():
            grants.add_resource(str(res.get("fullResourceName") or ""))


def _parse_cai_analysis(
    payload: dict[str, Any],
    scope: str,
) -> tuple[_GrantState, _CaiOutcome]:
    """Validate, filter conditions, check completeness, and extract CRM grants in one pass."""
    raw_main = payload.get("mainAnalysis")
    if raw_main is not None and not isinstance(raw_main, dict):
        _LOG.warning(
            "Cloud Asset analyzeIamPolicy on %s returned non-object mainAnalysis (%s)",
            scope,
            type(raw_main).__name__,
        )
        return _GrantState(), _CaiOutcome.FAILED

    main_analysis: dict[str, Any] = raw_main if isinstance(raw_main, dict) else {}
    results = main_analysis.get("analysisResults")
    if results is not None and not isinstance(results, list):
        _LOG.warning(
            "Cloud Asset analyzeIamPolicy on %s returned non-list analysisResults (%s)",
            scope,
            type(results).__name__,
        )
        return _GrantState(), _CaiOutcome.FAILED

    grants = _GrantState()
    item_incomplete = False
    for item in results or ():
        if not isinstance(item, dict):
            _LOG.warning(
                "Cloud Asset analyzeIamPolicy on %s returned non-object analysisResults entry",
                scope,
            )
            return _GrantState(), _CaiOutcome.FAILED
        binding = item.get("iamBinding")
        res_list = item.get("resourceList")
        acls = item.get("accessControlLists")
        if (
            (binding is not None and not isinstance(binding, dict))
            or (res_list is not None and not isinstance(res_list, list))
            or (acls is not None and not isinstance(acls, list))
        ):
            _LOG.warning(
                "Cloud Asset analyzeIamPolicy on %s returned malformed analysisResults fields",
                scope,
            )
            return _GrantState(), _CaiOutcome.FAILED
        if res_list and any(not isinstance(r, dict) for r in res_list):
            _LOG.warning(
                "Cloud Asset analyzeIamPolicy on %s returned non-object resourceList entry",
                scope,
            )
            return _GrantState(), _CaiOutcome.FAILED
        if acls and any(
            not isinstance(a, dict)
            or (a.get("resources") is not None and not isinstance(a.get("resources"), list))
            or (
                isinstance(a.get("resources"), list)
                and any(not isinstance(r, dict) for r in a["resources"])
            )
            for a in acls
        ):
            _LOG.warning(
                "Cloud Asset analyzeIamPolicy on %s returned malformed accessControlLists entry",
                scope,
            )
            return _GrantState(), _CaiOutcome.FAILED

        if item.get("fullyExplored") is False:
            item_incomplete = True
        if _is_conditional_cai_item(item):
            continue
        _collect_item_grants(item, grants)

    # Proto3 JSON omits `fullyExplored` when false; require explicit `True` on
    # either top-level or mainAnalysis and reject any false flag or nonCriticalErrors.
    top_fe = payload.get("fullyExplored")
    main_fe = main_analysis.get("fullyExplored")
    incomplete = (
        item_incomplete
        or top_fe is False
        or main_fe is False
        or (top_fe is not True and main_fe is not True)
        or bool(main_analysis.get("nonCriticalErrors"))
        or bool(payload.get("nonCriticalErrors"))
    )
    if incomplete:
        _LOG.warning(
            "Cloud Asset analyzeIamPolicy on %s returned incomplete analysis "
            "(fullyExplored not true or nonCriticalErrors present); "
            "treating sweep as non-authoritative",
            scope,
        )
        return grants, _CaiOutcome.FAILED

    return grants, _CaiOutcome.OK


class Authorizer:
    """Resolves per-user project access across Org, Folder, and Project hierarchy."""

    def __init__(
        self,
        *,
        permission: str | None = None,
        predefined_roles: Iterable[str] | None = None,
        quota_project: str | None = None,
        default_org_id: str | None = None,
        session: requests.Session | None = None,
        cache_ttl: int | None = None,
        max_stale_ttl: int | None = None,
        max_cache_entries: int | None = None,
        max_crm_fallback_projects: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        refresh_executor: ExecutorProtocol | None = None,
        project_executor: ExecutorProtocol | None = None,
    ) -> None:
        """Configure per-user IAM project authorization and bounded SWR caching.

        ``permission`` (``QMS_REQUIRED_PERMISSION``) is passed to Cloud Asset
        Inventory via ``accessSelector.permissions`` alongside
        ``predefined_roles`` (capped so ``len(predefined_roles) + 1 <= 10`` per
        CAI limits) and is checked against active custom IAM roles during CRM v3
        fallback. When ``cache_ttl`` is provided explicitly and ``max_stale_ttl``
        is omitted, ``max_stale_ttl`` defaults to ``cache_ttl``; set
        ``max_stale_ttl=0`` for write authorization so expired grants never serve
        stale. Numeric TTL, cache size, and fallback limits are clamped to valid
        bounds.

        If supplied, ``refresh_executor`` and ``project_executor`` MUST NOT
        share a bounded thread pool (to prevent re-entrant starvation deadlocks
        during SWR refreshes), and ``project_executor.submit`` must return a
        future-like object supporting ``.result()``.
        """
        self.permission = (
            permission or os.environ.get("QMS_REQUIRED_PERMISSION") or DEFAULT_PERMISSION
        )
        self.predefined_roles: frozenset[str] = (
            _PREDEFINED_VIEWER_ROLES
            if predefined_roles is None
            else frozenset(predefined_roles)
        )
        if len(self.predefined_roles) + 1 > _MAX_CAI_ACCESS_SELECTORS:
            raise ValueError(
                f"predefined_roles ({len(self.predefined_roles)}) + 1 permission exceeds "
                f"Cloud Asset Inventory's {_MAX_CAI_ACCESS_SELECTORS}-selector limit"
            )
        self.quota_project = quota_project or os.environ.get("QMS_PROJECT", "")
        self.default_org_id = default_org_id or os.environ.get("QMS_ORG", "")
        self._session = session
        resolved_ttl = AUTHZ_CACHE_TTL if cache_ttl is None else cache_ttl
        self._cache_ttl = max(0, resolved_ttl)
        if max_stale_ttl is not None:
            self._max_stale_ttl = max(0, max_stale_ttl)
        elif cache_ttl is not None:
            self._max_stale_ttl = self._cache_ttl
        else:
            self._max_stale_ttl = max(0, AUTHZ_MAX_STALE_TTL)
        resolved_max_entries = (
            MAX_AUTHZ_CACHE_ENTRIES if max_cache_entries is None else max_cache_entries
        )
        self._max_cache_entries = max(1, resolved_max_entries)
        resolved_cap = (
            MAX_CRM_FALLBACK_PROJECTS
            if max_crm_fallback_projects is None
            else max_crm_fallback_projects
        )
        self.max_crm_fallback_projects = max(0, resolved_cap)
        self._clock = clock
        self._refresh_executor: ExecutorProtocol = refresh_executor or _REFRESH_POOL
        self._project_executor: ExecutorProtocol = project_executor or _PROJECT_CHECK_POOL
        self._cache: OrderedDict[_AuthzCacheKey, _CacheEntry[frozenset[str]]] = OrderedDict()
        self._folder_ancestry_cache: OrderedDict[
            str, _CacheEntry[dict[str, frozenset[str]]]
        ] = OrderedDict()
        self._refreshing: set[tuple[_AuthzCacheKey, int]] = set()
        self._cache_epoch = 0
        self._lock = threading.Lock()
        self._session_lock = threading.Lock()

    def clear_cache(self) -> None:
        """Invalidate cached authorization grants and folder ancestry.

        Lookups already in flight when this method is called will not
        repopulate either cache upon completion.
        """
        with self._lock:
            self._cache_epoch += 1
            self._cache.clear()
            self._folder_ancestry_cache.clear()

    def _put_cache_if_newer(
        self,
        store: OrderedDict[_K, _CacheEntry[_V]],
        key: _K,
        value: _V,
        *,
        epoch: int,
        started_at: float,
    ) -> None:
        with self._lock:
            if self._cache_epoch != epoch:
                return
            existing = store.get(key)
            if existing is None or existing.fetched_at <= started_at:
                store[key] = _CacheEntry(
                    value=value,
                    expires_at=started_at + self._cache_ttl,
                    fetched_at=started_at,
                )
                store.move_to_end(key)
                while len(store) > self._max_cache_entries:
                    store.popitem(last=False)

    def _ancestry_org_id(self, target: ProjectTarget) -> str:
        """Org ID for folder-hierarchy lookup (falls back to default_org_id; never for org grants)."""
        return target.org_id or self.default_org_id

    def _authed_session(self) -> requests.Session:
        with self._session_lock:
            if self._session is not None:
                return self._session
            self._session = build_authorized_session(
                quota_project=self.quota_project,
                pool_size=20,
            )
            return self._session

    def _request_json_object(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        label: str,
        timeout: int,
        params: list[tuple[str, str]] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> _JsonResponse:
        """Issue an authenticated JSON request and return a typed ``_JsonResponse``."""
        try:
            sess = self._authed_session()
            if method == "GET":
                resp = sess.get(url, params=params, timeout=timeout)
            elif method == "POST":
                resp = sess.post(url, json=json_body, timeout=timeout)
            else:
                raise ValueError(f"Unsupported HTTP method: {method!r}")
        except (requests.RequestException, GoogleAuthError) as exc:
            _LOG.warning("%s failed: %s", label, exc)
            return _JsonResponse(payload=None, status_code=None)

        status = getattr(resp, "status_code", None)
        status_int = status if isinstance(status, int) else None
        if status_int != 200:
            snippet = str(getattr(resp, "text", ""))[:300]
            detail = f"HTTP {status}: {snippet}" if snippet else f"HTTP {status}"
            _LOG.warning("%s returned %s", label, detail)
            return _JsonResponse(payload=None, status_code=status_int)

        try:
            payload = resp.json()
        except ValueError as exc:
            _LOG.warning("%s returned invalid JSON: %s", label, exc)
            return _JsonResponse(payload=None, status_code=200)

        if not isinstance(payload, dict):
            _LOG.warning("%s returned non-object JSON (%s)", label, type(payload).__name__)
            return _JsonResponse(payload=None, status_code=200)

        return _JsonResponse(payload=payload, status_code=200)

    def _custom_role_has_permission(self, role_name: str) -> _PolicyCheckResult:
        """Check whether an active, non-disabled custom IAM role includes ``self.permission``."""
        url = f"{IAM_V1_BASE}/{role_name.lstrip('/')}"
        resp = self._request_json_object(
            "GET",
            url,
            label=f"IAM role lookup for {role_name}",
            timeout=IAM_ROLE_TIMEOUT_SECONDS,
        )
        if resp.payload is None:
            return _PolicyCheckResult(granted=False, ok=False)
        if resp.payload.get("deleted") is True:
            return _PolicyCheckResult(granted=False, ok=True)
        if str(resp.payload.get("stage") or "").upper() == "DISABLED":
            return _PolicyCheckResult(granted=False, ok=True)
        perms = resp.payload.get("includedPermissions")
        if perms is not None and not isinstance(perms, list):
            _LOG.warning(
                "IAM role lookup for %s returned non-list includedPermissions (%s)",
                role_name,
                type(perms).__name__,
            )
            return _PolicyCheckResult(granted=False, ok=False)
        return _PolicyCheckResult(granted=self.permission in (perms or ()), ok=True)

    def _crm_check_scope(self, scope: str, email: str) -> _PolicyCheckResult:
        """Check direct IAM bindings on ``scope`` via strongly-consistent CRM v3 getIamPolicy.

        Requests policy version 3 and skips conditional bindings fail-closed.
        Routes custom roles through IAM v1 permission lookup before matching
        predefined viewer roles.
        """
        url = f"{CRM_V3_BASE}/{scope}:getIamPolicy"
        resp = self._request_json_object(
            "POST",
            url,
            label=f"CRM getIamPolicy on {scope}",
            timeout=CRM_TIMEOUT_SECONDS,
            json_body={"options": {"requestedPolicyVersion": 3}},
        )
        if resp.payload is None:
            return _PolicyCheckResult(granted=False, ok=False)

        bindings = resp.payload.get("bindings")
        if bindings is not None and not isinstance(bindings, list):
            _LOG.warning(
                "CRM getIamPolicy on %s returned non-list bindings (%s)",
                scope,
                type(bindings).__name__,
            )
            return _PolicyCheckResult(granted=False, ok=False)

        member = _iam_member_for_email(email).lower()
        custom_role_lookup_failed = False
        for binding in bindings or ():
            if not isinstance(binding, dict):
                continue
            # Fail closed on IAM Conditions (including empty proto3 `{}`).
            if binding.get("condition") is not None:
                continue
            raw_members = binding.get("members")
            if not isinstance(raw_members, list):
                continue
            if member not in (str(m).lower() for m in raw_members):
                continue
            role = str(binding.get("role") or "")
            if _is_conditional_role(role):
                continue
            if role.startswith(("organizations/", "projects/")):
                role_res = self._custom_role_has_permission(role)
                if role_res.granted:
                    return _PolicyCheckResult(granted=True, ok=True)
                if not role_res.ok:
                    custom_role_lookup_failed = True
                continue
            if role in self.predefined_roles:
                return _PolicyCheckResult(granted=True, ok=True)

        return _PolicyCheckResult(granted=False, ok=not custom_role_lookup_failed)

    def _org_folder_ancestry_with_status(
        self, org_id: str
    ) -> tuple[dict[str, frozenset[str]], bool]:
        """Return ``({folder_id: frozenset(ancestor_folder_ids)}, ok)`` for ``organizations/{org_id}``.

        Uses Cloud Asset ``searchAllResources`` restricted strictly to
        ``cloudresourcemanager.googleapis.com/Folder`` so nested subfolder
        inheritance works without enabling unbounded ``expandResources=true``
        on ``analyzeIamPolicy``.
        """
        started_at = self._clock()
        with self._lock:
            epoch = self._cache_epoch
            cached = self._folder_ancestry_cache.get(org_id)
            if cached is not None and cached.expires_at > started_at:
                return cached.value, True

        url = f"{CLOUD_ASSET_BASE}/organizations/{org_id}:searchAllResources"
        direct_parents: dict[str, set[str]] = {}
        page_token = ""
        seen_tokens: set[str] = set()

        for _page in range(_MAX_ANCESTRY_PAGES):
            params: list[tuple[str, str]] = [
                ("assetTypes", "cloudresourcemanager.googleapis.com/Folder"),
                ("readMask", "name,folders,parentFullResourceName"),
                ("pageSize", "500"),
            ]
            if page_token:
                params.append(("pageToken", page_token))

            resp = self._request_json_object(
                "GET",
                url,
                label=f"Cloud Asset searchAllResources(Folder) on organizations/{org_id}",
                timeout=CAI_TIMEOUT_SECONDS,
                params=params,
            )
            if resp.payload is None:
                return {}, False

            results = resp.payload.get("results")
            if results is not None and not isinstance(results, list):
                _LOG.warning(
                    "Cloud Asset searchAllResources(Folder) on organizations/%s "
                    "returned non-list results (%s)",
                    org_id,
                    type(results).__name__,
                )
                return {}, False

            if not _merge_folder_parents(results or (), direct_parents):
                _LOG.warning(
                    "Cloud Asset searchAllResources(Folder) on organizations/%s "
                    "returned malformed folder entry",
                    org_id,
                )
                return {}, False

            next_token = str(resp.payload.get("nextPageToken") or "")
            if not next_token:
                break
            if next_token in seen_tokens:
                _LOG.warning(
                    "Cloud Asset searchAllResources(Folder) on organizations/%s "
                    "repeated nextPageToken; aborting pagination",
                    org_id,
                )
                return {}, False
            seen_tokens.add(next_token)
            page_token = next_token
        else:
            _LOG.warning(
                "Cloud Asset searchAllResources(Folder) on organizations/%s "
                "exceeded max pages (%d)",
                org_id,
                _MAX_ANCESTRY_PAGES,
            )
            return {}, False

        resolved = _compute_transitive_ancestors(direct_parents)
        self._put_cache_if_newer(
            self._folder_ancestry_cache,
            org_id,
            resolved,
            epoch=epoch,
            started_at=started_at,
        )
        return resolved, True

    def _query_cai_scope(self, scope: str, email: str) -> tuple[_GrantState, _CaiOutcome]:
        """Run Cloud Asset ``analyzeIamPolicy`` for ``scope`` without ``expandResources``."""
        url = f"{CLOUD_ASSET_BASE}/{scope}:analyzeIamPolicy"
        params: list[tuple[str, str]] = [
            ("analysisQuery.identitySelector.identity", _iam_member_for_email(email)),
            ("analysisQuery.options.expandGroups", "true"),
            ("analysisQuery.accessSelector.permissions", self.permission),
        ]
        for role in sorted(self.predefined_roles):
            params.append(("analysisQuery.accessSelector.roles", role))

        resp = self._request_json_object(
            "GET",
            url,
            label=f"Cloud Asset analyzeIamPolicy on {scope}",
            timeout=CAI_TIMEOUT_SECONDS,
            params=params,
        )
        if resp.payload is None:
            if resp.status_code == 403:
                return _GrantState(), _CaiOutcome.FORBIDDEN
            return _GrantState(), _CaiOutcome.FAILED

        return _parse_cai_analysis(resp.payload, scope)

    def _evaluate_scope(
        self,
        scope: str,
        email: str,
        *,
        crm_only: bool = False,
        credit_project_id: str | None = None,
    ) -> _ScopeAnalysisResult:
        """Evaluate ``scope`` via optional CAI ``analyzeIamPolicy`` + CRM v3 ``getIamPolicy``.

        ``expandResources`` is deliberately omitted: expanding broad roles like
        ``roles/owner`` or ``roles/viewer`` enumerates every child non-CRM asset
        (GCS buckets, BigQuery datasets, service accounts, etc.) and exceeds
        HTTP timeouts. Instead, ``analyzeIamPolicy`` returns policy attachment
        points (Org, Folder, Project) with ``expandGroups=true``, and nested
        subfolder inheritance is resolved via :meth:`_org_folder_ancestry_with_status`.
        """
        grants = _GrantState()
        cai_outcome = _CaiOutcome.NOT_RUN
        if not crm_only:
            grants, cai_outcome = self._query_cai_scope(scope, email)

        # If Cloud Asset authoritatively returned grants in this hierarchy, no CRM
        # getIamPolicy call is needed on this scope. Check CRM when crm_only is set,
        # when CAI failed/timed out/was incomplete, or when CAI returned 0 grants.
        crm_outcome = _CrmOutcome.NOT_RUN
        if crm_only or cai_outcome is not _CaiOutcome.OK or not grants.has_any:
            crm_res = self._crm_check_scope(scope, email)
            crm_outcome = _CrmOutcome.OK if crm_res.ok else _CrmOutcome.FAILED
            if crm_res.granted:
                grants.add_resource(scope)

        # A GCP project is a leaf CRM node; any unconditional CRM grant returned by
        # projects/{project_id}:analyzeIamPolicy (e.g. numeric project number or
        # inherited ancestor folder) necessarily authorizes credit_project_id.
        if credit_project_id and not crm_only and grants.has_any:
            grants.projects.add(credit_project_id)

        return _ScopeAnalysisResult(grants=grants, cai=cai_outcome, crm=crm_outcome)

    def _load_org_ancestry(
        self,
        state: _EvaluationState,
        org_ids: Iterable[str],
    ) -> None:
        for oid in sorted(set(org_ids)):
            if (
                oid in state.ancestry_by_org
                or oid in state.failed_ancestry_orgs
                or oid in state.cai_forbidden_orgs
            ):
                continue
            ancestry_map, ok = self._org_folder_ancestry_with_status(oid)
            if not ok:
                state.failed_ancestry_orgs.add(oid)
            else:
                state.ancestry_by_org[oid] = ancestry_map

    def _expand_nested_folders(
        self,
        state: _EvaluationState,
        target_list: Sequence[ProjectTarget],
    ) -> None:
        if not state.grants.folders:
            return
        orgs_needing_ancestry = {
            oid
            for t in target_list
            if t.folder_id
            and not state.grants.authorizes(t)
            and (oid := self._ancestry_org_id(t))
        }
        self._load_org_ancestry(state, orgs_needing_ancestry)
        for oid in sorted(orgs_needing_ancestry):
            ancestry_map = state.ancestry_by_org.get(oid)
            if ancestry_map is not None:
                state.grants.propagate_descendants(ancestry_map)

    def _evaluate_org_scopes(
        self,
        clean_email: str,
        target_list: Sequence[ProjectTarget],
        state: _EvaluationState,
    ) -> None:
        # Include default_org_id in Stage 1 so folder/project-level grants inside
        # that org can match targets whose org_id is empty, while _GrantState.authorizes
        # keeps org-level grants fail-closed against empty-org standalone targets.
        org_ids = sorted(
            {t.org_id for t in target_list if t.org_id}
            | ({self.default_org_id} if self.default_org_id else set())
        )
        for org_id in org_ids:
            res = self._evaluate_scope(f"organizations/{org_id}", clean_email)
            if res.cai is _CaiOutcome.OK:
                state.cai_explored_orgs.add(org_id)
                if res.crm is _CrmOutcome.NOT_RUN and org_id not in res.grants.orgs:
                    # Org CAI returned raw grant(s) without granting org_id itself,
                    # so org CRM was skipped; track in case only unmonitored projects matched.
                    state.orgs_needing_crm_fallback.add(org_id)
            elif res.cai is _CaiOutcome.FORBIDDEN:
                state.cai_forbidden_orgs.add(org_id)
            state.record_scope_outcome(res, is_leaf_project=False)

    def _evaluate_folder_scopes(
        self,
        clean_email: str,
        remaining_after_org: Sequence[ProjectTarget],
        state: _EvaluationState,
    ) -> None:
        # Resolve folder ancestry for any remaining folder-bearing targets whose org
        # is not 403-forbidden (including cai_explored_orgs that returned 200 empty,
        # so custom-role and fresh viewer grants on ancestor folders without direct
        # projects still resolve via strongly-consistent CRM v3).
        orgs_for_ancestor_walk = {
            oid
            for t in remaining_after_org
            if t.folder_id and (oid := self._ancestry_org_id(t))
        }
        self._load_org_ancestry(state, orgs_for_ancestor_walk)

        folder_orgs: dict[str, str] = {}
        for t in remaining_after_org:
            if not t.folder_id:
                continue
            ancestry_map = state.ancestry_by_org.get(self._ancestry_org_id(t), {})
            # Prefer non-empty org_id regardless of target list ordering.
            for fid in (t.folder_id, *ancestry_map.get(t.folder_id, ())):
                if t.org_id or fid not in folder_orgs:
                    folder_orgs[fid] = t.org_id

        folders_before = len(state.grants.folders)
        for folder_id in sorted(folder_orgs):
            folder_org = folder_orgs[folder_id]
            crm_only = bool(folder_org and folder_org in state.cai_explored_orgs)
            res = self._evaluate_scope(
                f"folders/{folder_id}",
                clean_email,
                crm_only=crm_only,
            )
            state.record_scope_outcome(res, is_leaf_project=False)

        if len(state.grants.folders) > folders_before:
            self._expand_nested_folders(state, remaining_after_org)

    def _evaluate_project_scopes(
        self,
        clean_email: str,
        remaining_after_folder: Sequence[ProjectTarget],
        state: _EvaluationState,
    ) -> None:
        if not remaining_after_folder:
            return

        to_check = list(remaining_after_folder)
        if len(to_check) > self.max_crm_fallback_projects:
            state.fallback_truncated = True
            _LOG.warning(
                "CRM fallback truncated from %d to %d projects (QMS_MAX_CRM_FALLBACK_PROJECTS)",
                len(to_check),
                self.max_crm_fallback_projects,
            )
            to_check = to_check[: self.max_crm_fallback_projects]
        if not to_check:
            return

        def _check_project(target: ProjectTarget) -> _ScopeAnalysisResult:
            # If Org CAI already returned 200 OK (empty) for target's own org,
            # skip redundant project-level CAI and check strongly-consistent CRM.
            crm_only = bool(target.org_id and target.org_id in state.cai_explored_orgs)
            return self._evaluate_scope(
                f"projects/{target.project_id}",
                clean_email,
                crm_only=crm_only,
                credit_project_id=target.project_id,
            )

        if len(to_check) == 1:
            results = [_check_project(to_check[0])]
        else:
            futs = [self._project_executor.submit(_check_project, t) for t in to_check]
            results = [fut.result() for fut in futs]

        for res in results:
            state.record_scope_outcome(res, is_leaf_project=True)

    def _compute_allowed_projects_with_status(
        self,
        clean_email: str,
        target_list: list[ProjectTarget],
    ) -> _AuthzResult:
        """Run the 3-stage Org -> Folder -> Project evaluation and track authoritativeness."""
        state = _EvaluationState()

        self._evaluate_org_scopes(clean_email, target_list, state)
        self._expand_nested_folders(state, target_list)

        # Orgs where Org CAI succeeded AND authorized >= 1 monitored target have no
        # indexing-lag fallback need; skip folder/project RPCs for those orgs.
        cai_settled_orgs = {
            t.org_id
            for t in target_list
            if t.org_id and t.org_id in state.cai_explored_orgs and state.grants.authorizes(t)
        }
        # If Org CAI returned only unmonitored project grants (so Org CRM was skipped
        # in Stage 1 and 0 monitored targets matched), check Org CRM directly now so
        # fresh or custom-role org bindings are not masked by unrelated projects.
        for org_id in sorted(state.orgs_needing_crm_fallback - cai_settled_orgs):
            org_crm_res = self._evaluate_scope(
                f"organizations/{org_id}",
                clean_email,
                crm_only=True,
            )
            state.record_scope_outcome(org_crm_res, is_leaf_project=False)

        remaining_after_org = [
            t
            for t in state.grants.unauthorized(target_list)
            if not (t.org_id and t.org_id in cai_settled_orgs)
        ]
        self._evaluate_folder_scopes(clean_email, remaining_after_org, state)

        remaining_after_folder = state.grants.unauthorized(remaining_after_org)
        self._evaluate_project_scopes(clean_email, remaining_after_folder, state)

        return state.to_result(target_list)

    def _background_refresh(
        self,
        cache_key: _AuthzCacheKey,
        clean_email: str,
        target_list: list[ProjectTarget],
        epoch: int,
    ) -> None:
        try:
            started_at = self._clock()
            authz_res = self._compute_allowed_projects_with_status(clean_email, target_list)
            if authz_res.authoritative:
                self._put_cache_if_newer(
                    self._cache,
                    cache_key,
                    authz_res.allowed_projects,
                    epoch=epoch,
                    started_at=started_at,
                )
        except Exception:  # noqa: BLE001
            _LOG.warning("background authz refresh failed for %s", clean_email, exc_info=True)
        finally:
            with self._lock:
                self._refreshing.discard((cache_key, epoch))

    def allowed_projects(
        self,
        email: str,
        targets: Iterable[ProjectTarget],
    ) -> frozenset[str]:
        """Return the subset of ``targets`` where ``email`` holds quota viewer access.

        Results are cached per ``(email, permission, targets)`` for ``cache_ttl``
        seconds with bounded stale-while-revalidate (SWR) background refresh up
        to ``cache_ttl + max_stale_ttl``. Once past ``max_stale_ttl``, requests
        revalidate synchronously so revoked grants cannot persist indefinitely.
        Transient API failures, partial scope errors, failed folder-ancestry
        expansion, or truncated project fallbacks fail closed and are not cached
        (preserving any valid SWR entry until hard expiry).
        """
        target_list: list[ProjectTarget] = list(dict.fromkeys(targets))
        if not target_list:
            return frozenset()

        clean_email = _strip_account_prefix(email)
        cache_key: _AuthzCacheKey = (clean_email, self.permission, frozenset(target_list))

        started_at = self._clock()
        stale_result: frozenset[str] | None = None
        should_refresh = False
        with self._lock:
            epoch = self._cache_epoch
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                if cached.expires_at > started_at:
                    return cached.value
                if started_at < cached.expires_at + self._max_stale_ttl:
                    # Bounded stale-while-revalidate: serve cached projects in 0ms while
                    # refreshing IAM bindings asynchronously in the background.
                    token = (cache_key, epoch)
                    if token not in self._refreshing:
                        self._refreshing.add(token)
                        should_refresh = True
                    stale_result = cached.value

        if stale_result is not None:
            if should_refresh:
                try:
                    self._refresh_executor.submit(
                        self._background_refresh,
                        cache_key,
                        clean_email,
                        target_list,
                        epoch,
                    )
                except Exception:
                    with self._lock:
                        self._refreshing.discard((cache_key, epoch))
                    raise
            return stale_result

        authz_res = self._compute_allowed_projects_with_status(clean_email, target_list)
        if authz_res.authoritative:
            self._put_cache_if_newer(
                self._cache,
                cache_key,
                authz_res.allowed_projects,
                epoch=epoch,
                started_at=started_at,
            )
        else:
            with self._lock:
                if self._cache_epoch == epoch:
                    # Evict only hard-expired entries so a slow failing request cannot
                    # delete a concurrently populated SWR-valid cache entry.
                    existing = self._cache.get(cache_key)
                    if (
                        existing is not None
                        and existing.expires_at + self._max_stale_ttl <= self._clock()
                    ):
                        self._cache.pop(cache_key, None)
        return authz_res.allowed_projects


_authorizer_lock = threading.Lock()
_authorizer: Authorizer | None = None
_alert_writer_authorizer: Authorizer | None = None


def authorizer() -> Authorizer:
    global _authorizer
    with _authorizer_lock:
        if _authorizer is None:
            _authorizer = Authorizer()
        return _authorizer


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def alert_writer_authorizer() -> Authorizer:
    """Return the fail-closed write authorizer checking ``monitoring.alertPolicies.create``.

    Uses ``max_stale_ttl=0`` so revoked alert-policy write grants never serve
    stale past ``QMS_WRITE_AUTHZ_CACHE_TTL`` (default 60s). Single-project write
    checks intentionally pass a 1-element hierarchy-enriched ``ProjectTarget``
    so per-project CRM fallback never trips ``MAX_CRM_FALLBACK_PROJECTS``
    truncation while bounded LRU eviction protects the 512 MiB container budget.
    """
    global _alert_writer_authorizer
    with _authorizer_lock:
        if _alert_writer_authorizer is None:
            write_ttl = _env_int("QMS_WRITE_AUTHZ_CACHE_TTL", DEFAULT_WRITE_AUTHZ_CACHE_TTL)
            _alert_writer_authorizer = Authorizer(
                permission=ALERT_CREATE_PERMISSION,
                predefined_roles=_PREDEFINED_ALERT_EDITOR_ROLES,
                cache_ttl=write_ttl,
                max_stale_ttl=0,
            )
        return _alert_writer_authorizer


def clear_authz_cache() -> None:
    with _authorizer_lock:
        viewer_inst = _authorizer
        writer_inst = _alert_writer_authorizer
    if viewer_inst is not None:
        viewer_inst.clear_cache()
    if writer_inst is not None:
        writer_inst.clear_cache()

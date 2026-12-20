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

"""Thin Cloud Monitoring v3 REST adapter for QMS alert policies and channels.

Pure domain/transport module with zero FastAPI/Starlette coupling. Uses
:func:`dashboard.gcp_http.build_authorized_session` (lazy initialization,
automatic OAuth2 token refresh, connection pooling) and epoch-guarded bounded
LRU TTL caching so warm 512 MiB Cloud Run workers stay responsive without
leaking memory, caching transient failures, or allowing pre-invalidation reads
to repopulate stale policies.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any

import requests
from google.auth.exceptions import GoogleAuthError

from collector.alerts import (
    QMS_LABEL_LIMIT_VALUE,
    QMS_LABEL_MANAGED_BY,
    QMS_LABEL_MANAGED_BY_VALUE,
    QMS_LABEL_QUOTA_KEY,
    QMS_LABEL_THRESHOLD_PCT,
    normalize_project_channel_name,
)
from collector.bqnames import validate_project

from .gcp_http import build_authorized_session

_LOG = logging.getLogger("qms.monitoring_alerts")

MONITORING_V3_BASE = "https://monitoring.googleapis.com/v3"
CONSOLE_POLICY_URL_PREFIX = "https://console.cloud.google.com/monitoring/alerting/policies/"
DEFAULT_CACHE_TTL = 60
DEFAULT_MAX_CACHE_ENTRIES = 256
DEFAULT_TIMEOUT_SECONDS = 10
_MAX_CHANNEL_PAGES = 10
_MAX_POLICY_PAGES = 25
_MAX_LOCK_ENTRIES = 512

# Strict non-secret allowlist for Notification Channel summary labels.
_SAFE_CHANNEL_LABEL_KEYS = ("email_address", "channel_name", "topic", "space")


class MonitoringError(Exception):
    """Base exception for Cloud Monitoring v3 adapter failures."""


class MonitoringPermissionError(MonitoringError):
    """Raised when Cloud Monitoring returns HTTP 403 Permission Denied."""


class MonitoringBadRequestError(MonitoringError):
    """Raised when Cloud Monitoring returns HTTP 400 Invalid Argument."""


class MonitoringApiError(MonitoringError):
    """Raised on network errors, auth failures, incomplete policy pagination, or 5xx responses."""


class DuplicateAlertPolicyError(MonitoringError):
    """Raised when a QMS-managed policy already exists for the target quota."""

    def __init__(self, existing: ExistingAlertPolicy) -> None:
        super().__init__(
            f"A QMS alert policy already exists for quota key {existing.qms_quota_key!r}"
        )
        self.existing = existing


@dataclass(frozen=True)
class NotificationChannel:
    """Safe, secret-redacted projection of a Cloud Monitoring NotificationChannel."""

    name: str
    display_name: str
    channel_type: str
    target_summary: str
    enabled: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "channel_type": self.channel_type,
            "target_summary": self.target_summary,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class ExistingAlertPolicy:
    """Projection of a QMS-managed Cloud Monitoring AlertPolicy."""

    name: str
    display_name: str
    enabled: bool
    qms_quota_key: str
    threshold_pct: int | None
    limit_value: int | None
    notification_channels: tuple[str, ...]
    console_url: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "enabled": self.enabled,
            "qms_quota_key": self.qms_quota_key,
            "threshold_pct": self.threshold_pct,
            "limit_value": self.limit_value,
            "notification_channels": list(self.notification_channels),
            "channel_count": len(self.notification_channels),
            "console_url": self.console_url,
        }


@dataclass(frozen=True)
class _CacheEntry:
    value: Any
    expires_at: float


@dataclass
class _RefLock:
    lock: threading.Lock
    refs: int = 0


def _safe_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(str(value).strip())
    except ValueError:
        return None


def _redact_webhook_url(raw_url: str) -> str:
    """Return strictly ``scheme://hostname`` for a webhook URL (never credentials/path/query)."""
    try:
        parsed = urllib.parse.urlsplit(raw_url.strip())
    except ValueError:
        return ""
    if parsed.scheme in ("https", "http") and parsed.hostname:
        return f"{parsed.scheme}://{parsed.hostname}"
    return ""


def mask_channel_summary(channel_type: str, labels: Any) -> str:
    """Extract a safe, secret-free human summary from NotificationChannel ``labels``."""
    if not isinstance(labels, dict):
        return ""
    for key in _SAFE_CHANNEL_LABEL_KEYS:
        val = labels.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    url_val = labels.get("url")
    if isinstance(url_val, str) and url_val.strip():
        return _redact_webhook_url(url_val)
    if channel_type == "pagerduty":
        return "PagerDuty service"
    return ""


def policy_console_url(project_id: str, policy_name: str) -> str:
    """Build a Cloud Console Alert Policy deep link from a policy resource name."""
    valid_project = validate_project(project_id)
    encoded_project = urllib.parse.quote(valid_project, safe="")
    parts = [p for p in str(policy_name or "").strip().split("/") if p]
    if len(parts) >= 4 and parts[-2] == "alertPolicies":
        policy_id = urllib.parse.quote(parts[-1], safe="")
        return f"{CONSOLE_POLICY_URL_PREFIX}{policy_id}?project={encoded_project}"
    return f"https://console.cloud.google.com/monitoring/alerting/policies?project={encoded_project}"


def index_policies_by_quota_key(
    policies: Iterable[ExistingAlertPolicy],
) -> dict[str, ExistingAlertPolicy]:
    """Index policies by ``qms_quota_key``, preferring enabled policies on key collision."""
    by_key: dict[str, ExistingAlertPolicy] = {}
    for policy in policies:
        existing = by_key.get(policy.qms_quota_key)
        if existing is None or (not existing.enabled and policy.enabled):
            by_key[policy.qms_quota_key] = policy
    return by_key


def _parse_policy(project_id: str, raw: dict[str, Any]) -> ExistingAlertPolicy | None:
    user_labels = raw.get("userLabels")
    if not isinstance(user_labels, dict):
        return None
    if user_labels.get(QMS_LABEL_MANAGED_BY) != QMS_LABEL_MANAGED_BY_VALUE:
        return None
    quota_key = str(user_labels.get(QMS_LABEL_QUOTA_KEY) or "").strip()
    if not quota_key:
        return None

    raw_channels = raw.get("notificationChannels")
    channels = (
        tuple(str(c) for c in raw_channels if isinstance(c, str) and c.strip())
        if isinstance(raw_channels, list)
        else ()
    )
    name = str(raw.get("name") or "").strip()
    return ExistingAlertPolicy(
        name=name,
        display_name=str(raw.get("displayName") or "").strip(),
        enabled=raw.get("enabled") is not False,
        qms_quota_key=quota_key,
        threshold_pct=_safe_int(user_labels.get(QMS_LABEL_THRESHOLD_PCT)),
        limit_value=_safe_int(user_labels.get(QMS_LABEL_LIMIT_VALUE)),
        notification_channels=channels,
        console_url=policy_console_url(project_id, name),
    )


def _extract_error_message(resp: requests.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                return str(err["message"])[:300]
    except ValueError:
        pass
    snippet = str(getattr(resp, "text", "") or "").strip()
    return snippet[:300] or f"HTTP {getattr(resp, 'status_code', 'unknown')}"


class MonitoringAlertsClient:
    """Thread-safe Cloud Monitoring v3 REST client with epoch-guarded bounded LRU caching."""

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        quota_project: str | None = None,
        cache_ttl: int = DEFAULT_CACHE_TTL,
        max_cache_entries: int = DEFAULT_MAX_CACHE_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session = session
        self._quota_project = (
            quota_project if quota_project is not None else os.environ.get("QMS_PROJECT", "")
        )
        self._cache_ttl = max(0, int(cache_ttl))
        self._max_cache_entries = max(1, int(max_cache_entries))
        self._clock = clock
        self._session_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()
        self._epochs: dict[str, int] = {"channels": 0, "policies": 0}
        self._create_locks_guard = threading.Lock()
        self._create_locks: OrderedDict[tuple[str, str], _RefLock] = OrderedDict()

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._cache.clear()
            for kind in self._epochs:
                self._epochs[kind] += 1

    def _invalidate_key(self, kind: str, project_id: str) -> None:
        key = (kind, project_id)
        with self._cache_lock:
            self._cache.pop(key, None)
            self._epochs[kind] = self._epochs.get(kind, 0) + 1

    def _invalidate_project_policies(self, project_id: str) -> None:
        self._invalidate_key("policies", project_id)

    def _snapshot_cache_version(self, kind: str) -> int:
        with self._cache_lock:
            return self._epochs.get(kind, 0)

    def _cache_get(self, kind: str, project_id: str) -> Any | None:
        now = self._clock()
        key = (kind, project_id)
        with self._cache_lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._cache.pop(key, None)
                return None
            self._cache.move_to_end(key)
            return entry.value

    def _cache_put(
        self,
        kind: str,
        project_id: str,
        value: Any,
        *,
        expected_version: int,
    ) -> None:
        if self._cache_ttl <= 0:
            return
        key = (kind, project_id)
        entry = _CacheEntry(value=value, expires_at=self._clock() + self._cache_ttl)
        with self._cache_lock:
            if self._epochs.get(kind, 0) != expected_version:
                return
            self._cache[key] = entry
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache_entries:
                self._cache.popitem(last=False)

    @contextlib.contextmanager
    def _quota_lock(self, project_id: str, quota_key: str) -> Iterator[None]:
        """Serialize check-then-create per ``(project_id, quota_key)`` with safe ref-counted LRU."""
        key = (project_id, quota_key)
        with self._create_locks_guard:
            entry = self._create_locks.get(key)
            if entry is None:
                entry = _RefLock(lock=threading.Lock(), refs=0)
                self._create_locks[key] = entry
            else:
                self._create_locks.move_to_end(key)
            entry.refs += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._create_locks_guard:
                entry.refs -= 1
                if len(self._create_locks) > _MAX_LOCK_ENTRIES:
                    evict_candidates = [
                        k for k, v in self._create_locks.items() if v.refs == 0 and k != key
                    ]
                    overflow = len(self._create_locks) - _MAX_LOCK_ENTRIES
                    for k in evict_candidates[:overflow]:
                        self._create_locks.pop(k, None)

    def _authed_session(self) -> requests.Session:
        with self._session_lock:
            if self._session is not None:
                return self._session
            self._session = build_authorized_session(
                quota_project=self._quota_project,
                pool_size=16,
            )
            return self._session

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        try:
            sess = self._authed_session()
            if method == "GET":
                resp = sess.get(url, params=params, timeout=timeout)
            elif method == "POST":
                resp = sess.post(url, json=json_body, timeout=timeout)
            else:
                raise ValueError(f"unsupported HTTP method: {method!r}")
        except (requests.RequestException, GoogleAuthError) as exc:
            raise MonitoringApiError(f"Cloud Monitoring request failed: {exc}") from exc

        status = getattr(resp, "status_code", None)
        if status == 403:
            raise MonitoringPermissionError(_extract_error_message(resp))
        if status == 400:
            raise MonitoringBadRequestError(_extract_error_message(resp))
        if not isinstance(status, int) or status < 200 or status >= 300:
            raise MonitoringApiError(
                f"Cloud Monitoring returned HTTP {status}: {_extract_error_message(resp)}"
            )

        try:
            payload = resp.json()
        except ValueError as exc:
            raise MonitoringApiError(f"Cloud Monitoring returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise MonitoringApiError(
                f"Cloud Monitoring returned non-object JSON ({type(payload).__name__})"
            )
        return payload

    def _paginate_items(
        self,
        url: str,
        *,
        items_key: str,
        label: str,
        max_pages: int,
        base_params: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        fail_on_incomplete: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch paginated list items, tracking whether pagination completed exhaustively."""
        items: list[dict[str, Any]] = []
        page_token = ""
        seen_tokens: set[str] = set()

        for _page in range(max_pages):
            params: dict[str, str] = {"pageSize": "100", **(base_params or {})}
            if page_token:
                params["pageToken"] = page_token
            payload = self._request_json("GET", url, params=params, timeout=timeout)
            raw_items = payload.get(items_key)
            if isinstance(raw_items, list):
                items.extend(item for item in raw_items if isinstance(item, dict))

            next_token = str(payload.get("nextPageToken") or "").strip()
            if not next_token:
                return items, True
            if next_token in seen_tokens:
                msg = f"{label} repeated nextPageToken; aborting pagination"
                if fail_on_incomplete:
                    raise MonitoringApiError(msg)
                _LOG.warning("%s", msg)
                return items, False
            seen_tokens.add(next_token)
            page_token = next_token

        msg = f"{label} exceeded max pages ({max_pages}) with nextPageToken still present"
        if fail_on_incomplete:
            raise MonitoringApiError(msg)
        _LOG.warning("%s", msg)
        return items, False

    def list_notification_channels(
        self,
        project_id: str,
        *,
        force_refresh: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[NotificationChannel]:
        """List enabled Notification Channels in ``project_id`` with secrets redacted."""
        valid_project = validate_project(project_id)
        if force_refresh:
            self._invalidate_key("channels", valid_project)
        else:
            cached = self._cache_get("channels", valid_project)
            if cached is not None:
                return list(cached)

        version = self._snapshot_cache_version("channels")
        url = f"{MONITORING_V3_BASE}/projects/{valid_project}/notificationChannels"
        raw_items, complete = self._paginate_items(
            url,
            items_key="notificationChannels",
            label=f"notificationChannels.list on {valid_project}",
            max_pages=_MAX_CHANNEL_PAGES,
            timeout=timeout,
            fail_on_incomplete=False,
        )

        channels: list[NotificationChannel] = []
        for item in raw_items:
            # Proto3 BoolValue defaults to enabled when omitted.
            if item.get("enabled") is False:
                continue
            raw_name = str(item.get("name") or "").strip()
            if not raw_name:
                continue
            name = normalize_project_channel_name(raw_name, project_id=valid_project)
            if not name:
                continue
            ch_type = str(item.get("type") or "unknown").strip()
            display = str(item.get("displayName") or "").strip() or ch_type
            summary = mask_channel_summary(ch_type, item.get("labels"))
            channels.append(
                NotificationChannel(
                    name=name,
                    display_name=display,
                    channel_type=ch_type,
                    target_summary=summary,
                    enabled=True,
                )
            )

        channels.sort(key=lambda c: (c.display_name.lower(), c.channel_type, c.name))
        if complete:
            self._cache_put(
                "channels", valid_project, tuple(channels), expected_version=version
            )
        return channels

    def get_cached_qms_alert_policies(
        self,
        project_id: str,
    ) -> list[ExistingAlertPolicy] | None:
        """Return a defensive shallow copy of unexpired cached QMS alert policies, or ``None`` on miss.

        Performs an in-memory cache lookup only (zero network RPCs) so concurrent
        batch fan-outs satisfy warm projects without consuming executor threads
        or queueing behind slow uncached Cloud Monitoring calls.

        Raises:
            ValueError: If ``project_id`` fails :func:`collector.bqnames.validate_project`.
        """
        valid_project = validate_project(project_id)
        cached = self._cache_get("policies", valid_project)
        if cached is None:
            return None
        return list(cached)

    def list_qms_alert_policies(
        self,
        project_id: str,
        *,
        force_refresh: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[ExistingAlertPolicy]:
        """List QMS-managed (``userLabels.managed_by="qms"``) alert policies in ``project_id``.

        Fails closed (raises :class:`MonitoringApiError` without caching) if
        pagination is truncated or repeats a page token so duplicate-policy
        checks never rely on partial results.
        """
        valid_project = validate_project(project_id)
        if force_refresh:
            self._invalidate_key("policies", valid_project)
        else:
            cached = self._cache_get("policies", valid_project)
            if cached is not None:
                return list(cached)

        version = self._snapshot_cache_version("policies")
        url = f"{MONITORING_V3_BASE}/projects/{valid_project}/alertPolicies"
        raw_items, _complete = self._paginate_items(
            url,
            items_key="alertPolicies",
            label=f"alertPolicies.list on {valid_project}",
            max_pages=_MAX_POLICY_PAGES,
            base_params={
                "filter": f'user_labels.{QMS_LABEL_MANAGED_BY}="{QMS_LABEL_MANAGED_BY_VALUE}"',
            },
            timeout=timeout,
            fail_on_incomplete=True,
        )

        policies = [
            parsed
            for item in raw_items
            if (parsed := _parse_policy(valid_project, item)) is not None
        ]
        self._cache_put("policies", valid_project, tuple(policies), expected_version=version)
        return policies

    def find_qms_policy_for_quota(
        self,
        project_id: str,
        quota_key: str,
        *,
        force_refresh: bool = False,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> ExistingAlertPolicy | None:
        """Find an existing QMS alert policy for ``quota_key``, preferring enabled policies."""
        policies = self.list_qms_alert_policies(
            project_id,
            force_refresh=force_refresh,
            timeout=timeout,
        )
        return index_policies_by_quota_key(policies).get(quota_key)

    def create_alert_policy(
        self,
        project_id: str,
        policy_payload: dict[str, Any],
        *,
        quota_key: str,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> ExistingAlertPolicy:
        """Create a QMS alert policy after a serialized duplicate-check on ``quota_key``."""
        valid_project = validate_project(project_id)
        with self._quota_lock(valid_project, quota_key):
            existing = self.find_qms_policy_for_quota(
                valid_project,
                quota_key,
                force_refresh=True,
                timeout=timeout,
            )
            if existing is not None:
                raise DuplicateAlertPolicyError(existing)

            url = f"{MONITORING_V3_BASE}/projects/{valid_project}/alertPolicies"
            try:
                created_raw = self._request_json(
                    "POST",
                    url,
                    json_body=policy_payload,
                    timeout=timeout,
                )
            except MonitoringApiError:
                # Ambiguous upstream failure (e.g. read timeout after GCP created
                # the policy) must drop the pre-create policy snapshot.
                self._invalidate_project_policies(valid_project)
                raise
            self._invalidate_project_policies(valid_project)
            parsed = _parse_policy(valid_project, created_raw)
            if parsed is not None:
                return parsed

            # Fallback if an upstream response omits echoed userLabels.
            fallback_merged = {
                **policy_payload,
                **created_raw,
                "userLabels": {
                    **(policy_payload.get("userLabels") or {}),
                    QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
                    QMS_LABEL_QUOTA_KEY: quota_key,
                },
            }
            fallback_parsed = _parse_policy(valid_project, fallback_merged)
            if fallback_parsed is None:
                raise MonitoringApiError(
                    "Cloud Monitoring returned an alert policy missing required metadata"
                )
            return fallback_parsed


_client_lock = threading.Lock()
_client: MonitoringAlertsClient | None = None


def monitoring_client() -> MonitoringAlertsClient:
    """Return the process-wide :class:`MonitoringAlertsClient` singleton."""
    global _client
    with _client_lock:
        if _client is None:
            _client = MonitoringAlertsClient()
        return _client


def clear_monitoring_cache() -> None:
    """Invalidate cached Notification Channels and QMS Alert Policies."""
    with _client_lock:
        inst = _client
    if inst is not None:
        inst.clear_cache()

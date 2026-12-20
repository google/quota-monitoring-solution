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

"""Service Limit (Quota) Recommender API source.

Queries ``google.resourcemanager.serviceLimit.Recommender``
(``recommender_subtype == "REVIEW_HIGH_QUOTA_UTILIZATION"``) via the
Recommender v1 REST API across active ``(project_id, location)`` pairs
discovered from Cloud Monitoring usage.

Why this matters:
* Surfaces native Active Assist quota utilization recommendations alongside
  QMS's 7d/30d empirical peak calculations.
* Extracts ``isAutoAdjustable`` and ``allowsQuotaIncreaseRequest`` from
  ``ServiceLimitOverview`` so operators can immediately see whether a quota is
  eligible for Quota Adjuster or whether Quota Increase Requests (QIRs) are
  blocked by service design.
* Uses ``x-goog-user-project: <billing_project>`` so ``recommender.googleapis.com``
  only needs to be enabled on the QMS host project.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass

import google.auth
import google.auth.transport.requests
import requests

from ..model import DailyRollup
from ..normalise import (
    CUSTOM_DIMENSION_LABELS,
    CUSTOM_DIMENSION_QUOTA_METRICS,
    format_custom_dimension_metric,
    format_custom_dimension_quota_id,
)
from .cloud_quotas import (
    DEFAULT_MAX_RPS,
    RETRYABLE_STATUS_CODES,
    build_pooled_session,
    parse_value,
)

_LOG = logging.getLogger(__name__)

_BASE = "https://recommender.googleapis.com/v1"
RECOMMENDER_ID = "google.resourcemanager.serviceLimit.Recommender"
_PAGE_SIZE = 200
DEFAULT_RECOMMENDER_MAX_RPS = float(
    os.environ.get("QMS_RECOMMENDER_MAX_RPS", str(DEFAULT_MAX_RPS))
)


class RecommenderError(RuntimeError):
    pass


class RecommenderTransientError(RecommenderError):
    """Raised when a retryable rate-limit (429) or 5xx error persists after backoff."""


@dataclass(frozen=True)
class QuotaRecommendation:
    """Normalized recommendation metadata for a single quota bucket."""

    project_id: str
    service: str
    quota_metric: str
    limit_name: str
    location: str
    has_active_recommendation: bool
    current_limit: int | None = None
    is_auto_adjustable: bool | None = None
    allows_quota_increase_request: bool | None = None
    recommendation_name: str = ""
    recommender_subtype: str = ""
    state: str = "ACTIVE"


class RecommenderSource:
    """Fetches ``google.resourcemanager.serviceLimit.Recommender`` recommendations.

    Thread-safe, cached per ``(project_id, location)``, and rate-limited with
    the same token-bucket and exponential backoff semantics as
    :class:`CloudQuotasSource`. Gracefully degrades to ``[]`` if the Recommender
    API is disabled or if the collector service account lacks
    ``roles/recommender.serviceLimitViewer``.
    """

    def __init__(
        self,
        *,
        billing_project: str,
        session: requests.Session | None = None,
        timeout: int = 60,
        max_rps: float | None = None,
        max_retries: int = 4,
    ) -> None:
        self.billing_project = billing_project
        self.timeout = timeout
        self.max_retries = max_retries
        resolved_rps = DEFAULT_RECOMMENDER_MAX_RPS if max_rps is None else max_rps
        self._min_interval = (1.0 / resolved_rps) if resolved_rps > 0 else 0.0
        self._next_allowed_at = 0.0
        self._session = session or build_pooled_session()
        self._credentials, _ = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self._cache: dict[tuple[str, str], list[QuotaRecommendation]] = {}
        self._lock = threading.Lock()

    def _token(self) -> str:
        with self._lock:
            if not self._credentials.valid:
                self._credentials.refresh(google.auth.transport.requests.Request())
            return self._credentials.token

    def _throttle(self) -> None:
        if self._min_interval <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            wait = self._next_allowed_at - now
            if wait > 0:
                self._next_allowed_at += self._min_interval
            else:
                wait = 0.0
                self._next_allowed_at = now + self._min_interval
        if wait > 0:
            time.sleep(wait)

    def _get(self, url: str, params: dict[str, str]) -> dict:
        delay = 0.5
        for attempt in range(self.max_retries + 1):
            self._throttle()
            response = self._session.get(
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {self._token()}",
                    "x-goog-user-project": self.billing_project,
                },
                timeout=self.timeout,
            )
            status = getattr(response, "status_code", 200)
            if isinstance(status, int) and status in RETRYABLE_STATUS_CODES:
                if attempt < self.max_retries:
                    _LOG.debug(
                        "Recommender HTTP %d on %s (attempt %d/%d); backing off %.1fs",
                        status,
                        url,
                        attempt + 1,
                        self.max_retries,
                        delay,
                    )
                    time.sleep(delay)
                    delay *= 2.0
                    continue
                raise RecommenderTransientError(
                    f"HTTP {status} from {url} after {self.max_retries} retries"
                )

            try:
                payload = response.json()
            except ValueError as exc:
                raise RecommenderError(f"HTTP {status} invalid JSON from {url}") from exc
            if not isinstance(payload, dict):
                raise RecommenderError(f"HTTP {status} unexpected payload from {url}")
            if "error" in payload:
                err = payload["error"]
                code = err.get("code") if isinstance(err, dict) else None
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                if code in RETRYABLE_STATUS_CODES or "RESOURCE_EXHAUSTED" in str(err):
                    if attempt < self.max_retries:
                        time.sleep(delay)
                        delay *= 2.0
                        continue
                    raise RecommenderTransientError(msg)
                raise RecommenderError(msg)
            if isinstance(status, int) and status >= 400:
                raise RecommenderError(f"HTTP {status} from {url}")
            return payload

        raise RecommenderTransientError(f"Exhausted retries for {url}")

    def list_recommendations(
        self, project_id: str, location: str = "global"
    ) -> list[QuotaRecommendation]:
        """Return serviceLimit recommendations for ``(project_id, location)``."""
        norm_loc = (location or "global").strip() or "global"
        cache_key = (project_id, norm_loc)
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                return cached

        url = (
            f"{_BASE}/projects/{project_id}/locations/{norm_loc}"
            f"/recommenders/{RECOMMENDER_ID}/recommendations"
        )
        items: list[QuotaRecommendation] = []
        page_token = ""
        transient_failure = False
        try:
            while True:
                params = {"pageSize": str(_PAGE_SIZE)}
                if page_token:
                    params["pageToken"] = page_token
                payload = self._get(url, params)
                for raw in payload.get("recommendations", []):
                    parsed = _parse_recommendation(
                        raw, project_id=project_id, fallback_location=norm_loc
                    )
                    if parsed is not None:
                        items.append(parsed)
                page_token = payload.get("nextPageToken", "")
                if not page_token:
                    break
        except RecommenderTransientError as exc:
            transient_failure = True
            _LOG.warning(
                "Transient Recommender failure for %s/%s: %s",
                project_id,
                norm_loc,
                exc,
            )
            items = []
        except (RecommenderError, requests.RequestException) as exc:
            # Missing IAM role, disabled API, or unsupported region/zone must
            # never abort quota collection.
            _LOG.warning(
                "ListRecommendations failed for %s/%s: %s",
                project_id,
                norm_loc,
                exc,
            )
            items = []

        if not transient_failure:
            with self._lock:
                self._cache[cache_key] = items
        return items


def _extract_dimensions(overview: dict) -> dict[str, str]:
    """Parse ``dimensionMap`` and ``dimensionKeys``/``dimensionValues`` from ``ServiceLimitOverview``."""
    dims: dict[str, str] = {}
    dim_map = overview.get("dimensionMap")
    if isinstance(dim_map, dict):
        for k, v in dim_map.items():
            clean_k = str(k or "").strip().lower()
            clean_v = str(v or "").strip()
            if clean_k and clean_v:
                dims[clean_k] = clean_v

    raw_keys = overview.get("dimensionKeys")
    raw_vals = overview.get("dimensionValues")
    if isinstance(raw_keys, str) and isinstance(raw_vals, str):
        keys = [k.strip().lower() for k in raw_keys.split(",")]
        vals = [v.strip() for v in raw_vals.split(",")]
        for k, v in zip(keys, vals, strict=False):
            if k and v:
                dims[k] = v
    elif isinstance(raw_keys, list) and isinstance(raw_vals, list):
        for k, v in zip(raw_keys, raw_vals, strict=False):
            clean_k = str(k or "").strip().lower()
            clean_v = str(v or "").strip()
            if clean_k and clean_v:
                dims[clean_k] = clean_v

    return dims


def _detect_overview_family(metric: str, dims: dict[str, str]) -> str | None:
    """Return the normalized uppercase hardware family if ``overview`` is a Gen 2 family quota."""
    family_dim = CUSTOM_DIMENSION_QUOTA_METRICS.get(metric)
    if family_dim and dims.get(family_dim):
        return dims[family_dim].strip().upper()
    for label in CUSTOM_DIMENSION_LABELS:
        if dims.get(label):
            return dims[label].strip().upper()
    return None


def _parse_recommendation(
    raw: dict,
    *,
    project_id: str,
    fallback_location: str = "global",
) -> QuotaRecommendation | None:
    """Parse a raw ``Recommendation`` JSON dict into :class:`QuotaRecommendation`."""
    content = raw.get("content")
    if not isinstance(content, dict):
        return None
    overview = content.get("overview")
    if not isinstance(overview, dict):
        return None

    base_metric = str(overview.get("metric") or "").strip()
    if not base_metric:
        return None

    service = str(overview.get("serviceName") or overview.get("service") or "").strip()
    if not service and "/" in base_metric:
        service = base_metric.split("/", 1)[0]

    base_limit_name = str(overview.get("quotaName") or overview.get("quotaId") or "").strip()

    dims = _extract_dimensions(overview)
    location = (
        dims.get("region")
        or dims.get("zone")
        or dims.get("location")
        or (fallback_location or "").strip()
        or "global"
    )

    family = _detect_overview_family(base_metric, dims)
    if family:
        quota_metric = format_custom_dimension_metric(base_metric, family)
        limit_name = format_custom_dimension_quota_id(base_limit_name, family)
    else:
        quota_metric = base_metric
        limit_name = base_limit_name

    state_info = raw.get("stateInfo")
    state = (
        str(state_info.get("state") or "ACTIVE").strip().upper()
        if isinstance(state_info, dict)
        else "ACTIVE"
    )
    has_active = state == "ACTIVE"

    current_limit = parse_value(overview.get("currentLimit"))

    raw_auto = overview.get("isAutoAdjustable")
    is_auto_adjustable = raw_auto if isinstance(raw_auto, bool) else None

    raw_qir = overview.get("allowsQuotaIncreaseRequest")
    allows_qir = raw_qir if isinstance(raw_qir, bool) else None

    return QuotaRecommendation(
        project_id=project_id,
        service=service,
        quota_metric=quota_metric,
        limit_name=limit_name,
        location=location,
        has_active_recommendation=has_active,
        current_limit=current_limit,
        is_auto_adjustable=is_auto_adjustable,
        allows_quota_increase_request=allows_qir,
        recommendation_name=str(raw.get("name") or ""),
        recommender_subtype=str(raw.get("recommenderSubtype") or ""),
        state=state,
    )


def _merge_rec(
    existing: QuotaRecommendation | None, incoming: QuotaRecommendation
) -> QuotaRecommendation:
    if existing is None:
        return incoming
    has_active = existing.has_active_recommendation or incoming.has_active_recommendation
    # Prefer attributes from the ACTIVE recommendation when merging.
    primary, secondary = (
        (incoming, existing)
        if incoming.has_active_recommendation and not existing.has_active_recommendation
        else (existing, incoming)
    )
    return QuotaRecommendation(
        project_id=primary.project_id,
        service=primary.service or secondary.service,
        quota_metric=primary.quota_metric,
        limit_name=primary.limit_name or secondary.limit_name,
        location=primary.location,
        has_active_recommendation=has_active,
        current_limit=(
            primary.current_limit
            if primary.current_limit is not None
            else secondary.current_limit
        ),
        is_auto_adjustable=(
            primary.is_auto_adjustable
            if primary.is_auto_adjustable is not None
            else secondary.is_auto_adjustable
        ),
        allows_quota_increase_request=(
            primary.allows_quota_increase_request
            if primary.allows_quota_increase_request is not None
            else secondary.allows_quota_increase_request
        ),
        recommendation_name=primary.recommendation_name or secondary.recommendation_name,
        recommender_subtype=primary.recommender_subtype or secondary.recommender_subtype,
        state="ACTIVE" if has_active else primary.state,
    )


def enrich_rollups_with_recommendations(
    rows: list[DailyRollup],
    recommendations: Iterable[QuotaRecommendation],
) -> int:
    """Join ``QuotaRecommendation`` metadata onto ``DailyRollup`` rows in place.

    Unmatched rows retain ``has_active_recommendation = False``,
    ``is_auto_adjustable = None``, and ``allows_quota_increase_request = None``
    so the UI can distinguish an explicit ``False`` from ``UNKNOWN``.

    Returns the number of ``DailyRollup`` rows matched.
    """
    by_exact: dict[tuple[str, str, str, str], QuotaRecommendation] = {}
    by_unscoped: dict[tuple[str, str, str], QuotaRecommendation] = {}
    by_metric_loc: dict[tuple[str, str, str], QuotaRecommendation] = {}
    metric_loc_limits: dict[tuple[str, str, str], set[str]] = {}

    for rec in recommendations:
        fallback_key = (rec.project_id, rec.quota_metric, rec.location)
        if rec.limit_name:
            exact_key = (
                rec.project_id,
                rec.quota_metric,
                rec.limit_name,
                rec.location,
            )
            by_exact[exact_key] = _merge_rec(by_exact.get(exact_key), rec)
            metric_loc_limits.setdefault(fallback_key, set()).add(rec.limit_name)
            by_metric_loc[fallback_key] = _merge_rec(by_metric_loc.get(fallback_key), rec)
        else:
            by_unscoped[fallback_key] = _merge_rec(by_unscoped.get(fallback_key), rec)

    matched = 0
    for row in rows:
        fallback_key = (row.key.project_id, row.key.quota_metric, row.key.location)
        rec = (
            by_exact.get(
                (
                    row.key.project_id,
                    row.key.quota_metric,
                    row.key.limit_name,
                    row.key.location,
                )
            )
            if row.key.limit_name
            else None
        )
        if rec is None:
            rec = by_unscoped.get(fallback_key)
        if (
            rec is None
            and not row.key.limit_name
            and len(metric_loc_limits.get(fallback_key, ())) == 1
        ):
            rec = by_metric_loc.get(fallback_key)

        if rec is not None:
            row.has_active_recommendation = rec.has_active_recommendation
            row.is_auto_adjustable = rec.is_auto_adjustable
            row.allows_quota_increase_request = rec.allows_quota_increase_request
            matched += 1

    return matched

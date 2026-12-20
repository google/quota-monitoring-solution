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

"""Lightweight threshold alerting and Cloud Monitoring alert policy builders.

Designed to require **zero additional GCP project configuration** by default:

1. **Structured stdout log event**: After each collection run, emits a single
   JSON log line (``event="QMS_QUOTA_THRESHOLD_SUMMARY"``) listing any
   comparable quotas whose peak utilization reached or exceeded the threshold
   (default 80%). Cloud Run automatically ingests stdout JSON into Cloud
   Logging with zero extra IAM roles or Terraform resources.
2. **Optional webhook digest**: If ``QMS_ALERT_WEBHOOK_URL`` (or
   ``--alert-webhook-url``) is provided (e.g. a Slack or Google Chat incoming
   webhook), posts a single consolidated summary card when one or more quotas
   cross the threshold.
3. **Canonical PromQL & AlertPolicy builder**: Single source of truth for
   Google Cloud Monitoring PromQL expressions, Cloud Monitoring v3
   ``AlertPolicy`` JSON payloads, ``userLabels`` deduplication keys,
   notification-channel validation, and GA ``gcloud monitoring policies create``
   commands shared across the collector and dashboard.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import urllib.parse
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

import requests

from .bqnames import validate_project
from .model import DailyRollup, QuotaClass
from .normalise import split_custom_dimension_metric

_LOG = logging.getLogger("qms.alerts")

DEFAULT_THRESHOLD = 0.80
UNLIMITED_LIMIT_THRESHOLD = 1e18
ALLOWED_ALERT_THRESHOLDS: tuple[float, ...] = (0.50, 0.70, 0.80, 0.90, 0.95)
MAX_NOTIFICATION_CHANNELS = 25

ALERT_POLICY_DURATION = "300s"
ALERT_POLICY_EVALUATION_INTERVAL = "60s"
ALERT_POLICY_AUTO_CLOSE = "86400s"

QMS_LABEL_MANAGED_BY = "managed_by"
QMS_LABEL_MANAGED_BY_VALUE = "qms"
QMS_LABEL_QUOTA_KEY = "qms_quota_key"
QMS_LABEL_THRESHOLD_PCT = "qms_threshold_pct"
QMS_LABEL_LIMIT_VALUE = "qms_limit_value"

_CHANNEL_RE = re.compile(r"^projects/([^/]+)/notificationChannels/([A-Za-z0-9_-]{1,128})$")
_MAX_DISPLAY_NAME_LEN = 200


@dataclass(frozen=True)
class ThresholdBreach:
    """A single quota bucket whose utilization reached or crossed the alert threshold."""

    project_id: str
    service: str
    quota_metric: str
    limit_name: str
    location: str
    quota_class: str
    usage_date_utc: str
    daily_peak_usage: float
    limit_value: int
    peak_ratio: float


def normalize_quota_identity(
    *,
    project_id: str | None,
    service: str | None,
    quota_metric: str | None,
    limit_name: str | None = "",
    location: str | None = "global",
) -> tuple[str, str, str, str, str]:
    """Return canonical ``(project_id, service, quota_metric, limit_name, location)``."""
    return (
        str(project_id or "").strip(),
        str(service or "").strip(),
        str(quota_metric or "").strip(),
        str(limit_name or "").strip(),
        str(location or "").strip() or "global",
    )


def quota_alert_key(
    *,
    project_id: str | None,
    service: str | None,
    quota_metric: str | None,
    limit_name: str | None = "",
    location: str | None = "global",
) -> str:
    """Deterministic 16-char lowercase hex key safe for GCP ``userLabels`` values."""
    parts = list(
        normalize_quota_identity(
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            limit_name=limit_name,
            location=location,
        )
    )
    canonical = json.dumps(parts, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def finite_limit_int(limit_value: Any, *, is_unlimited: bool = False) -> int | None:
    """Return the rounded positive integer limit, or ``None`` if unlimited or invalid."""
    if bool(is_unlimited) or limit_value is None or isinstance(limit_value, bool):
        return None
    try:
        numeric = float(limit_value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric) or numeric <= 0 or numeric >= UNLIMITED_LIMIT_THRESHOLD:
        return None
    limit_int = round(numeric)
    return limit_int if limit_int > 0 else None


def is_unlimited_limit(limit_value: Any, *, is_unlimited: bool = False) -> bool:
    """Return True when a quota has no finite positive integer upper bound."""
    return finite_limit_int(limit_value, is_unlimited=is_unlimited) is None


def normalize_alert_threshold(threshold: Any) -> float:
    """Validate ``threshold`` against :data:`ALLOWED_ALERT_THRESHOLDS`."""
    if isinstance(threshold, bool):
        raise TypeError(f"threshold must be numeric, got {threshold!r}")
    try:
        numeric = float(threshold)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid threshold: {threshold!r}") from exc
    if not math.isfinite(numeric):
        raise ValueError(f"threshold must be finite, got {threshold!r}")
    for allowed in ALLOWED_ALERT_THRESHOLDS:
        if abs(numeric - allowed) < 1e-9:
            return allowed
    allowed_str = ", ".join(f"{round(t * 100)}%" for t in ALLOWED_ALERT_THRESHOLDS)
    raise ValueError(
        f"threshold {threshold!r} is not one of the allowed presets ({allowed_str})"
    )


def normalize_project_channel_name(raw_name: str, *, project_id: str) -> str | None:
    """Normalize a Monitoring API channel resource name returned for ``project_id``.

    Cloud Monitoring may return numeric ``projects/{project_number}/notificationChannels/{id}``
    names when listing ``projects/{project_id}/notificationChannels``. Normalizes both
    ``project_id`` and numeric project-number prefixes to the canonical project-ID form so
    round-trips succeed even when ``project_number`` is absent from local metadata.
    Returns ``None`` for malformed or non-matching named-project resource names.
    """
    valid_project = validate_project(project_id)
    candidate = str(raw_name or "").strip()
    match = _CHANNEL_RE.fullmatch(candidate)
    if match is None:
        return None
    ch_scope, ch_id = match.group(1), match.group(2)
    if ch_scope == valid_project or ch_scope.isdigit():
        return f"projects/{valid_project}/notificationChannels/{ch_id}"
    return None


def validate_notification_channels(
    channels: Sequence[str] | None,
    *,
    project_id: str,
    project_number: str = "",
) -> list[str]:
    """Validate and normalize Notification Channel resource names for ``project_id``.

    Accepts canonical ``projects/{project_id}/notificationChannels/{id}`` names
    and, when ``project_number`` is supplied, normalizes numeric
    ``projects/{project_number}/notificationChannels/{id}`` names to the
    project-ID form. Rejects cross-project channels, malformed strings, and
    lists exceeding :data:`MAX_NOTIFICATION_CHANNELS`.
    """
    valid_project = validate_project(project_id)
    allowed_scopes = {valid_project}
    clean_number = str(project_number or "").strip()
    if clean_number and clean_number.isdigit():
        allowed_scopes.add(clean_number)

    if not channels:
        return []

    seen: set[str] = set()
    normalized: list[str] = []
    for raw in channels:
        if not isinstance(raw, str):
            raise TypeError(f"notification channel must be a string, got {type(raw).__name__}")
        candidate = raw.strip()
        match = _CHANNEL_RE.fullmatch(candidate)
        if match is None:
            raise ValueError(f"invalid notification channel resource name: {raw!r}")
        ch_scope, ch_id = match.group(1), match.group(2)
        if ch_scope not in allowed_scopes:
            raise ValueError(
                f"notification channel {raw!r} does not belong to project {valid_project!r}"
            )
        canonical = f"projects/{valid_project}/notificationChannels/{ch_id}"
        if canonical not in seen:
            seen.add(canonical)
            normalized.append(canonical)
            if len(normalized) > MAX_NOTIFICATION_CHANNELS:
                raise ValueError(
                    f"at most {MAX_NOTIFICATION_CHANNELS} notification channels may be attached"
                )
    return normalized


def _escape_promql_label(value: str) -> str:
    """Escape a value for safe interpolation inside a double-quoted PromQL label matcher."""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


def _coerce_rate_interval_seconds(interval_seconds: Any) -> int:
    """Normalize a rate quota enforcement interval into a positive integer number of seconds."""
    if interval_seconds is None or isinstance(interval_seconds, bool):
        return 60
    try:
        numeric = float(interval_seconds)
    except (TypeError, ValueError):
        return 60
    if not math.isfinite(numeric):
        return 60
    coerced = round(numeric)
    return coerced if coerced > 0 else 60


def evaluate_breaches(
    rows: list[DailyRollup],
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> list[ThresholdBreach]:
    """Return the latest comparable row per quota that meets or exceeds ``threshold``."""
    latest: dict[tuple, DailyRollup] = {}
    for row in rows:
        if not row.comparable or row.peak_ratio is None or row.limit_value is None:
            continue
        key = row.key.as_tuple()
        if key not in latest or row.usage_date_utc > latest[key].usage_date_utc:
            latest[key] = row

    breaches: list[ThresholdBreach] = []
    for row in latest.values():
        if row.peak_ratio is not None and row.peak_ratio >= threshold and row.limit_value:
            breaches.append(
                ThresholdBreach(
                    project_id=row.key.project_id,
                    service=row.key.service,
                    quota_metric=row.key.quota_metric,
                    limit_name=row.key.limit_name,
                    location=row.key.location,
                    quota_class=row.quota_class.value,
                    usage_date_utc=row.usage_date_utc.isoformat(),
                    daily_peak_usage=float(row.daily_peak_usage),
                    limit_value=int(row.limit_value),
                    peak_ratio=round(float(row.peak_ratio), 4),
                )
            )
    breaches.sort(key=lambda b: (-b.peak_ratio, b.project_id, b.quota_metric))
    return breaches


def emit_alert_summary(
    breaches: list[ThresholdBreach],
    *,
    threshold: float = DEFAULT_THRESHOLD,
    webhook_url: str = "",
    dashboard_url: str = "",
) -> dict:
    """Log a structured JSON summary and optionally post to a Slack/Chat webhook."""
    payload = {
        "severity": "WARNING" if breaches else "INFO",
        "event": "QMS_QUOTA_THRESHOLD_SUMMARY",
        "threshold": threshold,
        "breach_count": len(breaches),
        "breaches": [asdict(b) for b in breaches[:50]],
    }
    # Single-line JSON on stdout is parsed automatically as jsonPayload by Cloud Run.
    print(json.dumps(payload, sort_keys=True))

    if breaches and webhook_url:
        _post_webhook_digest(
            breaches,
            threshold=threshold,
            webhook_url=webhook_url,
            dashboard_url=dashboard_url,
        )
    return payload


def _post_webhook_digest(
    breaches: list[ThresholdBreach],
    *,
    threshold: float,
    webhook_url: str,
    dashboard_url: str = "",
) -> bool:
    """Send a concise Markdown digest compatible with both Google Chat and Slack."""
    parsed = urllib.parse.urlparse(webhook_url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        _LOG.warning("skipping invalid alert webhook URL scheme: %s", parsed.scheme)
        return False

    pct_label = f"{threshold * 100:.0f}%"
    lines = [
        f"*QMS Quota Alert*: *{len(breaches)}* quota(s) reached >= {pct_label} utilization:"
    ]
    for b in breaches[:15]:
        short_metric = (
            b.quota_metric.split("/", 1)[1] if "/" in b.quota_metric else b.quota_metric
        )
        lines.append(
            f"• `{b.project_id}` | `{short_metric}` (`{b.location}`): "
            f"*{b.peak_ratio * 100:.1f}%* ({b.daily_peak_usage:g} / {b.limit_value:,})"
        )
    if len(breaches) > 15:
        lines.append(f"_…and {len(breaches) - 15} more._")
    if dashboard_url:
        lines.append(f"View details: {dashboard_url}")

    body = {"text": "\n".join(lines)}
    try:
        resp = requests.post(webhook_url, json=body, timeout=10)
        resp.raise_for_status()
        return True
    except requests.RequestException as exc:
        _LOG.warning("webhook notification delivery failed: %s", exc)
        return False


def build_console_promql(
    *,
    project_id: str,
    quota_metric: str,
    location: str,
    quota_class: str,
    interval_seconds: float | None,
    limit_value: float | None,
    threshold: float = DEFAULT_THRESHOLD,
    include_comment: bool = True,
) -> str:
    """Build a PromQL alert query for Google Cloud Monitoring."""
    loc = _escape_promql_label(str(location or "").strip() or "global")
    proj = _escape_promql_label(str(project_id or "").strip())
    qclass = (quota_class or "RATE").upper()
    parsed_custom = split_custom_dimension_metric(quota_metric)
    if parsed_custom is not None:
        base_metric, dim_label, family = parsed_custom
        suffix = base_metric.split("/", 1)[1]
        metric_name = _escape_promql_label(f"compute.googleapis.com/quota/{suffix}/usage")
        fam_escaped = _escape_promql_label(family)
        expr = (
            f"max by (project_id, {dim_label}, location) ("
            f'{{"{metric_name}", monitored_resource="compute.googleapis.com/Location", '
            f'project_id="{proj}", {dim_label}="{fam_escaped}", location="{loc}"}})'
        )
    elif qclass == QuotaClass.ALLOCATION.value:
        metric_name = "serviceruntime.googleapis.com/quota/allocation/usage"
        qm_escaped = _escape_promql_label(str(quota_metric or "").strip())
        expr = (
            f"max by (project_id, quota_metric, location) ("
            f'{{"{metric_name}", monitored_resource="consumer_quota", '
            f'project_id="{proj}", quota_metric="{qm_escaped}", location="{loc}"}})'
        )
    else:
        metric_name = "serviceruntime.googleapis.com/quota/rate/net_usage"
        qm_escaped = _escape_promql_label(str(quota_metric or "").strip())
        eff_interval = _coerce_rate_interval_seconds(interval_seconds)
        if eff_interval >= 86400:
            window = (
                f"{eff_interval // 86400}d" if eff_interval % 86400 == 0 else f"{eff_interval}s"
            )
        elif eff_interval <= 60:
            window = "1m"
        else:
            window = f"{eff_interval}s"
        expr = (
            f"sum by (project_id, quota_metric, location) ("
            f'increase({{"{metric_name}", monitored_resource="consumer_quota", '
            f'project_id="{proj}", quota_metric="{qm_escaped}", location="{loc}"}}[{window}]))'
        )
        if eff_interval < 60:
            scale_div = round(60 / eff_interval, 4)
            div_str = str(int(scale_div)) if scale_div.is_integer() else str(scale_div)
            expr = f"({expr} / {div_str})"

    limit_int = finite_limit_int(limit_value)
    if limit_int is not None:
        base = f"({expr} / {limit_int}) >= {threshold:.2f}"
        if include_comment:
            cutoff = round(limit_int * threshold, 2)
            return f"{base}  # >= {cutoff:g} of {limit_int:,}"
        return base
    return expr


def _safe_dashboard_url(dashboard_url: str) -> str:
    """Return a sanitized http(s) dashboard URL or empty string if invalid."""
    raw = str(dashboard_url or "").strip()
    if not raw:
        return ""
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme in ("https", "http") and parsed.netloc:
        return raw.replace("\r", "").replace("\n", "")
    return ""


def _truncate_display_name(name: str, max_len: int = _MAX_DISPLAY_NAME_LEN) -> str:
    if len(name) <= max_len:
        return name
    return name[: max_len - 1].rstrip() + "…"


def _build_policy_documentation(
    *,
    project_id: str,
    service: str,
    quota_metric: str,
    limit_name: str,
    location: str,
    pct_int: int,
    limit_int: int,
    created_by: str = "",
    dashboard_url: str = "",
) -> str:
    """Render Markdown documentation for a QMS-managed Cloud Monitoring alert policy."""
    encoded_proj = urllib.parse.quote(project_id, safe="")
    quotas_url = f"https://console.cloud.google.com/iam-admin/quotas?project={encoded_proj}"
    recommender_url = (
        "https://console.cloud.google.com/home/recommendations/list/"
        f"QUOTAS_SERVICE_LIMIT?project={encoded_proj}"
    )
    doc_lines = [
        (
            f"Quota utilization for **`{quota_metric}`** in project **`{project_id}`** "
            f"(`{location}`) reached or exceeded **{pct_int}%** of the snapshot limit."
        ),
        "",
        f"- **Project**: `{project_id}`",
        f"- **Service**: `{service or 'unknown'}`",
        f"- **Quota Metric**: `{quota_metric}`",
    ]
    if limit_name:
        doc_lines.append(f"- **Limit Name**: `{limit_name}`")
    doc_lines.extend(
        [
            f"- **Location**: `{location}`",
            f"- **Threshold**: `{pct_int}%`",
            f"- **Snapshot Limit**: `{limit_int:,}`",
        ]
    )
    clean_creator = str(created_by or "").replace("\r", "").replace("\n", "").strip()
    if clean_creator:
        doc_lines.append(f"- **Created via QMS by**: `{clean_creator}`")
    doc_lines.extend(
        [
            "",
            f"- [Manage Quotas in Cloud Console]({quotas_url})",
            f"- [Active Assist Quota Recommender]({recommender_url})",
        ]
    )
    safe_dash = _safe_dashboard_url(dashboard_url)
    if safe_dash:
        doc_lines.append(f"- [Open QMS Dashboard]({safe_dash})")
    doc_lines.extend(
        [
            "",
            (
                f"_Note: PromQL evaluates usage against a snapshot limit of `{limit_int:,}`. "
                "If you increase this quota, update the policy denominator in Cloud Console._"
            ),
        ]
    )
    return "\n".join(doc_lines)


def build_alert_policy_payload(
    *,
    project_id: str,
    service: str,
    quota_metric: str,
    limit_name: str = "",
    location: str = "global",
    quota_class: str = "RATE",
    interval_seconds: float | None = None,
    limit_value: float | None = None,
    is_unlimited: bool = False,
    threshold: float = DEFAULT_THRESHOLD,
    notification_channels: Sequence[str] | None = None,
    project_number: str = "",
    created_by: str = "",
    dashboard_url: str = "",
) -> dict[str, Any]:
    """Build a Cloud Monitoring v3 ``AlertPolicy`` JSON payload for one finite quota."""
    norm_proj, norm_svc, norm_metric, norm_limit, norm_loc = normalize_quota_identity(
        project_id=project_id,
        service=service,
        quota_metric=quota_metric,
        limit_name=limit_name,
        location=location,
    )
    validate_project(norm_proj)
    if not norm_metric:
        raise ValueError("quota_metric is required")

    canonical_threshold = normalize_alert_threshold(threshold)
    limit_int = finite_limit_int(limit_value, is_unlimited=is_unlimited)
    if limit_int is None:
        raise ValueError(
            "Cannot create a percentage-utilization alert for an unlimited or non-positive quota."
        )

    pct_int = round(canonical_threshold * 100)
    channels = validate_notification_channels(
        notification_channels,
        project_id=norm_proj,
        project_number=project_number,
    )
    qkey = quota_alert_key(
        project_id=norm_proj,
        service=norm_svc,
        quota_metric=norm_metric,
        limit_name=norm_limit,
        location=norm_loc,
    )
    short_metric = norm_metric.split("/", 1)[1] if "/" in norm_metric else norm_metric
    limit_part = f" [{norm_limit}]" if norm_limit else ""
    display_name = _truncate_display_name(
        f"[QMS] {norm_proj} {short_metric}{limit_part} ({norm_loc}) >= {pct_int}%"
    )
    condition_display = _truncate_display_name(
        f"{short_metric}{limit_part} ({norm_loc}) utilization >= {pct_int}%"
    )
    promql = build_console_promql(
        project_id=norm_proj,
        quota_metric=norm_metric,
        location=norm_loc,
        quota_class=quota_class,
        interval_seconds=interval_seconds,
        limit_value=limit_int,
        threshold=canonical_threshold,
        include_comment=False,
    )
    doc_markdown = _build_policy_documentation(
        project_id=norm_proj,
        service=norm_svc,
        quota_metric=norm_metric,
        limit_name=norm_limit,
        location=norm_loc,
        pct_int=pct_int,
        limit_int=limit_int,
        created_by=created_by,
        dashboard_url=dashboard_url,
    )

    payload: dict[str, Any] = {
        "displayName": display_name,
        "combiner": "OR",
        "enabled": True,
        "conditions": [
            {
                "displayName": condition_display,
                "conditionPrometheusQueryLanguage": {
                    "query": promql,
                    "duration": ALERT_POLICY_DURATION,
                    "evaluationInterval": ALERT_POLICY_EVALUATION_INTERVAL,
                },
            }
        ],
        "alertStrategy": {
            "autoClose": ALERT_POLICY_AUTO_CLOSE,
        },
        "userLabels": {
            QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
            QMS_LABEL_QUOTA_KEY: qkey,
            QMS_LABEL_THRESHOLD_PCT: str(pct_int),
            QMS_LABEL_LIMIT_VALUE: str(limit_int),
        },
        "documentation": {
            "mimeType": "text/markdown",
            "content": doc_markdown,
        },
    }
    if channels:
        payload["notificationChannels"] = channels
    return payload


def gcloud_alert_command_prefix(project_id: str) -> str:
    """Return the canonical GA ``gcloud monitoring policies create`` command prefix."""
    valid_project = validate_project(project_id)
    return f'gcloud monitoring policies create --project="{valid_project}" --policy-from-file=-'


def build_gcloud_alert_command(project_id: str, policy_payload: dict[str, Any]) -> str:
    """Render a GA ``gcloud monitoring policies create`` command for ``policy_payload``."""
    policy_json = json.dumps(policy_payload, indent=2)
    return f"{gcloud_alert_command_prefix(project_id)} <<'EOF'\n{policy_json}\nEOF"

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

"""Unit tests for lightweight zero-GCP-config quota alerting (Decision 4)."""

from __future__ import annotations

import datetime as dt
from typing import Any
from unittest.mock import MagicMock

import pytest
from starlette.requests import Request

import dashboard.app as app_mod
from collector.alerts import (
    ALLOWED_ALERT_THRESHOLDS,
    QMS_LABEL_LIMIT_VALUE,
    QMS_LABEL_MANAGED_BY,
    QMS_LABEL_MANAGED_BY_VALUE,
    QMS_LABEL_QUOTA_KEY,
    QMS_LABEL_THRESHOLD_PCT,
    UNLIMITED_LIMIT_THRESHOLD,
    build_alert_policy_payload,
    build_console_promql,
    build_gcloud_alert_command,
    emit_alert_summary,
    evaluate_breaches,
    finite_limit_int,
    gcloud_alert_command_prefix,
    is_unlimited_limit,
    normalize_alert_threshold,
    normalize_project_channel_name,
    normalize_quota_identity,
    quota_alert_key,
    validate_notification_channels,
)
from collector.model import (
    DailyRollup,
    DataQualityFlag,
    IntervalSource,
    LimitScope,
    QuotaClass,
    QuotaKey,
)
from dashboard.authz import CallerIdentity, ProjectTarget


def _fake_request(path: str = "/") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "query_string": b"",
    }
    return Request(scope)


def _rollup(
    *,
    project_id: str = "example-host-project",
    service: str = "compute.googleapis.com",
    quota_metric: str = "compute.googleapis.com/cpus",
    limit_name: str = "CPUs-per-project-region",
    location: str = "asia-south1",
    quota_class: QuotaClass = QuotaClass.ALLOCATION,
    usage_date: dt.date = dt.date(2026, 10, 3),
    peak_usage: float = 85.0,
    limit_value: int | None = 100,
    is_unlimited: bool = False,
    flags: tuple[DataQualityFlag, ...] = (),
) -> DailyRollup:
    return DailyRollup(
        key=QuotaKey(
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            limit_name=limit_name,
            location=location,
        ),
        usage_date_utc=usage_date,
        usage_date_local=usage_date,
        window_boundary="UTC",
        quota_class=quota_class,
        scope=LimitScope.PROJECT,
        interval_seconds=None if quota_class == QuotaClass.ALLOCATION else 60,
        interval_source=IntervalSource.CLOUD_QUOTAS,
        current_usage=peak_usage,
        daily_peak_usage=peak_usage,
        limit_value=limit_value,
        is_unlimited=is_unlimited,
        is_precise=True,
        flags=flags,
    )


def test_evaluate_breaches_filters_latest_comparable_at_or_above_threshold() -> None:
    rows = [
        # Older day had 95% but latest day dropped to 50% -> should NOT breach
        _rollup(
            quota_metric="compute.googleapis.com/cpus",
            usage_date=dt.date(2026, 10, 1),
            peak_usage=95.0,
            limit_value=100,
        ),
        _rollup(
            quota_metric="compute.googleapis.com/cpus",
            usage_date=dt.date(2026, 10, 3),
            peak_usage=50.0,
            limit_value=100,
        ),
        # Latest day at 82% -> SHOULD breach 80% threshold
        _rollup(
            quota_metric="aiplatform.googleapis.com/online_prediction_requests",
            service="aiplatform.googleapis.com",
            quota_class=QuotaClass.RATE,
            usage_date=dt.date(2026, 10, 3),
            peak_usage=82.0,
            limit_value=100,
        ),
        # Non-comparable (per-user limit) -> should NOT breach even if usage > limit
        _rollup(
            quota_metric="dns.googleapis.com/default",
            usage_date=dt.date(2026, 10, 3),
            peak_usage=95.0,
            limit_value=100,
            flags=(DataQualityFlag.LIMIT_SCOPE_NOT_COMPARABLE,),
        ),
    ]

    breaches = evaluate_breaches(rows, threshold=0.80)
    assert len(breaches) == 1
    assert breaches[0].quota_metric == "aiplatform.googleapis.com/online_prediction_requests"
    assert breaches[0].peak_ratio == 0.82


def test_emit_alert_summary_logs_json_and_posts_webhook(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        _rollup(
            quota_metric="compute.googleapis.com/cpus",
            usage_date=dt.date(2026, 10, 3),
            peak_usage=91.0,
            limit_value=100,
        )
    ]
    breaches = evaluate_breaches(rows, threshold=0.80)
    posted: list[dict[str, Any]] = []

    def fake_post(url: str, json: dict[str, Any], timeout: int = 10) -> MagicMock:
        posted.append({"url": url, "json": json, "timeout": timeout})
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        return resp

    monkeypatch.setattr("collector.alerts.requests.post", fake_post)
    summary = emit_alert_summary(
        breaches,
        threshold=0.80,
        webhook_url="https://chat.googleapis.com/v1/spaces/AAA/messages",
        dashboard_url="https://qms-dashboard-100200300400.asia-south1.run.app",
    )
    assert summary["event"] == "QMS_QUOTA_THRESHOLD_SUMMARY"
    assert summary["breach_count"] == 1
    assert summary["severity"] == "WARNING"
    out = capsys.readouterr().out
    assert '"event": "QMS_QUOTA_THRESHOLD_SUMMARY"' in out
    assert len(posted) == 1
    assert "91.0%" in posted[0]["json"]["text"]


def test_build_console_promql_for_allocation_and_rate_quotas() -> None:
    alloc_q = build_console_promql(
        project_id="example-host-project",
        quota_metric="compute.googleapis.com/cpus",
        location="asia-south1",
        quota_class="ALLOCATION",
        interval_seconds=None,
        limit_value=24,
        threshold=0.80,
    )
    assert "serviceruntime.googleapis.com/quota/allocation/usage" in alloc_q
    assert 'monitored_resource="consumer_quota"' in alloc_q
    assert "/ 24) >= 0.80" in alloc_q

    rate_q = build_console_promql(
        project_id="example-host-project",
        quota_metric="aiplatform.googleapis.com/online_prediction_requests",
        location="asia-south1",
        quota_class="RATE",
        interval_seconds=60,
        limit_value=600,
        threshold=0.80,
    )
    assert "serviceruntime.googleapis.com/quota/rate/net_usage" in rate_q
    assert "[1m]" in rate_q
    assert "/ 600) >= 0.80" in rate_q

    custom_q = build_console_promql(
        project_id="example-host-project",
        quota_metric="compute.googleapis.com/cpus_per_vm_family/C4",
        location="us-central1",
        quota_class="ALLOCATION",
        interval_seconds=None,
        limit_value=128,
        threshold=0.80,
    )
    assert "compute.googleapis.com/quota/cpus_per_vm_family/usage" in custom_q
    assert 'monitored_resource="compute.googleapis.com/Location"' in custom_q
    assert 'vm_family="C4"' in custom_q
    assert "/ 128) >= 0.80" in custom_q

    egress_q = build_console_promql(
        project_id="example-host-project",
        quota_metric="storage.googleapis.com/google_egress_bandwidth",
        location="us-central1",
        quota_class="RATE",
        interval_seconds=1,
        limit_value=25000000000,
        threshold=0.80,
    )
    assert "/ 60)" in egress_q
    assert "/ 25000000000) >= 0.80" in egress_q


def test_dashboard_api_alerts_and_header_bell_scoped_per_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_repo = MagicMock()
    fake_repo.project = "example-host-project"
    fake_repo.dataset = "quota_monitoring"
    fake_repo.known_projects.return_value = [
        ProjectTarget(
            project_id="proj-allowed",
            project_number="111",
            folder_id="",
            org_id="123456789012",
        ),
        ProjectTarget(
            project_id="proj-denied",
            project_number="222",
            folder_id="",
            org_id="123456789012",
        ),
    ]

    def fake_snapshot(
        limit: int = 500,
        min_ratio: float = 0.0,
        allowed_projects: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        del limit, min_ratio
        all_rows = [
            {
                "project_id": "proj-allowed",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/cpus",
                "limit_name": "CPUs",
                "location": "asia-south1",
                "quota_class": "ALLOCATION",
                "interval_seconds": None,
                "limit_value": 100,
                "is_unlimited": False,
                "peak_usage_7d": 85,
                "peak_ratio_7d": 0.85,
                "peak_ratio_30d": 0.85,
                "current_ratio": 0.80,
                "quota_adjuster_enabled": None,
            },
            {
                "project_id": "proj-denied",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/ssd_total_gb",
                "limit_name": "SSD",
                "location": "asia-south1",
                "quota_class": "ALLOCATION",
                "interval_seconds": None,
                "limit_value": 100,
                "is_unlimited": False,
                "peak_usage_7d": 95,
                "peak_ratio_7d": 0.95,
                "peak_ratio_30d": 0.95,
                "current_ratio": 0.95,
                "quota_adjuster_enabled": None,
            },
        ]
        filtered = [
            r for r in all_rows if not allowed_projects or r["project_id"] in allowed_projects
        ]
        return {
            "summary": {"tracked": len(filtered), "critical": 0, "warning": len(filtered)},
            "risk": filtered,
            "movers": [],
            "hierarchy": [],
            "quality": [],
            "freshness": {
                "collected_at": dt.datetime(2026, 10, 3, 9, 0, tzinfo=dt.UTC),
                "rows_total": 10,
            },
        }

    fake_repo.snapshot.side_effect = fake_snapshot
    fake_auth = MagicMock()
    fake_auth.permission = "cloudquotas.quotaInfos.list"
    fake_auth.allowed_projects.return_value = frozenset({"proj-allowed"})

    monkeypatch.setattr(app_mod, "repo", lambda: fake_repo)
    monkeypatch.setattr(app_mod, "authorizer", lambda: fake_auth)
    monkeypatch.setattr(
        app_mod,
        "authenticate_request",
        lambda _req: CallerIdentity(
            email="admin@example.com",
            sub="123",
            auth_source="iap",
        ),
    )

    payload = app_mod.api_alerts(_fake_request("/api/alerts"), threshold=0.80)
    assert payload["count"] == 1
    assert payload["alerts"][0]["project_id"] == "proj-allowed"
    assert payload["alerts"][0]["worst_ratio"] == 0.85

    r_html = app_mod.index(_fake_request("/"), min_ratio=0.0, limit=500)
    assert r_html.status_code == 200
    body_text = bytes(r_html.body).decode("utf-8")
    assert 'id="btn-alerts"' in body_text
    assert 'id="drawer-console-actions"' in body_text


@pytest.mark.parametrize(
    ("interval_seconds", "expected_window", "expected_scale"),
    [
        (None, "[1m]", None),
        (0, "[1m]", None),
        (-1, "[1m]", None),
        (1, "[1m]", "/ 60)"),
        (10, "[1m]", "/ 6)"),
        (60, "[1m]", None),
        (100, "[100s]", None),
        (100.0, "[100s]", None),
        (3600, "[3600s]", None),
        (86400, "[1d]", None),
        (604800, "[7d]", None),
    ],
)
def test_build_console_promql_rate_intervals_and_comment_toggle(
    interval_seconds: float | None,
    expected_window: str,
    expected_scale: str | None,
) -> None:
    """UT-1: Rate PromQL emits clean integer windows, safe <=0 fallback, and comment control."""
    q_clean = build_console_promql(
        project_id="proj-alpha",
        quota_metric="aiplatform.googleapis.com/online_prediction_requests",
        location="us-central1",
        quota_class="RATE",
        interval_seconds=interval_seconds,
        limit_value=100.6,
        threshold=0.80,
        include_comment=False,
    )
    assert "#" not in q_clean
    assert expected_window in q_clean
    assert ".0s]" not in q_clean
    assert "/ 101) >= 0.80" in q_clean
    if expected_scale is not None:
        assert expected_scale in q_clean
    else:
        assert "/ 60)" not in q_clean

    q_comment = build_console_promql(
        project_id="proj-alpha",
        quota_metric="aiplatform.googleapis.com/online_prediction_requests",
        location="us-central1",
        quota_class="RATE",
        interval_seconds=interval_seconds,
        limit_value=100.6,
        threshold=0.80,
        include_comment=True,
    )
    assert "# >= 80.8 of 101" in q_comment


@pytest.mark.parametrize(
    ("quota_metric", "expected_metric", "expected_dim", "expected_family"),
    [
        (
            "compute.googleapis.com/cpus_per_vm_family/C4",
            "compute.googleapis.com/quota/cpus_per_vm_family/usage",
            "vm_family",
            "C4",
        ),
        (
            "compute.googleapis.com/gpus_per_gpu_family/NVIDIA_H100_80GB",
            "compute.googleapis.com/quota/gpus_per_gpu_family/usage",
            "gpu_family",
            "NVIDIA_H100_80GB",
        ),
        (
            "compute.googleapis.com/tpus_per_tpu_family/V5E",
            "compute.googleapis.com/quota/tpus_per_tpu_family/usage",
            "tpu_family",
            "V5E",
        ),
    ],
)
def test_build_console_promql_custom_dimensions_and_label_escaping(
    quota_metric: str,
    expected_metric: str,
    expected_dim: str,
    expected_family: str,
) -> None:
    """UT-1: Custom-dimension Gen 2 metrics and escaped PromQL label literals."""
    q = build_console_promql(
        project_id='proj-"a"\\1',
        quota_metric=quota_metric,
        location='us-central1"\\x',
        quota_class="ALLOCATION",
        interval_seconds=None,
        limit_value=64,
        threshold=0.90,
        include_comment=False,
    )
    assert expected_metric in q
    assert 'monitored_resource="compute.googleapis.com/Location"' in q
    assert f'{expected_dim}="{expected_family}"' in q
    assert r'project_id="proj-\"a\"\\1"' in q
    assert r'location="us-central1\"\\x"' in q
    assert "/ 64) >= 0.90" in q

    # Unlimited / non-positive / sub-0.5 limits emit raw usage PromQL without division by zero.
    for bad_limit in (None, 0, -5, 0.4, UNLIMITED_LIMIT_THRESHOLD, float("nan")):
        raw_q = build_console_promql(
            project_id="proj-alpha",
            quota_metric="compute.googleapis.com/cpus",
            location="",
            quota_class="ALLOCATION",
            interval_seconds=None,
            limit_value=bad_limit,
            include_comment=False,
        )
        assert ") >=" not in raw_q
        assert 'location="global"' in raw_q


def test_quota_alert_key_determinism_normalization_and_collision_freedom() -> None:
    """UT-2: Canonical JSON-array hashing normalizes nulls and avoids delimiter collisions."""
    import re

    k1 = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name=None,
        location=None,
    )
    k2 = quota_alert_key(
        project_id=" proj-alpha ",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="",
        location="",
    )
    k3 = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="   ",
        location="global",
    )
    assert k1 == k2 == k3
    assert re.fullmatch(r"[0-9a-f]{16}", k1)

    # Distinct tuples that would collide under naive "|" or ":" concatenation must differ.
    c1 = quota_alert_key(
        project_id="proj-alpha",
        service="svc|a",
        quota_metric="b",
        limit_name="c:d",
        location="global",
    )
    c2 = quota_alert_key(
        project_id="proj-alpha",
        service="svc",
        quota_metric="a|b",
        limit_name="c",
        location="d:global",
    )
    assert c1 != c2
    assert normalize_quota_identity(
        project_id="p", service=None, quota_metric="m", limit_name=None, location=""
    ) == ("p", "", "m", "", "global")


def test_build_alert_policy_payload_and_gcloud_command_schema() -> None:
    """UT-3: Monitoring v3 AlertPolicy completeness, GA gcloud CLI, and strict validation."""
    import json

    payload = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
        quota_class="ALLOCATION",
        interval_seconds=None,
        limit_value=120.4,
        threshold=0.90,
        notification_channels=[
            "projects/123456789/notificationChannels/ch-1",
            "projects/proj-alpha/notificationChannels/ch-1",
            "projects/proj-alpha/notificationChannels/ch-2",
        ],
        project_number="123456789",
        created_by="sre@example.com",
        dashboard_url="https://qms.example.com/",
    )

    assert payload["displayName"].startswith("[QMS] proj-alpha cpus [CPUS-per-project-region]")
    assert "(us-central1) >= 90%" in payload["displayName"]
    assert payload["combiner"] == "OR"
    assert payload["enabled"] is True
    assert payload["alertStrategy"] == {"autoClose": "86400s"}
    assert len(payload["conditions"]) == 1
    cond = payload["conditions"][0]
    assert cond["displayName"]
    pql = cond["conditionPrometheusQueryLanguage"]
    assert pql["duration"] == "300s"
    assert pql["evaluationInterval"] == "60s"
    assert "#" not in pql["query"]
    assert "/ 120) >= 0.90" in pql["query"]

    labels = payload["userLabels"]
    assert labels[QMS_LABEL_MANAGED_BY] == QMS_LABEL_MANAGED_BY_VALUE
    assert labels[QMS_LABEL_THRESHOLD_PCT] == "90"
    assert labels[QMS_LABEL_LIMIT_VALUE] == "120"
    assert labels[QMS_LABEL_QUOTA_KEY] == quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS-per-project-region",
        location="us-central1",
    )
    # Numeric channel normalized & deduplicated.
    assert payload["notificationChannels"] == [
        "projects/proj-alpha/notificationChannels/ch-1",
        "projects/proj-alpha/notificationChannels/ch-2",
    ]

    doc = payload["documentation"]
    assert doc["mimeType"] == "text/markdown"
    assert (
        "https://console.cloud.google.com/iam-admin/quotas?project=proj-alpha" in doc["content"]
    )
    assert "QUOTAS_SERVICE_LIMIT?project=proj-alpha" in doc["content"]
    assert "https://qms.example.com/" in doc["content"]
    assert "sre@example.com" in doc["content"]

    cmd = build_gcloud_alert_command("proj-alpha", payload)
    assert cmd.startswith('gcloud monitoring policies create --project="proj-alpha"')
    assert "gcloud alpha" not in cmd
    body_json = cmd.split("<<'EOF'\n", 1)[1].rsplit("\nEOF", 1)[0]
    assert json.loads(body_json) == payload


def test_build_alert_policy_payload_rejects_invalid_inputs_and_channels() -> None:
    """UT-3: Strict rejection of unlimited/non-positive/NaN limits, bad thresholds/projects/channels."""
    for bad_limit in (
        None,
        0,
        -10,
        0.4,
        0.5,
        UNLIMITED_LIMIT_THRESHOLD,
        float("nan"),
        float("inf"),
    ):
        assert is_unlimited_limit(bad_limit) is True
        with pytest.raises(ValueError, match=r"unlimited|non-positive"):
            build_alert_policy_payload(
                project_id="proj-alpha",
                service="compute.googleapis.com",
                quota_metric="compute.googleapis.com/cpus",
                limit_value=bad_limit,
                threshold=0.80,
            )

    with pytest.raises(ValueError, match=r"unlimited|non-positive"):
        build_alert_policy_payload(
            project_id="proj-alpha",
            service="compute.googleapis.com",
            quota_metric="compute.googleapis.com/cpus",
            limit_value=100,
            is_unlimited=True,
            threshold=0.80,
        )

    with pytest.raises(ValueError, match="allowed presets"):
        normalize_alert_threshold(0.85)
    with pytest.raises(TypeError, match="numeric"):
        normalize_alert_threshold(True)
    for t in ALLOWED_ALERT_THRESHOLDS:
        assert normalize_alert_threshold(t) == t

    for bad_proj in ("", "proj-a/../proj-b", "INVALID_UPPER", "a;rm -rf"):
        with pytest.raises(ValueError):
            build_alert_policy_payload(
                project_id=bad_proj,
                service="compute.googleapis.com",
                quota_metric="compute.googleapis.com/cpus",
                limit_value=100,
            )
        with pytest.raises(ValueError):
            build_gcloud_alert_command(bad_proj, {"displayName": "x"})

    # Reject javascript: or malformed dashboard URL silently in documentation.
    p_unsafe_dash = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_value=100,
        dashboard_url="javascript:alert(1)",
    )
    assert "javascript:" not in p_unsafe_dash["documentation"]["content"]

    # Channel validation boundaries.
    with pytest.raises(ValueError, match="does not belong"):
        validate_notification_channels(
            ["projects/other-proj/notificationChannels/1"],
            project_id="proj-alpha",
        )
    with pytest.raises(ValueError, match="invalid notification channel"):
        validate_notification_channels(["not-a-channel"], project_id="proj-alpha")
    with pytest.raises(ValueError, match="at most 25"):
        validate_notification_channels(
            [f"projects/proj-alpha/notificationChannels/{i}" for i in range(26)],
            project_id="proj-alpha",
        )
    assert (
        normalize_project_channel_name(
            "projects/999888/notificationChannels/ch-7", project_id="proj-alpha"
        )
        == "projects/proj-alpha/notificationChannels/ch-7"
    )
    assert (
        normalize_project_channel_name(
            "projects/other-proj/notificationChannels/ch-7", project_id="proj-alpha"
        )
        is None
    )


def test_finite_limit_int_and_gcloud_alert_command_prefix() -> None:
    """Type-narrowing finite_limit_int and server-owned gcloud CLI prefix stay consistent."""
    assert finite_limit_int(100) == 100
    assert finite_limit_int(100.6) == 101
    assert finite_limit_int("24") == 24
    assert finite_limit_int(100, is_unlimited=True) is None
    for bad in (
        None,
        True,
        False,
        0,
        -1,
        0.4,
        0.5,
        UNLIMITED_LIMIT_THRESHOLD,
        float("nan"),
        "x",
    ):
        assert finite_limit_int(bad) is None
        assert is_unlimited_limit(bad) is True

    prefix = gcloud_alert_command_prefix("proj-alpha")
    assert (
        prefix
        == 'gcloud monitoring policies create --project="proj-alpha" --policy-from-file=-'
    )
    with pytest.raises(ValueError):
        gcloud_alert_command_prefix("bad;proj")

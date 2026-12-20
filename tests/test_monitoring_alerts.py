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

"""Hermetic unit tests for dashboard.monitoring_alerts.MonitoringAlertsClient (UT-4, UT-5)."""

from __future__ import annotations

import threading
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests
from google.auth.exceptions import GoogleAuthError

import dashboard.monitoring_alerts as mon_mod
from collector.alerts import (
    QMS_LABEL_LIMIT_VALUE,
    QMS_LABEL_MANAGED_BY,
    QMS_LABEL_MANAGED_BY_VALUE,
    QMS_LABEL_QUOTA_KEY,
    QMS_LABEL_THRESHOLD_PCT,
    build_alert_policy_payload,
    quota_alert_key,
)
from dashboard.monitoring_alerts import (
    DuplicateAlertPolicyError,
    MonitoringAlertsClient,
    MonitoringApiError,
    MonitoringBadRequestError,
    MonitoringPermissionError,
    clear_monitoring_cache,
    index_policies_by_quota_key,
    mask_channel_summary,
    monitoring_client,
)


class _FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _json_resp(payload: Any, status_code: int = 200) -> MagicMock:
    resp = MagicMock(status_code=status_code)
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


@pytest.fixture(autouse=True)
def _reset_monitoring_singleton(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guarantee zero singleton leakage across tests (TEST-2)."""
    monkeypatch.setattr(mon_mod, "_client", None)


def test_list_notification_channels_pagination_proto3_enabled_and_normalization() -> None:
    """UT-4: Multi-page pagination, proto3 omitted enabled, and numeric project_number normalization."""
    session = MagicMock()
    session.get.side_effect = [
        _json_resp(
            {
                "notificationChannels": [
                    {
                        # Numeric project_number prefix + proto3 omitted enabled (defaults True)
                        "name": "projects/123456789/notificationChannels/101",
                        "type": "email",
                        "displayName": "SRE On-Call",
                        "labels": {"email_address": "sre@example.com"},
                    },
                    {
                        # Explicitly disabled -> must be excluded
                        "name": "projects/proj-alpha/notificationChannels/102",
                        "type": "email",
                        "displayName": "Muted Channel",
                        "enabled": False,
                        "labels": {"email_address": "muted@example.com"},
                    },
                    {
                        # Cross-project named channel -> dropped defensively
                        "name": "projects/other-proj/notificationChannels/999",
                        "type": "email",
                        "displayName": "Foreign",
                        "enabled": True,
                        "labels": {"email_address": "bad@example.com"},
                    },
                ],
                "nextPageToken": "page-2",
            }
        ),
        _json_resp(
            {
                "notificationChannels": [
                    {
                        "name": "projects/proj-alpha/notificationChannels/202",
                        "type": "slack",
                        "displayName": "Alerts Slack",
                        "enabled": True,
                        "labels": {
                            "channel_name": "#quota-alerts",
                            "auth_token": "xoxb-secret-token",
                        },
                    }
                ]
            }
        ),
    ]
    client = MonitoringAlertsClient(session=session, clock=_FakeClock(10.0))

    channels = client.list_notification_channels("proj-alpha")
    assert len(channels) == 2
    assert [c.display_name for c in channels] == ["Alerts Slack", "SRE On-Call"]
    assert channels[0].name == "projects/proj-alpha/notificationChannels/202"
    assert channels[0].target_summary == "#quota-alerts"
    assert "xoxb" not in channels[0].target_summary
    # Numeric prefix normalized to canonical project_id form for safe round-trip.
    assert channels[1].name == "projects/proj-alpha/notificationChannels/101"
    assert channels[1].target_summary == "sre@example.com"
    assert session.get.call_count == 2


def test_list_notification_channels_stops_without_caching_on_repeated_token_and_max_pages() -> (
    None
):
    """UT-4: Repeated nextPageToken and 10-page cap stop loops and do not cache incomplete lists."""
    session_loop = MagicMock()
    session_loop.get.side_effect = [
        _json_resp({"notificationChannels": [], "nextPageToken": "tok-1"}),
        _json_resp({"notificationChannels": [], "nextPageToken": "tok-1"}),
        # Second invocation must hit network again (incomplete result was NOT cached).
        _json_resp({"notificationChannels": []}),
    ]
    client_loop = MonitoringAlertsClient(session=session_loop, clock=_FakeClock(0.0))
    assert client_loop.list_notification_channels("proj-alpha") == []
    assert session_loop.get.call_count == 2
    assert client_loop.list_notification_channels("proj-alpha") == []
    assert session_loop.get.call_count == 3

    page_num = [0]

    def endless_pages(*_args: Any, **_kwargs: Any) -> MagicMock:
        page_num[0] += 1
        return _json_resp({"notificationChannels": [], "nextPageToken": f"tok-{page_num[0]}"})

    session_cap = MagicMock()
    session_cap.get.side_effect = endless_pages
    client_cap = MonitoringAlertsClient(session=session_cap, clock=_FakeClock(0.0))
    assert client_cap.list_notification_channels("proj-alpha") == []
    assert session_cap.get.call_count == 10
    # Re-calling hits upstream again because the truncated 10-page list was not cached.
    assert client_cap.list_notification_channels("proj-alpha") == []
    assert session_cap.get.call_count == 20


def test_list_qms_alert_policies_and_create_fail_closed_on_incomplete_pagination() -> None:
    """High-severity regression: incomplete alertPolicies pagination must fail closed without caching."""
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    payload = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
        quota_class="ALLOCATION",
        limit_value=100,
        threshold=0.80,
    )

    # 1. Repeated nextPageToken raises MonitoringApiError and blocks POST /alertPolicies.
    session_loop = MagicMock()
    session_loop.get.side_effect = [
        _json_resp({"alertPolicies": [], "nextPageToken": "dup-tok"}),
        _json_resp({"alertPolicies": [], "nextPageToken": "dup-tok"}),
        # Next call after error must still query upstream (nothing cached).
        _json_resp({"alertPolicies": []}),
    ]
    client_loop = MonitoringAlertsClient(session=session_loop, clock=_FakeClock(0.0))
    with pytest.raises(MonitoringApiError, match="repeated nextPageToken"):
        client_loop.create_alert_policy("proj-alpha", payload, quota_key=qkey)
    assert session_loop.post.call_count == 0
    assert client_loop.list_qms_alert_policies("proj-alpha") == []
    assert session_loop.get.call_count == 3

    # 2. Exceeding _MAX_POLICY_PAGES with non-empty nextPageToken raises MonitoringApiError.
    counter = [0]

    def endless_policies(*_args: Any, **_kwargs: Any) -> MagicMock:
        counter[0] += 1
        return _json_resp({"alertPolicies": [], "nextPageToken": f"p-{counter[0]}"})

    session_cap = MagicMock()
    session_cap.get.side_effect = endless_policies
    client_cap = MonitoringAlertsClient(session=session_cap, clock=_FakeClock(0.0))
    with pytest.raises(MonitoringApiError, match="exceeded"):
        client_cap.create_alert_policy("proj-alpha", payload, quota_key=qkey)
    assert session_cap.get.call_count == mon_mod._MAX_POLICY_PAGES
    assert session_cap.post.call_count == 0


def test_webhook_secret_redaction_strips_credentials_paths_queries_and_secret_labels() -> None:
    """UT-4 / SEC-4: Webhook summaries emit strictly scheme://hostname and never leak secrets or SMS numbers."""
    summary = mask_channel_summary(
        "webhook_tokenauth",
        {
            "url": "https://usr:s3cr3t@hooks.slack.com/services/T1/B2/SECRET_TOKEN?key=abc#frag",
            "auth_token": "tok-999",
            "password": "pw-999",
            "service_key": "pd-key",
        },
    )
    assert summary == "https://hooks.slack.com"
    for secret in ("usr", "s3cr3t", "SECRET_TOKEN", "key=abc", "tok-999", "pw-999", "pd-key"):
        assert secret not in summary

    assert (
        mask_channel_summary("pagerduty", {"service_key": "secret-pd-key"})
        == "PagerDuty service"
    )
    assert mask_channel_summary("webhook_basicauth", {"password": "pw", "username": "u"}) == ""
    # SMS phone numbers are excluded from _SAFE_CHANNEL_LABEL_KEYS per plan spec.
    assert mask_channel_summary("sms", {"number": "+15551234567"}) == ""
    assert (
        mask_channel_summary("pubsub", {"topic": "projects/p/topics/qms"})
        == "projects/p/topics/qms"
    )
    assert mask_channel_summary("webhook_tokenauth", {"url": "javascript:alert(1)"}) == ""


def test_channels_cache_ttl_force_refresh_lru_and_non_caching_of_failures() -> None:
    """UT-4: TTL caching, force_refresh, LRU eviction, and never caching transient errors."""
    clock = _FakeClock(100.0)
    session = MagicMock()
    session.get.side_effect = [
        # First call fails with 503 -> must NOT be cached
        _json_resp({"error": {"message": "transient"}}, status_code=503),
        # Second call succeeds -> cached for 60s
        _json_resp(
            {
                "notificationChannels": [
                    {
                        "name": "projects/proj-a/notificationChannels/1",
                        "type": "email",
                        "displayName": "A",
                        "labels": {"email_address": "a@example.com"},
                    }
                ]
            }
        ),
        # After force_refresh -> fetches fresh
        _json_resp(
            {
                "notificationChannels": [
                    {
                        "name": "projects/proj-a/notificationChannels/2",
                        "type": "email",
                        "displayName": "A2",
                        "labels": {"email_address": "a2@example.com"},
                    }
                ]
            }
        ),
        # proj-b and proj-c evict proj-a when max_cache_entries=2
        _json_resp({"notificationChannels": []}),
        _json_resp({"notificationChannels": []}),
        _json_resp({"notificationChannels": []}),
    ]
    client = MonitoringAlertsClient(
        session=session, cache_ttl=60, max_cache_entries=2, clock=clock
    )

    with pytest.raises(MonitoringApiError):
        client.list_notification_channels("proj-a")

    first = client.list_notification_channels("proj-a")
    assert [c.display_name for c in first] == ["A"]
    # Cached hit at t=130 (< 160)
    clock.now = 130.0
    second = client.list_notification_channels("proj-a")
    assert [c.display_name for c in second] == ["A"]
    assert session.get.call_count == 2

    # force_refresh bypasses cache
    refreshed = client.list_notification_channels("proj-a", force_refresh=True)
    assert [c.display_name for c in refreshed] == ["A2"]
    assert session.get.call_count == 3

    # Fill 2 more projects -> LRU evicts proj-a
    client.list_notification_channels("proj-b")
    client.list_notification_channels("proj-c")
    client.list_notification_channels("proj-a")
    assert session.get.call_count == 6


def test_list_qms_alert_policies_defensive_filter_safe_int_and_enabled_precedence() -> None:
    """UT-5: Filter param, client-side managed_by guard, corrupted int labels, enabled precedence."""
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    session = MagicMock()
    session.get.return_value = _json_resp(
        {
            "alertPolicies": [
                # Non-QMS policy returned erroneously by server -> must be ignored
                {
                    "name": "projects/proj-alpha/alertPolicies/non-qms",
                    "displayName": "Manual Alert",
                    "userLabels": {"managed_by": "terraform", QMS_LABEL_QUOTA_KEY: qkey},
                },
                # Disabled QMS policy with corrupted non-integer userLabels
                {
                    "name": "projects/proj-alpha/alertPolicies/111",
                    "displayName": "[QMS] Disabled Policy",
                    "enabled": False,
                    "userLabels": {
                        QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
                        QMS_LABEL_QUOTA_KEY: qkey,
                        QMS_LABEL_THRESHOLD_PCT: "not-a-number",
                        QMS_LABEL_LIMIT_VALUE: "abc",
                    },
                },
                # Enabled QMS policy (proto3 omitted enabled -> True)
                {
                    "name": "projects/proj-alpha/alertPolicies/222",
                    "displayName": "[QMS] Active Policy",
                    "notificationChannels": ["projects/proj-alpha/notificationChannels/1"],
                    "userLabels": {
                        QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
                        QMS_LABEL_QUOTA_KEY: qkey,
                        QMS_LABEL_THRESHOLD_PCT: "80",
                        QMS_LABEL_LIMIT_VALUE: "100",
                    },
                },
            ]
        }
    )
    client = MonitoringAlertsClient(session=session, clock=_FakeClock(0.0))

    policies = client.list_qms_alert_policies("proj-alpha")
    assert len(policies) == 2
    # Verify filter parameter passed to Monitoring v3
    call_params = session.get.call_args.kwargs["params"]
    assert call_params["filter"] == 'user_labels.managed_by="qms"'

    disabled_pol, active_pol = policies
    assert disabled_pol.enabled is False
    assert disabled_pol.threshold_pct is None
    assert disabled_pol.limit_value is None
    assert (
        disabled_pol.console_url
        == "https://console.cloud.google.com/monitoring/alerting/policies/111?project=proj-alpha"
    )
    assert active_pol.enabled is True
    assert active_pol.threshold_pct == 80
    assert active_pol.limit_value == 100

    # Shared helper and find_qms_policy_for_quota both prefer enabled=True on collision.
    indexed = index_policies_by_quota_key(policies)
    assert indexed[qkey].name == "projects/proj-alpha/alertPolicies/222"
    chosen = client.find_qms_policy_for_quota("proj-alpha", qkey)
    assert chosen is not None
    assert chosen.name == "projects/proj-alpha/alertPolicies/222"
    assert chosen.enabled is True


def test_create_alert_policy_concurrent_duplicate_lock_and_cache_invalidation() -> None:
    """UT-5: Concurrent creates on same (project, quota_key) issue <=1 POST and bust cache."""
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    payload = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
        quota_class="ALLOCATION",
        limit_value=100,
        threshold=0.80,
    )

    state_lock = threading.Lock()
    created_policies: list[dict[str, Any]] = []
    post_count = [0]
    barrier = threading.Barrier(2)

    def fake_get(url: str, **_kwargs: Any) -> MagicMock:
        assert url.endswith("/projects/proj-alpha/alertPolicies")
        with state_lock:
            return _json_resp({"alertPolicies": list(created_policies)})

    def fake_post(url: str, json: dict[str, Any], **_kwargs: Any) -> MagicMock:
        assert url.endswith("/projects/proj-alpha/alertPolicies")
        with state_lock:
            post_count[0] += 1
            created_raw = {
                **json,
                "name": f"projects/proj-alpha/alertPolicies/pol-{post_count[0]}",
                "enabled": True,
            }
            created_policies.append(created_raw)
            return _json_resp(created_raw, status_code=200)

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post

    client = MonitoringAlertsClient(session=session, cache_ttl=300, clock=_FakeClock(0.0))
    # Prime policy cache with empty list so we can prove create invalidates it.
    assert client.list_qms_alert_policies("proj-alpha") == []

    outcomes: list[Any] = []

    def worker() -> None:
        barrier.wait()
        try:
            outcomes.append(
                ("created", client.create_alert_policy("proj-alpha", payload, quota_key=qkey))
            )
        except DuplicateAlertPolicyError as exc:
            outcomes.append(("duplicate", exc.existing))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert post_count[0] == 1
    kinds = sorted(o[0] for o in outcomes)
    assert kinds == ["created", "duplicate"]

    # Cache was invalidated on create, so subsequent list observes the new policy.
    after = client.list_qms_alert_policies("proj-alpha")
    assert len(after) == 1
    assert after[0].name == "projects/proj-alpha/alertPolicies/pol-1"


def test_create_alert_policy_epoch_blocks_stale_in_flight_list_repopulation() -> None:
    """In-flight list_qms_alert_policies started before create must not repopulate stale cache."""
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    payload = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
        quota_class="ALLOCATION",
        limit_value=100,
        threshold=0.80,
    )

    reader_entered = threading.Event()
    release_reader = threading.Event()
    created_policies: list[dict[str, Any]] = []
    get_calls = [0]

    def fake_get(_url: str, **_kwargs: Any) -> MagicMock:
        get_calls[0] += 1
        call_no = get_calls[0]
        if call_no == 1:
            # Slow reader started before create; pauses before returning empty pre-create snapshot.
            reader_entered.set()
            release_reader.wait(timeout=5.0)
            return _json_resp({"alertPolicies": []})
        return _json_resp({"alertPolicies": list(created_policies)})

    def fake_post(_url: str, json: dict[str, Any], **_kwargs: Any) -> MagicMock:
        created_raw = {
            **json,
            "name": "projects/proj-alpha/alertPolicies/pol-epoch",
            "enabled": True,
        }
        created_policies.append(created_raw)
        return _json_resp(created_raw, status_code=200)

    session = MagicMock()
    session.get.side_effect = fake_get
    session.post.side_effect = fake_post
    client = MonitoringAlertsClient(session=session, cache_ttl=300, clock=_FakeClock(0.0))

    stale_result: list[Any] = []
    reader = threading.Thread(
        target=lambda: stale_result.append(client.list_qms_alert_policies("proj-alpha"))
    )
    reader.start()
    try:
        assert reader_entered.wait(timeout=5.0)
        created = client.create_alert_policy("proj-alpha", payload, quota_key=qkey)
        assert created.name == "projects/proj-alpha/alertPolicies/pol-epoch"
    finally:
        release_reader.set()
        reader.join(timeout=5.0)

    assert stale_result == [[]]
    # Subsequent read MUST miss the discarded stale write and observe the created policy.
    fresh = client.list_qms_alert_policies("proj-alpha")
    assert [p.name for p in fresh] == ["projects/proj-alpha/alertPolicies/pol-epoch"]


def test_create_alert_policy_invalidates_cache_on_ambiguous_post_error() -> None:
    """Ambiguous POST MonitoringApiError (e.g., ReadTimeout) must drop the pre-create policy cache."""
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    payload = build_alert_policy_payload(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
        quota_class="ALLOCATION",
        limit_value=100,
        threshold=0.80,
    )
    session = MagicMock()
    session.get.side_effect = [
        # Pre-create duplicate check inside create_alert_policy returns empty list.
        _json_resp({"alertPolicies": []}),
        # Subsequent lookup after ambiguous POST failure must hit upstream and observe committed policy.
        _json_resp(
            {
                "alertPolicies": [
                    {
                        **payload,
                        "name": "projects/proj-alpha/alertPolicies/committed-on-timeout",
                        "enabled": True,
                    }
                ]
            }
        ),
    ]
    session.post.side_effect = requests.exceptions.ReadTimeout("read timed out after commit")
    client = MonitoringAlertsClient(session=session, cache_ttl=300, clock=_FakeClock(0.0))

    with pytest.raises(MonitoringApiError, match="read timed out"):
        client.create_alert_policy("proj-alpha", payload, quota_key=qkey)

    found = client.find_qms_policy_for_quota("proj-alpha", qkey)
    assert found is not None
    assert found.name == "projects/proj-alpha/alertPolicies/committed-on-timeout"
    assert session.get.call_count == 2


def test_force_refresh_blocks_stale_in_flight_channel_read_from_overwriting_cache() -> None:
    """A slow non-forced read started before force_refresh=True must not overwrite fresher data."""
    slow_entered = threading.Event()
    release_slow = threading.Event()
    call_no = [0]

    def fake_get(_url: str, **_kwargs: Any) -> MagicMock:
        call_no[0] += 1
        if call_no[0] == 1:
            slow_entered.set()
            release_slow.wait(timeout=5.0)
            return _json_resp(
                {
                    "notificationChannels": [
                        {
                            "name": "projects/proj-alpha/notificationChannels/stale",
                            "type": "email",
                            "displayName": "Stale",
                            "labels": {"email_address": "stale@example.com"},
                        }
                    ]
                }
            )
        return _json_resp(
            {
                "notificationChannels": [
                    {
                        "name": "projects/proj-alpha/notificationChannels/fresh",
                        "type": "email",
                        "displayName": "Fresh",
                        "labels": {"email_address": "fresh@example.com"},
                    }
                ]
            }
        )

    session = MagicMock()
    session.get.side_effect = fake_get
    client = MonitoringAlertsClient(session=session, cache_ttl=300, clock=_FakeClock(0.0))

    slow_out: list[Any] = []
    t = threading.Thread(
        target=lambda: slow_out.append(client.list_notification_channels("proj-alpha"))
    )
    t.start()
    try:
        assert slow_entered.wait(timeout=5.0)
        refreshed = client.list_notification_channels("proj-alpha", force_refresh=True)
        assert [c.display_name for c in refreshed] == ["Fresh"]
    finally:
        release_slow.set()
        t.join(timeout=5.0)

    assert [c.display_name for c in slow_out[0]] == ["Stale"]
    # Cached result must still be Fresh (slow read discarded by epoch bump) with 0 extra RPCs.
    cached = client.list_notification_channels("proj-alpha")
    assert [c.display_name for c in cached] == ["Fresh"]
    assert session.get.call_count == 2


def test_monitoring_client_typed_error_mapping_and_singleton_cache_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UT-5 / MOD-3: Distinct typed domain exceptions and behavioral singleton cache clearing."""
    session = MagicMock()
    client = MonitoringAlertsClient(session=session, clock=_FakeClock(0.0))

    session.get.return_value = _json_resp({"error": {"message": "denied"}}, status_code=403)
    with pytest.raises(MonitoringPermissionError, match="denied"):
        client.list_notification_channels("proj-alpha")

    session.get.return_value = _json_resp({"error": {"message": "bad filter"}}, status_code=400)
    with pytest.raises(MonitoringBadRequestError, match="bad filter"):
        client.list_qms_alert_policies("proj-alpha")

    session.get.side_effect = requests.exceptions.Timeout("timed out")
    with pytest.raises(MonitoringApiError, match="timed out"):
        client.list_notification_channels("proj-alpha")

    session.get.side_effect = GoogleAuthError("token refresh failed")
    with pytest.raises(MonitoringApiError, match="token refresh failed"):
        client.list_notification_channels("proj-alpha")

    # Behavioral check: clear_monitoring_cache() forces process-wide singleton to re-fetch upstream.
    singleton_session = MagicMock()
    singleton_session.get.side_effect = [
        _json_resp({"notificationChannels": []}),
        _json_resp({"notificationChannels": []}),
    ]
    monkeypatch.setattr(
        mon_mod,
        "_client",
        MonitoringAlertsClient(session=singleton_session, cache_ttl=300, clock=_FakeClock(0.0)),
    )
    inst = monitoring_client()
    assert inst.list_notification_channels("proj-alpha") == []
    assert inst.list_notification_channels("proj-alpha") == []
    assert singleton_session.get.call_count == 1
    clear_monitoring_cache()
    assert inst.list_notification_channels("proj-alpha") == []
    assert singleton_session.get.call_count == 2


def test_get_cached_qms_alert_policies_fast_path_ttl_defensive_copy_and_invalidation() -> None:
    """Fast-path returns None on miss/expiry, defensive copy on warm hit (0 RPCs), validates project."""
    clock = _FakeClock(10.0)
    qkey = quota_alert_key(
        project_id="proj-alpha",
        service="compute.googleapis.com",
        quota_metric="compute.googleapis.com/cpus",
        limit_name="CPUS",
        location="us-central1",
    )
    session = MagicMock()
    session.get.return_value = _json_resp(
        {
            "alertPolicies": [
                {
                    "name": "projects/proj-alpha/alertPolicies/10",
                    "displayName": "[QMS] CPUs",
                    "enabled": True,
                    "userLabels": {
                        QMS_LABEL_MANAGED_BY: QMS_LABEL_MANAGED_BY_VALUE,
                        QMS_LABEL_QUOTA_KEY: qkey,
                        QMS_LABEL_THRESHOLD_PCT: "80",
                        QMS_LABEL_LIMIT_VALUE: "100",
                    },
                }
            ]
        }
    )
    client = MonitoringAlertsClient(session=session, cache_ttl=60, clock=clock)

    # Cold miss -> None with 0 network RPCs.
    assert client.get_cached_qms_alert_policies("proj-alpha") is None
    assert session.get.call_count == 0

    # Invalid project rejected cleanly without touching cache or network.
    with pytest.raises(ValueError, match="project"):
        client.get_cached_qms_alert_policies("bad/../proj")

    # Warm the cache via list_qms_alert_policies.
    listed = client.list_qms_alert_policies("proj-alpha")
    assert len(listed) == 1
    assert session.get.call_count == 1

    # Warm hit returns defensive copy with 0 extra RPCs.
    clock.now = 50.0
    cached = client.get_cached_qms_alert_policies("proj-alpha")
    assert cached is not None
    assert [p.name for p in cached] == ["projects/proj-alpha/alertPolicies/10"]
    cached.clear()
    assert len(client.get_cached_qms_alert_policies("proj-alpha") or []) == 1
    assert session.get.call_count == 1

    # Expired TTL returns None.
    clock.now = 71.0
    assert client.get_cached_qms_alert_policies("proj-alpha") is None

    # Re-warm then clear_cache() invalidates fast-path immediately.
    client.list_qms_alert_policies("proj-alpha")
    assert client.get_cached_qms_alert_policies("proj-alpha") is not None
    client.clear_cache()
    assert client.get_cached_qms_alert_policies("proj-alpha") is None

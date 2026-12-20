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

"""Unit and integration tests for Service Limit (Quota) Recommender and Selective Alerting."""

from __future__ import annotations

import datetime as dt
import logging
from unittest.mock import MagicMock

import pytest
from starlette.requests import Request

from collector import cli
from collector.model import (
    DailyRollup,
    IntervalSource,
    LimitScope,
    QuotaClass,
    QuotaDefinition,
    QuotaKey,
    UsageKey,
    UsageSample,
)
from collector.rollup import UsageBundle, build_rollups
from collector.sinks.bigquery import SCHEMA, BigQuerySink, Placement, _to_json
from collector.sinks.views import _definitions
from collector.sources.recommender import (
    RECOMMENDER_ID,
    QuotaRecommendation,
    RecommenderSource,
    _parse_recommendation,
    enrich_rollups_with_recommendations,
)
from dashboard.app import _serialise_risk_row, api_risk
from dashboard.authz import CallerIdentity
from dashboard.queries import Repository, clear_cache

DAY = dt.date(2026, 10, 2)
COLLECTED_AT = dt.datetime(2026, 10, 2, 12, 0, tzinfo=dt.UTC)


def _make_rollup(
    project_id: str = "proj-a",
    service: str = "compute.googleapis.com",
    quota_metric: str = "compute.googleapis.com/cpus",
    limit_name: str = "CPUS-per-project-region",
    location: str = "us-central1",
) -> DailyRollup:
    return DailyRollup(
        key=QuotaKey(
            project_id=project_id,
            service=service,
            quota_metric=quota_metric,
            limit_name=limit_name,
            location=location,
        ),
        usage_date_utc=DAY,
        usage_date_local=None,
        window_boundary="UTC",
        quota_class=QuotaClass.ALLOCATION,
        interval_seconds=None,
        interval_source=IntervalSource.NOT_APPLICABLE,
        scope=LimitScope.REGION,
        current_usage=85.0,
        daily_peak_usage=90.0,
        limit_value=100,
        is_unlimited=False,
        is_precise=True,
    )


class TestRecommenderParsing:
    """UT-1 & UT-2: Standard and Compute Engine Gen 2 custom-dimension parsing."""

    def test_parse_standard_service_limit_overview_active_and_inactive(self) -> None:
        raw_active = {
            "name": (
                "projects/101/locations/us-central1/recommenders/"
                "google.resourcemanager.serviceLimit.Recommender/recommendations/rec-1"
            ),
            "recommenderSubtype": "REVIEW_HIGH_QUOTA_UTILIZATION",
            "stateInfo": {"state": "ACTIVE"},
            "content": {
                "overview": {
                    "serviceName": "compute.googleapis.com",
                    "metric": "compute.googleapis.com/cpus",
                    "quotaName": "CPUS-per-project-region",
                    "currentLimit": 200,
                    "isAutoAdjustable": True,
                    "allowsQuotaIncreaseRequest": False,
                    "dimensionKeys": "region",
                    "dimensionValues": "us-central1",
                }
            },
        }
        rec = _parse_recommendation(raw_active, project_id="proj-a", fallback_location="global")
        assert rec is not None
        assert rec.project_id == "proj-a"
        assert rec.service == "compute.googleapis.com"
        assert rec.quota_metric == "compute.googleapis.com/cpus"
        assert rec.limit_name == "CPUS-per-project-region"
        assert rec.location == "us-central1"
        assert rec.current_limit == 200
        assert rec.has_active_recommendation is True
        assert rec.is_auto_adjustable is True
        assert rec.allows_quota_increase_request is False
        assert rec.state == "ACTIVE"
        assert rec.recommender_subtype == "REVIEW_HIGH_QUOTA_UTILIZATION"

        # Non-ACTIVE state (e.g. DISMISSED or CLAIMED) sets has_active_recommendation=False
        # while still preserving isAutoAdjustable / allowsQuotaIncreaseRequest metadata.
        raw_dismissed = {
            **raw_active,
            "stateInfo": {"state": "DISMISSED"},
        }
        rec_dismissed = _parse_recommendation(
            raw_dismissed, project_id="proj-a", fallback_location="global"
        )
        assert rec_dismissed is not None
        assert rec_dismissed.has_active_recommendation is False
        assert rec_dismissed.state == "DISMISSED"
        assert rec_dismissed.is_auto_adjustable is True
        assert rec_dismissed.allows_quota_increase_request is False

    def test_parse_gen2_custom_dimension_families_and_location_defaults(self) -> None:
        # 1. Comma-separated string dimensionKeys/dimensionValues with whitespace & lowercase family
        raw_c4 = {
            "name": "projects/101/locations/us-central1/recommenders/r/recommendations/rec-c4",
            "recommenderSubtype": "REVIEW_HIGH_QUOTA_UTILIZATION",
            "stateInfo": {"state": "ACTIVE"},
            "content": {
                "overview": {
                    "serviceName": "compute.googleapis.com",
                    "metric": "compute.googleapis.com/cpus_per_vm_family",
                    "quotaName": "CPUS-PER-VM-FAMILY-per-project-region",
                    "currentLimit": "128",
                    "isAutoAdjustable": True,
                    "allowsQuotaIncreaseRequest": True,
                    "dimensionKeys": "region, vm_family",
                    "dimensionValues": "us-central1, c4",
                }
            },
        }
        rec_c4 = _parse_recommendation(raw_c4, project_id="proj-a")
        assert rec_c4 is not None
        assert rec_c4.quota_metric == "compute.googleapis.com/cpus_per_vm_family/C4"
        assert rec_c4.limit_name == "CPUS-PER-VM-FAMILY-per-project-region/C4"
        assert rec_c4.location == "us-central1"
        assert rec_c4.current_limit == 128

        # 2. List representation of dimensionKeys/dimensionValues for GPU family
        raw_gpu = {
            "stateInfo": {"state": "ACTIVE"},
            "content": {
                "overview": {
                    "metric": "compute.googleapis.com/gpus_per_gpu_family",
                    "quotaId": "GPUS-PER-GPU-FAMILY-per-project-region",
                    "dimensionKeys": ["region", "gpu_family"],
                    "dimensionValues": ["asia-east1", "nvidia_h100"],
                }
            },
        }
        rec_gpu = _parse_recommendation(raw_gpu, project_id="proj-a")
        assert rec_gpu is not None
        assert rec_gpu.service == "compute.googleapis.com"
        assert rec_gpu.quota_metric == "compute.googleapis.com/gpus_per_gpu_family/NVIDIA_H100"
        assert rec_gpu.limit_name == "GPUS-PER-GPU-FAMILY-per-project-region/NVIDIA_H100"
        assert rec_gpu.location == "asia-east1"
        assert rec_gpu.is_auto_adjustable is None
        assert rec_gpu.allows_quota_increase_request is None

        # 3. dimensionMap representation for local_ssd_total_storage_per_vm_family and TPU family
        # with omitted location defaulting to 'global'
        raw_tpu = {
            "stateInfo": {"state": "ACTIVE"},
            "content": {
                "overview": {
                    "serviceName": "compute.googleapis.com",
                    "metric": "compute.googleapis.com/tpus_per_tpu_family",
                    "quotaName": "TPUS-PER-TPU-FAMILY-per-project",
                    "dimensionMap": {"tpu_family": "tpu_v5p"},
                }
            },
        }
        rec_tpu = _parse_recommendation(raw_tpu, project_id="proj-a", fallback_location="")
        assert rec_tpu is not None
        assert rec_tpu.quota_metric == "compute.googleapis.com/tpus_per_tpu_family/TPU_V5P"
        assert rec_tpu.limit_name == "TPUS-PER-TPU-FAMILY-per-project/TPU_V5P"
        assert rec_tpu.location == "global"


class TestRecommenderTransport:
    """UT-3: HTTP 403/404 graceful degradation and 429/503 exponential backoff."""

    def test_http_403_and_404_log_warning_and_return_empty(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        fake_creds = MagicMock(valid=True)
        fake_creds.token = "fake-oauth-token"  # noqa: S105
        monkeypatch.setattr(
            "collector.sources.recommender.google.auth.default",
            lambda **_kw: (fake_creds, "host-proj"),
        )
        session = MagicMock()
        resp_403 = MagicMock(status_code=403)
        resp_403.json.return_value = {
            "error": {
                "code": 403,
                "message": "Caller lacks roles/recommender.serviceLimitViewer",
            }
        }
        resp_404 = MagicMock(status_code=404)
        resp_404.json.return_value = {}

        session.get.side_effect = [resp_403, resp_404]
        src = RecommenderSource(
            billing_project="host-proj", session=session, max_rps=0, max_retries=2
        )

        with caplog.at_level(logging.WARNING):
            res_403 = src.list_recommendations("proj-forbidden", "us-central1")
            res_404 = src.list_recommendations("proj-disabled", "global")

        assert res_403 == []
        assert res_404 == []
        assert "ListRecommendations failed for proj-forbidden/us-central1" in caplog.text
        assert "ListRecommendations failed for proj-disabled/global" in caplog.text
        # Permanent 403/404 errors are cached so the same (project, location) is not re-queried
        assert ("proj-forbidden", "us-central1") in src._cache

    def test_http_429_and_503_retry_with_backoff_and_succeed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_creds = MagicMock(valid=True)
        fake_creds.token = "fake-oauth-token"  # noqa: S105
        monkeypatch.setattr(
            "collector.sources.recommender.google.auth.default",
            lambda **_kw: (fake_creds, "host-proj"),
        )
        sleep_delays: list[float] = []
        monkeypatch.setattr("collector.sources.recommender.time.sleep", sleep_delays.append)

        session = MagicMock()
        resp_429 = MagicMock(status_code=429)
        resp_503 = MagicMock(status_code=503)
        resp_page1 = MagicMock(status_code=200)
        resp_page1.json.return_value = {
            "recommendations": [
                {
                    "name": "rec-1",
                    "recommenderSubtype": "REVIEW_HIGH_QUOTA_UTILIZATION",
                    "stateInfo": {"state": "ACTIVE"},
                    "content": {
                        "overview": {
                            "serviceName": "compute.googleapis.com",
                            "metric": "compute.googleapis.com/cpus",
                            "quotaName": "CPUS-per-project-region",
                            "currentLimit": 100,
                            "isAutoAdjustable": True,
                            "allowsQuotaIncreaseRequest": True,
                            "dimensionKeys": "region",
                            "dimensionValues": "us-central1",
                        }
                    },
                }
            ],
            "nextPageToken": "page-2",
        }
        resp_page2 = MagicMock(status_code=200)
        resp_page2.json.return_value = {
            "recommendations": [
                {
                    "name": "rec-2",
                    "recommenderSubtype": "REVIEW_HIGH_QUOTA_UTILIZATION",
                    "stateInfo": {"state": "ACTIVE"},
                    "content": {
                        "overview": {
                            "serviceName": "iam.googleapis.com",
                            "metric": "iam.googleapis.com/service_accounts",
                            "quotaName": "ServiceAccountsPerProject",
                            "currentLimit": 100,
                            "isAutoAdjustable": False,
                            "allowsQuotaIncreaseRequest": False,
                        }
                    },
                }
            ]
        }

        session.get.side_effect = [resp_429, resp_503, resp_page1, resp_page2]
        src = RecommenderSource(
            billing_project="host-proj", session=session, max_rps=0, max_retries=3
        )
        recs = src.list_recommendations("proj-a", "us-central1")
        assert len(recs) == 2
        assert sleep_delays == [0.5, 1.0]
        # Verify x-goog-user-project header was sent
        _, call_kwargs = session.get.call_args
        assert call_kwargs["headers"]["x-goog-user-project"] == "host-proj"
        assert RECOMMENDER_ID in session.get.call_args[0][0]

        # Second call hits cache without extra HTTP calls
        assert len(src.list_recommendations("proj-a", "us-central1")) == 2
        assert session.get.call_count == 4

        # Persistent 503 exhaustion does NOT poison the cache
        session.get.side_effect = [resp_503, resp_503, resp_503, resp_503]
        assert src.list_recommendations("proj-transient", "global") == []
        assert ("proj-transient", "global") not in src._cache


class TestRollupEnrichment:
    """UT-4: Enriching DailyRollup records with tri-state boolean semantics."""

    def test_enrich_rollups_subset_preserves_tristate_none_for_unmatched(self) -> None:
        row_matched = _make_rollup(
            quota_metric="compute.googleapis.com/cpus_per_vm_family/C4",
            limit_name="CPUS-PER-VM-FAMILY-per-project-region/C4",
            location="us-central1",
        )
        row_fixed_inactive = _make_rollup(
            service="iam.googleapis.com",
            quota_metric="iam.googleapis.com/service_accounts",
            limit_name="ServiceAccountsPerProject",
            location="global",
        )
        row_unmatched = _make_rollup(
            quota_metric="compute.googleapis.com/SSD_TOTAL_GB",
            limit_name="SSD-TOTAL-GB-per-project-region",
            location="us-west1",
        )

        recs = [
            QuotaRecommendation(
                project_id="proj-a",
                service="compute.googleapis.com",
                quota_metric="compute.googleapis.com/cpus_per_vm_family/C4",
                limit_name="CPUS-PER-VM-FAMILY-per-project-region/C4",
                location="us-central1",
                has_active_recommendation=True,
                current_limit=128,
                is_auto_adjustable=True,
                allows_quota_increase_request=True,
            ),
            QuotaRecommendation(
                project_id="proj-a",
                service="iam.googleapis.com",
                quota_metric="iam.googleapis.com/service_accounts",
                limit_name="",  # Omitted limit_name falls back to (project, metric, location)
                location="global",
                has_active_recommendation=False,
                current_limit=100,
                is_auto_adjustable=False,
                allows_quota_increase_request=False,
                state="DISMISSED",
            ),
        ]

        matched_count = enrich_rollups_with_recommendations(
            [row_matched, row_fixed_inactive, row_unmatched], recs
        )
        assert matched_count == 2

        assert row_matched.has_active_recommendation is True
        assert row_matched.is_auto_adjustable is True
        assert row_matched.allows_quota_increase_request is True

        assert row_fixed_inactive.has_active_recommendation is False
        assert row_fixed_inactive.is_auto_adjustable is False
        assert row_fixed_inactive.allows_quota_increase_request is False

        # Unmatched row MUST retain None (not False!) for tri-state booleans
        assert row_unmatched.has_active_recommendation is False
        assert row_unmatched.is_auto_adjustable is None
        assert row_unmatched.allows_quota_increase_request is None

    def test_merge_rec_prefers_active_and_isolates_distinct_limit_names(self) -> None:
        # Two rollups sharing the same metric & location but with different limit_names
        row_per_day = _make_rollup(
            service="dns.googleapis.com",
            quota_metric="dns.googleapis.com/default",
            limit_name="DefaultPerDayPerProject",
            location="global",
        )
        row_per_min = _make_rollup(
            service="dns.googleapis.com",
            quota_metric="dns.googleapis.com/default",
            limit_name="DefaultPerMinutePerProject",
            location="global",
        )
        # First an inactive recommendation, then an active recommendation for DefaultPerDayPerProject
        recs = [
            QuotaRecommendation(
                project_id="proj-a",
                service="dns.googleapis.com",
                quota_metric="dns.googleapis.com/default",
                limit_name="DefaultPerDayPerProject",
                location="global",
                has_active_recommendation=False,
                current_limit=10000,
                is_auto_adjustable=False,
                allows_quota_increase_request=True,
                state="DISMISSED",
            ),
            QuotaRecommendation(
                project_id="proj-a",
                service="dns.googleapis.com",
                quota_metric="dns.googleapis.com/default",
                limit_name="DefaultPerDayPerProject",
                location="global",
                has_active_recommendation=True,
                current_limit=None,
                is_auto_adjustable=True,
                allows_quota_increase_request=None,
                state="ACTIVE",
            ),
        ]
        matched = enrich_rollups_with_recommendations([row_per_day, row_per_min], recs)
        assert matched == 1
        assert row_per_day.has_active_recommendation is True
        # Preferred from ACTIVE rec:
        assert row_per_day.is_auto_adjustable is True
        # Inherited from secondary rec since primary had None:
        assert row_per_day.allows_quota_increase_request is True

        # row_per_min has a different limit_name and must NOT match DefaultPerDayPerProject!
        assert row_per_min.has_active_recommendation is False
        assert row_per_min.is_auto_adjustable is None
        assert row_per_min.allows_quota_increase_request is None

        # If an unscoped recommendation (limit_name="") also arrives for the same metric,
        # it must not be shadowed by the scoped DefaultPerDayPerProject entry and should
        # enrich row_per_min as a fallback.
        recs_with_unscoped = [
            *recs,
            QuotaRecommendation(
                project_id="proj-a",
                service="dns.googleapis.com",
                quota_metric="dns.googleapis.com/default",
                limit_name="",
                location="global",
                has_active_recommendation=False,
                current_limit=500,
                is_auto_adjustable=False,
                allows_quota_increase_request=False,
                state="DISMISSED",
            ),
        ]
        matched_both = enrich_rollups_with_recommendations(
            [row_per_day, row_per_min], recs_with_unscoped
        )
        assert matched_both == 2
        assert row_per_day.has_active_recommendation is True
        assert row_per_min.has_active_recommendation is False
        assert row_per_min.is_auto_adjustable is False
        assert row_per_min.allows_quota_increase_request is False

        # Also verify malformed raw recommendations return None cleanly
        assert _parse_recommendation({}, project_id="proj-a") is None
        assert _parse_recommendation({"content": {}}, project_id="proj-a") is None
        assert (
            _parse_recommendation(
                {"content": {"overview": {"metric": "   "}}}, project_id="proj-a"
            )
            is None
        )

    def test_cli_enrich_rollups_queries_active_locations_plus_global(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sample = UsageSample(
            key=UsageKey(
                project_id="proj-a",
                service="compute.googleapis.com",
                quota_metric="compute.googleapis.com/cpus",
                location="us-central1",
            ),
            observed_at=COLLECTED_AT,
            value=90.0,
            window_seconds=None,
        )
        bundle = UsageBundle(
            allocation_peaks=[sample], rate_daily_totals=[], rate_minute_peaks=[]
        )
        defs = {
            ("proj-a", "compute.googleapis.com"): [
                QuotaDefinition(
                    service="compute.googleapis.com",
                    quota_id="CPUS-per-project-region",
                    quota_metric="compute.googleapis.com/cpus",
                    quota_class=QuotaClass.ALLOCATION,
                    interval_seconds=None,
                    interval_source=IntervalSource.NOT_APPLICABLE,
                    scope=LimitScope.REGION,
                    values_by_location={"us-central1": 100},
                )
            ]
        }
        rows = build_rollups(bundle, defs)
        queried_pairs: list[tuple[str, str]] = []

        class FakeRecommender:
            def __init__(self, *, billing_project: str) -> None:
                self.billing_project = billing_project

            def list_recommendations(
                self, project_id: str, location: str
            ) -> list[QuotaRecommendation]:
                queried_pairs.append((project_id, location))
                if location == "us-central1":
                    return [
                        QuotaRecommendation(
                            project_id=project_id,
                            service="compute.googleapis.com",
                            quota_metric="compute.googleapis.com/cpus",
                            limit_name="CPUS-per-project-region",
                            location="us-central1",
                            has_active_recommendation=True,
                            is_auto_adjustable=True,
                            allows_quota_increase_request=True,
                        )
                    ]
                return []

        monkeypatch.setattr(cli, "RecommenderSource", FakeRecommender)
        recs = cli.enrich_rollups(rows, bundle, billing_project="host-proj", max_workers=2)
        assert sorted(queried_pairs) == [("proj-a", "global"), ("proj-a", "us-central1")]
        assert len(recs) == 1
        assert rows[0].has_active_recommendation is True
        assert rows[0].is_auto_adjustable is True
        assert rows[0].allows_quota_increase_request is True


class TestSinkAndViewsContract:
    """UT-5, IT-1, IT-2: BigQuery schema evolution, JSON serialization, and SQL views."""

    def test_bigquery_ensure_table_evolves_three_recommender_columns_and_serializes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from google.cloud import bigquery

        fake_client = MagicMock()
        # Simulate an existing quota_daily table lacking the 3 new recommender columns
        legacy_schema = [
            f
            for f in SCHEMA
            if f.name
            not in {
                "has_active_recommendation",
                "is_auto_adjustable",
                "allows_quota_increase_request",
            }
        ]
        existing_table = MagicMock()
        existing_table.schema = legacy_schema
        fake_client.create_table.return_value = existing_table

        monkeypatch.setattr(
            "collector.sinks.bigquery.bigquery.Client", lambda **_kw: fake_client
        )
        sink = BigQuerySink("host-proj", "quota_monitoring", location="US")
        sink.ensure_table()

        fake_client.update_table.assert_called_once_with(existing_table, ["schema"])
        updated_names = [f.name for f in existing_table.schema]
        for col in (
            "has_active_recommendation",
            "is_auto_adjustable",
            "allows_quota_increase_request",
        ):
            assert col in updated_names
            field = next(f for f in existing_table.schema if f.name == col)
            assert field.field_type == "BOOL"
            assert field.mode == "NULLABLE"

        row = _make_rollup()
        row.has_active_recommendation = True
        row.is_auto_adjustable = False
        row.allows_quota_increase_request = True
        payload = _to_json(
            row,
            COLLECTED_AT,
            Placement(
                org_id="900",
                folder_id="500",
                project_number="101",
                quota_adjuster_enabled=True,
            ),
        )
        assert payload["has_active_recommendation"] is True
        assert payload["is_auto_adjustable"] is False
        assert payload["allows_quota_increase_request"] is True

        # Unmatched row serializes None for tri-state booleans
        unmatched = _make_rollup()
        unmatched_payload = _to_json(unmatched, COLLECTED_AT, None)
        assert unmatched_payload["has_active_recommendation"] is False
        assert unmatched_payload["is_auto_adjustable"] is None
        assert unmatched_payload["allows_quota_increase_request"] is None
        assert isinstance(bigquery.SchemaField("is_auto_adjustable", "BOOL"), object)

    def test_sql_views_project_recommender_fields_and_preserve_hierarchy_grain(
        self,
    ) -> None:
        defs = _definitions("host-proj.quota_monitoring.quota_daily")
        risk_sql = defs["quota_risk"]
        assert (
            "COALESCE(l.has_active_recommendation, FALSE) AS has_active_recommendation"
            in risk_sql
        )
        assert "l.is_auto_adjustable" in risk_sql
        assert "l.allows_quota_increase_request" in risk_sql

        hierarchy_sql = defs["quota_hierarchy"]
        assert "COUNTIF(has_active_recommendation) AS recommended_quotas" in hierarchy_sql
        assert "GROUP BY org_id, folder_id, project_id" in hierarchy_sql
        assert "GROUP BY org_id, folder_id, project_id, service" not in hierarchy_sql


class TestDashboardRecommendedFilterAndAlertBuilder:
    """IT-3 & IT-4: Dual-path recommended_only filtering and Detail Drawer alert builder."""

    def test_repository_recommended_only_in_memory_and_sql_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clear_cache()
        monkeypatch.setattr("dashboard.queries.bigquery.Client", lambda **_kw: MagicMock())
        r = Repository(project="host-proj", dataset="quota_monitoring", location="US")

        sample_rows = [
            {
                "project_id": "proj-a",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/cpus_per_vm_family/C4",
                "limit_name": "CPUS-PER-VM-FAMILY-per-project-region/C4",
                "location": "us-central1",
                "peak_ratio_30d": 0.92,
                "peak_ratio_7d": 0.88,
                "has_active_recommendation": True,
                "is_auto_adjustable": True,
                "allows_quota_increase_request": True,
                "last_seen": DAY,
            },
            {
                "project_id": "proj-a",
                "service": "iam.googleapis.com",
                "quota_metric": "iam.googleapis.com/service_accounts",
                "limit_name": "ServiceAccountsPerProject",
                "location": "global",
                "peak_ratio_30d": 0.40,
                "peak_ratio_7d": 0.40,
                "has_active_recommendation": False,
                "is_auto_adjustable": None,
                "allows_quota_increase_request": False,
                "last_seen": DAY,
            },
        ]
        monkeypatch.setattr(r, "_all_risk", lambda: sample_rows)
        monkeypatch.setattr(r, "_all_quality_by_project", list)

        # 1. In-memory path (< RISK_CACHE_LIMIT)
        rec_rows = r.risk(recommended_only=True, allowed_projects={"proj-a"})
        assert len(rec_rows) == 1
        assert rec_rows[0]["quota_metric"] == "compute.googleapis.com/cpus_per_vm_family/C4"
        summary = r.summary(allowed_projects={"proj-a"})
        assert summary["tracked"] == 2
        assert summary["recommended"] == 1
        facets = r.facets(allowed_projects={"proj-a"})
        by_metric = {f["m"]: f for f in facets}
        assert by_metric["compute.googleapis.com/cpus_per_vm_family/C4"]["rec"] == 1
        assert by_metric["iam.googleapis.com/service_accounts"]["rec"] == 0

        # 2. BigQuery SQL fallback path (>= RISK_CACHE_LIMIT)
        clear_cache()
        monkeypatch.setattr("dashboard.queries.RISK_CACHE_LIMIT", 2)
        executed_sql: list[str] = []

        def fake_rows(sql: str, params: list | None = None) -> list[dict]:
            del params
            executed_sql.append(sql)
            if "GROUP BY project_id, service, quota_metric" in sql:
                return [
                    {
                        "project_id": "proj-a",
                        "service": "compute.googleapis.com",
                        "quota_metric": "compute.googleapis.com/cpus_per_vm_family/C4",
                        "quota_count": 1,
                        "recommended_count": 1,
                        "critical_count": 1,
                        "warning_count": 0,
                        "max_ratio_30d": 0.92,
                        "last_seen": DAY,
                    }
                ]
            if "has_active_recommendation = TRUE" in sql:
                return [sample_rows[0]]
            return []

        monkeypatch.setattr(r, "_rows", fake_rows)
        fallback_rec = r.risk(recommended_only=True, allowed_projects={"proj-a"})
        assert len(fallback_rec) == 1
        assert any("has_active_recommendation = TRUE" in s for s in executed_sql)
        fallback_summary = r.summary(allowed_projects={"proj-a"})
        assert fallback_summary["recommended"] == 1

    def _mock_risk_row(self) -> dict:
        return {
            "project_id": "proj-1",
            "service": "compute.googleapis.com",
            "quota_metric": "compute.googleapis.com/cpus_per_vm_family/C4",
            "limit_name": "CPUS-PER-VM-FAMILY-per-project-region/C4",
            "location": "us-central1",
            "quota_class": "ALLOCATION",
            "interval_seconds": None,
            "quota_adjuster_enabled": True,
            "has_active_recommendation": True,
            "is_auto_adjustable": True,
            "allows_quota_increase_request": False,
            "is_unlimited": False,
            "limit_value": 128,
            "peak_usage_7d": 96,
            "peak_ratio_7d": 0.75,
            "peak_ratio_30d": 0.90,
        }

    def test_api_risk_and_serialise_risk_row_tristate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dashboard.authz import AuthzContext

        monkeypatch.setattr(
            "dashboard.app._require_caller",
            lambda _req: CallerIdentity(email="viewer@example.com", auth_source="iap"),
        )
        fake_repo = MagicMock()
        fake_repo.risk.return_value = [self._mock_risk_row()]
        monkeypatch.setattr("dashboard.app.repo", lambda: fake_repo)
        monkeypatch.setattr(
            "dashboard.app._resolve_authz",
            lambda caller, _r: AuthzContext(
                email=caller.email,
                auth_source="iap",
                permission="cloudquotas.quotaInfos.list",
                allowed_projects=frozenset({"proj-1"}),
                total_projects=1,
            ),
        )

        req = Request({"type": "http", "method": "GET", "path": "/api/risk", "headers": []})
        res = api_risk(req, recommended_only=True)
        fake_repo.risk.assert_called_once()
        assert fake_repo.risk.call_args.kwargs["recommended_only"] is True
        assert res["count"] == 1
        row = res["rows"][0]
        assert row["has_active_recommendation"] is True
        assert row["is_auto_adjustable"] == "TRUE"
        assert row["allows_quota_increase_request"] == "FALSE"

        unmatched_serialised = _serialise_risk_row(
            {
                "project_id": "proj-1",
                "service": "compute.googleapis.com",
                "quota_metric": "compute.googleapis.com/cpus",
                "has_active_recommendation": False,
                "is_auto_adjustable": None,
                "allows_quota_increase_request": None,
            }
        )
        assert unmatched_serialised["has_active_recommendation"] is False
        assert unmatched_serialised["is_auto_adjustable"] == "UNKNOWN"
        assert unmatched_serialised["allows_quota_increase_request"] == "UNKNOWN"

    def test_alert_builder_template_contract(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        html = (root / "dashboard" / "templates" / "index.html").read_text()
        alerts_js = (root / "dashboard" / "static" / "alerts.js").read_text()
        for attr in ("data-recommended", "data-auto-adjustable", "data-allows-qir"):
            assert attr in html
        # Legacy client-side PromQL / gcloud-alpha builders are retired in favor of
        # server-generated payloads from collector/alerts.py via /api/alerts/context.
        assert "buildQuotaPromQL" not in html
        assert "buildGcloudAlertCommand" not in html
        assert "gcloud alpha" not in html
        assert "QmsAlerts.loadDrawerAlertContext" in html
        assert "gcloud alpha" not in alerts_js

    def test_index_ssr_renders_recommender_and_fixed_limit_badges(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dashboard.app import index as index_route
        from dashboard.authz import AuthzContext

        monkeypatch.setattr(
            "dashboard.app._require_caller",
            lambda _req: CallerIdentity(email="viewer@example.com", auth_source="iap"),
        )
        fake_repo = MagicMock()
        fake_repo.snapshot.return_value = {
            "summary": {
                "tracked": 2,
                "recommended": 1,
                "critical": 1,
                "warning": 0,
                "projects": 1,
                "services": 2,
                "last_seen": DAY,
                "excluded": 0,
            },
            "facets": [
                {
                    "p": "proj-1",
                    "s": "compute.googleapis.com",
                    "m": "compute.googleapis.com/cpus_per_vm_family/C4",
                    "c": 1,
                    "rec": 1,
                    "r": 0.90,
                }
            ],
            "risk": [
                self._mock_risk_row(),
                {
                    "project_id": "proj-1",
                    "service": "compute.googleapis.com",
                    "quota_metric": "compute.googleapis.com/cpus",
                    "limit_name": "CPUS-per-project-region",
                    "location": "us-central1",
                    "quota_class": "ALLOCATION",
                    "interval_seconds": None,
                    "quota_adjuster_enabled": False,
                    "has_active_recommendation": False,
                    "is_auto_adjustable": None,
                    "allows_quota_increase_request": None,
                    "is_unlimited": False,
                    "limit_value": 100,
                    "peak_usage_7d": 20,
                    "peak_ratio_7d": 0.20,
                    "peak_ratio_30d": 0.20,
                },
            ],
            "movers": [],
            "hierarchy": [
                {
                    "org_id": "900",
                    "folder_id": "500",
                    "project_id": "proj-1",
                    "quota_adjuster_enabled": True,
                    "quotas_tracked": 2,
                    "recommended_quotas": 1,
                    "critical_30d": 1,
                    "warning_30d": 0,
                    "worst_30d": 0.90,
                }
            ],
            "quality": [],
            "freshness": {"collected_at": COLLECTED_AT, "latest_day": DAY, "rows_total": 2},
        }
        fake_repo.project = "host-proj"
        fake_repo.dataset = "quota_monitoring"
        monkeypatch.setattr("dashboard.app.repo", lambda: fake_repo)
        monkeypatch.setattr(
            "dashboard.app._resolve_authz",
            lambda caller, _r: AuthzContext(
                email=caller.email,
                auth_source="iap",
                permission="cloudquotas.quotaInfos.list",
                allowed_projects=frozenset({"proj-1"}),
                total_projects=1,
            ),
        )

        ssr_resp = index_route(
            Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
            min_ratio=0.0,
            project_id="",
            service="",
            quota_metric="",
            recommended_only=True,
            limit=500,
        )
        ssr_body = bytes(ssr_resp.body).decode("utf-8")
        assert 'data-recommended="TRUE"' in ssr_body
        assert 'data-auto-adjustable="TRUE"' in ssr_body
        assert 'data-allows-qir="FALSE"' in ssr_body
        assert 'data-allows-qir="UNKNOWN"' in ssr_body
        assert "Active Assist" in ssr_body
        assert "Fixed Limit" in ssr_body
        assert "recommendedOnly: true" in ssr_body
        assert "CUSTOM_DIM_METRICS" not in ssr_body
        assert "/static/alerts.js" in ssr_body
        assert (
            "<th>Recommended</th>" in ssr_body or 'class="num-col">Recommended</th>' in ssr_body
        )

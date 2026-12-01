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

"""Command line entry point.

Three subcommands:

``collect``  -- daily run: gather usage + limits, roll up, write to BigQuery.
``backfill`` -- same, over a wider window, for first-time setup.
``verify``   -- print the full derivation for a sample of quotas so a human can
                reconcile them against the Cloud Console. This exists because
                the previous generation of this tool published wrong numbers
                confidently and nobody could tell where they came from.
"""

from __future__ import annotations

import argparse
import datetime as dt
import logging
import os
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

from .model import DailyRollup, QuotaDefinition
from .rollup import UsageBundle, build_rollups
from .sinks.bigquery import Placement
from .sources.cloud_quotas import CloudQuotasSource
from .sources.hierarchy import HierarchySource
from .sources.monitoring import MonitoringSource
from .sources.recommender import (
    QuotaRecommendation,
    RecommenderSource,
    enrich_rollups_with_recommendations,
)

_LOG = logging.getLogger("qms")
DEFAULT_COLLECTOR_WORKERS = int(os.environ.get("QMS_COLLECTOR_WORKERS", "8"))


def utc_midnight(offset_days: int = 0) -> dt.datetime:
    today = dt.datetime.now(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - dt.timedelta(days=offset_days)


def _collect_project_monitoring(
    project_id: str,
    *,
    start: dt.datetime,
    end: dt.datetime,
) -> tuple[list, list, list]:
    """Collect allocation, daily rate, and minute rate usage for a single project."""
    _LOG.info("collecting %s", project_id)
    monitoring = MonitoringSource(project_id)
    try:
        alloc = monitoring.allocation_daily_peaks(start=start, end=end)
        r_daily = monitoring.rate_daily_totals(start=start, end=end)
        r_min = monitoring.rate_minute_peaks(start=start, end=end)
        return alloc, r_daily, r_min
    except Exception as exc:  # noqa: BLE001 - see below
        # Intentionally broad. In an org-wide sweep a single project with a
        # transient API error, a missing API, or a permissions gap must not
        # abort collection for every other project.
        _LOG.error("monitoring read failed for %s: %s", project_id, exc)
        return [], [], []


def _parallel_map(fn, items: list, *, max_workers: int | None = None) -> list:
    """Execute ``fn`` over ``items`` using a bounded thread pool when concurrency > 1."""
    if not items:
        return []
    workers = max(1, max_workers if max_workers is not None else DEFAULT_COLLECTOR_WORKERS)
    if len(items) <= 1 or workers == 1:
        return [fn(item) for item in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        futs = [pool.submit(fn, item) for item in items]
        return [fut.result() for fut in futs]


def gather(
    *,
    projects: list[str],
    billing_project: str,
    days: int,
    max_workers: int | None = None,
) -> tuple[UsageBundle, dict[tuple[str, str], list[QuotaDefinition]]]:
    end = utc_midnight()
    start = utc_midnight(days)

    quotas = CloudQuotasSource(billing_project=billing_project)
    allocation: list = []
    rate_daily: list = []
    rate_minute: list = []
    definitions: dict[tuple[str, str], list[QuotaDefinition]] = {}

    per_project_results = _parallel_map(
        lambda pid: _collect_project_monitoring(pid, start=start, end=end),
        projects,
        max_workers=max_workers,
    )

    for alloc, r_daily, r_min in per_project_results:
        allocation.extend(alloc)
        rate_daily.extend(r_daily)
        rate_minute.extend(r_min)

    bundle = UsageBundle(allocation, rate_daily, rate_minute)

    # Usage-driven fan-out: ask Cloud Quotas only about services that actually
    # showed usage in the window. Deriving the service list from the samples
    # just collected -- rather than a separate instant query -- avoids both an
    # extra round trip and a silent mismatch: an instant query only looks back
    # five minutes, and these metrics are written sporadically enough that it
    # routinely returns nothing.
    # CloudQuotasSource enforces a thread-safe 14 RPS token bucket so concurrent
    # workers stay well below the 1,200 RPM ReadRequestsPerMinute quota.
    pairs = sorted(active_services(bundle))
    pair_defs = _parallel_map(
        lambda pair: quotas.list_quota_infos(f"projects/{pair[0]}", pair[1]),
        pairs,
        max_workers=max_workers,
    )
    for key, defs in zip(pairs, pair_defs, strict=False):
        definitions[key] = defs

    _LOG.info(
        "fetched %d quota definitions across %d (project, service) pairs",
        sum(len(v) for v in definitions.values()),
        len(definitions),
    )
    return bundle, definitions


def active_services(bundle: UsageBundle) -> set[tuple[str, str]]:
    """``(project_id, service)`` pairs present anywhere in the collected usage."""
    pairs: set[tuple[str, str]] = set()
    for samples in (
        bundle.allocation_peaks,
        bundle.rate_daily_totals,
        bundle.rate_minute_peaks,
    ):
        for sample in samples:
            pairs.add((sample.key.project_id, sample.key.service))
    return pairs


def active_locations(bundle: UsageBundle) -> set[tuple[str, str]]:
    """``(project_id, location)`` pairs present in collected usage, plus ``global`` per project."""
    pairs: set[tuple[str, str]] = set()
    for samples in (
        bundle.allocation_peaks,
        bundle.rate_daily_totals,
        bundle.rate_minute_peaks,
    ):
        for sample in samples:
            loc = (sample.key.location or "global").strip() or "global"
            pairs.add((sample.key.project_id, loc))
            pairs.add((sample.key.project_id, "global"))
    return pairs


def enrich_rollups(
    rows: list[DailyRollup],
    bundle: UsageBundle,
    *,
    billing_project: str,
    max_workers: int | None = None,
) -> list[QuotaRecommendation]:
    """Fetch Service Limit (Quota) Recommender insights for active ``(project_id, location)`` pairs
    and enrich ``DailyRollup`` rows in place."""
    if not rows:
        return []
    loc_pairs = sorted(active_locations(bundle))
    if not loc_pairs:
        return []

    recommender = RecommenderSource(billing_project=billing_project)
    recommendations: list[QuotaRecommendation] = []
    for batch in _parallel_map(
        lambda pair: recommender.list_recommendations(pair[0], pair[1]),
        loc_pairs,
        max_workers=max_workers,
    ):
        recommendations.extend(batch)

    matched = enrich_rollups_with_recommendations(rows, recommendations)
    _LOG.info(
        "fetched %d quota recommendations across %d (project, location) pairs (%d rollup rows matched)",
        len(recommendations),
        len(loc_pairs),
        matched,
    )
    return recommendations


def enrich_placements(
    projects: list[str],
    placements: dict[str, Placement],
    *,
    billing_project: str,
    max_workers: int | None = None,
) -> dict[str, Placement]:
    """Attach read-only ``quota_adjuster_enabled`` status to each project's placement."""
    quotas = CloudQuotasSource(billing_project=billing_project)
    enriched: dict[str, Placement] = {}
    statuses = _parallel_map(
        lambda pid: quotas.get_quota_adjuster_enabled(f"projects/{pid}"),
        projects,
        max_workers=max_workers,
    )
    enabled_by_proj = dict(zip(projects, statuses, strict=False))

    for project_id in projects:
        base = placements.get(
            project_id,
            Placement(org_id=None, folder_id=None, project_number=None),
        )
        enriched[project_id] = Placement(
            org_id=base.org_id,
            folder_id=base.folder_id,
            project_number=base.project_number,
            quota_adjuster_enabled=enabled_by_proj.get(project_id),
        )
    return enriched


def _collect_enriched_rollups(
    args: argparse.Namespace,
) -> tuple[list[DailyRollup], dict[str, Placement]]:
    """Run the shared discovery -> usage -> definition -> rollup -> recommender pipeline."""
    projects, placements = resolve_projects(args)
    placements = enrich_placements(projects, placements, billing_project=args.billing_project)
    bundle, definitions = gather(
        projects=projects, billing_project=args.billing_project, days=args.days
    )
    rows = build_rollups(bundle, definitions)
    enrich_rollups(rows, bundle, billing_project=args.billing_project)
    return rows, placements


def cmd_collect(args: argparse.Namespace) -> int:
    from .alerts import DEFAULT_THRESHOLD, emit_alert_summary, evaluate_breaches

    rows, placements = _collect_enriched_rollups(args)
    _LOG.info("built %d rows", len(rows))
    summarise(rows, placements=placements)

    threshold = getattr(args, "alert_threshold", DEFAULT_THRESHOLD)
    breaches = evaluate_breaches(rows, threshold=threshold)
    emit_alert_summary(
        breaches,
        threshold=threshold,
        webhook_url=getattr(args, "alert_webhook_url", ""),
        dashboard_url=os.environ.get("QMS_DASHBOARD_URL", ""),
    )

    if args.dry_run:
        print("\n-- dry run, nothing written --")
        return 0

    from .sinks.bigquery import BigQuerySink

    sink = BigQuerySink(args.billing_project, args.dataset, location=args.bq_location)
    sink.ensure_table()
    sink.delete_days(sorted({row.usage_date_utc for row in rows}))
    sink.write(rows, collected_at=dt.datetime.now(dt.UTC), placements=placements)
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    """Print the full derivation of each ratio so it can be checked by hand."""
    rows, placements = _collect_enriched_rollups(args)

    latest: dict[tuple, DailyRollup] = {}
    for row in rows:
        key = row.key.as_tuple()
        if key not in latest or row.usage_date_utc > latest[key].usage_date_utc:
            latest[key] = row

    selected = sorted(
        latest.values(),
        key=lambda r: (r.peak_ratio is None, -(r.peak_ratio or 0)),
    )
    if args.filter:
        needle = args.filter.lower()
        selected = [
            r
            for r in selected
            if needle in r.key.quota_metric.lower() or needle in r.key.limit_name.lower()
        ]
    selected = selected[: args.limit]

    for row in selected:
        placement = placements.get(row.key.project_id)
        adj = placement.quota_adjuster_enabled if placement else None
        adj_str = "ENABLED" if adj is True else ("DISABLED" if adj is False else "unknown")
        print("=" * 78)
        print(f"{row.key.project_id}  {row.key.quota_metric}")
        print(f"  limit_name      : {row.key.limit_name or '(none found)'}")
        print(f"  location        : {row.key.location}")
        print(f"  quota class     : {row.quota_class.value}")
        print(f"  limit scope     : {row.scope.value}")
        print(f"  quota adjuster  : {adj_str}")
        print(
            f"  recommender     : active={row.has_active_recommendation}  "
            f"auto_adjustable={row.is_auto_adjustable}  "
            f"allows_qir={row.allows_quota_increase_request}"
        )
        print(
            f"  interval        : {row.interval_seconds}s (source: {row.interval_source.value})"
        )
        print(f"  window boundary : {row.window_boundary}")
        print(f"  date (UTC)      : {row.usage_date_utc}")
        print(f"  numerator (peak): {row.daily_peak_usage}")
        print(f"  numerator (curr): {row.current_usage}")
        print(f"  denominator     : {row.limit_value}  unlimited={row.is_unlimited}")
        ratio = row.peak_ratio
        print(f"  peak ratio      : {'n/a' if ratio is None else f'{ratio:.4%}'}")
        if row.flags:
            print(f"  flags           : {', '.join(f.value for f in row.flags)}")
        if not row.comparable:
            print("  -> no ratio published; see flags above")
    print("=" * 78)
    print(f"{len(selected)} shown of {len(latest)} buckets")
    summarise(rows, placements=placements)
    return 0


def summarise(
    rows: list[DailyRollup],
    *,
    placements: dict[str, Placement] | None = None,
) -> None:
    flag_counts: Counter[str] = Counter()
    for row in rows:
        for flag in row.flags:
            flag_counts[flag.value] += 1
    comparable = sum(1 for r in rows if r.comparable)
    recommended = sum(1 for r in rows if r.has_active_recommendation)

    print("\n-- data quality --")
    print(f"  rows            : {len(rows)}")
    print(f"  comparable      : {comparable}")
    print(f"  not comparable  : {len(rows) - comparable}")
    print(f"  recommended     : {recommended}")
    for flag, count in flag_counts.most_common():
        print(f"    {flag:<32} {count}")

    by_project: dict[str, int] = defaultdict(int)
    for row in rows:
        by_project[row.key.project_id] += 1
    print("  rows per project:")
    for project, count in sorted(by_project.items()):
        placement = (placements or {}).get(project)
        adj = placement.quota_adjuster_enabled if placement else None
        adj_tag = (
            " [adjuster: ON]" if adj is True else (" [adjuster: OFF]" if adj is False else "")
        )
        print(f"    {project:<40} {count}{adj_tag}")


def cmd_views(args: argparse.Namespace) -> int:
    """(Re)create the views the dashboard reads.

    Separate from ``collect`` because the two change on different schedules:
    the data is refreshed daily, the view definitions only when we change the
    SQL. Running it is cheap and idempotent, so the deploy does it every time.
    """
    from google.cloud import bigquery

    from .sinks.views import ensure_views

    client = bigquery.Client(project=args.billing_project, location=args.bq_location)
    created = ensure_views(client, args.billing_project, args.dataset)
    for name in created:
        print(f"  {args.billing_project}.{args.dataset}.{name}")
    print(f"{len(created)} views ready")
    return 0


def resolve_projects(args: argparse.Namespace) -> tuple[list[str], dict[str, Placement]]:
    """Return the projects to scan, plus where each one sits in the hierarchy.

    The placement map is what lets the dashboard roll up by folder and org. It
    is only available when we discovered the projects ourselves; an explicit
    ``--projects`` list tells us nothing about the tree, and walking it just to
    label two projects is not worth the API calls.
    """
    if args.projects:
        return args.projects, {}
    if args.organization:
        hierarchy = HierarchySource(billing_project=args.billing_project)
        nodes = hierarchy.walk(f"organizations/{args.organization}")
        _LOG.info("discovered %d active projects in org %s", len(nodes), args.organization)
        placements = {
            node.project_id: Placement(
                org_id=node.org_id,
                folder_id=node.folder_id,
                project_number=node.project_number,
            )
            for node in nodes
        }
        return [node.project_id for node in nodes], placements
    return [args.billing_project], {}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="qms", description=__doc__)
    parser.add_argument(
        "--billing-project",
        default=os.environ.get("QMS_PROJECT", ""),
        help="project hosting the dataset and billing the API calls",
    )
    parser.add_argument("--organization", default=os.environ.get("QMS_ORG", ""))
    parser.add_argument("--projects", nargs="*", default=None)
    parser.add_argument("--dataset", default=os.environ.get("QMS_DATASET", "quota_monitoring"))
    parser.add_argument(
        "--bq-location",
        default=os.environ.get("QMS_BQ_LOCATION", "US"),
        help="dataset location; cannot be changed after the dataset is created",
    )
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument(
        "--alert-threshold",
        type=float,
        default=float(os.environ.get("QMS_ALERT_THRESHOLD", "0.80")),
        help="utilization ratio (0..1) that triggers threshold summary logging / webhooks",
    )
    parser.add_argument(
        "--alert-webhook-url",
        default=os.environ.get("QMS_ALERT_WEBHOOK_URL", ""),
        help="optional Slack / Google Chat incoming webhook URL for daily >= threshold digest",
    )
    parser.add_argument("-v", "--verbose", action="store_true")

    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="collect and write to BigQuery")
    collect.add_argument("--dry-run", action="store_true")
    collect.set_defaults(func=cmd_collect, days=2)

    backfill = sub.add_parser("backfill", help="collect a wide window")
    backfill.add_argument("--dry-run", action="store_true")
    backfill.set_defaults(func=cmd_collect)

    verify = sub.add_parser("verify", help="print ratio derivations for reconciliation")
    verify.add_argument("--limit", type=int, default=20)
    verify.add_argument("--filter", default="")
    verify.set_defaults(func=cmd_verify)

    views = sub.add_parser("views", help="create or replace the dashboard's BigQuery views")
    views.set_defaults(func=cmd_views)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if not args.billing_project:
        parser.error("--billing-project (or QMS_PROJECT) is required")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

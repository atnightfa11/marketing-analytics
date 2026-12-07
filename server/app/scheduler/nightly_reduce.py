from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import math
import logging
import resource
import secrets
import sys
import time
from collections import defaultdict

from sqlalchemy import delete, func, select, text, tuple_, union
from sqlalchemy.ext.asyncio import AsyncSession

from ..breakdown_logic import (
    BREAKDOWN_DIMENSIONS,
    TIME_PARTING_DIMENSIONS,
    TIME_PARTING_STORAGE_DAY_TYPES,
    aggregate_reports_for_breakdown,
)
from ..config import get_settings
from ..engagement import engagement_totals
from ..hostnames import hostname_from_payload
from ..ldp.rr_decoder import confidence_interval, rr_unbiased_estimate, standard_error
from ..models import (
    BreakdownRollup,
    DashboardSite,
    DpWindow,
    LdpReport,
    RawReport,
    ReducerWatermark,
    ReducerRun,
    SegmentRollup,
    SiteEpsilonLog,
)
from ..segment_rollups import SEGMENT_VERSION, aggregate_reports_for_segments, segment_history_complete
from ..publication_mechanisms import (
    ENGAGEMENT_METRICS,
    LEGACY_OBSERVED_V1,
    OBSERVED_SESSION_METRICS,
    OBSERVED_V1,
    PRO_LDP_V1,
    PUBLICATION_MECHANISMS,
    STANDARD_DP_V1,
    legacy_publication_mechanism,
    window_publication_mechanism,
)

settings = get_settings()
REDUCER_VERSION = "rollups-v1"
logger = logging.getLogger(__name__)


async def _lock_site_day(session: AsyncSession, site_id: str, day: dt.date) -> None:
    if session.bind.dialect.name == "postgresql":
        key = int.from_bytes(hashlib.sha256(f"reduce:{site_id}:{day}".encode()).digest()[:8], "big", signed=True)
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _laplace_scale(epsilon: float) -> float:
    return 1.0 / max(epsilon, 1e-6)


def _laplace_variance(scale: float) -> float:
    # Laplace(0, b) variance is 2*b^2
    return 2.0 * (scale**2)


def _uniform_unit_interval(site_id: str, metric: str, window_start: dt.datetime, secret: str | None) -> float:
    # Use a keyed deterministic CSPRNG stream when a secret is configured so
    # noise is stable across reducer re-runs but still unpredictable externally.
    if secret:
        context = f"{site_id}|{metric}|{window_start.isoformat()}|standard-v1"
        digest = hmac.new(secret.encode("utf-8"), context.encode("utf-8"), hashlib.sha256).digest()
        raw = int.from_bytes(digest[:8], "big")
        # map to (0,1), avoiding exact endpoints
        return (raw + 0.5) / (2**64)

    # Fallback: true CSPRNG draw (non-deterministic across re-runs)
    raw = secrets.randbits(64)
    return (raw + 0.5) / (2**64)


def _laplace_noise(scale: float, site_id: str, metric: str, window_start: dt.datetime, secret: str | None) -> float:
    # Inverse CDF sampler for Laplace(0, scale)
    u = _uniform_unit_interval(site_id, metric, window_start, secret)
    if u < 0.5:
        return scale * math.log(2.0 * u)
    return -scale * math.log(2.0 * (1.0 - u))


def _resolve_day_window(
    *,
    days: int,
    start_day: dt.date | None,
    end_day: dt.date | None,
) -> tuple[dt.date, dt.date]:
    if start_day and end_day:
        return (start_day, end_day) if start_day <= end_day else (end_day, start_day)
    if start_day:
        return start_day, start_day
    if end_day:
        return end_day, end_day
    today = dt.datetime.now(dt.timezone.utc).date()
    window_days = max(1, days)
    # Include both sides of UTC for sites whose local date is already tomorrow.
    return today - dt.timedelta(days=window_days), today + dt.timedelta(days=1)


def _raw_report_value(report: RawReport) -> float:
    payload = report.payload if isinstance(report.payload, dict) else {}
    if report.kind == "revenue":
        try:
            return max(0.0, float(payload.get("value", 0.0)))
        except (TypeError, ValueError):
            return 0.0
    if payload.get("historical_import"):
        try:
            return max(0.0, float(payload.get("value", 0.0)))
        except (TypeError, ValueError):
            return 0.0
    return 1.0


def _bucket_start(timestamp: dt.datetime, bucket_minutes: int) -> dt.datetime:
    bucket_seconds = max(1, bucket_minutes) * 60
    ts = int(timestamp.replace(second=0, microsecond=0).timestamp())
    floored = ts - (ts % bucket_seconds)
    return dt.datetime.fromtimestamp(floored, tz=dt.timezone.utc)


def _day_start(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.timezone.utc)


def _event_timestamp(report: RawReport) -> dt.datetime:
    payload = report.payload if isinstance(report.payload, dict) else {}
    raw_value = payload.get("_client_timestamp")
    if isinstance(raw_value, str) and raw_value:
        try:
            parsed = dt.datetime.fromisoformat(raw_value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                return parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc)
        except ValueError:
            pass
    timestamp = report.server_received_at
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=dt.timezone.utc)
    return timestamp.astimezone(dt.timezone.utc)


def _split_inactivity_sessions(
    timestamps: list[dt.datetime],
    *,
    max_gap_seconds: int,
) -> list[list[dt.datetime]]:
    unique_timestamps = sorted(set(timestamps))
    if not unique_timestamps:
        return []
    sessions: list[list[dt.datetime]] = [[unique_timestamps[0]]]
    for timestamp in unique_timestamps[1:]:
        gap_seconds = (timestamp - sessions[-1][-1]).total_seconds()
        if gap_seconds > max_gap_seconds:
            sessions.append([timestamp])
        else:
            sessions[-1].append(timestamp)
    return sessions


def _rolling_session_counts(reports: list[RawReport]) -> tuple[float, int | None]:
    """Keep event totals unchanged; count conversions once per inactivity session.

    Missing identities or aggregate imports make the converted-session count
    unknowable for the whole day, rather than implying a zero conversion rate.
    """
    timestamps_by_identity: dict[str, list[dt.datetime]] = defaultdict(list)
    conversion_times_by_identity: dict[str, set[dt.datetime]] = defaultdict(set)
    fallback_sessions = 0.0
    complete = True
    for report in reports:
        payload = report.payload if isinstance(report.payload, dict) else {}
        if payload.get("historical_import"):
            complete = False
            if report.kind == "sessions":
                fallback_sessions += _raw_report_value(report)
            continue
        visitor_hmac = payload.get("_visitor_day_hmac")
        session_hmac = payload.get("_session_hmac")
        if isinstance(visitor_hmac, str) and visitor_hmac:
            identity = f"visitor:{visitor_hmac}"
        elif isinstance(session_hmac, str) and session_hmac:
            identity = f"session:{session_hmac}"
        else:
            complete = False
            if report.kind == "sessions":
                fallback_sessions += _raw_report_value(report)
            continue
        timestamp = _event_timestamp(report)
        timestamps_by_identity[identity].append(timestamp)
        if report.kind == "conversions":
            conversion_times_by_identity[identity].add(timestamp)

    max_gap_seconds = max(1, settings.SESSION_WINDOW_MINUTES) * 60
    identified_sessions = converted_sessions = 0
    for identity, timestamps in timestamps_by_identity.items():
        visits = _split_inactivity_sessions(timestamps, max_gap_seconds=max_gap_seconds)
        identified_sessions += len(visits)
        conversion_times = conversion_times_by_identity.get(identity)
        if conversion_times:
            converted_sessions += sum(any(timestamp in conversion_times for timestamp in visit) for visit in visits)
    return float(identified_sessions) + fallback_sessions, converted_sessions if complete else None


def _engagement_totals(reports: list[RawReport]) -> tuple[int, float, float]:
    events_by_visitor: dict[str, list[tuple[dt.datetime, str]]] = defaultdict(list)
    for report in reports:
        payload = report.payload if isinstance(report.payload, dict) else {}
        if payload.get("historical_import"):
            continue
        identity_hmac = payload.get("_visitor_day_hmac") or payload.get("_session_hmac")
        if not isinstance(identity_hmac, str) or not identity_hmac:
            continue
        events_by_visitor[identity_hmac].append((_event_timestamp(report), report.kind))

    bounced_sessions = 0.0
    visit_duration_seconds = 0.0
    session_count = 0
    max_gap_seconds = max(1, settings.SESSION_WINDOW_MINUTES) * 60
    for events in events_by_visitor.values():
        count, bounced, duration = engagement_totals(events, max_gap_seconds=max_gap_seconds)
        session_count += count
        bounced_sessions += bounced
        visit_duration_seconds += duration
    return session_count, bounced_sessions, visit_duration_seconds


def _coherent_traffic_values(
    pageviews: float,
    sessions: float,
    visitors: float,
) -> tuple[float, float, float]:
    """Project noisy traffic counts onto pageviews >= sessions >= visitors."""
    blocks: list[tuple[float, int]] = []
    for raw_value in (pageviews, sessions, visitors):
        blocks.append((max(0.0, float(raw_value)), 1))
        while len(blocks) >= 2 and blocks[-2][0] < blocks[-1][0]:
            right_value, right_weight = blocks.pop()
            left_value, left_weight = blocks.pop()
            weight = left_weight + right_weight
            blocks.append(
                (
                    (left_value * left_weight + right_value * right_weight) / weight,
                    weight,
                )
            )
    projected: list[float] = []
    for value, weight in blocks:
        projected.extend([value] * weight)
    return projected[0], projected[1], projected[2]


async def _upsert_window(
    session: AsyncSession,
    *,
    site_id: str,
    plan: str,
    metric: str,
    window_start: dt.datetime,
    window_end: dt.datetime,
    value: float,
    variance: float,
    publication_mechanism: str,
) -> None:
    se = standard_error(variance)
    ci80 = confidence_interval(value, se, 1.2816)
    ci95 = confidence_interval(value, se, 1.9599)
    existing = (
        await session.execute(
            select(DpWindow).where(
                DpWindow.site_id == site_id,
                DpWindow.plan == plan,
                DpWindow.metric == metric,
                DpWindow.window_start == window_start,
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.publication_mechanism = publication_mechanism
        existing.window_end = window_end
        existing.value = max(0.0, value)
        existing.variance = max(0.0, variance)
        existing.ci80_low = max(0.0, ci80[0])
        existing.ci80_high = max(0.0, ci80[1])
        existing.ci95_low = max(0.0, ci95[0])
        existing.ci95_high = max(0.0, ci95[1])
        return

    session.add(
        DpWindow(
            site_id=site_id,
            plan=plan,
            publication_mechanism=publication_mechanism,
            window_start=window_start,
            window_end=window_end,
            metric=metric,
            value=max(0.0, value),
            variance=max(0.0, variance),
            ci80_low=max(0.0, ci80[0]),
            ci80_high=max(0.0, ci80[1]),
            ci95_low=max(0.0, ci95[0]),
            ci95_high=max(0.0, ci95[1]),
        )
    )


async def _apply_standard_traffic_consistency(
    session: AsyncSession,
    *,
    site_id: str,
    day: dt.date,
) -> None:
    window_start = _day_start(day)
    rows = (
        await session.execute(
            select(DpWindow).where(
                DpWindow.site_id == site_id,
                DpWindow.plan == "standard",
                DpWindow.window_start == window_start,
                DpWindow.metric.in_(("pageviews", "sessions", "uniques")),
            )
        )
    ).scalars().all()
    by_metric = {row.metric: row for row in rows}
    if set(by_metric) != {"pageviews", "sessions", "uniques"}:
        return
    projected = _coherent_traffic_values(
        by_metric["pageviews"].value,
        by_metric["sessions"].value,
        by_metric["uniques"].value,
    )
    for metric, value in zip(("pageviews", "sessions", "uniques"), projected):
        row = by_metric[metric]
        row.value = value
        se = standard_error(row.variance)
        ci80 = confidence_interval(value, se, 1.2816)
        ci95 = confidence_interval(value, se, 1.9599)
        row.ci80_low = max(0.0, ci80[0])
        row.ci80_high = max(0.0, ci80[1])
        row.ci95_low = max(0.0, ci95[0])
        row.ci95_high = max(0.0, ci95[1])


async def _replace_breakdown_rollups(
    session: AsyncSession,
    *,
    site_id: str,
    plan: str,
    day: dt.date,
    reports: list[RawReport],
    site_timezone: str,
) -> int:
    await session.execute(
        delete(BreakdownRollup).where(
            BreakdownRollup.site_id == site_id,
            BreakdownRollup.plan == plan,
            BreakdownRollup.day == day,
        )
    )

    hostnames = sorted(
        {
            host
            for report in reports
            for host in [hostname_from_payload(report.payload if isinstance(report.payload, dict) else {})]
            if host
        }
    )
    hostname_scopes: list[tuple[str, str | None]] = [("", None)]
    hostname_scopes.extend((hostname, hostname) for hostname in hostnames)

    inserted = 0
    now = dt.datetime.now(dt.timezone.utc)
    for hostname_scope, hostname_filter in hostname_scopes:
        for dimension in BREAKDOWN_DIMENSIONS:
            storage_day_types = (
                TIME_PARTING_STORAGE_DAY_TYPES if dimension in TIME_PARTING_DIMENSIONS else ("all",)
            )
            for day_type in storage_day_types:
                buckets = aggregate_reports_for_breakdown(
                    reports=reports,
                    dimension=dimension,
                    site_timezone=site_timezone,
                    hostname_filter=hostname_filter,
                    day_type=day_type,
                )
                for label, metrics in buckets.items():
                    for metric, value in metrics.items():
                        if value <= 0:
                            continue
                        session.add(
                            BreakdownRollup(
                                site_id=site_id,
                                plan=plan,
                                day=day,
                                dimension=dimension,
                                hostname=hostname_scope,
                                day_type=day_type,
                                label=label,
                                metric=metric,
                                value=value,
                                updated_at=now,
                            )
                        )
                        inserted += 1
                        if inserted % settings.REDUCER_WRITE_BATCH_SIZE == 0:
                            await session.flush()
    return inserted


async def _replace_segment_rollups(
    session: AsyncSession,
    *,
    site_id: str,
    plan: str,
    day: dt.date,
    reports: list[RawReport],
) -> int:
    await session.execute(
        delete(SegmentRollup).where(
            SegmentRollup.site_id == site_id,
            SegmentRollup.plan == plan,
            SegmentRollup.day == day,
        )
    )

    max_gap_seconds = max(1, settings.SESSION_WINDOW_MINUTES) * 60
    buckets = aggregate_reports_for_segments(reports, max_gap_seconds=max_gap_seconds)
    now = dt.datetime.now(dt.timezone.utc)
    inserted = 0
    for key, metrics in buckets.items():
        for metric, value in metrics.items():
            if value <= 0:
                continue
            session.add(
                SegmentRollup(
                    site_id=site_id,
                    plan=plan,
                    day=day,
                    metric=metric,
                    value=value,
                    updated_at=now,
                    **key.as_model_kwargs(),
                )
            )
            inserted += 1
            if inserted % settings.REDUCER_WRITE_BATCH_SIZE == 0:
                await session.flush()
    return inserted


async def _count_dp_windows_for_day(
    session: AsyncSession,
    *,
    site_id: str,
    plan: str,
    day: dt.date,
) -> int:
    rows = (
        await session.execute(
            select(DpWindow).where(
                DpWindow.site_id == site_id,
                DpWindow.plan == plan,
                DpWindow.window_start >= _day_start(day),
                DpWindow.window_start < _day_start(day + dt.timedelta(days=1)),
            )
        )
    ).scalars().all()
    return len(rows)


async def _mark_reducer_success(
    session: AsyncSession,
    *,
    site_id: str,
    plan: str,
    day: dt.date,
    raw_report_count: int,
    dp_window_count: int,
    breakdown_rollup_count: int,
    segment_rollup_count: int,
    segment_coverage_complete: bool,
    reduced_at: dt.datetime,
    publication_mechanism: str,
) -> None:
    existing = (
        await session.execute(
            select(ReducerWatermark).where(
                ReducerWatermark.site_id == site_id,
                ReducerWatermark.plan == plan,
                ReducerWatermark.day == day,
                ReducerWatermark.reducer_version == REDUCER_VERSION,
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.publication_mechanism = publication_mechanism
        existing.status = "success"
        existing.raw_report_count = raw_report_count
        existing.dp_window_count = dp_window_count
        existing.breakdown_rollup_count = breakdown_rollup_count
        existing.segment_version = SEGMENT_VERSION
        existing.segment_rollup_count = segment_rollup_count
        existing.segment_coverage_complete = segment_coverage_complete
        existing.reduced_at = reduced_at
        existing.raw_purged_at = None
        existing.error = None
        return

    session.add(
        ReducerWatermark(
            site_id=site_id,
            plan=plan,
            day=day,
            reducer_version=REDUCER_VERSION,
            publication_mechanism=publication_mechanism,
            status="success",
            raw_report_count=raw_report_count,
            dp_window_count=dp_window_count,
            breakdown_rollup_count=breakdown_rollup_count,
            segment_version=SEGMENT_VERSION,
            segment_rollup_count=segment_rollup_count,
            segment_coverage_complete=segment_coverage_complete,
            reduced_at=reduced_at,
            raw_purged_at=None,
            error=None,
        )
    )


async def purge_reduced_raw_reports(
    session: AsyncSession,
    *,
    now: dt.datetime | None = None,
) -> int:
    if not settings.RAW_REPORT_PURGE_ENABLED:
        return 0

    effective_now = now or dt.datetime.now(dt.timezone.utc)
    retention_hours = max(0, settings.RAW_REPORT_RETENTION_HOURS)
    cutoff = effective_now - dt.timedelta(hours=retention_hours)
    watermarks = (
        await session.execute(
            select(ReducerWatermark).where(
                ReducerWatermark.reducer_version == REDUCER_VERSION,
                ReducerWatermark.status == "success",
                ReducerWatermark.raw_purged_at.is_(None),
                ReducerWatermark.dp_window_count > 0,
                ReducerWatermark.breakdown_rollup_count > 0,
                ReducerWatermark.segment_version == SEGMENT_VERSION,
                ReducerWatermark.segment_rollup_count.is_not(None),
                ReducerWatermark.reduced_at <= cutoff,
            )
        )
    ).scalars().all()
    if not settings.FREE_RAW_PURGE_ENABLED:
        watermarks = [watermark for watermark in watermarks if watermark.plan == "standard"]

    deleted_total = 0
    for watermark in watermarks:
        await _lock_site_day(session, watermark.site_id, watermark.day)
        await session.refresh(watermark)
        if watermark.raw_purged_at is not None or watermark.reduced_at.replace(tzinfo=dt.timezone.utc) > cutoff:
            continue
        if watermark.plan == "pro":
            continue
        current_count = await session.scalar(select(func.count()).select_from(RawReport).where(
            RawReport.site_id == watermark.site_id, RawReport.day == watermark.day,
        ))
        if current_count != watermark.raw_report_count:
            continue
        stored_windows = await _count_dp_windows_for_day(session, site_id=watermark.site_id,
                                                       plan=watermark.plan, day=watermark.day)
        stored_breakdowns = await session.scalar(select(func.count()).select_from(BreakdownRollup).where(
            BreakdownRollup.site_id == watermark.site_id, BreakdownRollup.plan == watermark.plan,
            BreakdownRollup.day == watermark.day,
        ))
        stored_segments = await session.scalar(select(func.count()).select_from(SegmentRollup).where(
            SegmentRollup.site_id == watermark.site_id, SegmentRollup.plan == watermark.plan,
            SegmentRollup.day == watermark.day,
        ))
        if stored_windows != watermark.dp_window_count or stored_breakdowns != watermark.breakdown_rollup_count or stored_segments != watermark.segment_rollup_count:
            continue
        late_raw = (
            await session.execute(
                select(RawReport.id).where(
                    RawReport.site_id == watermark.site_id,
                    RawReport.day == watermark.day,
                    RawReport.server_received_at > watermark.reduced_at,
                ).limit(1)
            )
        ).scalars().first()
        if late_raw is not None:
            continue
        result = await session.execute(
            delete(RawReport).where(
                RawReport.site_id == watermark.site_id,
                RawReport.day == watermark.day,
                RawReport.server_received_at <= watermark.reduced_at,
            )
        )
        if result.rowcount and result.rowcount > 0:
            deleted_total += int(result.rowcount)

        remaining = (
            await session.execute(
                select(RawReport.id).where(
                    RawReport.site_id == watermark.site_id,
                    RawReport.day == watermark.day,
                ).limit(1)
            )
        ).scalars().first()
        if remaining is None:
            watermark.raw_purged_at = effective_now

    return deleted_total


async def unreduced_recent_raw_days(
    session: AsyncSession,
    *,
    days: int,
) -> list[dt.date]:
    """Return recent raw days that still need a successful reducer watermark."""
    start, end = _resolve_day_window(days=days, start_day=None, end_day=None)
    raw_site_day_rows = (
        await session.execute(
            select(RawReport.site_id, RawReport.day, func.max(RawReport.server_received_at))
            .where(RawReport.day >= start, RawReport.day <= end)
            .group_by(RawReport.site_id, RawReport.day)
        )
    ).all()
    if not raw_site_day_rows:
        return []

    success_rows = (
        await session.execute(
            select(
                ReducerWatermark.site_id,
                ReducerWatermark.plan,
                ReducerWatermark.day,
                ReducerWatermark.reduced_at,
                ReducerWatermark.raw_purged_at,
                ReducerWatermark.segment_version,
            ).where(
                ReducerWatermark.reducer_version == REDUCER_VERSION,
                ReducerWatermark.status == "success",
                ReducerWatermark.day >= start,
                ReducerWatermark.day <= end,
            )
            .order_by(ReducerWatermark.reduced_at, ReducerWatermark.id)
        )
    ).all()
    success_map = {
        (site_id, day): (reduced_at, raw_purged_at, segment_version)
        for site_id, plan, day, reduced_at, raw_purged_at, segment_version in success_rows
    }

    missing_days: set[dt.date] = set()
    for site_id, day, latest_raw_received_at in raw_site_day_rows:
        watermark_state = success_map.get((site_id, day))
        if watermark_state is None:
            missing_days.add(day)
            continue
        reduced_at, raw_purged_at, segment_version = watermark_state
        if raw_purged_at is None and (latest_raw_received_at > reduced_at or segment_version != SEGMENT_VERSION):
            missing_days.add(day)

    return sorted(missing_days)


async def _reduce_site_day(
    session: AsyncSession,
    site_id: str,
    day: dt.date,
):
    start = end = day
    # A conservative receipt cutoff prevents purge from deleting concurrent arrivals.
    reduced_at = dt.datetime.now(dt.timezone.utc)
    noise_secret = settings.AGGREGATE_DP_NOISE_SECRET or settings.SESSION_HMAC_SECRET
    site_record = await session.get(DashboardSite, site_id)
    from ..dependencies import get_site_plan
    publication = await session.scalar(
        select(ReducerWatermark).where(
            ReducerWatermark.site_id == site_id, ReducerWatermark.day == day,
            ReducerWatermark.status == "success",
        ).order_by(ReducerWatermark.reduced_at.desc(), ReducerWatermark.id.desc()).limit(1)
    )
    if publication:
        plan = publication.plan
        mechanism = publication.publication_mechanism or legacy_publication_mechanism(plan)
    else:
        # Some retained history predates watermarks. Preserve that day's plan
        # and method before deleting/rebuilding any windows.
        legacy_window = await session.scalar(select(DpWindow).where(
            DpWindow.site_id == site_id,
            DpWindow.window_start >= _day_start(day),
            DpWindow.window_start < _day_start(day + dt.timedelta(days=1)),
            DpWindow.metric.not_in(OBSERVED_SESSION_METRICS | ENGAGEMENT_METRICS),
        ).order_by(DpWindow.published_at.desc(), DpWindow.plan.desc(), DpWindow.id.desc()).limit(1))
        if legacy_window:
            plan = legacy_window.plan
            mechanism = window_publication_mechanism(legacy_window)
        else:
            plan = await get_site_plan(site_id, session)
            mechanism = PRO_LDP_V1 if plan == "pro" else OBSERVED_V1
    if mechanism not in PUBLICATION_MECHANISMS:
        raise RuntimeError("Unknown publication mechanism; outputs preserved")
    plan_map = {site_id: plan}
    # DP stays executable for historical replay only. New Solo/Standard days
    # are observed; billing changes cannot choose or reset the mechanism.
    legacy_standard_dp = mechanism == STANDARD_DP_V1
    site_timezones = {site_id: site_record.timezone if site_record else "UTC"}

    # Solo/internal free + Standard raw path
    raw_reports = (
        await session.execute(
            select(RawReport)
            .where(RawReport.site_id == site_id, RawReport.day == day)
            .order_by(RawReport.server_received_at, RawReport.id)
            .limit(settings.REDUCER_MAX_REPORTS_PER_SITE_DAY + 1)
        )
    ).scalars().all()
    if len(raw_reports) > settings.REDUCER_MAX_REPORTS_PER_SITE_DAY:
        raise RuntimeError("Site/day exceeds REDUCER_MAX_REPORTS_PER_SITE_DAY; outputs preserved")
    purged = await session.scalar(select(ReducerWatermark.site_id).where(
        ReducerWatermark.site_id == site_id, ReducerWatermark.day == day,
        ReducerWatermark.raw_purged_at.is_not(None),
    ).limit(1))
    if purged and raw_reports:
        raise RuntimeError("Cannot rebuild a purged day from partial raw history; outputs preserved")
    affected_site_plans = {
        (report.site_id, plan_map.get(report.site_id, "free"))
        for report in raw_reports
        if plan_map.get(report.site_id, "free") != "pro"
    }
    for site_id, plan in affected_site_plans:
        await session.execute(
            delete(DpWindow).where(
                DpWindow.site_id == site_id,
                DpWindow.plan == plan,
                DpWindow.window_start >= _day_start(start),
                DpWindow.window_start < _day_start(end + dt.timedelta(days=1)),
            ).execution_options(synchronize_session="fetch")
        )
        await session.execute(
            delete(SegmentRollup).where(
                SegmentRollup.site_id == site_id,
                SegmentRollup.plan == plan,
                SegmentRollup.day >= start,
                SegmentRollup.day <= end,
            )
        )
    raw_buckets: dict[tuple[str, str, dt.datetime], list[RawReport]] = defaultdict(list)
    raw_reports_by_site_day: dict[tuple[str, str, dt.date], list[RawReport]] = defaultdict(list)
    raw_counts_by_site_day: dict[tuple[str, str, dt.date], int] = defaultdict(int)
    deduped_session_markers: set[tuple[str, dt.datetime, str]] = set()
    deduped_unique_markers: set[tuple[str, dt.date, str]] = set()
    epsilon_totals: dict[tuple[str, dt.date], float] = defaultdict(float)

    for report in raw_reports:
        plan = plan_map.get(report.site_id, "free")
        if plan == "pro":
            continue
        raw_reports_by_site_day[(report.site_id, plan, report.day)].append(report)
        raw_counts_by_site_day[(report.site_id, plan, report.day)] += 1
        payload = report.payload if isinstance(report.payload, dict) else {}
        if report.kind == "sessions":
            session_hmac = payload.get("_session_hmac")
            if isinstance(session_hmac, str) and session_hmac:
                session_bucket_start = _bucket_start(report.server_received_at, settings.SESSION_WINDOW_MINUTES)
                marker = (report.site_id, session_bucket_start, session_hmac)
                if marker in deduped_session_markers:
                    continue
                deduped_session_markers.add(marker)
        elif report.kind == "uniques":
            visitor_day_hmac = payload.get("_visitor_day_hmac")
            if isinstance(visitor_day_hmac, str) and visitor_day_hmac:
                marker = (report.site_id, report.day, visitor_day_hmac)
                if marker in deduped_unique_markers:
                    continue
                deduped_unique_markers.add(marker)
        window_start = _day_start(report.day)
        raw_buckets[(report.site_id, report.kind, window_start)].append(report)
        if legacy_standard_dp:
            epsilon_totals[(report.site_id, report.day)] += min(
                settings.AGGREGATE_DP_EPSILON, max(0.0, report.epsilon_used)
            )

    session_counts_by_site_day = {
        key: _rolling_session_counts(reports) for key, reports in raw_reports_by_site_day.items()
    }
    for (site_id, metric, window_start), items in raw_buckets.items():
        plan = plan_map.get(site_id, "free")
        window_end = window_start + dt.timedelta(days=1)
        if metric == "sessions":
            base_value, _ = session_counts_by_site_day[(site_id, plan, window_start.date())]
        else:
            base_value = sum(_raw_report_value(item) for item in items)
        if base_value <= 0 and mechanism != OBSERVED_V1:
            continue
        if legacy_standard_dp:
            scale = _laplace_scale(settings.AGGREGATE_DP_EPSILON)
            noise = _laplace_noise(scale, site_id, metric, window_start, noise_secret)
            value = max(0.0, base_value + noise)
            if metric == "sessions":
                # Keep standard sessions bounded by deduped session keys for replay resistance.
                value = min(value, base_value)
            # Privacy for standard windows comes from the Laplace noise added above.
            # We intentionally do not apply an additional SNR suppression gate here:
            # truncating small daily values one-sidedly biased sparse metrics
            # (notably conversions/revenue) downward and created gaps in the series.
            variance = _laplace_variance(scale)
        else:
            value = base_value
            variance = 0.0 if mechanism == OBSERVED_V1 else max(1.0, base_value)

        await _upsert_window(
            session,
            site_id=site_id,
            plan=plan,
            metric=metric,
            window_start=window_start,
            window_end=window_end,
            value=value,
            variance=variance,
            publication_mechanism=mechanism,
        )

    for site_id, plan, day in raw_reports_by_site_day:
        if legacy_standard_dp:
            await _apply_standard_traffic_consistency(session, site_id=site_id, day=day)

    for (site_id, plan, day), reports_for_day in raw_reports_by_site_day.items():
        observed_sessions, converted_sessions = session_counts_by_site_day[(site_id, plan, day)]
        if converted_sessions is not None:
            # Store the matched observed pair, including zero conversions. Using
            # a noised KPI denominator here would change the meaning of the rate.
            for metric, value in (("observed_sessions", observed_sessions), ("converted_sessions", converted_sessions)):
                await _upsert_window(
                    session, site_id=site_id, plan=plan, metric=metric,
                    window_start=_day_start(day), window_end=_day_start(day + dt.timedelta(days=1)),
                    value=value, variance=0.0,
                    publication_mechanism=OBSERVED_V1,
                )
        engagement_session_count, bounced_sessions, visit_duration_seconds = _engagement_totals(reports_for_day)
        if engagement_session_count <= 0:
            continue
        window_start = _day_start(day)
        window_end = window_start + dt.timedelta(days=1)
        await _upsert_window(
            session,
            site_id=site_id,
            plan=plan,
            metric="bounced_sessions",
            window_start=window_start,
            window_end=window_end,
            value=bounced_sessions,
            variance=0.0 if mechanism == OBSERVED_V1 else max(1.0, bounced_sessions),
            publication_mechanism=OBSERVED_V1 if mechanism == OBSERVED_V1 else LEGACY_OBSERVED_V1,
        )
        await _upsert_window(
            session,
            site_id=site_id,
            plan=plan,
            metric="visit_duration_seconds",
            window_start=window_start,
            window_end=window_end,
            value=visit_duration_seconds,
            variance=0.0 if mechanism == OBSERVED_V1 else max(1.0, visit_duration_seconds),
            publication_mechanism=OBSERVED_V1 if mechanism == OBSERVED_V1 else LEGACY_OBSERVED_V1,
        )

    breakdown_counts_by_site_day: dict[tuple[str, str, dt.date], int] = defaultdict(int)
    segment_counts_by_site_day: dict[tuple[str, str, dt.date], int] = {}
    segment_count = 0
    for (site_id, plan, day), reports_for_day in raw_reports_by_site_day.items():
        breakdown_counts_by_site_day[(site_id, plan, day)] = await _replace_breakdown_rollups(
            session,
            site_id=site_id,
            plan=plan,
            day=day,
            reports=reports_for_day,
            site_timezone=site_timezones.get(site_id, "UTC"),
        )
        segment_counts_by_site_day[(site_id, plan, day)] = await _replace_segment_rollups(
            session,
            site_id=site_id,
            plan=plan,
            day=day,
            reports=reports_for_day,
        )
        segment_count += segment_counts_by_site_day[(site_id, plan, day)]

    # Pro LDP path
    ldp_reports = (
        await session.execute(select(LdpReport).where(
            LdpReport.site_id == site_id, LdpReport.day == day,
        ).limit(settings.REDUCER_MAX_REPORTS_PER_SITE_DAY + 1))
    ).scalars().all()
    if len(ldp_reports) > settings.REDUCER_MAX_REPORTS_PER_SITE_DAY:
        raise RuntimeError("Pro site/day exceeds REDUCER_MAX_REPORTS_PER_SITE_DAY; outputs preserved")
    pro_buckets: dict[tuple[str, str, dt.datetime], list[LdpReport]] = defaultdict(list)
    for report in ldp_reports:
        plan = plan_map.get(report.site_id, "free")
        if plan != "pro":
            continue
        window_start = report.server_received_at.replace(second=0, microsecond=0)
        pro_buckets[(report.site_id, report.kind, window_start)].append(report)

    for (site_id, metric, window_start), items in pro_buckets.items():
        if len(items) < settings.MIN_REPORTS_PER_WINDOW:
            continue
        ones = sum(item.payload.get("randomized_bit", 0) for item in items)
        total = len(items)
        epsilon = items[0].epsilon_used
        sampling = items[0].sampling_rate
        estimate, variance = rr_unbiased_estimate(ones, total, epsilon, sampling)
        se = standard_error(variance)
        if se == 0:
            continue
        snr = estimate / se
        if snr < 1.5:
            continue
        window_end = window_start + dt.timedelta(minutes=3 if metric == "uniques" else 15)
        await _upsert_window(
            session,
            site_id=site_id,
            plan="pro",
            metric=metric,
            window_start=window_start,
            window_end=window_end,
            value=estimate,
            variance=variance,
            publication_mechanism=PRO_LDP_V1,
        )

    for (site_id, day), epsilon_total in epsilon_totals.items():
        existing_eps = (
            await session.execute(
                select(SiteEpsilonLog).where(
                    SiteEpsilonLog.site_id == site_id,
                    SiteEpsilonLog.day == day,
                    SiteEpsilonLog.plan == "standard",
                )
            )
        ).scalar_one_or_none()
        if existing_eps:
            existing_eps.epsilon_total = epsilon_total
        else:
            session.add(SiteEpsilonLog(site_id=site_id, day=day, plan="standard", epsilon_total=epsilon_total))

    for (site_id, plan, day), raw_report_count in raw_counts_by_site_day.items():
        await _mark_reducer_success(
            session,
            site_id=site_id,
            plan=plan,
            day=day,
            raw_report_count=raw_report_count,
            dp_window_count=await _count_dp_windows_for_day(session, site_id=site_id, plan=plan, day=day),
            breakdown_rollup_count=breakdown_counts_by_site_day.get((site_id, plan, day), 0),
            segment_rollup_count=segment_counts_by_site_day.get((site_id, plan, day), 0),
            segment_coverage_complete=segment_history_complete(raw_reports_by_site_day[(site_id, plan, day)]),
            reduced_at=reduced_at,
            publication_mechanism=mechanism,
        )

    return len(raw_reports) + len(ldp_reports), segment_count


async def reduce_reports(
    session: AsyncSession,
    days: int = 1,
    start_day: dt.date | None = None,
    end_day: dt.date | None = None,
    site_id: str | None = None,
):
    start, end = _resolve_day_window(days=days, start_day=start_day, end_day=end_day)
    # Keyset discovery avoids holding either all events or all jobs in memory.
    raw_jobs = select(RawReport.site_id, RawReport.day).where(RawReport.day.between(start, end))
    ldp_jobs = select(LdpReport.site_id, LdpReport.day).where(LdpReport.day.between(start, end))
    if site_id is not None:
        raw_jobs = raw_jobs.where(RawReport.site_id == site_id)
        ldp_jobs = ldp_jobs.where(LdpReport.site_id == site_id)
    jobs = union(raw_jobs, ldp_jobs).subquery()
    cursor = None
    while True:
        query = select(jobs.c.site_id, jobs.c.day).order_by(jobs.c.site_id, jobs.c.day).limit(1)
        if cursor is not None:
            query = query.where(tuple_(jobs.c.site_id, jobs.c.day) > cursor)
        job = (await session.execute(query)).first()
        if job is None:
            break
        site_id, day = job
        started = time.monotonic()
        raw_count = segment_count = 0
        try:
            await _lock_site_day(session, site_id, day)
            raw_count, segment_count = await _reduce_site_day(session, site_id, day)
            await session.merge(ReducerRun(
                site_id=site_id, day=day, status="success",
                finished_at=dt.datetime.now(dt.timezone.utc),
                duration_seconds=time.monotonic() - started,
                process_peak_rss_bytes=int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * (1 if sys.platform == "darwin" else 1024),
                raw_report_count=raw_count, segment_rollup_count=segment_count, error=None,
            ))
            await session.commit()
        except Exception as exc:
            await session.rollback()
            await session.merge(ReducerRun(
                site_id=site_id, day=day, status="failed",
                finished_at=dt.datetime.now(dt.timezone.utc),
                duration_seconds=time.monotonic() - started,
                process_peak_rss_bytes=int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * (1 if sys.platform == "darwin" else 1024),
                raw_report_count=0, segment_rollup_count=0,
                error=str(exc)[:1000] if isinstance(exc, RuntimeError) else type(exc).__name__,
            ))
            await session.commit()
            raise
        logger.info("Reduced site=%s day=%s reports=%d segments=%d seconds=%.3f", site_id, day, raw_count, segment_count, time.monotonic() - started)
        cursor = (site_id, day)
    await purge_reduced_raw_reports(session)
    await session.commit()

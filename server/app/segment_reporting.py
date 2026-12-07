"""One coverage-aware source for filtered trends and dimension tables."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select

from .config import get_settings
from .models import RawReport, ReducerWatermark, SegmentRollup
from .report_history import published_plan_clause
from .segment_rollups import (
    SEGMENT_DIMENSIONS, SEGMENT_VERSION, SegmentKey, aggregate_reports_for_segments,
    normalize_segment_filters, resolve_segment_grain, segment_history_complete,
)

def parse_filters(values: list[str] | None, hostname: str | None = None):
    pairs = []
    for value in values or []:
        if ":" not in value:
            raise HTTPException(400, "segment filters must use dimension:value format")
        pairs.append(tuple(value.split(":", 1)))
    if hostname:
        existing = [value for dimension, value in pairs if dimension == "hostname"]
        if existing and existing != [hostname]:
            raise HTTPException(400, "Conflicting hostname filters")
        if not existing:
            pairs.append(("hostname", hostname))
    try:
        return normalize_segment_filters(pairs)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def resolve_query(filters, dimension: str | None = None):
    # Resolve by dimension only; the placeholder never becomes a query predicate.
    pairs = list(filters)
    if dimension and dimension not in dict(pairs):
        pairs.append((dimension, "Unknown"))
    try:
        _, dimensions, grain = resolve_segment_grain(pairs)
        return dimensions, grain
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@dataclass
class SegmentResult:
    days: dict[dt.date, dict[SegmentKey, dict[str, float]]]
    unavailable_days: list[dt.date]
    provisional_days: list[dt.date]

    @property
    def complete(self):
        return not self.unavailable_days and not self.provisional_days


async def load_segments(*, session, site_id, plan, filters, dimensions, grain, days, today):
    if not days:
        return SegmentResult({}, [], [])
    watermarks = (await session.execute(select(ReducerWatermark).where(
        ReducerWatermark.site_id == site_id,
        published_plan_clause(ReducerWatermark, plan),
        ReducerWatermark.status == "success", ReducerWatermark.day.in_(days),
    ).order_by(ReducerWatermark.reduced_at, ReducerWatermark.id))).scalars().all()
    latest = {row.day: row for row in watermarks}
    covered = {day for day, row in latest.items()
               if row.segment_version == SEGMENT_VERSION and row.segment_coverage_complete
               and row.segment_rollup_count is not None}
    result = {day: {} for day in covered}
    if covered:
        stmt = select(SegmentRollup).where(
            SegmentRollup.site_id == site_id, published_plan_clause(SegmentRollup, plan),
            SegmentRollup.grain == grain, SegmentRollup.day.in_(covered),
        )
        for dimension, value in filters:
            stmt = stmt.where(getattr(SegmentRollup, dimension) == value)
        for dimension in SEGMENT_DIMENSIONS:
            if dimension not in dimensions:
                stmt = stmt.where(getattr(SegmentRollup, dimension) == "")
        for row in (await session.execute(stmt)).scalars():
            key = SegmentKey(grain=grain, **{d: getattr(row, d) for d in SEGMENT_DIMENSIONS})
            result[row.day].setdefault(key, {})[row.metric] = row.value

    provisional = {day for day in covered if day >= today}
    # Never reinterpret a successfully reduced old/missing segment day as live
    # raw data. The worker must explicitly rebuild a complete retained day.
    for day in sorted(set(days) - set(latest)):
        reports = (await session.execute(select(RawReport).where(
            RawReport.site_id == site_id, RawReport.day == day,
        ).order_by(RawReport.server_received_at, RawReport.id)
          .limit(get_settings().REDUCER_MAX_REPORTS_PER_SITE_DAY + 1))).scalars().all()
        if len(reports) > get_settings().REDUCER_MAX_REPORTS_PER_SITE_DAY:
            raise HTTPException(503, "Filtered reporting is waiting for reduction")
        if not segment_history_complete(reports):
            continue
        buckets = aggregate_reports_for_segments(
            reports, max_gap_seconds=max(1, get_settings().SESSION_WINDOW_MINUTES) * 60, grains=[dimensions],
        )
        result[day] = {key: metrics for key, metrics in buckets.items()
                       if all(getattr(key, d) == value for d, value in filters)}
        provisional.add(day)
    return SegmentResult(result, sorted(set(days) - set(result)), sorted(provisional))


def breakdown_buckets(result: SegmentResult, dimension: str):
    buckets = defaultdict(lambda: defaultdict(float))
    for day, rows in result.days.items():
        for key, metrics in rows.items():
            label = day.strftime("%A") if dimension == "day_of_week" else getattr(key, dimension)
            for metric, value in metrics.items():
                buckets[label][metric] += value
    return dict(buckets)

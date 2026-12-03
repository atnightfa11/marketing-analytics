from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..dashboard_auth import require_dashboard_auth
from ..dependencies import get_site_plan, require_site_access
from ..entitlements import filter_allowed_forecast_metrics, retention_cutoff_day
from ..forecast_status import forecast_state, latest_forecasts_by_metric, refreshes_by_metric
from ..ldp.rr_decoder import confidence_interval, standard_error
from ..models import DpWindow, get_session
from ..report_history import published_plan_clause
from ..publication_mechanisms import OBSERVED_V1, window_publication_mechanism
from ..schemas import MetricsResponse, MetricStatistic
from ..session_conversions import (
    SESSION_CONVERSION_COVERAGE_METRICS,
    SESSION_CONVERSION_METRICS,
    session_conversion_totals,
)

router = APIRouter(tags=["metrics"])


def _window_bound(value: str | None, *, end: bool = False) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid metric date bound") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    if end and len(value) == 10:
        parsed += dt.timedelta(days=1)
    return parsed.astimezone(dt.timezone.utc)


@router.get("/metrics", response_model=MetricsResponse)
async def get_metrics(
    site_id: str,
    start: str | None = None,
    end: str | None = None,
    metrics: list[str] | None = Query(default=None),
    _auth_claims: dict | None = Depends(require_dashboard_auth),
    _site_access: None = Depends(require_site_access),
    plan: str = Depends(get_site_plan),
    session: AsyncSession = Depends(get_session),
):
    start_bound, end_bound = _window_bound(start), _window_bound(end, end=True)
    if start_bound and end_bound and start_bound >= end_bound:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid metric date range")
    stmt = select(DpWindow).where(DpWindow.site_id == site_id, published_plan_clause(DpWindow, plan))
    cutoff_day = retention_cutoff_day(plan)
    if cutoff_day is not None:
        cutoff_start = dt.datetime.combine(cutoff_day, dt.time.min, tzinfo=dt.timezone.utc)
        if start:
            try:
                requested_start = dt.date.fromisoformat(start[:10])
            except ValueError as exc:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid start date") from exc
            if requested_start < cutoff_day:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Solo includes 12 months of aggregate history. Upgrade to Standard for forever aggregate retention.",
                )
        stmt = stmt.where(DpWindow.window_start >= cutoff_start)
    if start_bound:
        stmt = stmt.where(DpWindow.window_start >= start_bound)
    if end_bound:
        stmt = stmt.where(DpWindow.window_end <= end_bound)
    include_conversion_rate = not metrics or "conversion_rate" in metrics
    if metrics:
        stored_metrics = set(metrics)
        if include_conversion_rate:
            stored_metrics |= SESSION_CONVERSION_METRICS | SESSION_CONVERSION_COVERAGE_METRICS
        stmt = stmt.where(DpWindow.metric.in_(stored_metrics))
    rows = (await session.execute(stmt.order_by(DpWindow.window_start))).scalars().all()

    aggregated: dict[str, dict[str, float | dt.datetime | None]] = {}
    mechanisms: dict[str, set[str]] = {}
    for row in rows:
        if row.metric in SESSION_CONVERSION_METRICS or (metrics and row.metric not in metrics):
            continue
        bucket = aggregated.setdefault(
            row.metric,
            {"value": 0.0, "variance": 0.0, "published_at": None},
        )
        mechanisms.setdefault(row.metric, set()).add(window_publication_mechanism(row))
        bucket["value"] = float(bucket["value"] or 0.0) + row.value
        bucket["variance"] = float(bucket["variance"] or 0.0) + max(0.0, row.variance)
        if row.published_at and (
            bucket["published_at"] is None or row.published_at > bucket["published_at"]  # type: ignore[operator]
        ):
            bucket["published_at"] = row.published_at

    metric_map: dict[str, MetricStatistic] = {}
    for metric, values in aggregated.items():
        value = float(values["value"] or 0.0)
        variance = float(values["variance"] or 0.0)
        se = standard_error(variance)
        snr = value / se if se > 0 else 0.0
        if plan == "pro" and (snr < 1.5 or value <= 0):
            continue
        metric_map[metric] = MetricStatistic(
            metric=metric,
            value=value,
            variance=variance,
            standard_error=se,
            snr=snr,
            published_at=values["published_at"],
            ci80=_ci(value, se, 1.2816),
            ci95=_ci(value, se, 1.9599),
            has_anomaly=False,
            publication_mechanisms=sorted(mechanisms[metric]),
        )

    if plan == "pro" and "sessions" in metric_map and "pageviews" in metric_map:
        sessions_metric = metric_map["sessions"]
        pageviews_metric = metric_map["pageviews"]
        if sessions_metric.value > pageviews_metric.value:
            sessions_metric.value = pageviews_metric.value

    # Surface the per-metric anomaly flag from the latest fresh forecast row so the
    # dashboard can highlight anomalies across metrics (not just the one being viewed).
    # Mirrors the freshness gate used by /api/forecast so the two stay consistent.
    if metric_map:
        latest_forecasts = await latest_forecasts_by_metric(
            session, site_id, plan, filter_allowed_forecast_metrics(plan, metric_map.keys())
        )
        refreshes = await refreshes_by_metric(session, site_id, plan)
        for metric, forecast_row in latest_forecasts.items():
            if metric in metric_map and forecast_state(forecast_row, refreshes.get(metric)) == "ready":
                metric_map[metric].has_anomaly = bool(forecast_row.has_anomaly)

    conversion_totals = session_conversion_totals(rows) if include_conversion_rate else None
    if conversion_totals is not None:
        conversion_rate = conversion_totals.rate
        metric_map["conversion_rate"] = MetricStatistic(
            metric="conversion_rate",
            value=conversion_rate,
            variance=0.0,
            standard_error=0.0,
            # Descriptive observed proportion, not a forecast or a DP estimate.
            snr=0.0,
            published_at=conversion_totals.published_at,
            ci80=_ci(conversion_rate, 0.0, 1.2816),
            ci95=_ci(conversion_rate, 0.0, 1.9599),
            has_anomaly=False,
            publication_mechanisms=[OBSERVED_V1],
        )

    return MetricsResponse(site_id=site_id, metrics=list(metric_map.values()))


def _ci(value: float, se: float, z: float):
    low, high = confidence_interval(value, se, z)
    return {"low": max(0.0, low), "high": max(0.0, high)}

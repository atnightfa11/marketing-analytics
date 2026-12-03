from __future__ import annotations

from collections.abc import Iterable
import datetime as dt

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .forecast_freshness import forecast_is_fresh
from .models import DpWindow, Forecast, ForecastRefresh
from .report_history import published_plan_clause
from .reporting_time import site_today

MIN_FORECAST_DAYS = 60


async def completed_metric_history(session: AsyncSession, site_id: str, plan: str, metric: str):
    today = await site_today(session, site_id)
    boundary = dt.datetime.combine(today, dt.time.min, tzinfo=dt.timezone.utc)
    rows = (await session.execute(select(DpWindow).where(
        DpWindow.site_id == site_id, DpWindow.metric == metric,
        published_plan_clause(DpWindow, plan), DpWindow.window_start < boundary,
    ).order_by(DpWindow.window_start))).scalars().all()
    days = {row.window_start.date() for row in rows}
    through = max(days) if days else None
    missing = (through - min(days)).days + 1 - len(days) if days else 0
    summary = {"observed_days": len(days), "missing_days": missing, "data_through": through}
    return rows, today, summary


def history_forecast_status(rows, today: dt.date, summary: dict) -> str:
    if summary["observed_days"] < MIN_FORECAST_DAYS:
        return "insufficient_history"
    if summary["data_through"] < today - dt.timedelta(days=1):
        return "awaiting_data"
    if not any(row.value > 0 for row in rows):
        return "insufficient_signal"
    return "pending"


async def record_forecast_refresh(session, *, site_id, plan, metric, status, attempted_at, summary):
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    values = dict(site_id=site_id, plan=plan, metric=metric, status=status, attempted_at=attempted_at, **summary)
    stmt = insert(ForecastRefresh).values(**values)
    await session.execute(stmt.on_conflict_do_update(
        index_elements=["site_id", "plan", "metric"],
        set_={key: value for key, value in values.items() if key not in {"site_id", "plan", "metric"}},
        where=ForecastRefresh.attempted_at <= stmt.excluded.attempted_at,
    ))
    await session.commit()


def forecast_state(latest: Forecast | None, refresh: ForecastRefresh | None, now=None) -> str:
    def utc(value):
        return value.replace(tzinfo=dt.timezone.utc) if value.tzinfo is None else value

    newer_outcome = refresh is not None and (
        latest is None or latest.trained_at is None
        or utc(refresh.attempted_at) >= utc(latest.trained_at)
    )
    if newer_outcome and refresh.status != "ready":
        return refresh.status
    if latest is not None:
        return "ready" if forecast_is_fresh(latest, now) else "stale"
    return "pending"


async def refreshes_by_metric(session: AsyncSession, site_id: str, plan: str) -> dict[str, ForecastRefresh]:
    rows = (await session.execute(select(ForecastRefresh).where(
        ForecastRefresh.site_id == site_id, ForecastRefresh.plan == plan,
    ))).scalars().all()
    return {row.metric: row for row in rows}


async def latest_forecasts_by_metric(
    session: AsyncSession,
    site_id: str,
    plan: str,
    metrics: Iterable[str] | None = None,
) -> dict[str, Forecast]:
    """Return the most recent forecast row (max ``day``) per metric for a site/plan.

    Freshness is intentionally not applied here: callers gate on
    ``forecast_state`` alongside the latest refresh outcome themselves. Centralising
    the query keeps the "latest row per metric" selection consistent across the
    metrics, site-health, and forecast surfaces.
    """
    stmt = select(Forecast).where(Forecast.site_id == site_id, Forecast.plan == plan)
    if metrics is not None:
        metric_list = list(metrics)
        if not metric_list:
            return {}
        stmt = stmt.where(Forecast.metric.in_(metric_list))
    stmt = stmt.order_by(Forecast.metric, Forecast.day.asc())

    latest: dict[str, Forecast] = {}
    for row in (await session.execute(stmt)).scalars().all():
        # day-ascending order means the last write per metric is the max day.
        latest[row.metric] = row
    return latest

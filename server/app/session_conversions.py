"""Session conversion rates from matched, complete observed daily counts."""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from dataclasses import dataclass

from .models import DpWindow

SESSION_CONVERSION_METRICS = frozenset({"observed_sessions", "converted_sessions"})
SESSION_CONVERSION_COVERAGE_METRICS = frozenset({"pageviews", "sessions", "uniques", "conversions", "revenue"})


@dataclass(frozen=True)
class SessionConversionTotals:
    sessions: float
    converted_sessions: float
    published_at: dt.datetime | None

    @property
    def rate(self) -> float:
        return self.converted_sessions / self.sessions


def session_conversion_totals(windows: list[DpWindow]) -> SessionConversionTotals | None:
    """Do not substitute event totals or partial coverage for converted sessions."""
    buckets: dict[tuple[str, dt.datetime, dt.datetime], dict[str, DpWindow]] = defaultdict(dict)
    for row in windows:
        if row.metric in SESSION_CONVERSION_COVERAGE_METRICS | SESSION_CONVERSION_METRICS:
            if row.plan == "pro":
                return None
            buckets[(row.plan, row.window_start, row.window_end)][row.metric] = row
    sessions = converted = 0.0
    published_at = None
    for bucket in buckets.values():
        if not SESSION_CONVERSION_METRICS.issubset(bucket):
            return None
        observed_row = bucket["observed_sessions"]
        converted_row = bucket["converted_sessions"]
        if not (
            math.isfinite(observed_row.value)
            and math.isfinite(converted_row.value)
            and 0 <= converted_row.value <= observed_row.value
        ):
            return None
        sessions += observed_row.value
        converted += converted_row.value
        for row in (observed_row, converted_row):
            if row.published_at and (published_at is None or row.published_at > published_at):
                published_at = row.published_at
    if sessions <= 0:
        return None
    return SessionConversionTotals(sessions, converted, published_at)

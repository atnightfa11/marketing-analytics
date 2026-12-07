from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from itertools import product
from typing import Iterable

from .breakdown_logic import (
    _rolling_session_markers,
    SourceAttributes,
    source_attributes_from_payload,
    normalize_conversion_event,
    normalize_country_code,
    normalize_device_bucket,
    normalize_page_path,
    normalize_attribution_label,
    normalize_source_label,
    raw_report_value,
    visitor_marker,
)
from .engagement import INTERACTIVE_KINDS, engagement_totals
from .hostnames import hostname_from_payload, normalize_hostname

SEGMENT_DIMENSIONS = (
    "hostname",
    "channel",
    "source",
    "source_medium",
    "campaign",
    "content",
    "term",
    "country",
    "device",
    "page",
    "conversion_type",
)
SEGMENT_DIMENSION_ALIASES = {
    "goal": "conversion_type",
}
SEGMENT_VERSION = "segments-v2"
BREAKDOWN_SEGMENT_DIMENSIONS = {
    "channels": "channel", "sources": "source", "source_medium": "source_medium",
    "campaign": "campaign", "content": "content", "term": "term", "pages": "page",
    "countries": "country", "devices": "device", "conversions": "conversion_type", "hostnames": "hostname",
}
SEGMENT_METRICS = (
    "pageviews",
    "sessions",
    "uniques",
    "conversions",
    "revenue",
    "bounced_sessions",
    "visit_duration_seconds",
)

_BASE_SEGMENT_GRAINS: tuple[tuple[str, ...], ...] = (
    ("channel",),
    ("source",),
    ("source_medium",),
    ("campaign",),
    ("content",),
    ("term",),
    ("country",),
    ("device",),
    ("page",),
    ("conversion_type",),
    ("channel", "country"),
    ("channel", "device"),
    ("channel", "page"),
    ("channel", "conversion_type"),
    ("source", "country"),
    ("source", "device"),
    ("source", "page"),
    ("source", "conversion_type"),
    ("source", "country", "device"),
    ("source", "country", "page"),
    ("source", "device", "page"),
    ("source", "country", "device", "page"),
    ("source", "country", "device", "conversion_type"),
    ("page", "conversion_type"),
    ("country", "device", "page"),
    ("country", "device", "conversion_type"),
    ("source_medium", "country"),
    ("source_medium", "device"),
    ("source_medium", "page"),
    ("source_medium", "conversion_type"),
    ("source_medium", "campaign"),
    ("campaign", "country"),
    ("campaign", "device"),
    ("campaign", "page"),
    ("campaign", "conversion_type"),
    ("country", "device"),
    ("country", "page"),
    ("country", "conversion_type"),
    ("device", "page"),
    ("device", "conversion_type"),
    ("channel", "country", "device"),
    ("channel", "country", "page"),
    ("channel", "device", "page"),
    ("source_medium", "country", "device"),
    ("source_medium", "country", "page"),
    ("source_medium", "device", "page"),
    ("source_medium", "campaign", "country"),
    ("source_medium", "campaign", "device"),
    ("campaign", "country", "device"),
    ("channel", "country", "device", "conversion_type"),
    ("source_medium", "country", "device", "conversion_type"),
    ("source_medium", "campaign", "country", "device"),
)
# Retain finite, explicit query shapes. Add the common acquisition drilldowns
# and conversion cohorts, not the exponential cross-product of all dimensions.
_ACQUISITION_GRAINS = tuple(
    tuple(d for d in SEGMENT_DIMENSIONS if d in (*pair, *geo))
    for pair in (("channel", "source"), ("source", "source_medium"), ("source", "campaign"))
    for geo in ((), ("country",), ("device",), ("country", "device"))
)
_BASE_SEGMENT_GRAINS = tuple(dict.fromkeys((
    *_BASE_SEGMENT_GRAINS, *_ACQUISITION_GRAINS,
    *(tuple((*grain, "conversion_type")) for grain in _BASE_SEGMENT_GRAINS
      if "conversion_type" not in grain and len(grain) <= 3),
)))
SUPPORTED_SEGMENT_GRAINS: tuple[tuple[str, ...], ...] = (
    ("hostname",),
    *_BASE_SEGMENT_GRAINS,
    *(("hostname", *grain) for grain in _BASE_SEGMENT_GRAINS),
)
SUPPORTED_SEGMENT_GRAIN_SET = {grain for grain in SUPPORTED_SEGMENT_GRAINS}

@dataclass(frozen=True)
class SegmentKey:
    grain: str
    hostname: str = ""
    channel: str = ""
    source: str = ""
    source_medium: str = ""
    campaign: str = ""
    content: str = ""
    term: str = ""
    country: str = ""
    device: str = ""
    page: str = ""
    conversion_type: str = ""

    def as_model_kwargs(self) -> dict[str, str]:
        return {
            "grain": self.grain,
            "hostname": self.hostname,
            "channel": self.channel,
            "source": self.source,
            "source_medium": self.source_medium,
            "campaign": self.campaign,
            "content": self.content,
            "term": self.term,
            "country": self.country,
            "device": self.device,
            "page": self.page,
            "conversion_type": self.conversion_type,
        }


def grain_name(dimensions: Iterable[str]) -> str:
    return "+".join(dimensions)


def normalize_segment_dimension(dimension: str) -> str:
    normalized = SEGMENT_DIMENSION_ALIASES.get(dimension.strip(), dimension.strip())
    if normalized not in SEGMENT_DIMENSIONS:
        raise ValueError(f"unsupported segment dimension: {dimension}")
    return normalized


def normalize_segment_value(dimension: str, value: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise ValueError("segment filter values cannot be blank")
    if dimension == "hostname":
        normalized = normalize_hostname(trimmed)
        if not normalized:
            raise ValueError("hostname segment filter must be a valid host value")
        return normalized[:255]
    if dimension == "source":
        return normalize_source_label(trimmed)[:120]
    if dimension == "source_medium":
        return trimmed[:160]
    if dimension in {"campaign", "content", "term"}:
        return normalize_attribution_label(trimmed, limit=160)[:160]
    if dimension == "channel":
        return trimmed[:120]
    if dimension == "country":
        return normalize_country_code(trimmed)[:32]
    if dimension == "device":
        return normalize_device_bucket(trimmed)[:32]
    if dimension == "page":
        return normalize_page_path(trimmed)[:220]
    if dimension == "conversion_type":
        return normalize_conversion_event(trimmed)[:120]
    return trimmed[:120]


def normalize_segment_filters(filters: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], ...]:
    by_dimension: dict[str, str] = {}
    for raw_dimension, raw_value in filters:
        dimension = normalize_segment_dimension(raw_dimension)
        if dimension in by_dimension:
            raise ValueError(f"duplicate segment dimension: {dimension}")
        by_dimension[dimension] = normalize_segment_value(dimension, raw_value)
    return tuple((dimension, by_dimension[dimension]) for dimension in SEGMENT_DIMENSIONS if dimension in by_dimension)


def resolve_segment_grain(filters: Iterable[tuple[str, str]]) -> tuple[tuple[str, str], tuple[str, ...], str]:
    normalized_filters = normalize_segment_filters(filters)
    dimensions = tuple(dimension for dimension, _value in normalized_filters)
    if not dimensions:
        raise ValueError("at least one segment filter is required")
    if dimensions not in SUPPORTED_SEGMENT_GRAIN_SET:
        readable = ", ".join(dimensions)
        raise ValueError(f"segment combination is not available yet: {readable}")
    return normalized_filters, dimensions, grain_name(dimensions)


def segment_key_from_filters(normalized_filters: Iterable[tuple[str, str]], grain: str) -> SegmentKey:
    values = {dimension: value for dimension, value in normalized_filters}
    return SegmentKey(grain=grain, **{dimension: values.get(dimension, "") for dimension in SEGMENT_DIMENSIONS})


def _event_timestamp(report) -> dt.datetime:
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


def _dimensions_for_report(report, source_by_session: dict, session_markers: dict) -> dict[str, str]:
    payload = report.payload if isinstance(report.payload, dict) else {}
    marker = session_markers.get(id(report))
    source_attributes = source_by_session.get(marker) if marker else None
    if source_attributes is None:
        source_attributes = source_attributes_from_payload(payload)

    hostname = hostname_from_payload(payload) or "Unknown"
    return {
        "hostname": hostname[:255],
        "channel": source_attributes.channel[:120],
        "source": source_attributes.source[:120],
        "source_medium": source_attributes.source_medium[:160],
        "campaign": source_attributes.campaign[:160],
        "content": source_attributes.content[:160],
        "term": source_attributes.term[:160],
        "country": normalize_country_code(payload.get("_country_code"))[:32],
        "device": normalize_device_bucket(payload.get("_device_bucket"))[:32],
        "page": normalize_page_path(payload.get("url"))[:220],
        "conversion_type": normalize_conversion_event(payload.get("conversion_type"))[:120],
    }


def _build_source_context(reports: list, session_markers: dict) -> dict[tuple[object, ...], SourceAttributes]:
    source_by_session: dict[tuple[object, ...], SourceAttributes] = {}
    for report in sorted(reports, key=_event_timestamp):
        if report.kind != "sessions":
            continue
        payload = report.payload if isinstance(report.payload, dict) else {}
        if payload.get("historical_import"):
            continue
        marker = session_markers.get(id(report))
        if marker and marker not in source_by_session:
            source_by_session[marker] = source_attributes_from_payload(payload)
    # A session-start signal can be lost while pageviews still arrive. Keep
    # first-touch attribution consistent across that reconstructed visit.
    for report in sorted(reports, key=_event_timestamp):
        marker = session_markers.get(id(report))
        if marker and marker not in source_by_session and not report.payload.get("historical_import"):
            source_by_session[marker] = source_attributes_from_payload(report.payload)
    return source_by_session


def segment_history_complete(reports: list) -> bool:
    # Aggregate imports and unidentified legacy events cannot establish a
    # complete session/dimension cohort, even when some rollups exist.
    return bool(reports) and all(
        isinstance(report.payload, dict)
        and not report.payload.get("historical_import")
        and visitor_marker(report.day, report.payload) is not None
        for report in reports
    )


def aggregate_reports_for_segments(
    reports: list, *, max_gap_seconds: int, grains: Iterable[tuple[str, ...]] | None = None,
) -> dict[SegmentKey, dict[str, float]]:
    session_markers = _rolling_session_markers(reports, max_gap_seconds=max_gap_seconds)
    source_by_session = _build_source_context(reports, session_markers)
    metric_sums: defaultdict[SegmentKey, dict[str, float]] = defaultdict(lambda: {metric: 0.0 for metric in SEGMENT_METRICS})
    visitor_markers: defaultdict[SegmentKey, set[tuple[dt.date, str]]] = defaultdict(set)
    sessions: defaultdict[tuple, list] = defaultdict(list)
    for report in reports:
        payload = report.payload if isinstance(report.payload, dict) else {}
        if payload.get("historical_import"):
            continue
        sessions[session_markers.get(id(report), ("unidentified", id(report)))].append(report)

    requested_grains = tuple(grains) if grains is not None else SUPPORTED_SEGMENT_GRAINS
    for marker, visit in sessions.items():
        dimensions_by_report = {id(report): _dimensions_for_report(report, source_by_session, session_markers) for report in visit}
        for grain in requested_grains:
            context_dimensions = tuple(d for d in grain if d not in {"page", "conversion_type"})
            contexts: defaultdict[tuple, list] = defaultdict(list)
            for report in visit:
                values = dimensions_by_report[id(report)]
                if any(d in {"campaign", "content", "term"} and values[d] == "Unknown" for d in context_dimensions):
                    continue
                contexts[tuple(values[d] for d in context_dimensions)].append(report)
            for context, events in contexts.items():
                pages = {dimensions_by_report[id(r)]["page"] for r in events if r.kind == "pageviews"} - {"Unknown"}
                types = {dimensions_by_report[id(r)]["conversion_type"] for r in events if r.kind in {"conversions", "revenue"}}
                interactive = [r for r in events if r.kind in INTERACTIVE_KINDS]
                for page, conversion_type in product(pages if "page" in grain else [""], types if "conversion_type" in grain else [""]):
                    grain_values = dict(zip(context_dimensions, context))
                    grain_values.update(page=page, conversion_type=conversion_type)
                    key = SegmentKey(grain=grain_name(grain), **grain_values)
                    metrics = metric_sums[key]
                    # Membership is decided from the complete visit. A page
                    # restricts pageview counts; a type restricts action counts.
                    # Neither selection is allowed to create new sessions.
                    metrics["pageviews"] += sum(r.kind == "pageviews" and (not page or dimensions_by_report[id(r)]["page"] == page) for r in events)
                    actions = [r for r in events if not conversion_type or dimensions_by_report[id(r)]["conversion_type"] == conversion_type]
                    metrics["conversions"] += sum(r.kind == "conversions" for r in actions)
                    metrics["revenue"] += sum(raw_report_value(r) for r in actions if r.kind == "revenue")
                    metrics["sessions"] += float(marker[0] != "unidentified" or any(r.kind == "sessions" for r in events))
                    for report in events:
                        visitor = visitor_marker(report.day, report.payload)
                        if visitor:
                            visitor_markers[key].add(visitor)
                        elif report.kind == "uniques":
                            metrics["uniques"] += 1
                    if interactive:
                        _, bounces, duration = engagement_totals(
                            [(_event_timestamp(r), r.kind) for r in interactive], max_gap_seconds=max_gap_seconds,
                        )
                        metrics["visit_duration_seconds"] += duration
                        metrics["bounced_sessions"] += bounces
    for key, visitors in visitor_markers.items():
        metric_sums[key]["uniques"] += len(visitors)

    return {
        key: {metric: value for metric, value in metrics.items() if value > 0}
        for key, metrics in metric_sums.items()
        if any(value > 0 for value in metrics.values())
    }

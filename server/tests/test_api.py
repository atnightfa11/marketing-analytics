import asyncio
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

# Add the parent directory to Python path so we can import the app module
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DB_PATH = Path(__file__).parent / "test.db"
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{TEST_DB_PATH}"
os.environ["UPLOAD_TOKEN_SECRET"] = "test-upload-token-secret"
os.environ["SESSION_HMAC_SECRET"] = "test-session-hmac-secret"
os.environ["ADMIN_API_TOKEN"] = "test-admin-api-token"
os.environ["COLLECT_ENDPOINT_TOKEN"] = "test-collect-token"
os.environ["DASHBOARD_AUTH_ENABLED"] = "false"
os.environ["DASHBOARD_AUTH_SECRET"] = "test-dashboard-auth-secret"
os.environ["DASHBOARD_AUTH_ALLOW_PLAINTEXT_DEV"] = "true"
os.environ["SHUFFLE_MAX_DELAY_SECONDS"] = "0"
os.environ["AUTO_CREATE_DB_SCHEMA"] = "true"
os.environ["CLIENT_IP_SOURCE"] = "direct"
os.environ["ALERT_WEBHOOK_TOKEN"] = "test-alert-token"
# Effectively disable login throttling for the suite (many tests log in repeatedly
# from the same TestClient IP). A dedicated test lowers this to verify the limiter.
os.environ["LOGIN_RATE_LIMIT_PER_MINUTE"] = "100000"
# Keep the suite hermetic: never inherit real Stripe/billing config from a local .env,
# otherwise billing-gated tests pass or fail depending on the working directory. Tests
# that exercise billing set their own Stripe config (and restore it) per-test.
os.environ["BILLING_ENABLED"] = "false"
os.environ["STRIPE_SECRET_KEY"] = ""
os.environ["STRIPE_WEBHOOK_SECRET"] = ""
os.environ["STRIPE_SOLO_PRICE_ID"] = ""
os.environ["STRIPE_STANDARD_PRICE_ID"] = ""
os.environ["STRIPE_EARLY_ADOPTER_STANDARD_PRICE_ID"] = ""
os.environ["STRIPE_ADDITIONAL_SITE_PRICE_ID"] = ""
os.environ["STRIPE_PAGEVIEW_CAPACITY_PRICE_ID"] = ""
os.environ["STRIPE_PRO_PRICE_ID"] = ""

ADMIN_HEADERS = {"X-Admin-Token": os.environ["ADMIN_API_TOKEN"]}
COLLECT_HEADERS = {"X-Collect-Token": os.environ["COLLECT_ENDPOINT_TOKEN"]}

from app.main import app, settings as app_settings  # noqa: E402
from sqlalchemy import select  # noqa: E402

from argon2 import PasswordHasher  # noqa: E402

from app.config import Settings  # noqa: E402
from app.models import Base, BreakdownRollup, DashboardNote, DashboardSite, DashboardSiteAccess, DashboardUser, DpWindow, Forecast, HistoricalImportBatch, IS_POSTGRES, LdpReport, RawReport, ReducerWatermark, SegmentRollup, SiteAlertSettings, SiteApiKey, SiteGoal, SiteIpBlock, SitePlan, StripeEvent, UploadToken, async_engine, async_session_factory  # noqa: E402
from app.dashboard_auth import settings as dashboard_auth_settings  # noqa: E402
from app import dashboard_auth as dashboard_auth_module  # noqa: E402
from app.breakdown_logic import aggregate_reports_for_breakdown  # noqa: E402
from app.maintenance import purge_expired_upload_tokens, settings as maintenance_settings  # noqa: E402
from app.routers import shuffle as shuffle_router  # noqa: E402
from app.routers.shuffle import STANDARD_ID_VERSION, _derive_country_code, _derive_timezone_hint, derive_daily_visitor_key, derive_standard_session_key, resolve_client_ip  # noqa: E402
from app.geoip_db import ensure_geoip_database  # noqa: E402
from app.scheduler.nightly_reduce import REDUCER_VERSION, _coherent_traffic_values, purge_reduced_raw_reports, reduce_reports, settings as reduce_settings, unreduced_recent_raw_days  # noqa: E402
from app.scheduler.prophet_job import _forecast_fit_frame, _forecast_horizon_frame, _non_negative_forecast_interval, _with_anomaly_flags  # noqa: E402
from app.segment_rollups import SegmentKey, aggregate_reports_for_segments  # noqa: E402
from app.models import AccountUsage, ReducerRun, TokenNonce  # noqa: E402
from app.usage_accounting import record_pageviews, usage_context  # noqa: E402
from app.routers.upload_token import sign_claims  # noqa: E402


def _continuous_visit(day, visitor="one", hostname="example.com"):
    events = [(0, "sessions", "/pricing"), (0, "pageviews", "/pricing"),
              (10, "conversions", "/thanks"), (20, "pageviews", "/other"),
              (40, "pageviews", "/other"), (55, "conversions", "/thanks"),
              (60, "pageviews", "/pricing")]
    return [SimpleNamespace(kind=kind, day=day,
        server_received_at=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=10, minutes=minute),
        payload={"url": page, "conversion_type": "form_submit", "referrer_source": "google.com",
                 "_hostname": hostname, "_country_code": "US", "_device_bucket": "mobile",
                 "_visitor_day_hmac": visitor}) for minute, kind, page in events]


def test_segments_use_full_visit_before_page_and_conversion_selection():
    day = date(2026, 12, 1)
    reports = _continuous_visit(day)
    segments = aggregate_reports_for_segments(reports, max_gap_seconds=1800)
    for grain, values, pageviews in [
        ("page", {"page": "/pricing"}, 2),
        ("conversion_type", {"conversion_type": "Form Submit"}, 4),
        ("page+conversion_type", {"page": "/pricing", "conversion_type": "Form Submit"}, 2),
        ("source+country+device", {"source": "Google", "country": "US", "device": "Mobile"}, 4),
    ]:
        metrics = segments[SegmentKey(grain=grain, **values)]
        assert metrics["sessions"] == 1
        assert metrics["uniques"] == 1
        assert metrics["pageviews"] == pageviews
        assert metrics["conversions"] == 2
        assert metrics["visit_duration_seconds"] == 3600
        assert metrics.get("bounced_sessions", 0) == 0
    for dimension, label in [("pages", "/pricing"), ("conversions", "Form Submit"), ("sources", "Google")]:
        buckets = aggregate_reports_for_breakdown(reports=reports, dimension=dimension, site_timezone="UTC")
        assert buckets[label]["sessions"] == 1

    # A genuine inactivity gap creates a second visit, not a second visitor.
    later = _continuous_visit(day)
    for report in later:
        report.server_received_at += timedelta(hours=3)
    segments = aggregate_reports_for_segments(reports + later, max_gap_seconds=1800, grains=[("page",)])
    assert segments[SegmentKey(grain="page", page="/pricing")]["sessions"] == 2
    assert segments[SegmentKey(grain="page", page="/pricing")]["uniques"] == 1


def test_segment_membership_does_not_cross_hostname_contexts():
    reports = _continuous_visit(date(2026, 12, 1))
    for report in reports:
        if report.kind == "conversions":
            report.payload["_hostname"] = "shop.example.com"
    segments = aggregate_reports_for_segments(reports, max_gap_seconds=1800)
    assert SegmentKey(grain="hostname+page+conversion_type", hostname="example.com", page="/pricing", conversion_type="Form Submit") not in segments
    assert segments[SegmentKey(grain="hostname", hostname="shop.example.com")]["sessions"] == 1


@pytest.mark.asyncio
async def test_imported_aggregates_never_become_zero_filter_history(client, monkeypatch):
    site = "aggregate-only-filter-coverage"
    day = date(2026, 12, 1)
    await _set_site_plan(site, "standard")
    for report in _continuous_visit(day):
        await _insert_raw_report(site_id=site, kind=report.kind, payload=report.payload, day=day, server_received_at=report.server_received_at)
    await _insert_raw_report(site_id=site, kind="pageviews", payload={"historical_import": True, "value": 100},
                             day=day, server_received_at=datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc))
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    params = {"site_id": site, "metric": "pageviews", "start": day.isoformat(), "end": day.isoformat(), "filter": "source:Google"}
    assert client.get("/api/aggregate/segments", params=params).json()["unavailable_days"] == [day.isoformat()]
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site)
    data = client.get("/api/aggregate/segments", params=params).json()
    assert data["windows"] == [] and data["unavailable_days"] == [day.isoformat()]
    table = client.get("/api/breakdown", params={**params, "dimension": "countries"}).json()
    assert table["status"] == "unavailable" and table["rows"] == []


def test_segment_capabilities_and_invalid_filters(client):
    from app.segment_rollups import SUPPORTED_SEGMENT_GRAINS
    response = client.get("/api/aggregate/segment-capabilities", params={"site_id": "filter-capabilities"})
    assert response.status_code == 200
    assert response.json()["combinations"] == [list(grain) for grain in SUPPORTED_SEGMENT_GRAINS]
    assert len(SUPPORTED_SEGMENT_GRAINS) == len(set(SUPPORTED_SEGMENT_GRAINS))
    for filters in [["country:US", "country:CA"], ["goal:Form Submit", "conversion_type:Form Submit"], ["content:banner", "term:lake"], ["invalid"]]:
        params = [("site_id", "invalid-filters"), ("metric", "sessions"), ("dimension", "countries"), *(("filter", item) for item in filters)]
        for path in ["/api/aggregate/segments", "/api/breakdown"]:
            assert client.get(path, params=params).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_filtered_dashboard_consistent_before_and_after_purge(client, monkeypatch, plan):
    site = f"filter-consistency-{plan}"
    day = date(2026, 12, 1)
    await _set_site_plan(site, plan)
    for report in _continuous_visit(day):
        await _insert_raw_report(site_id=site, kind=report.kind, payload=report.payload,
                                 day=day, server_received_at=report.server_received_at)
    params = [("site_id", site), ("start", day.isoformat()), ("end", day.isoformat()),
              ("filter", "source:Google"), ("filter", "country:US"), ("filter", "device:Mobile")]

    def check(complete):
        for metric, expected in [("pageviews", 4), ("sessions", 1), ("uniques", 1), ("conversions", 2)]:
            response = client.get("/api/aggregate/segments", params=params + [("metric", metric)])
            assert response.status_code == 200, response.text
            assert response.json()["coverage_complete"] is complete
            assert response.json()["unavailable_days"] == []
            assert sum(row["value"] for row in response.json()["windows"]) == expected
        for dimension, label, metric, expected in [("pages", "/pricing", "pageviews", 2),
                ("conversions", "Form Submit", "conversions", 2), ("countries", "US", "sessions", 1),
                ("channels", "Organic Search", "sessions", 1)]:
            response = client.get("/api/breakdown", params=params + [("dimension", dimension)])
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["coverage_complete"] is complete
            assert {row["label"]: row["metrics"][metric] for row in data["rows"]}[label] == expected
        unavailable = client.get("/api/breakdown", params=params + [("dimension", "hour_of_day")]).json()
        assert unavailable["status"] == "unsupported"
        assert unavailable["rows"] == []

    check(False)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_RETENTION_HOURS", 0)
    monkeypatch.setattr(reduce_settings, "FREE_RAW_PURGE_ENABLED", True)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site)
        assert not (await session.execute(select(RawReport).where(RawReport.site_id == site))).scalars().all()
    check(True)
    zero = client.get("/api/aggregate/segments", params=[(key, "source:Bing" if key == "filter" and value == "source:Google" else value) for key, value in params] + [("metric", "pageviews")]).json()
    assert zero["coverage_complete"] is True
    assert len(zero["windows"]) == 1 and zero["windows"][0]["value"] == 0
    missing = client.get("/api/aggregate/segments", params=[(key, (day - timedelta(days=1)).isoformat() if key == "start" else value) for key, value in params] + [("metric", "pageviews")]).json()
    assert missing["coverage_complete"] is False
    assert missing["unavailable_days"] == [(day - timedelta(days=1)).isoformat()]
    assert len(missing["windows"]) == 1


@pytest.mark.asyncio
async def test_old_segment_history_is_not_certified_or_rescanned(client, monkeypatch):
    site = "legacy-segment-coverage"
    day = datetime.now(timezone.utc).date() - timedelta(days=1)
    await _set_site_plan(site, "free")
    for report in _continuous_visit(day):
        await _insert_raw_report(site_id=site, kind=report.kind, payload=report.payload, day=day, server_received_at=report.server_received_at)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site)
        watermark = await session.scalar(select(ReducerWatermark).where(ReducerWatermark.site_id == site))
        watermark.segment_version = None
        watermark.segment_coverage_complete = False
        await session.commit()
        assert day in await unreduced_recent_raw_days(session, days=7)
    params = {"site_id": site, "metric": "pageviews", "start": day.isoformat(), "end": day.isoformat(), "filter": "source:Google"}
    data = client.get("/api/aggregate/segments", params=params).json()
    assert data["windows"] == [] and data["unavailable_days"] == [day.isoformat()]
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site)
    assert client.get("/api/aggregate/segments", params=params).json()["coverage_complete"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["version", "count", "missing_row"])
async def test_purge_requires_reconciled_current_segments(client, monkeypatch, damage):
    site = f"segment-purge-guard-{damage}"
    day = date(2026, 12, 1)
    await _set_site_plan(site, "standard")
    for report in _continuous_visit(day):
        await _insert_raw_report(site_id=site, kind=report.kind, payload=report.payload, day=day, server_received_at=report.server_received_at)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site)
        watermark = await session.scalar(select(ReducerWatermark).where(ReducerWatermark.site_id == site))
        if damage == "version":
            watermark.segment_version = None
        elif damage == "count":
            watermark.segment_rollup_count += 1
        else:
            row = await session.scalar(select(SegmentRollup).where(SegmentRollup.site_id == site))
            await session.delete(row)
        await session.commit()
        monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", True)
        monkeypatch.setattr(reduce_settings, "RAW_REPORT_RETENTION_HOURS", 0)
        await purge_reduced_raw_reports(session)
        assert (await session.execute(select(RawReport).where(RawReport.site_id == site))).scalars().all()
        assert watermark.raw_purged_at is None


@pytest.mark.parametrize("events, expected", [
    ([(0, "pageviews")], (1, 1, 0)),
    ([(0, "pageviews"), (120, "conversions")], (1, 0, 120)),
    ([(0, "pageviews"), (120, "revenue")], (1, 0, 120)),
    ([(0, "pageviews"), (0, "pageviews")], (1, 0, 0)),
    ([(0, "pageviews"), (120, "uniques"), (240, "sessions")], (1, 1, 0)),
    ([(0, "pageviews"), (1801, "conversions")], (2, 1, 0)),
    ([(0, "pageviews"), (1800, "conversions")], (1, 0, 1800)),
])
def test_interactive_engagement_semantics(events, expected):
    from app.engagement import engagement_totals
    start = datetime(2026, 5, 7, tzinfo=timezone.utc)
    assert engagement_totals([(start + timedelta(seconds=seconds), kind) for seconds, kind in events], max_gap_seconds=1800) == expected


@pytest.mark.asyncio
async def test_conversion_engagement_matches_site_and_segment_rollups(client):
    site_id = "engagement-interactions"
    day = date(2026, 5, 7)
    await _set_site_plan(site_id, "free")
    for minute, kind in [(25, "sessions"), (25, "pageviews"), (35, "conversions"), (40, "uniques")]:
        timestamp = datetime(2026, 5, 7, 10, minute, tzinfo=timezone.utc)
        await _insert_raw_report(site_id=site_id, kind=kind, day=day, server_received_at=timestamp, payload={
            "url": "/", "conversion_type": "form_submit", "referrer_source": "google.com",
            "_visitor_day_hmac": "visitor-a", "_session_hmac": f"clock-bucket-{minute // 30}",
            "_client_timestamp": timestamp.isoformat(), "_device_bucket": "Mobile",
            "_hostname": "example.com",
        })
    params = {"site_id": site_id, "metric": "visit_duration_seconds", "hostname": "example.com",
              "start": day.isoformat(), "end": day.isoformat()}
    live_day = client.get("/api/aggregate", params=params)
    assert live_day.status_code == 200
    assert sum(row["value"] for row in live_day.json()["windows"]) == 600
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day)
        windows = (await session.execute(select(DpWindow).where(DpWindow.site_id == site_id))).scalars().all()
        by_metric = {row.metric: row.value for row in windows}
        assert by_metric["bounced_sessions"] == 0
        assert by_metric["visit_duration_seconds"] == 600
        assert by_metric["sessions"] == 1
        segments = (await session.execute(select(SegmentRollup).where(
            SegmentRollup.site_id == site_id, SegmentRollup.grain == "device",
            SegmentRollup.device == "Mobile",
        ))).scalars().all()
        by_metric = {row.metric: row.value for row in segments}
        assert by_metric.get("bounced_sessions", 0) == 0
        assert by_metric["visit_duration_seconds"] == 600
        assert by_metric["sessions"] == 1
        page_duration = await session.scalar(select(SegmentRollup.value).where(
            SegmentRollup.site_id == site_id, SegmentRollup.grain == "page",
            SegmentRollup.page == "/", SegmentRollup.metric == "visit_duration_seconds",
        ))
        assert page_duration == 600
    reduced_day = client.get("/api/aggregate", params=params)
    assert reduced_day.status_code == 200
    assert sum(row["value"] for row in reduced_day.json()["windows"]) == 600


@pytest.mark.parametrize("source", ["com.reddit.frontpage", "android-app://com.reddit.frontpage", "reddit.com", "www.reddit.com"])
def test_reddit_app_attribution_is_organic_social(source):
    from app.breakdown_logic import source_attributes_from_payload
    result = source_attributes_from_payload({"referrer_source": source, "referrer_bucket": "referral"})
    assert result.source == "Reddit"
    assert result.channel == "Organic Social"
    assert result.source_medium == "Reddit/Organic Social"
    paid = source_attributes_from_payload({"utm_source": "reddit", "utm_medium": "cpc"})
    assert paid.channel == "Paid Social"


@pytest.mark.parametrize("stamp, zone, expected", [
    ("2026-05-08T04:59:00+00:00", "America/Chicago", "2026-05-07"),
    ("2026-05-08T05:00:00+00:00", "America/Chicago", "2026-05-08"),
    ("2026-03-08T07:59:00+00:00", "America/Chicago", "2026-03-08"),
    ("2026-03-08T08:01:00+00:00", "America/Chicago", "2026-03-08"),
    ("2025-11-02T06:30:00+00:00", "America/Chicago", "2025-11-02"),
    ("2025-11-02T07:30:00+00:00", "America/Chicago", "2025-11-02"),
    ("2026-05-08T11:00:00+00:00", "Pacific/Kiritimati", "2026-05-09"),
])
def test_reporting_dates_follow_site_timezone_and_dst(stamp, zone, expected):
    from app.reporting_time import reporting_day
    site = DashboardSite(timezone=zone)
    assert reporting_day(site, datetime.fromisoformat(stamp)).isoformat() == expected


def test_timezone_cutover_preserves_legacy_days_and_does_not_reopen_yesterday():
    from app.reporting_time import reporting_day, reporting_timezone, schedule_timezone
    site = DashboardSite(timezone="UTC")
    now = datetime(2026, 10, 24, 18, tzinfo=timezone.utc)
    schedule_timezone(site, "America/Chicago", now)
    assert site.reporting_timezone_effective_at == datetime(2026, 10, 25, 5, tzinfo=timezone.utc)
    assert reporting_timezone(site, now) == "UTC"
    assert reporting_day(site, datetime(2026, 10, 24, 2, tzinfo=timezone.utc)) == date(2026, 10, 24)
    # First reporting day covers the transition; every later day starts at local midnight.
    assert reporting_day(site, datetime(2026, 10, 25, 2, tzinfo=timezone.utc)) == date(2026, 10, 25)
    assert reporting_day(site, datetime(2026, 10, 26, 4, 59, tzinfo=timezone.utc)) == date(2026, 10, 25)
    assert reporting_day(site, datetime(2026, 10, 26, 5, tzinfo=timezone.utc)) == date(2026, 10, 26)
    schedule_timezone(site, "America/Chicago", datetime(2026, 10, 27, tzinfo=timezone.utc))
    assert site.previous_reporting_timezone == "UTC"  # Saving unchanged settings preserves lineage.


def test_dayparting_uses_event_time_and_site_zone_not_browser_zone():
    report = SimpleNamespace(
        kind="pageviews", day=date(2026, 5, 7),
        server_received_at=datetime(2026, 5, 8, 5, 1, tzinfo=timezone.utc),
        payload={"_client_timestamp": "2026-05-08T04:59:00+00:00", "_reporting_timezone": "America/Chicago",
                 "_timezone_hint": "Asia/Tokyo", "_visitor_day_hmac": "v", "url": "/"},
    )
    buckets = aggregate_reports_for_breakdown(reports=[report], dimension="hour_of_day", site_timezone="UTC")
    assert buckets["11 PM"]["pageviews"] == 1
    assert len(buckets) == 1


@pytest.mark.asyncio
async def test_forecast_excludes_incomplete_local_day_even_after_utc_midnight(client, monkeypatch):
    from app.scheduler import prophet_job
    from app import forecast_status
    site_id = "forecast-local-day"
    local_today = date(2026, 5, 7)
    async def today_for_site(session, queried_site):
        assert queried_site == site_id
        return local_today
    monkeypatch.setattr(forecast_status, "site_today", today_for_site)
    for offset in range(60):
        await _insert_dp_window(site_id=site_id, plan="free", metric="pageviews", value=100,
                                window_start=datetime.combine(local_today - timedelta(days=offset), datetime.min.time(), timezone.utc))
    async with async_session_factory() as session:
        # Only 59 completed local days. Today's partial row must not get us
        # over the training gate just because UTC has already moved on.
        assert await prophet_job.train_prophet(session, site_id, "pageviews") is None


@pytest.mark.asyncio
async def test_ingestion_stores_local_days_and_rotates_identity_at_local_midnight(client, monkeypatch):
    site_id = "local-reporting-days"
    await _set_site_plan(site_id, "free")
    async with async_session_factory() as session:
        session.add(DashboardUser(username="timezone-owner", email="timezone@example.test", password_hash="test"))
        await session.flush()
        session.add(DashboardSite(site_id=site_id, owner_username="timezone-owner", site_name=site_id,
                                  allowed_origin="https://example.com", timezone="America/Chicago"))
        await session.commit()
    monkeypatch.setattr(shuffle_router.settings, "MAX_OUT_OF_ORDER_SECONDS", 100_000_000)
    timestamps = ["2026-05-07T23:59:00+00:00", "2026-05-08T00:01:00+00:00", "2026-05-08T05:01:00+00:00"]
    response = client.post("/api/collect", headers={**COLLECT_HEADERS, "X-Timezone": "Asia/Tokyo"}, json={
        "site_id": site_id, "server_received_at": datetime.now(timezone.utc).isoformat(),
        "reports": [{"site_id": site_id, "kind": "pageviews", "client_timestamp": stamp,
                     "epsilon_used": 1, "sampling_rate": 1, "nonce": f"timezone-{i}",
                     "payload": {"url": "/", "_reporting_timezone": "fake", "_client_timestamp": "fake"}}
                    for i, stamp in enumerate(timestamps)],
    })
    assert response.status_code == 202
    async with async_session_factory() as session:
        rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id).order_by(RawReport.id))).scalars().all()
        assert [row.day for row in rows] == [date(2026, 5, 7), date(2026, 5, 7), date(2026, 5, 8)]
        assert rows[0].payload["_visitor_day_hmac"] == rows[1].payload["_visitor_day_hmac"]
        assert rows[1].payload["_visitor_day_hmac"] != rows[2].payload["_visitor_day_hmac"]
        assert all(row.payload["_reporting_timezone"] == "America/Chicago" for row in rows)
        assert [row.payload["_client_timestamp"] for row in rows] == timestamps


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_raw_collection_has_no_shuffle_delay_and_retry_is_idempotent(client, monkeypatch, plan):
    site_id = f"no-shuffle-delay-{plan}"
    await _set_site_plan(site_id, plan)
    token = client.post("/api/upload-token", headers=ADMIN_HEADERS, json={
        "site_id": site_id, "plan": plan, "allowed_origin": "https://example.com", "epsilon_budget": 1, "sampling_rate": 1,
    }).json()["token"]
    monkeypatch.setattr(shuffle_router.settings, "SHUFFLE_MAX_DELAY_SECONDS", 120)
    def unexpected_delay(_):
        raise AssertionError("Solo/Standard must not enter the random-delay path")
    monkeypatch.setattr(shuffle_router.secrets, "randbelow", unexpected_delay)
    batch = [{"site_id": site_id, "kind": "pageviews", "payload": {"url": "/"},
              "client_timestamp": datetime.now(timezone.utc).isoformat(), "epsilon_used": 1,
              "sampling_rate": 1, "nonce": "same-event"}]
    for nonce in ("first-request", "retried-request"):
        response = client.post("/api/shuffle", headers={"Origin": "https://example.com"},
                               json={"token": token, "nonce": f"{plan}-{nonce}", "batch": batch})
        assert response.status_code == 202
    async with async_session_factory() as session:
        rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        assert len(rows) == 1


def test_readiness_fails_on_schema_drift(client, monkeypatch):
    from app.routers import health

    async def outdated_schema(session):
        return False

    monkeypatch.setattr(health.settings, "AUTO_CREATE_DB_SCHEMA", False)
    monkeypatch.setattr(health, "schema_is_current", outdated_schema)
    response = client.get("/health/readiness")
    assert response.status_code == 503
    assert response.json()["detail"]["checks"]["schema_current"] is False


@pytest.mark.asyncio
async def test_unpaid_checkout_does_not_collect_and_late_checkout_cannot_revive_cancel(client, monkeypatch):
    from app.routers import stripe_billing
    from app.entitlements import collection_is_active
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_current_standard")
    snapshot = {"id": "sub_checkout_gate", "customer": "cus_checkout_gate", "status": "incomplete",
                "items": {"data": [{"price": {"id": "price_current_standard"}}]}}

    async def retrieve(_):
        return snapshot

    monkeypatch.setattr(stripe_billing, "_retrieve_current_subscription", retrieve)
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="checkout-payment-gate", plan="free"))
        await session.commit()
    event = {"id": "evt_checkout_unpaid", "type": "checkout.session.completed", "data": {"object": {
        "metadata": {"site_id": "checkout-payment-gate", "plan": "standard"},
        "customer": "cus_checkout_gate", "subscription": "sub_checkout_gate", "payment_status": "unpaid",
    }}}
    monkeypatch.setattr(stripe_billing.stripe.Webhook, "construct_event", lambda **_: event)
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}").status_code == 200
    async with async_session_factory() as session:
        record = await session.get(SitePlan, "checkout-payment-gate")
        assert not collection_is_active(record)
        record.stripe_subscription_status = "canceled"
        record.plan = "free"
        await session.commit()
    event["id"] = "evt_checkout_late_paid"
    event["data"]["object"]["payment_status"] = "paid"
    snapshot["status"] = "canceled"
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}").status_code == 200
    async with async_session_factory() as session:
        record = await session.get(SitePlan, "checkout-payment-gate")
        assert record.stripe_subscription_status == "canceled"
        assert not collection_is_active(record)


@pytest.mark.asyncio
async def test_password_recovery_is_single_use_and_revokes_old_sessions(client, monkeypatch):
    import hashlib
    from app.models import PasswordReset
    from app.routers import password_recovery as recovery
    recovery.attempts.clear()
    monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
    monkeypatch.setattr(recovery.settings, "ALERT_EMAIL_SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(recovery.settings, "ALERT_EMAIL_FROM", "support@example.test")
    sent = []

    async def capture_email(recipients, subject, body):
        sent.append((recipients, body))

    monkeypatch.setattr(recovery, "send_email", capture_email)
    async with async_session_factory() as session:
        session.add(DashboardUser(username="reset-owner", email="reset@example.test",
                                  password_hash=PasswordHasher().hash("old-password")))
        await session.commit()
    old_token = dashboard_auth_module.create_access_token("reset-owner")[0]
    old_headers = {"Authorization": f"Bearer {old_token}"}
    assert client.get("/api/auth/me", headers=old_headers).status_code == 200
    response = client.post("/api/auth/password-reset/request", json={"email": " RESET@example.test "})
    unknown = client.post("/api/auth/password-reset/request", json={"email": "absent@example.test"})
    assert response.status_code == unknown.status_code == 200
    assert response.json() == unknown.json()
    assert len(sent) == 1
    token = sent[0][1].split("#token=", 1)[1].split()[0]
    async with async_session_factory() as session:
        row = await session.get(PasswordReset, hashlib.sha256(token.encode()).hexdigest())
        assert row and row.token_hash != token
        session.add(PasswordReset(token_hash=hashlib.sha256(b"x"*32).hexdigest(), username="reset-owner",
                                  expires_at=datetime.now(timezone.utc)-timedelta(minutes=1)))
        await session.commit()
    assert client.post("/api/auth/password-reset/confirm", json={"token": "x"*32, "password": "new-password"}).status_code == 400
    payload = {"token": token, "password": "new-password"}
    assert client.post("/api/auth/password-reset/confirm", json=payload).status_code == 200
    assert client.post("/api/auth/password-reset/confirm", json=payload).status_code == 400
    assert client.get("/api/auth/me", headers=old_headers).status_code == 401
    assert client.post("/api/auth/login", json={"username": "reset-owner", "password": "old-password"}).status_code == 401
    login = client.post("/api/auth/login", json={"username": "reset-owner", "password": "new-password"})
    assert login.status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {login.json()['access_token']}"}).status_code == 200
    client.cookies.clear()


@pytest.mark.asyncio
async def test_password_recovery_failed_delivery_removes_token_and_throttles(client, monkeypatch):
    from app.models import PasswordReset
    from app.routers import password_recovery as recovery
    recovery.attempts.clear()
    monkeypatch.setattr(recovery.settings, "ALERT_EMAIL_SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(recovery.settings, "ALERT_EMAIL_FROM", "support@example.test")

    async def fail_email(*args):
        raise RuntimeError("SMTP unavailable")

    monkeypatch.setattr(recovery, "send_email", fail_email)
    async with async_session_factory() as session:
        session.add(DashboardUser(username="reset-failure", email="reset-failure@example.test", password_hash="unused"))
        await session.commit()
    for _ in range(3):
        assert client.post("/api/auth/password-reset/request", json={"email": "reset-failure@example.test"}).status_code == 200
    assert client.post("/api/auth/password-reset/request", json={"email": "reset-failure@example.test"}).status_code == 429
    async with async_session_factory() as session:
        assert not (await session.execute(select(PasswordReset).where(PasswordReset.username == "reset-failure"))).scalars().all()


@pytest.mark.asyncio
async def test_standard_add_sites_inherits_account_and_retry_never_duplicates(client, monkeypatch):
    from uuid import uuid4
    from app.models import SiteProvisioning
    from app.routers import sites
    from app.dependencies import get_site_plan
    from app.entitlements import require_active_collection
    from fastapi import HTTPException
    monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
    monkeypatch.setattr(sites.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(sites.settings, "STRIPE_ADDITIONAL_SITE_PRICE_ID", "price_extra_test")
    owner = "provision-owner"
    async with async_session_factory() as session:
        session.add(DashboardUser(username=owner, email="provision@example.test", password_hash="unused"))
        session.add(DashboardSite(site_id="provision-first", owner_username=owner, site_name="First", allowed_origin="https://first.test"))
        session.add(SitePlan(site_id="provision-first", plan="standard", stripe_subscription_id="sub_provision",
                             stripe_subscription_status="active"))
        await session.commit()
    headers = {"Authorization": f"Bearer {dashboard_auth_module.create_access_token(owner)[0]}"}
    charges = []
    subscription = {"status": "active", "items": {"data": []}}
    monkeypatch.setattr(sites.stripe.Subscription, "retrieve", lambda *a, **kw: subscription)

    def create_item(**kwargs):
        charges.append(kwargs)
        return {"id": "si_added", "quantity": kwargs["quantity"]}

    monkeypatch.setattr(sites.stripe.SubscriptionItem, "create", create_item)
    for number in (2, 3):
        response = client.post("/api/sites", headers=headers, json={"request_id": str(uuid4()),
                               "site_name": f"Site {number}", "site_domain": f"site{number}.test"})
        assert response.status_code == 200, response.text
        async with async_session_factory() as session:
            assert await get_site_plan(response.json()["site_id"], session) == "standard"
    assert charges == []
    payload = {"request_id": str(uuid4()), "site_name": "Fourth", "site_domain": "fourth.test"}
    approval = client.post("/api/sites", headers=headers, json=payload)
    assert approval.status_code == 409 and "adds $5/month" in approval.text
    async with async_session_factory() as session:
        assert await session.get(SiteProvisioning, payload["request_id"]) is None
    payload["approved_monthly_increase_usd"] = 5
    first = client.post("/api/sites", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    repeated = client.post("/api/sites", headers=headers, json=payload)
    assert repeated.json() == first.json()
    assert len(charges) == 1
    assert charges[0]["quantity"] == 1
    assert charges[0]["proration_behavior"] == "none"
    assert charges[0]["idempotency_key"] == f"valid-site:{payload['request_id']}"
    async with async_session_factory() as session:
        assert len((await session.execute(select(DashboardSite).where(DashboardSite.owner_username == owner))).scalars().all()) == 4
        assert (await session.get(SitePlan, "provision-first")).extra_site_quantity == 1
        fourth = first.json()["site_id"]
        assert await get_site_plan(fourth, session) == "standard"
        account = await session.get(SitePlan, "provision-first")
        account.stripe_subscription_status = "canceled"
        await session.commit()
        assert await get_site_plan(fourth, session) == "free"
        with pytest.raises(HTTPException, match="Collection requires"):
            await require_active_collection(session, fourth)


@pytest.mark.asyncio
async def test_add_site_billing_failure_is_resumable_and_owner_scoped(client, monkeypatch):
    from uuid import uuid4
    from app.routers import sites
    monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
    monkeypatch.setattr(sites.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(sites.settings, "STRIPE_ADDITIONAL_SITE_PRICE_ID", "price_extra_retry")
    async with async_session_factory() as session:
        for owner in ("retry-owner", "retry-other"):
            session.add(DashboardUser(username=owner, email=f"{owner}@example.test", password_hash="unused"))
        for number in range(3):
            session.add(DashboardSite(site_id=f"retry-{number}", owner_username="retry-owner", site_name=str(number), allowed_origin=f"https://retry{number}.test"))
        session.add(SitePlan(site_id="retry-0", plan="standard", stripe_subscription_id="sub_retry", stripe_subscription_status="active"))
        await session.commit()
    headers = {"Authorization": f"Bearer {dashboard_auth_module.create_access_token('retry-owner')[0]}"}
    other = {"Authorization": f"Bearer {dashboard_auth_module.create_access_token('retry-other')[0]}"}
    payload = {"request_id": str(uuid4()), "site_name": "Retry site", "site_domain": "retry-new.test", "approved_monthly_increase_usd": 5}

    def fail_billing(*args):
        raise sites.stripe.error.APIConnectionError("ambiguous connection failure")

    monkeypatch.setattr(sites, "purchase_slots", fail_billing)
    assert client.post("/api/sites", headers=headers, json=payload).status_code == 502
    assert client.get("/api/sites/provisioning", headers=headers).json()["request_id"] == payload["request_id"]
    assert client.get("/api/sites/provisioning", headers=other).json() is None
    assert client.post("/api/sites", headers=other, json=payload).status_code == 409
    assert client.post("/api/sites", headers=headers, json={**payload, "request_id": str(uuid4())}).status_code == 409
    monkeypatch.setattr(sites, "purchase_slots", lambda row: ("si_recovered", 1))
    assert client.post("/api/sites", headers=headers, json=payload).status_code == 200
    assert client.get("/api/sites/provisioning", headers=headers).json() is None


@pytest.mark.asyncio
async def test_collection_requires_payment_but_preserves_complimentary_beta(client):
    from fastapi import HTTPException
    from app.entitlements import require_active_collection, effective_plan_for_record
    now = datetime.now(timezone.utc)
    async with async_session_factory() as session:
        for state, allowed in [(None, True), ("incomplete", False), ("active", True), ("canceled", False), ("past_due", True)]:
            record = SitePlan(site_id=f"collection-state-{state}", plan="free", stripe_subscription_status=state,
                              stripe_subscription_id="sub_state" if state else None,
                              billing_grace_ends_at=now+timedelta(days=1) if state == "past_due" else None)
            session.add(record)
            await session.flush()
            if allowed:
                await require_active_collection(session, record.site_id)
            else:
                with pytest.raises(HTTPException):
                    await require_active_collection(session, record.site_id)
            if state == "past_due":
                record.billing_grace_ends_at = now-timedelta(days=1)
                with pytest.raises(HTTPException):
                    await require_active_collection(session, record.site_id)
        assert effective_plan_for_record(SitePlan(plan="standard", stripe_subscription_status="incomplete")) == "free"
        await session.rollback()


def test_account_workflow_migration_preserves_existing_users():
    import runpy
    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE dashboard_users (username VARCHAR(64) PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO dashboard_users VALUES ('existing')")
        migration = runpy.run_path(str(Path(__file__).parents[1] / "alembic/versions/2026_10_21_account_workflows.py"))
        with Operations.context(MigrationContext.configure(connection)):
            migration["upgrade"]()
            assert connection.exec_driver_sql("SELECT auth_version FROM dashboard_users").scalar() == 0
            assert {"password_resets", "site_provisioning"}.issubset(sa.inspect(connection).get_table_names())
            migration["downgrade"]()
            assert connection.exec_driver_sql("SELECT username FROM dashboard_users").scalar() == "existing"
    engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type,snapshot_state,snapshot_price", [
    ("customer.subscription.updated", "canceled", "price_order_standard"),
    ("customer.subscription.deleted", "active", "price_order_standard"),
    ("invoice.payment_failed", "active", "price_order_standard"),
    ("invoice.paid", "past_due", "price_order_standard"),
    ("checkout.session.completed", "canceled", "price_order_standard"),
    ("customer.subscription.updated", "active", "price_order_solo"),
])
async def test_billing_uses_current_state_not_delayed_snapshots(client, monkeypatch, event_type, snapshot_state, snapshot_price):
    from app.routers import stripe_billing as billing
    from app.entitlements import collection_is_active
    from uuid import uuid4
    site_id = f"ordered-{uuid4().hex}"
    monkeypatch.setattr(billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_order_standard")
    monkeypatch.setattr(billing.settings, "STRIPE_SOLO_PRICE_ID", "price_order_solo")
    async with async_session_factory() as session:
        session.add(SitePlan(site_id=site_id, plan="standard", stripe_subscription_id=site_id,
                             stripe_customer_id="cus_order", stripe_subscription_status="active"))
        await session.commit()
    snapshot = {"id": site_id, "customer": "cus_order", "status": snapshot_state,
                "metadata": {"site_id": site_id, "plan": "standard"},
                "items": {"data": [{"price": {"id": snapshot_price}, "quantity": 1}]}}

    async def retrieve(subscription_id):
        assert subscription_id == site_id
        return snapshot

    monkeypatch.setattr(billing, "_retrieve_current_subscription", retrieve)
    event = {"id": f"evt_{site_id}", "created": 1, "type": event_type, "data": {"object": {
        "id": site_id, "subscription": site_id, "customer": "cus_order", "status": "active",
        "metadata": {"site_id": site_id, "plan": "standard"}, "payment_status": "paid",
    }}}
    monkeypatch.setattr(billing.stripe.Webhook, "construct_event", lambda **_: event)
    response = client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}")
    assert response.status_code == 200, response.text
    async with async_session_factory() as session:
        record = await session.get(SitePlan, site_id)
        assert record.stripe_subscription_status == snapshot_state
        assert record.plan == ("free" if snapshot_state == "canceled" or snapshot_price.endswith("solo") else "standard")
        assert collection_is_active(record) == (snapshot_state != "canceled")


@pytest.mark.asyncio
async def test_billing_reconciliation_failure_retries_same_event(client, monkeypatch):
    from app.routers import stripe_billing as billing
    from fastapi import HTTPException
    monkeypatch.setattr(billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_retry_standard")
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="order-retry", plan="standard", stripe_subscription_id="sub_order_retry",
                             stripe_subscription_status="active"))
        await session.commit()
    fail = True

    async def retrieve(_):
        if fail:
            raise HTTPException(503, "Stripe unavailable")
        return {"id": "sub_order_retry", "customer": "cus_retry", "status": "canceled",
                "items": {"data": [{"price": {"id": "price_retry_standard"}}]}}

    monkeypatch.setattr(billing, "_retrieve_current_subscription", retrieve)
    event = {"id": "evt_retry_reconcile", "type": "invoice.payment_failed", "data": {"object": {
        "parent": {"subscription_details": {"subscription": {"id": "sub_order_retry"}}},
    }}}
    monkeypatch.setattr(billing.stripe.Webhook, "construct_event", lambda **_: event)
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").status_code == 503
    async with async_session_factory() as session:
        assert await session.get(StripeEvent, event["id"]) is None
        assert (await session.get(SitePlan, "order-retry")).stripe_subscription_status == "active"
    fail = False
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").status_code == 200
    async with async_session_factory() as session:
        assert (await session.get(SitePlan, "order-retry")).stripe_subscription_status == "canceled"


@pytest.mark.asyncio
async def test_old_subscription_cannot_replace_new_subscription(client, monkeypatch):
    from app.routers import stripe_billing as billing
    monkeypatch.setattr(billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_replace_standard")
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="replaced-account", plan="standard", stripe_subscription_id="sub_replaced_old",
                             stripe_subscription_status="canceled", stripe_customer_id="cus_old"))
        await session.commit()
    snapshots = {
        "sub_replaced_old": {"id": "sub_replaced_old", "customer": "cus_old", "status": "canceled", "created": 100,
                             "metadata": {"site_id": "replaced-account"}},
        "sub_replaced_new": {"id": "sub_replaced_new", "customer": "cus_new", "status": "active", "created": 200,
                             "metadata": {"site_id": "replaced-account"},
                             "items": {"data": [{"price": {"id": "price_replace_standard"}}]}},
    }

    async def retrieve(subscription_id):
        return snapshots[subscription_id]

    monkeypatch.setattr(billing, "_retrieve_current_subscription", retrieve)
    event = {"id": "evt_replaced_new", "type": "customer.subscription.created",
             "data": {"object": snapshots["sub_replaced_new"]}}
    monkeypatch.setattr(billing.stripe.Webhook, "construct_event", lambda **_: event)
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").status_code == 200
    for event_type in ("customer.subscription.deleted", "checkout.session.completed", "invoice.payment_failed"):
        event.update(id=f"evt_old_{event_type}", type=event_type,
                     data={"object": {"id": "sub_replaced_old", "subscription": "sub_replaced_old", "customer": "cus_old",
                                      "metadata": {"site_id": "replaced-account"}}})
        response = client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}")
        assert response.status_code == 200 and response.json()["status"] == "superseded"
    async with async_session_factory() as session:
        record = await session.get(SitePlan, "replaced-account")
        assert record.stripe_subscription_id == "sub_replaced_new"
        assert record.stripe_subscription_status == "active"
        assert record.stripe_customer_id == "cus_new"


@pytest.mark.asyncio
async def test_one_off_invoice_and_unrecognized_price_cannot_change_plan(client, monkeypatch):
    from app.routers import stripe_billing as billing
    monkeypatch.setattr(billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="price-unknown", plan="standard", stripe_subscription_id="sub_unknown",
                             stripe_customer_id="cus_unknown", stripe_subscription_status="active"))
        await session.commit()

    snapshot = {"id": "sub_unknown", "customer": "cus_unknown", "status": "past_due",
                "items": {"data": [{"price": {"id": "price_unconfigured"}}]}}

    async def retrieve(_):
        return snapshot

    monkeypatch.setattr(billing, "_retrieve_current_subscription", retrieve)
    event = {"id": "evt_one_off", "type": "invoice.payment_failed", "data": {"object": {"customer": "cus_unknown"}}}
    monkeypatch.setattr(billing.stripe.Webhook, "construct_event", lambda **_: event)
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").json()["status"] == "ignored"
    event["id"] = "evt_unknown_price"
    event["data"]["object"]["subscription"] = "sub_unknown"
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").status_code == 409
    async with async_session_factory() as session:
        assert (await session.get(SitePlan, "price-unknown")).plan == "standard"
        assert await session.get(StripeEvent, "evt_unknown_price") is None
    # Cancellation must still revoke collection for an archived/unconfigured price.
    snapshot["status"] = "canceled"
    assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "test"}, content=b"{}").status_code == 200
    async with async_session_factory() as session:
        assert (await session.get(SitePlan, "price-unknown")).stripe_subscription_status == "canceled"


@pytest.mark.asyncio
async def test_current_subscription_lookup_has_bounded_timeout_and_retries_via_webhook(monkeypatch):
    from app.routers import stripe_billing as billing
    from fastapi import HTTPException

    def fail_retrieve(subscription_id):
        assert subscription_id == "sub_network_failure"
        raise billing.stripe.error.APIConnectionError("unavailable")

    def fake_client(api_key, **kwargs):
        assert kwargs["max_network_retries"] == 0
        assert kwargs["http_client"]._timeout == 10
        assert "stripe_version" not in kwargs
        return SimpleNamespace(subscriptions=SimpleNamespace(retrieve=fail_retrieve))

    monkeypatch.setattr(billing.stripe, "StripeClient", fake_client)
    with pytest.raises(HTTPException) as error:
        await billing._retrieve_current_subscription("sub_network_failure")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_history_survives_upgrade_downgrade_without_double_counting(client):
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=10)
    site_id = "history-plan-continuity"
    async with async_session_factory() as session:
        session.add(SitePlan(site_id=site_id, plan="free"))
        for plan, value in [("free", 100), ("standard", 999)]:
            session.add(DpWindow(site_id=site_id, plan=plan, metric="pageviews", window_start=day,
                                 window_end=day+timedelta(days=1), value=value, variance=1,
                                 ci80_low=value, ci80_high=value, ci95_low=value, ci95_high=value))
        session.add(ReducerWatermark(site_id=site_id, plan="free", day=day.date(), reducer_version=REDUCER_VERSION,
                                    status="success", raw_report_count=100, dp_window_count=1, breakdown_rollup_count=1,
                                    reduced_at=day+timedelta(days=1), raw_purged_at=day+timedelta(days=4)))
        session.add(BreakdownRollup(site_id=site_id, plan="free", day=day.date(), dimension="sources",
                                    hostname="", day_type="all", label="Direct", metric="sessions", value=50))
        await session.commit()
    for plan in ["free", "standard", "free"]:
        await _set_site_plan(site_id, plan)
        response = client.get("/api/aggregate", params={"site_id": site_id, "metric": "pageviews",
                              "start": day.date().isoformat(), "end": day.date().isoformat()})
        assert response.status_code == 200, response.text
        assert [row["value"] for row in response.json()["windows"]] == [100]
        breakdown = client.get("/api/breakdown", params={"site_id": site_id, "dimension": "sources",
                               "start": day.date().isoformat(), "end": day.date().isoformat()})
        assert breakdown.status_code == 200, breakdown.text
        assert breakdown.json()["totals"]["sessions"] == 50


@pytest.mark.asyncio
async def test_import_cannot_replace_purged_day_or_remove_other_metrics(client):
    day = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=20)
    site_id = "purged-import-protection"
    async with async_session_factory() as session:
        session.add(SitePlan(site_id=site_id, plan="standard"))
        for metric, value in [("pageviews", 100), ("sessions", 50)]:
            session.add(DpWindow(site_id=site_id, plan="standard", metric=metric, window_start=day,
                                 window_end=day+timedelta(days=1), value=value, variance=1,
                                 ci80_low=value, ci80_high=value, ci95_low=value, ci95_high=value))
        session.add(ReducerWatermark(site_id=site_id, plan="standard", day=day.date(), reducer_version=REDUCER_VERSION,
                                    status="success", raw_report_count=150, dp_window_count=2, breakdown_rollup_count=1,
                                    reduced_at=day+timedelta(days=1), raw_purged_at=day+timedelta(days=4)))
        await session.commit()
    payload = {"site_id": site_id, "csv_text": f"day,metric,value\n{day.date()},pageviews,200\n"}
    preview = client.post("/api/import/historical-csv/preview", json=payload)
    assert preview.status_code == 200, preview.text
    assert not preview.json()["valid"]
    assert preview.json()["live_overlaps"]
    assert client.post("/api/import/historical-csv", json=payload).status_code == 409
    async with async_session_factory() as session:
        rows = (await session.execute(select(DpWindow).where(DpWindow.site_id == site_id))).scalars().all()
        assert {row.metric: row.value for row in rows} == {"pageviews": 100, "sessions": 50}
        # A late historical row must not bypass reducer's purged-day guard either.
        session.add(RawReport(site_id=site_id, kind="pageviews", day=day.date(), payload={"historical_import": True, "value": 200},
                              epsilon_used=0, sampling_rate=1, server_received_at=day))
        await session.commit()
        with pytest.raises(RuntimeError, match="Cannot rebuild a purged day"):
            await reduce_reports(session, start_day=day.date(), end_day=day.date(), site_id=site_id)
        rows = (await session.execute(select(DpWindow).where(DpWindow.site_id == site_id))).scalars().all()
        assert {row.metric: row.value for row in rows} == {"pageviews": 100, "sessions": 50}


@pytest.mark.asyncio
async def test_import_blocks_live_day_even_when_import_metric_is_different(client):
    day = datetime.now(timezone.utc).date() - timedelta(days=5)
    site_id = "import-other-metric"
    async with async_session_factory() as session:
        session.add(SitePlan(site_id=site_id, plan="standard"))
        session.add(RawReport(site_id=site_id, kind="sessions", day=day, payload={}, epsilon_used=0, sampling_rate=1))
        await session.commit()
    assert client.post("/api/import/historical-csv", json={"site_id": site_id,
                       "csv_text": f"day,metric,value\n{day},pageviews,10\n"}).status_code == 409


@pytest.mark.asyncio
async def test_capacity_request_is_owner_only_durable_and_never_charges(client, monkeypatch):
    from app import billing_capacity
    from app.models import CapacityRequest
    from app.routers import stripe_billing
    from fastapi import BackgroundTasks, HTTPException
    from app.schemas import CapacityRequestPayload
    now = datetime.now(timezone.utc)
    for name, value in (("STRIPE_SECRET_KEY", "sk_test_only"), ("STRIPE_WEBHOOK_SECRET", "whsec_test")):
        monkeypatch.setattr(stripe_billing.settings, name, value)
    monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
    async with async_session_factory() as session:
        for suffix in ("a", "b"):
            session.add(DashboardSite(site_id=f"capacity-{suffix}", owner_username="capacity-owner",
                                      site_name=suffix, allowed_origin="https://example.com", timezone="UTC"))
        session.add(SitePlan(site_id="capacity-a", plan="standard", stripe_customer_id="cus_capacity",
                             stripe_subscription_id="sub_capacity", stripe_subscription_status="active",
                             stripe_current_period_start=now-timedelta(days=5), stripe_current_period_end=now+timedelta(days=25)))
        await session.commit()
        await record_pageviews(session, "capacity-a", 900_000, now)
        await record_pageviews(session, "capacity-b", 200_000, now)
        await session.commit()
        payload = CapacityRequestPayload(site_id="capacity-b", additional_millions=2)
        tasks = BackgroundTasks()
        with pytest.raises(HTTPException) as forbidden:
            await billing_capacity.request_capacity(payload, tasks, {"sub": "not-owner"}, session)
        assert forbidden.value.status_code == 403
        result = await billing_capacity.request_capacity(payload, tasks, {"sub": "capacity-owner"}, session)
        repeated = await billing_capacity.request_capacity(payload, tasks, {"sub": "capacity-owner"}, session)
        assert result == repeated
        assert result["monthly_price_usd"] == 30
        assert len(tasks.tasks) == 1
        assert (await session.get(SitePlan, "capacity-a")).extra_pageview_quantity == 0
        with pytest.raises(HTTPException) as conflict:
            await billing_capacity.request_capacity(CapacityRequestPayload(site_id="capacity-a", additional_millions=3), tasks, {"sub": "capacity-owner"}, session)
        assert conflict.value.status_code == 409
        summary = await stripe_billing.billing_usage("capacity-b", {"sub": "capacity-owner"}, session)
        assert summary["current_period"]["accepted_pageviews"] == 1_100_000
        assert summary["total_pageview_capacity"] == 1_000_000
        assert summary["automatic_billing"] is False
        assert summary["pending_request"]["request_id"] == result["request_id"]
        assert len((await session.execute(select(CapacityRequest).where(CapacityRequest.account_key == "owner:capacity-owner"))).scalars().all()) == 1
    # Administration stays token-authenticated, independently of dashboard cookies.
    assert client.get("/api/admin/billing/capacity-requests").status_code in {401, 403}
    assert client.get("/api/admin/billing/capacity-requests", headers=ADMIN_HEADERS).status_code == 200
    resolved = client.post("/api/admin/billing/capacity-requests/resolve", headers=ADMIN_HEADERS,
                           json={"request_id": result["request_id"], "status": "declined"})
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "declined"


@pytest.mark.asyncio
async def test_billing_reads_do_not_mutate_stripe_and_existing_checkout_is_blocked(client, monkeypatch):
    from app.routers import stripe_billing
    from app.schemas import CheckoutSessionRequest, BillingPortalSessionRequest
    from fastapi import HTTPException
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_SECRET_KEY", "sk_test_only")
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_WEBHOOK_SECRET", "whsec_test_only")
    monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
    def no_stripe(*args, **kwargs):
        raise AssertionError("No Stripe mutation expected")
    monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "create", no_stripe)
    monkeypatch.setattr(stripe_billing.stripe.SubscriptionItem, "create", no_stripe)
    monkeypatch.setattr(stripe_billing.stripe.SubscriptionItem, "modify", no_stripe)
    async with async_session_factory() as session:
        session.add(DashboardSite(site_id="billing-solo-safe", owner_username="billing-safe", site_name="Solo",
                                  allowed_origin="https://example.com", timezone="UTC"))
        session.add(SitePlan(site_id="billing-solo-safe", plan="free", stripe_customer_id="cus_safe",
                             stripe_subscription_id="sub_safe", stripe_subscription_status="active"))
        await session.commit()
        status = await stripe_billing.billing_status("billing-solo-safe", {"sub": "billing-safe"}, session)
        assert status.can_manage_billing
        assert status.is_billing_owner
        assert status.aggregate_retention_days is None
        with pytest.raises(HTTPException) as conflict:
            await stripe_billing.create_checkout_session(CheckoutSessionRequest(site_id="billing-solo-safe", plan="standard"), {"sub": "billing-safe"}, session)
        assert conflict.value.status_code == 409
        with pytest.raises(HTTPException) as forbidden:
            await stripe_billing.create_billing_portal_session(BillingPortalSessionRequest(site_id="billing-solo-safe"), {"sub": "member"}, session)
        assert forbidden.value.status_code == 403
        monkeypatch.setattr(stripe_billing.stripe.billing_portal.Session, "create",
                            lambda **kwargs: SimpleNamespace(id="bps_safe", url="https://billing.stripe.test/session"))
        portal = await stripe_billing.create_billing_portal_session(BillingPortalSessionRequest(site_id="billing-solo-safe"), {"sub": "billing-safe"}, session)
        assert portal.session_id == "bps_safe"


@pytest.mark.asyncio
async def test_capacity_policy_handles_solo_provisional_and_ambiguous_accounts(client):
    from app.billing_capacity import account_billing_record, capacity_policy
    from app.routers.stripe_billing import billing_usage
    now = datetime.now(timezone.utc)
    async with async_session_factory() as session:
        site = DashboardSite(site_id="capacity-provisional", owner_username="provisional-owner", site_name="Test",
                             allowed_origin="https://example.com", timezone="UTC")
        session.add(site)
        await session.commit()
        await record_pageviews(session, site.site_id, 120_000, now)
        await session.commit()
        result = await billing_usage(site.site_id, None, session)
        assert result["total_pageview_capacity"] == 100_000
        assert result["current_period"]["period_basis"] == "unassigned_calendar_month"
        assert result["automatic_billing"] is False
        assert not result["can_request_capacity"]
        session.add(SitePlan(site_id=site.site_id, plan="standard", stripe_subscription_id="sub_amb_a", stripe_subscription_status="active"))
        session.add(DashboardSite(site_id="capacity-ambiguous", owner_username=site.owner_username, site_name="Other",
                                  allowed_origin="https://example.com", timezone="UTC"))
        session.add(SitePlan(site_id="capacity-ambiguous", plan="standard", stripe_subscription_id="sub_amb_b", stripe_subscription_status="active"))
        await session.commit()
        record, ambiguous = await account_billing_record(session, site)
        assert ambiguous
        assert capacity_policy(record, None, ambiguous)["total_pageview_capacity"] is None
        assert not capacity_policy(record, None, ambiguous)["can_request_capacity"]


@pytest.mark.asyncio
async def test_subscription_price_overrides_old_metadata_and_recognizes_capacity(client, monkeypatch):
    from app.routers import stripe_billing
    for name, value in (("STRIPE_SECRET_KEY", "sk_test_only"), ("STRIPE_WEBHOOK_SECRET", "whsec_test"),
                        ("STRIPE_STANDARD_PRICE_ID", "price_standard_test"),
                        ("STRIPE_PAGEVIEW_CAPACITY_PRICE_ID", "price_capacity_test")):
        monkeypatch.setattr(stripe_billing.settings, name, value)
    event = {"id": "evt_capacity_plan_change", "type": "customer.subscription.updated", "data": {"object": {
        "id": "sub_new_standard", "customer": "cus_new_standard", "status": "active",
        "metadata": {"site_id": "new-standard-capacity", "plan": "free"},
        "items": {"data": [
            {"id": "si_capacity", "price": {"id": "price_capacity_test"}, "quantity": 2},
            {"id": "si_base", "price": {"id": "price_standard_test"}, "quantity": 1,
             "current_period_start": 1790812800, "current_period_end": 1793491200},
        ]},
    }}}
    async def retrieve(_):
        return event["data"]["object"]
    monkeypatch.setattr(stripe_billing, "_retrieve_current_subscription", retrieve)
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="new-standard-capacity", plan="free"))
        await session.commit()
    async def no_sync(*args):
        pass
    monkeypatch.setattr(stripe_billing, "_sync_extra_site_subscription_item", no_sync)
    monkeypatch.setattr(stripe_billing.stripe.Webhook, "construct_event", lambda **_: event)
    response = client.post("/api/stripe/webhook", content=b"{}", headers={"Stripe-Signature": "mock"})
    assert response.status_code == 200
    assert client.post("/api/stripe/webhook", content=b"{}", headers={"Stripe-Signature": "mock"}).json()["status"] == "duplicate"
    async with async_session_factory() as session:
        record = await session.get(SitePlan, "new-standard-capacity")
        assert record.plan == "standard"
        assert record.extra_pageview_quantity == 2
        assert record.stripe_current_period_start is not None
        from app.billing_capacity import capacity_policy
        assert capacity_policy(record, None, False)["total_pageview_capacity"] == 3_000_000
    for value in (0, -1, 101, 1.5, True):
        from app.schemas import CapacityRequestPayload
        with pytest.raises(ValueError):
            CapacityRequestPayload(site_id="site", additional_millions=value)


@pytest.mark.asyncio
async def test_usage_dedupes_events_and_survives_raw_deletion(client):
    from sqlalchemy import delete
    site_id = "usage-dedupe"
    now = datetime.now(timezone.utc)
    event = {"site_id": site_id, "kind": "pageviews", "nonce": "page-1", "payload": {"url": "/"},
             "epsilon_used": 1, "sampling_rate": 1, "client_timestamp": now.isoformat()}
    payload = {"site_id": site_id, "server_received_at": now.isoformat(), "reports": [
        event, event, {**event, "nonce": "session-1", "kind": "sessions"},
        {**event, "nonce": "import-1", "payload": {"historical_import": True, "value": 1000}},
        {**event, "nonce": "wrong-site", "site_id": "different-tenant"},
        {**event, "nonce": "late", "client_timestamp": (now - timedelta(hours=1)).isoformat()},
    ]}
    for _ in range(2):
        assert client.post("/api/collect", json=payload, headers=COLLECT_HEADERS).status_code == 202
    async with async_session_factory() as session:
        usage = (await session.execute(select(AccountUsage).where(AccountUsage.site_id == site_id))).scalar_one()
        assert usage.accepted_pageviews == 1
        assert usage.period_basis == "unassigned_calendar_month"
        reports = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        assert len(reports) == 2
        await session.execute(delete(RawReport).where(RawReport.site_id == site_id))
        await session.commit()
    assert client.post("/api/collect", json=payload, headers=COLLECT_HEADERS).status_code == 202
    async with async_session_factory() as session:
        assert (await session.execute(select(AccountUsage.accepted_pageviews).where(AccountUsage.site_id == site_id))).scalar_one() == 1
        assert not (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()


@pytest.mark.asyncio
async def test_usage_pools_owner_sites_and_uses_exact_subscription_period(client, monkeypatch):
    now = datetime.now(timezone.utc)
    start, end = now - timedelta(days=10, hours=3), now + timedelta(days=20)
    async with async_session_factory() as session:
        session.add(DashboardUser(username="usage-owner", email="usage@example.com", password_hash="test"))
        for site_id in ("usage-owned-a", "usage-owned-b"):
            session.add(DashboardSite(site_id=site_id, owner_username="usage-owner", site_name=site_id,
                                      allowed_origin="https://example.com", timezone="UTC"))
        session.add(SitePlan(site_id="usage-owned-a", plan="standard", stripe_subscription_id="sub_usage",
                             stripe_current_period_start=start, stripe_current_period_end=end))
        await session.commit()
        await record_pageviews(session, "usage-owned-a", 3, now)
        await record_pageviews(session, "usage-owned-b", 4, now)
        await session.commit()
        rows = (await session.execute(select(AccountUsage).where(AccountUsage.account_key == "owner:usage-owner"))).scalars().all()
        assert sum(row.accepted_pageviews for row in rows) == 7
        assert all(row.period_basis == "stripe_period" for row in rows)
        assert all(row.period_start.replace(tzinfo=timezone.utc) == start for row in rows)
        _, _, _, basis = await usage_context(session, "usage-owned-b", end)
        assert basis == "unassigned_calendar_month"  # Renewal not confirmed; never invent billable usage.
        from app.routers.stripe_billing import billing_usage
        from fastapi import HTTPException
        monkeypatch.setattr(dashboard_auth_settings, "DASHBOARD_AUTH_ENABLED", True)
        with pytest.raises(HTTPException) as forbidden:
            await billing_usage(site_id="usage-owned-b", auth_claims={"sub": "other-user"}, session=session)
        assert forbidden.value.status_code == 403
        summary = await billing_usage(site_id="usage-owned-b", auth_claims={"sub": "usage-owner"}, session=session)
        assert summary["periods"][0]["accepted_pageviews"] == 7


@pytest.mark.asyncio
async def test_ingest_failure_rolls_back_batch_receipt_and_usage(client, monkeypatch):
    site_id = "usage-rollback"
    token = client.post("/api/upload-token", json={"site_id": site_id, "allowed_origin": "https://example.com",
                       "epsilon_budget": 1, "sampling_rate": 1}, headers=ADMIN_HEADERS).json()["token"]
    payload = {"token": token, "nonce": "rollback-batch", "batch": [{
        "site_id": site_id, "kind": "pageviews", "nonce": "rollback-event", "payload": {"url": "/"},
        "epsilon_used": 1, "sampling_rate": 1, "client_timestamp": datetime.now(timezone.utc).isoformat(),
    }]}
    original = shuffle_router.record_pageviews
    async def fail(*args, **kwargs):
        raise RuntimeError("Injected accounting failure")
    monkeypatch.setattr(shuffle_router, "record_pageviews", fail)
    with pytest.raises(RuntimeError, match="Injected accounting"):
        client.post("/api/shuffle", json=payload, headers={"Origin": "https://example.com"})
    async with async_session_factory() as session:
        assert (await session.execute(select(TokenNonce).where(TokenNonce.jti == "rollback-batch"))).scalar_one_or_none() is None
        assert not (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
    monkeypatch.setattr(shuffle_router, "record_pageviews", original)
    assert client.post("/api/shuffle", json=payload, headers={"Origin": "https://example.com"}).status_code == 202
    async with async_session_factory() as session:
        assert (await session.execute(select(AccountUsage.accepted_pageviews).where(AccountUsage.site_id == site_id))).scalar_one() == 1


@pytest.mark.asyncio
async def test_bounded_reducer_preserves_purged_history_and_rolls_back_failure(client, monkeypatch):
    from app.scheduler import nightly_reduce as reducer
    site_id = "bounded-reducer"
    old, recent = date(2026, 1, 2), date(2026, 1, 3)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(site_id=site_id, plan="free", metric="pageviews", value=90,
                            window_start=datetime(2026, 1, 2, tzinfo=timezone.utc))
    await _insert_raw_report(site_id=site_id, kind="pageviews", payload={"url": "/"}, day=recent,
                             server_received_at=datetime(2026, 1, 3, tzinfo=timezone.utc))
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=old, end_day=recent)
        await reduce_reports(session, start_day=old, end_day=recent)
        values = (await session.execute(select(DpWindow.value).where(DpWindow.site_id == site_id,
                  DpWindow.metric == "pageviews").order_by(DpWindow.window_start))).scalars().all()
        assert values == [90, 1]
    async def fail(*args, **kwargs):
        raise RuntimeError("Injected segment failure")
    monkeypatch.setattr(reducer, "_replace_segment_rollups", fail)
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="Injected segment"):
            await reduce_reports(session, start_day=recent, end_day=recent)
        values = (await session.execute(select(DpWindow.value).where(DpWindow.site_id == site_id,
                  DpWindow.metric == "pageviews").order_by(DpWindow.window_start))).scalars().all()
        assert values == [90, 1]
        run = await session.get(ReducerRun, (site_id, recent))
        assert run.status == "failed"
        assert (await session.execute(select(ReducerWatermark.status).where(ReducerWatermark.site_id == site_id))).scalar_one() == "success"


@pytest.mark.asyncio
async def test_reducer_row_guard_preserves_existing_outputs(client, monkeypatch):
    site_id, day = "bounded-overflow", date(2026, 1, 4)
    await _set_site_plan(site_id, "free")
    for index in range(2):
        await _insert_raw_report(site_id=site_id, kind="pageviews", payload={"url": f"/{index}"}, day=day,
                                 server_received_at=datetime(2026, 1, 4, tzinfo=timezone.utc))
    await _insert_dp_window(site_id=site_id, plan="free", metric="pageviews", value=42,
                            window_start=datetime(2026, 1, 4, tzinfo=timezone.utc))
    monkeypatch.setattr(reduce_settings, "REDUCER_MAX_REPORTS_PER_SITE_DAY", 1)
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError, match="exceeds"):
            await reduce_reports(session, start_day=day, end_day=day)
        assert (await session.execute(select(DpWindow.value).where(DpWindow.site_id == site_id))).scalar_one() == 42


@pytest.fixture
def publication_cleanup():
    yield
    # The existing API suite shares a session-scoped DB. These fault-injection
    # rows must not become jobs for unrelated scheduler/catch-up tests.
    async def cleanup():
        from sqlalchemy import delete
        sites = ["observed-free", "observed-standard", "legacy-dp-False", "legacy-dp-True",
                 "small-counts-free", "small-counts-standard", "observed-purge-history", "unknown-publication"]
        async with async_session_factory() as session:
            for table in reversed(Base.metadata.sorted_tables):
                if "site_id" in table.c:
                    await session.execute(delete(table).where(table.c.site_id.in_(sites)))
            await session.commit()
    asyncio.run(cleanup())


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_new_publications_are_observed_without_noise_or_count_projection(client, monkeypatch, plan, publication_cleanup):
    from app.scheduler import nightly_reduce as reducer
    from app.publication_mechanisms import OBSERVED_V1
    from app.models import SiteEpsilonLog

    site_id, day = f"observed-{plan}", date(2026, 12, 2)
    start = datetime.combine(day, datetime.min.time(), timezone.utc)
    await _set_site_plan(site_id, plan)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    monkeypatch.setattr(reduce_settings, "MIN_REPORTS_PER_WINDOW", 100000)

    def no_noise(*args, **kwargs):
        raise AssertionError("Frozen DP must not run on new publications")

    monkeypatch.setattr(reducer, "_laplace_noise", no_noise)
    # A second observed session without a pageview must not be clipped to one.
    events = [("pageviews", "a"), ("sessions", "a"), ("uniques", "a"),
              ("conversions", "a"), ("conversions", "a"), ("revenue", "a"), ("sessions", "b")]
    for kind, identity in events:
        await _insert_raw_report(site_id=site_id, kind=kind, day=day, server_received_at=start,
                                 payload={"url": "/", "value": 0, "conversion_type": "form_submit",
                                          "_visitor_day_hmac": identity, "_hostname": "example.test"})

    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site_id)
        rows = (await session.execute(select(DpWindow).where(DpWindow.site_id == site_id))).scalars().all()
        by_metric = {row.metric: row for row in rows}
        for metric, expected in {"pageviews": 1, "sessions": 2, "uniques": 1, "conversions": 2,
                                 "revenue": 0, "observed_sessions": 2, "converted_sessions": 1}.items():
            row = by_metric[metric]
            assert row.value == expected
            assert row.variance == 0
            assert row.ci80_low == row.ci80_high == row.ci95_low == row.ci95_high == expected
            assert row.publication_mechanism == OBSERVED_V1
        assert (await session.scalar(select(ReducerWatermark).where(
            ReducerWatermark.site_id == site_id))).publication_mechanism == OBSERVED_V1
        assert await session.scalar(select(SiteEpsilonLog).where(SiteEpsilonLog.site_id == site_id)) is None
        snapshot = {row.metric: row.value for row in rows}

    # Neither billing changes nor old epsilon configuration can re-noise a day.
    await _set_site_plan(site_id, "free" if plan == "standard" else "standard")
    monkeypatch.setattr(reduce_settings, "AGGREGATE_DP_EPSILON", 0.0001)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day, site_id=site_id)
        rows = (await session.execute(select(DpWindow).where(DpWindow.site_id == site_id))).scalars().all()
        assert {row.metric: row.value for row in rows} == snapshot
        assert all(row.plan == plan and row.publication_mechanism == OBSERVED_V1 for row in rows)

    params = {"site_id": site_id, "start": str(day), "end": str(day)}
    response = client.get("/api/metrics", params=params)
    assert response.status_code == 200
    metrics = {row["metric"]: row for row in response.json()["metrics"]}
    assert metrics["pageviews"]["value"] == 1
    assert metrics["sessions"]["value"] == 2
    assert metrics["revenue"]["value"] == 0
    assert metrics["conversion_rate"]["value"] == 0.5
    assert metrics["pageviews"]["publication_mechanisms"] == [OBSERVED_V1]
    response = client.get("/api/aggregate", params={**params, "metric": "pageviews"})
    assert response.status_code == 200
    assert response.json()["windows"][0]["publication_mechanism"] == OBSERVED_V1
    assert response.json()["windows"][0]["variance"] == 0
    response = client.get("/api/aggregate/segments", params={**params, "metric": "pageviews", "filter": "hostname:example.test"})
    assert response.status_code == 200
    assert response.json()["windows"][0]["variance"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("has_watermark", [False, True])
async def test_frozen_standard_dp_remains_for_legacy_replay(client, monkeypatch, has_watermark, publication_cleanup):
    from app.scheduler import nightly_reduce as reducer
    from app.publication_mechanisms import STANDARD_DP_V1
    from app.models import SiteEpsilonLog

    site_id, day = f"legacy-dp-{has_watermark}", date(2026, 12, 1)
    start = datetime.combine(day, datetime.min.time(), timezone.utc)
    # Billing no longer selects the publication policy, even without a watermark.
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(site_id=site_id, plan="standard", metric="pageviews", value=3, window_start=start)
    if has_watermark:
        async with async_session_factory() as session:
            session.add(ReducerWatermark(site_id=site_id, plan="standard", day=day,
                                         reducer_version=REDUCER_VERSION, status="success", reduced_at=start,
                                         raw_report_count=1, dp_window_count=1, breakdown_rollup_count=1))
            await session.commit()
    await _insert_raw_report(site_id=site_id, kind="pageviews", day=day, server_received_at=start, payload={"url": "/"})
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    monkeypatch.setattr(reduce_settings, "AGGREGATE_DP_EPSILON", 1)
    calls = []

    def legacy_noise(*args):
        calls.append(args)
        return 2

    monkeypatch.setattr(reducer, "_laplace_noise", legacy_noise)
    async with async_session_factory() as session:
        for _ in range(2):
            await reduce_reports(session, start_day=day, end_day=day, site_id=site_id)
            row = await session.scalar(select(DpWindow).where(DpWindow.site_id == site_id))
            assert (row.value, row.variance, row.plan, row.publication_mechanism) == (3, 2, "standard", STANDARD_DP_V1)
        watermark = await session.scalar(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        assert watermark.publication_mechanism == STANDARD_DP_V1
        assert await session.scalar(select(SiteEpsilonLog).where(SiteEpsilonLog.site_id == site_id)) is not None
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_low_and_zero_historical_counts_are_not_suppressed(client, plan, publication_cleanup):
    site_id = f"small-counts-{plan}"
    await _set_site_plan(site_id, plan)
    start = datetime(2026, 11, 30, tzinfo=timezone.utc)
    for metric, value in (("pageviews", 0), ("sessions", 1), ("conversions", 0)):
        await _insert_dp_window(site_id=site_id, plan=plan, metric=metric, value=value, variance=100, window_start=start)
    response = client.get("/api/metrics", params={"site_id": site_id})
    assert response.status_code == 200
    assert {row["metric"]: row["value"] for row in response.json()["metrics"]} == {
        "pageviews": 0, "sessions": 1, "conversions": 0,
    }


@pytest.mark.asyncio
async def test_observed_purge_and_legacy_history_preserve_publication_methods(client, monkeypatch, publication_cleanup):
    from app.publication_mechanisms import OBSERVED_V1, STANDARD_DP_V1

    site_id = "observed-purge-history"
    old, new = date(2026, 11, 30), date(2026, 12, 1)
    await _set_site_plan(site_id, "standard")
    await _insert_dp_window(site_id=site_id, plan="standard", metric="pageviews", value=12.345,
                            variance=2, window_start=datetime(2026, 11, 30, tzinfo=timezone.utc))
    await _insert_raw_report(site_id=site_id, kind="pageviews", day=new,
                             server_received_at=datetime(2026, 12, 1, tzinfo=timezone.utc), payload={"url": "/"})
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", True)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_RETENTION_HOURS", 0)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=old, end_day=new, site_id=site_id)
        assert (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all() == []
        watermark = await session.scalar(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        assert watermark.raw_purged_at and watermark.publication_mechanism == OBSERVED_V1
        await reduce_reports(session, start_day=old, end_day=new, site_id=site_id)
    response = client.get("/api/aggregate", params={"site_id": site_id, "metric": "pageviews", "start": str(old), "end": str(new)})
    assert response.status_code == 200
    rows = response.json()["windows"]
    assert [row["value"] for row in rows] == [12.345, 1]
    assert [row["publication_mechanism"] for row in rows] == [STANDARD_DP_V1, OBSERVED_V1]
    response = client.get("/api/metrics", params={"site_id": site_id})
    metric = next(row for row in response.json()["metrics"] if row["metric"] == "pageviews")
    assert metric["value"] == 13.345
    assert metric["variance"] == 2
    assert metric["publication_mechanisms"] == [OBSERVED_V1, STANDARD_DP_V1]


@pytest.mark.asyncio
async def test_unknown_publication_method_preserves_outputs(client, monkeypatch, publication_cleanup):
    site_id, day = "unknown-publication", date(2026, 12, 1)
    start = datetime.combine(day, datetime.min.time(), timezone.utc)
    await _set_site_plan(site_id, "standard")
    await _insert_dp_window(site_id=site_id, plan="standard", metric="pageviews", value=42, window_start=start)
    await _insert_raw_report(site_id=site_id, kind="pageviews", day=day, server_received_at=start, payload={"url": "/"})
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", False)
    async with async_session_factory() as session:
        row = await session.scalar(select(DpWindow).where(DpWindow.site_id == site_id))
        row.publication_mechanism = "future-method"
        await session.commit()
        with pytest.raises(RuntimeError, match="Unknown publication"):
            await reduce_reports(session, start_day=day, end_day=day, site_id=site_id)
        row = await session.scalar(select(DpWindow).where(DpWindow.site_id == site_id))
        assert row.value == 42
        assert row.publication_mechanism == "future-method"


async def _prepare_database() -> None:
    assert not IS_POSTGRES, "Tests expect sqlite database"
    if TEST_DB_PATH.exists():
        TEST_DB_PATH.unlink()
    table = Base.metadata.tables["ldp_reports"]
    pk_cols = list(table.primary_key.columns.keys())
    assert pk_cols == ["id"], f"Unexpected ldp_reports PK columns: {pk_cols}"
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def _set_site_plan(site_id: str, plan: str) -> None:
    async with async_session_factory() as session:
        record = await session.get(SitePlan, site_id)
        if record:
            record.plan = plan
        else:
            session.add(SitePlan(site_id=site_id, plan=plan))
        await session.commit()


async def _count_reports(site_id: str) -> tuple[int, int]:
    async with async_session_factory() as session:
        raw_count = len((await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all())
        ldp_count = len((await session.execute(select(LdpReport).where(LdpReport.site_id == site_id))).scalars().all())
        return raw_count, ldp_count


async def _create_site_api_key(site_id: str, key_id: str, full_key: str, allowed_origin: str, active: bool = True) -> None:
    async with async_session_factory() as session:
        session.add(
            SiteApiKey(
                site_id=site_id,
                key_id=key_id,
                key_prefix=f"vsk_{key_id}",
                key_hash=PasswordHasher().hash(full_key),
                allowed_origin_pattern=allowed_origin,
                is_active=active,
            )
        )
        await session.commit()


async def _insert_dp_window(
    *,
    site_id: str,
    plan: str,
    metric: str,
    value: float,
    variance: float = 1.0,
    window_start: datetime | None = None,
) -> None:
    start = (window_start or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    minutes = 3 if metric == "uniques" else 15
    end = start + timedelta(minutes=minutes)
    ci80_half = 1.2816
    ci95_half = 1.9599
    async with async_session_factory() as session:
        existing = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == site_id,
                    DpWindow.plan == plan,
                    DpWindow.metric == metric,
                    DpWindow.window_start == start,
                )
            )
        ).scalar_one_or_none()
        if existing:
            existing.window_end = end
            existing.value = value
            existing.variance = variance
            existing.ci80_low = max(0.0, value - ci80_half)
            existing.ci80_high = max(0.0, value + ci80_half)
            existing.ci95_low = max(0.0, value - ci95_half)
            existing.ci95_high = max(0.0, value + ci95_half)
        else:
            session.add(
                DpWindow(
                    site_id=site_id,
                    plan=plan,
                    metric=metric,
                    window_start=start,
                    window_end=end,
                    value=value,
                    variance=variance,
                    ci80_low=max(0.0, value - ci80_half),
                    ci80_high=max(0.0, value + ci80_half),
                    ci95_low=max(0.0, value - ci95_half),
                    ci95_high=max(0.0, value + ci95_half),
                )
            )
        await session.commit()


async def _insert_raw_report(
    *,
    site_id: str,
    kind: str,
    payload: dict,
    day: date | None = None,
    server_received_at: datetime | None = None,
) -> None:
    received_at = (server_received_at or datetime.now(timezone.utc)).replace(microsecond=0)
    async with async_session_factory() as session:
        session.add(
            RawReport(
                site_id=site_id,
                kind=kind,
                day=day or received_at.date(),
                payload=payload,
                epsilon_used=1.0,
                sampling_rate=1.0,
                server_received_at=received_at,
            )
        )
        await session.commit()


def _attribution_report(
    *,
    kind: str,
    payload: dict,
    minute: int,
    day: date = date(2026, 5, 9),
) -> SimpleNamespace:
    timestamp = datetime(day.year, day.month, day.day, 14, minute, tzinfo=timezone.utc)
    return SimpleNamespace(kind=kind, payload=payload, day=day, server_received_at=timestamp)


@pytest.fixture(scope="session", autouse=True)
def setup_database():
    asyncio.run(_prepare_database())
    yield
    asyncio.run(async_engine.dispose())
    TEST_DB_PATH.unlink(missing_ok=True)


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as test_client:
        yield test_client


def test_production_settings_fail_closed():
    with pytest.raises(ValueError, match="DASHBOARD_AUTH_ENABLED"):
        Settings(
            _env_file=None,
            UPLOAD_TOKEN_SECRET="test-upload-token-secret",
            APP_ENV="production",
            DASHBOARD_AUTH_ENABLED=False,
            DASHBOARD_AUTH_SECRET="test-dashboard-auth-secret",
        )

    with pytest.raises(ValueError, match="DASHBOARD_AUTH_ALLOW_PLAINTEXT_DEV"):
        Settings(
            _env_file=None,
            UPLOAD_TOKEN_SECRET="test-upload-token-secret",
            APP_ENV="production",
            DASHBOARD_AUTH_ENABLED=True,
            DASHBOARD_AUTH_SECRET="test-dashboard-auth-secret",
            DASHBOARD_AUTH_ALLOW_PLAINTEXT_DEV=True,
        )

    with pytest.raises(ValueError, match="required Stripe config"):
        Settings(
            _env_file=None,
            UPLOAD_TOKEN_SECRET="test-upload-token-secret",
            APP_ENV="production",
            DASHBOARD_AUTH_ENABLED=True,
            DASHBOARD_AUTH_SECRET="test-dashboard-auth-secret",
            BILLING_ENABLED=True,
        )


@pytest.mark.asyncio
async def test_token_issue_and_revoke(client):
    response = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-a",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 0.5,
        },
        headers=ADMIN_HEADERS,
    )
    assert response.status_code == 200
    token = response.json()["token"]
    jti = response.json()["jti"]

    revoke = client.post("/api/admin/revoke-token", json={"jti": jti}, headers=ADMIN_HEADERS)
    assert revoke.status_code == 204

    shuffle = client.post(
        "/api/shuffle",
        json={
            "token": token,
            "nonce": "nonce-invalid",
            "batch": [],
        },
        headers={"Origin": "https://example.com"},
    )
    assert shuffle.status_code == 401


@pytest.mark.asyncio
async def test_shuffle_rejects_tampered_upload_token(client):
    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-token-tamper",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    assert token_resp.status_code == 200
    token = token_resp.json()["token"]
    serialized, signature = token.split(".", 1)
    replacement = "A" if signature[0] != "A" else "B"
    tampered = f"{serialized}.{replacement}{signature[1:]}"

    shuffle = client.post(
        "/api/shuffle",
        json={"token": tampered, "nonce": "nonce-tampered-token", "batch": []},
        headers={"Origin": "https://example.com"},
    )
    assert shuffle.status_code == 401
    assert shuffle.json()["detail"] == "Invalid token"


@pytest.mark.asyncio
async def test_shuffle_rejects_signed_but_unregistered_upload_token(client):
    now = datetime.now(timezone.utc)
    token = sign_claims(
        {
            "site_id": "site-token-unregistered",
            "plan": "free",
            "allowed_origin": "https://example.com",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=15)).timestamp()),
            "jti": "unregistered-jti",
            "sampling_rate": 1.0,
            "epsilon_budget": 1.0,
        }
    )

    shuffle = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "nonce-unregistered-token", "batch": []},
        headers={"Origin": "https://example.com"},
    )
    assert shuffle.status_code == 401
    assert shuffle.json()["detail"] == "Token not registered"


@pytest.mark.asyncio
async def test_purge_expired_upload_tokens_keeps_recent_and_active_tokens():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    original_grace_seconds = maintenance_settings.UPLOAD_TOKEN_PURGE_GRACE_SECONDS
    maintenance_settings.UPLOAD_TOKEN_PURGE_GRACE_SECONDS = 24 * 60 * 60
    hasher = PasswordHasher()
    try:
        async with async_session_factory() as session:
            session.add_all(
                [
                    UploadToken(
                        site_id="site-purge",
                        jti="purge-old-expired",
                        token_hash=hasher.hash("purge-old-expired-token"),
                        iat=now - timedelta(days=3),
                        exp=now - timedelta(days=2),
                        allowed_origin="https://example.com",
                        sampling_rate=1.0,
                        epsilon_budget=1.0,
                    ),
                    UploadToken(
                        site_id="site-purge",
                        jti="purge-recent-expired",
                        token_hash=hasher.hash("purge-recent-expired-token"),
                        iat=now - timedelta(hours=2),
                        exp=now - timedelta(hours=1),
                        allowed_origin="https://example.com",
                        sampling_rate=1.0,
                        epsilon_budget=1.0,
                    ),
                    UploadToken(
                        site_id="site-purge",
                        jti="purge-active",
                        token_hash=hasher.hash("purge-active-token"),
                        iat=now,
                        exp=now + timedelta(minutes=15),
                        allowed_origin="https://example.com",
                        sampling_rate=1.0,
                        epsilon_budget=1.0,
                    ),
                ]
            )
            await session.commit()

            deleted = await purge_expired_upload_tokens(session, now=now)
            remaining = {
                token.jti
                for token in (
                    await session.execute(
                        select(UploadToken).where(UploadToken.site_id == "site-purge")
                    )
                ).scalars()
            }

        assert deleted == 1
        assert remaining == {"purge-recent-expired", "purge-active"}
    finally:
        maintenance_settings.UPLOAD_TOKEN_PURGE_GRACE_SECONDS = original_grace_seconds


@pytest.mark.asyncio
async def test_nonce_replay_rejected(client):
    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-a",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    token = token_resp.json()["token"]

    batch = [
        {
            "site_id": "site-a",
            "kind": "pageviews",
            "payload": {"randomized_bit": 1, "probability_true": 0.6, "probability_false": 0.4, "variance": 0.24},
            "epsilon_used": 0.5,
            "sampling_rate": 1.0,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        }
    ]
    first = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "same-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert first.status_code == 202
    second = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "same-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert second.status_code in (401, 409)


@pytest.mark.asyncio
async def test_shuffle_requires_origin_header(client):
    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-origin-required",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    token = token_resp.json()["token"]

    batch = [
        {
            "site_id": "site-origin-required",
            "kind": "pageviews",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        }
    ]
    resp = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "nonce-origin-required", "batch": batch},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_stale_payload_rejected(client):
    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-b",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    token = token_resp.json()["token"]
    stale_ts = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    batch = [
        {
            "site_id": "site-b",
            "kind": "pageviews",
            "payload": {"randomized_bit": 1, "probability_true": 0.6, "probability_false": 0.4, "variance": 0.24},
            "epsilon_used": 0.5,
            "sampling_rate": 1.0,
            "client_timestamp": stale_ts,
        }
    ]
    resp = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "fresh-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert resp.status_code == 202  # accepted but dropped internally


@pytest.mark.asyncio
async def test_forecast_requires_history(client):
    response = client.get("/api/forecast/pageviews", params={"site_id": "missing"})
    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_history"
    assert response.json()["forecast"] == []
    assert response.json()["observed_days"] == 0


@pytest.mark.asyncio
async def test_forecast_response_clamps_stored_negative_values(client):
    site_id = "site-negative-forecast"
    await _set_site_plan(site_id, "standard")

    async with async_session_factory() as session:
        session.add(
            Forecast(
                site_id=site_id,
                plan="standard",
                metric="pageviews",
                day=date(2026, 6, 15),
                yhat=12.0,
                yhat_lower=-8.0,
                yhat_upper=20.0,
                mape=0.1,
                has_anomaly=True,
                z_score=0.0,
                anomaly_day=date(2026, 6, 14),
                anomaly_actual=30.0,
                anomaly_expected=12.0,
                trained_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    response = client.get("/api/forecast/pageviews", params={"site_id": site_id})

    assert response.status_code == 200
    assert response.json()["forecast"] == [
        {"day": "2026-06-15", "yhat": 12.0, "yhat_lower": 0.0, "yhat_upper": 20.0}
    ]
    assert response.json()["anomaly_day"] == "2026-06-14"
    assert response.json()["anomaly_actual"] == 30.0
    assert response.json()["anomaly_expected"] == 12.0


@pytest.mark.asyncio
async def test_forecast_response_hides_stale_or_untrained_forecasts(client):
    site_id = "site-stale-forecast"
    await _set_site_plan(site_id, "standard")
    old_trained_at = datetime.now(timezone.utc) - timedelta(days=3)

    async with async_session_factory() as session:
        session.add_all(
            [
                Forecast(
                    site_id=site_id,
                    plan="standard",
                    metric="pageviews",
                    day=date(2026, 6, 15),
                    yhat=12.0,
                    yhat_lower=10.0,
                    yhat_upper=14.0,
                    mape=0.1,
                    has_anomaly=False,
                    z_score=0.0,
                    trained_at=None,
                ),
                Forecast(
                    site_id=site_id,
                    plan="standard",
                    metric="sessions",
                    day=date(2026, 6, 15),
                    yhat=8.0,
                    yhat_lower=6.0,
                    yhat_upper=10.0,
                    mape=0.1,
                    has_anomaly=False,
                    z_score=0.0,
                    trained_at=old_trained_at,
                ),
            ]
        )
        await session.commit()

    untrained = client.get("/api/forecast/pageviews", params={"site_id": site_id})
    stale = client.get("/api/forecast/sessions", params={"site_id": site_id})

    for response in (untrained, stale):
        assert response.status_code == 200
        assert response.json()["status"] == "stale"
        assert response.json()["forecast"] == []


@pytest.mark.asyncio
async def test_solo_blocks_advanced_forecast_metrics(client):
    site_id = "site-solo-forecast-gate"
    await _set_site_plan(site_id, "free")

    async with async_session_factory() as session:
        session.add(
            Forecast(
                site_id=site_id,
                plan="free",
                metric="revenue",
                day=date.today() + timedelta(days=1),
                yhat=25.0,
                yhat_lower=20.0,
                yhat_upper=30.0,
                mape=0.1,
                has_anomaly=False,
                z_score=0.0,
                trained_at=datetime.now(timezone.utc),
            )
        )
        await session.commit()

    blocked = client.get("/api/forecast/revenue", params={"site_id": site_id})
    assert blocked.status_code == 403
    assert "Upgrade to Standard" in blocked.json()["detail"]

    allowed = client.get("/api/forecast/pageviews", params={"site_id": site_id})
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "insufficient_history"


def test_non_negative_forecast_interval_preserves_valid_bounds():
    assert _non_negative_forecast_interval(12.0, -8.0, 20.0) == (12.0, 0.0, 20.0)
    assert _non_negative_forecast_interval(-5.0, -10.0, -1.0) == (0.0, 0.0, 0.0)
    assert _non_negative_forecast_interval(5.0, 8.0, 3.0) == (5.0, 5.0, 5.0)


def test_forecast_calendar_preserves_explicit_zero_but_never_invents_missing_days():
    from app.scheduler.prophet_job import _daily_dataframe
    frame = _daily_dataframe([
        {"ds": date(2026, 1, 1), "y": 4},
        {"ds": date(2026, 1, 1), "y": 6},
        {"ds": date(2026, 1, 3), "y": 0},
        {"ds": date(2026, 2, 1), "y": 10},
    ])
    assert frame.to_dict("records") == [
        {"ds": date(2026, 1, 1), "y": 10},
        {"ds": date(2026, 1, 3), "y": 0},
        {"ds": date(2026, 2, 1), "y": 10},
    ]
    # Pre-outage observations must not masquerade as a recent 28-day baseline.
    old = [{"ds": date(2026, 1, 1) + timedelta(days=i), "y": 100} for i in range(28)]
    scored = _with_anomaly_flags(_daily_dataframe([*old, {"ds": date(2026, 3, 1), "y": 1000}]))
    assert not bool(scored.iloc[-1]["is_anomaly"])


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected", [
    ("sparse_import", "insufficient_history"),
    ("recent_outage", "awaiting_data"),
    ("explicit_zeros", "insufficient_signal"),
    ("interior_gap", "pending"),
])
async def test_forecast_refresh_records_history_coverage(client, monkeypatch, case, expected):
    from app.models import ForecastRefresh
    from app.scheduler import prophet_job
    site_id = f"forecast-coverage-{case}"
    today = datetime.now(timezone.utc).date()
    offsets = list(range(1, 81))
    if case == "sparse_import":
        offsets = offsets[::4]
    elif case == "recent_outage":
        offsets = list(range(4, 84))
    elif case == "interior_gap":
        offsets = [i for i in offsets if not 20 <= i <= 29]
    for offset in offsets:
        await _insert_dp_window(site_id=site_id, metric="pageviews", plan="free",
                                value=0 if case == "explicit_zeros" else 10,
                                window_start=datetime.combine(today - timedelta(days=offset), datetime.min.time(), timezone.utc))
    before = client.get("/api/forecast/pageviews", params={"site_id": site_id}).json()
    assert before["status"] == expected
    assert before["observed_days"] == len(offsets)
    assert before["missing_days"] == max(offsets) - min(offsets) + 1 - len(offsets)

    async def skipped_training(*args, **kwargs):
        assert case == "interior_gap"  # Other cases must never reach the model.
        return None
    monkeypatch.setattr(prophet_job, "train_prophet", skipped_training)
    async with async_session_factory() as session:
        assert await prophet_job.refresh_site_metric_forecast(session, site_id=site_id, metric="pageviews") is None
    async with async_session_factory() as session:
        saved = await session.get(ForecastRefresh, (site_id, "free", "pageviews"))
        assert saved.status == ("insufficient_signal" if case == "interior_gap" else expected)
        assert saved.observed_days == len(offsets)
    after = client.get("/api/forecast/pageviews", params={"site_id": site_id}).json()
    assert after["status"] == saved.status
    assert after["attempted_at"]


@pytest.mark.asyncio
async def test_forecast_failed_refresh_is_durable_and_recovers(client, monkeypatch):
    from app.models import ForecastRefresh
    from app.scheduler import prophet_job
    site_id = "forecast-failure-recovery"
    today = datetime.now(timezone.utc).date()
    for offset in range(1, 61):
        await _insert_dp_window(site_id=site_id, metric="pageviews", plan="free", value=100,
                                window_start=datetime.combine(today - timedelta(days=offset), datetime.min.time(), timezone.utc))
    async def broken_training(*args, **kwargs):
        raise RuntimeError("internal diagnostic must not reach the dashboard")
    monkeypatch.setattr(prophet_job, "train_prophet", broken_training)
    async with async_session_factory() as session:
        with pytest.raises(RuntimeError):
            await prophet_job.refresh_site_metric_forecast(session, site_id=site_id, metric="pageviews")
    failed = client.get("/api/forecast/pageviews", params={"site_id": site_id})
    assert failed.json()["status"] == "failed"
    assert failed.json()["forecast"] == []
    assert "internal diagnostic" not in failed.text

    async def successful_training(session, **kwargs):
        row = Forecast(site_id=site_id, plan="free", metric="pageviews", day=today,
                       yhat=100, yhat_lower=80, yhat_upper=120, mape=0.1,
                       trained_at=datetime.now(timezone.utc), has_anomaly=False, z_score=0)
        session.add(row)
        await session.commit()
        return [row]
    async def no_customer_alert(*args, **kwargs):
        return None
    monkeypatch.setattr(prophet_job, "train_prophet", successful_training)
    monkeypatch.setattr(prophet_job, "notify_anomaly_if_needed", no_customer_alert)
    async with async_session_factory() as session:
        await prophet_job.refresh_site_metric_forecast(session, site_id=site_id, metric="pageviews")
    ready = client.get("/api/forecast/pageviews", params={"site_id": site_id}).json()
    assert ready["status"] == "ready"
    assert ready["forecast"][0]["yhat"] == 100
    async with async_session_factory() as session:
        saved = await session.get(ForecastRefresh, (site_id, "free", "pageviews"))
        assert saved.status == "ready"


@pytest.mark.asyncio
async def test_breakdown_comparisons_lookup_exact_labels_and_preserve_denominators(client):
    site_id = "comparison-long-tail"
    day = date(2026, 11, 1)
    async with async_session_factory() as session:
        session.add(ReducerWatermark(site_id=site_id, plan="free", day=day, reducer_version=REDUCER_VERSION,
                                    status="success", raw_report_count=100, dp_window_count=1,
                                    breakdown_rollup_count=55, reduced_at=datetime.now(timezone.utc)))
        for index in range(1, 56):
            session.add(BreakdownRollup(site_id=site_id, plan="free", day=day, dimension="sources",
                                       label=f"source-{index}", metric="sessions", value=index,
                                       hostname="", day_type="all"))
        await session.commit()
    params = {"site_id": site_id, "dimension": "sources", "start": str(day), "end": str(day), "limit": 50}
    top = client.get("/api/breakdown", params=params).json()
    assert top["truncated"]
    assert "source-1" not in {row["label"] for row in top["rows"]}
    requested = client.get("/api/breakdown", params={**params, "label": ["source-1", "new-source"]}).json()
    assert requested["rows"][0]["value"] == 1
    assert requested["total"] == top["total"] == sum(range(1, 56))
    assert requested["matched_labels"] == ["source-1", "new-source"]
    assert not requested["truncated"]
    assert requested["coverage_complete"]
    partial = client.get("/api/breakdown", params={**params, "start": str(day - timedelta(days=1))}).json()
    assert not partial["coverage_complete"]
    assert partial["total"] == top["total"]
    assert client.get("/api/breakdown", params={**params, "label": [str(i) for i in range(51)]}).status_code == 422


def test_forecast_anomaly_detection_excludes_spike_from_fit():
    import pandas as pd

    start = date(2026, 1, 1)
    rows = [{"ds": start + timedelta(days=offset), "y": 100.0} for offset in range(35)]
    rows.append({"ds": start + timedelta(days=35), "y": 1200.0})

    scored = _with_anomaly_flags(pd.DataFrame(rows))
    fit = _forecast_fit_frame(scored)

    assert bool(scored.iloc[-1]["is_anomaly"]) is True
    assert scored.iloc[-1]["anomaly_z"] > 0
    assert scored.iloc[-1]["anomaly_expected"] == 100.0
    assert len(fit) == len(scored) - 1
    assert fit["y"].max() == 100.0


def test_sparse_anomaly_detection_suppresses_single_count_jitter():
    import pandas as pd

    start = date(2026, 1, 1)
    sparse_history = [0.0] * 27 + [1.0]
    jitter_rows = [
        {"ds": start + timedelta(days=offset), "y": value}
        for offset, value in enumerate([*sparse_history, 1.0])
    ]
    spike_rows = [
        {"ds": start + timedelta(days=offset), "y": value}
        for offset, value in enumerate([*sparse_history, 5.0])
    ]

    jitter_scored = _with_anomaly_flags(pd.DataFrame(jitter_rows))
    spike_scored = _with_anomaly_flags(pd.DataFrame(spike_rows))

    assert bool(jitter_scored.iloc[-1]["is_anomaly"]) is False
    assert bool(spike_scored.iloc[-1]["is_anomaly"]) is True


def test_forecast_horizon_starts_after_latest_observed_day_when_latest_is_anomaly():
    import pandas as pd

    start = date(2026, 1, 1)
    rows = [{"ds": start + timedelta(days=offset), "y": 100.0} for offset in range(35)]
    rows.append({"ds": start + timedelta(days=35), "y": 1200.0})
    scored = _with_anomaly_flags(pd.DataFrame(rows))

    horizon = _forecast_horizon_frame(scored, 3)

    assert bool(scored.iloc[-1]["is_anomaly"]) is True
    assert horizon["ds"].tolist() == [
        date(2026, 2, 6),
        date(2026, 2, 7),
        date(2026, 2, 8),
    ]


@pytest.mark.asyncio
async def test_dashboard_notes_create_list_and_delete(client):
    site_id = "site-dashboard-notes"
    original_auth_enabled = dashboard_auth_settings.DASHBOARD_AUTH_ENABLED
    original_allow_unclaimed = dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = False
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = True
    try:
        create_resp = client.post(
            "/api/notes",
            json={
                "site_id": site_id,
                "day": "2026-06-15",
                "metric": "pageviews",
                "body": "Heavy rain increased lake-level checks.",
            },
        )
        assert create_resp.status_code == 201
        note = create_resp.json()
        assert note["site_id"] == site_id
        assert note["day"] == "2026-06-15"
        assert note["metric"] == "pageviews"
        assert note["body"] == "Heavy rain increased lake-level checks."

        list_resp = client.get(
            "/api/notes",
            params={"site_id": site_id, "start": "2026-06-01", "end": "2026-06-30"},
        )
        assert list_resp.status_code == 200
        assert [row["id"] for row in list_resp.json()["notes"]] == [note["id"]]

        delete_resp = client.delete(f"/api/notes/{note['id']}", params={"site_id": site_id})
        assert delete_resp.status_code == 204

        async with async_session_factory() as session:
            remaining = (
                await session.execute(select(DashboardNote).where(DashboardNote.site_id == site_id))
            ).scalars().all()
        assert remaining == []
    finally:
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = original_auth_enabled
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = original_allow_unclaimed


@pytest.mark.asyncio
async def test_site_alert_settings_store_destinations_without_echoing_slack_secret(client):
    site_id = "site-alert-settings"
    owner = "alert-owner"
    original_auth_enabled = dashboard_auth_settings.DASHBOARD_AUTH_ENABLED
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = False
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="alert-owner@example.com",
                password_hash="hash",
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Alert Settings",
                allowed_origin="https://alerts.example.com",
            )
        )
        session.add(SitePlan(site_id=site_id, plan="standard"))
        await session.commit()

    try:
        default = client.get("/api/site-alerts", params={"site_id": site_id})
        assert default.status_code == 200
        assert default.json()["anomaly_alerts_enabled"] is False
        assert default.json()["slack_webhook_url_set"] is False

        missing_webhook = client.put(
            "/api/site-alerts",
            json={
                "site_id": site_id,
                "anomaly_alerts_enabled": True,
                "slack_enabled": True,
                "email_enabled": False,
                "email_recipients": [],
            },
        )
        assert missing_webhook.status_code == 400

        saved = client.put(
            "/api/site-alerts",
            json={
                "site_id": site_id,
                "anomaly_alerts_enabled": True,
                "slack_enabled": True,
                "slack_webhook_url": "https://hooks.slack.com/services/T000/B000/secret",
                "email_enabled": True,
                "email_recipients": ["Ops@example.com", "alerts@example.com"],
            },
        )
        assert saved.status_code == 200
        body = saved.json()
        assert body["anomaly_alerts_enabled"] is True
        assert body["slack_enabled"] is True
        assert body["slack_webhook_url_set"] is True
        assert "slack_webhook_url" not in body
        assert body["email_enabled"] is True
        assert body["email_recipients"] == ["ops@example.com", "alerts@example.com"]

        async with async_session_factory() as session:
            row = (
                await session.execute(select(SiteAlertSettings).where(SiteAlertSettings.site_id == site_id))
            ).scalar_one()
            assert row.slack_webhook_url == "https://hooks.slack.com/services/T000/B000/secret"
    finally:
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = original_auth_enabled


@pytest.mark.asyncio
async def test_site_goals_are_owner_managed_and_update_in_place(client):
    site_id = "site-goals"
    owner = "goals-owner"
    original_auth_enabled = dashboard_auth_settings.DASHBOARD_AUTH_ENABLED
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = False
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="goals-owner@example.com",
                password_hash="hash",
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Goals Site",
                allowed_origin="https://goals.example.com",
            )
        )
        await session.commit()

    try:
        empty = client.get("/api/site-goals", params={"site_id": site_id})
        assert empty.status_code == 200
        assert empty.json()["goals"] == []

        saved = client.put(
            "/api/site-goals",
            json={"site_id": site_id, "metric": "revenue", "target": 5000, "period_days": 30},
        )
        assert saved.status_code == 200
        assert saved.json()["goals"][0]["metric"] == "revenue"
        assert saved.json()["goals"][0]["target"] == 5000

        updated = client.put(
            "/api/site-goals",
            json={"site_id": site_id, "metric": "revenue", "target": 7500, "period_days": 30},
        )
        assert updated.status_code == 200
        assert updated.json()["goals"][0]["target"] == 7500

        conversion_all = client.put(
            "/api/site-goals",
            json={"site_id": site_id, "metric": "conversions", "target": 100, "period_days": 30},
        )
        assert conversion_all.status_code == 200
        conversion_specific = client.put(
            "/api/site-goals",
            json={
                "site_id": site_id,
                "metric": "conversions",
                "conversion_type": "demo_request",
                "target": 25,
                "period_days": 30,
            },
        )
        assert conversion_specific.status_code == 200
        conversion_type_goals = [
            goal for goal in conversion_specific.json()["goals"] if goal["metric"] == "conversions"
        ]
        assert any(goal["conversion_type"] is None and goal["target"] == 100 for goal in conversion_type_goals)
        assert any(goal["conversion_type"] == "Demo Request" and goal["target"] == 25 for goal in conversion_type_goals)

        conversion_specific_update = client.put(
            "/api/site-goals",
            json={
                "site_id": site_id,
                "metric": "conversions",
                "conversion_type": "demo-request",
                "target": 40,
                "period_days": 30,
            },
        )
        assert conversion_specific_update.status_code == 200
        conversion_type_goals = [
            goal for goal in conversion_specific_update.json()["goals"] if goal["metric"] == "conversions"
        ]
        assert sum(1 for goal in conversion_type_goals if goal["conversion_type"] == "Demo Request") == 1
        assert any(goal["conversion_type"] == "Demo Request" and goal["target"] == 40 for goal in conversion_type_goals)

        invalid_scope = client.put(
            "/api/site-goals",
            json={
                "site_id": site_id,
                "metric": "revenue",
                "conversion_type": "purchase",
                "target": 500,
                "period_days": 30,
            },
        )
        assert invalid_scope.status_code == 400

        async with async_session_factory() as session:
            rows = (
                await session.execute(
                    select(SiteGoal).where(SiteGoal.site_id == site_id, SiteGoal.metric == "revenue")
                )
            ).scalars().all()
            assert len(rows) == 1
            assert rows[0].target == 7500

        deleted_specific = client.delete(
            "/api/site-goals/conversions",
            params={"site_id": site_id, "conversion_type": "demo_request"},
        )
        assert deleted_specific.status_code == 200
        assert all(goal["conversion_type"] != "Demo Request" for goal in deleted_specific.json()["goals"])
        assert any(goal["metric"] == "conversions" and goal["conversion_type"] is None for goal in deleted_specific.json()["goals"])

        deleted = client.delete("/api/site-goals/revenue", params={"site_id": site_id})
        assert deleted.status_code == 200
        assert all(goal["metric"] != "revenue" for goal in deleted.json()["goals"])
    finally:
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = original_auth_enabled


@pytest.mark.asyncio
async def test_health_endpoints(client):
    assert client.get("/health/liveness").status_code == 200
    assert client.get("/health/readiness").status_code == 200


def test_metrics_endpoint_is_hidden_without_configured_token(client, monkeypatch):
    monkeypatch.setattr(app_settings, "METRICS_PUBLIC", False)
    monkeypatch.setattr(app_settings, "METRICS_AUTH_TOKEN", None)

    response = client.get("/metrics")

    assert response.status_code == 404


def test_metrics_endpoint_requires_configured_token(client, monkeypatch):
    monkeypatch.setattr(app_settings, "METRICS_PUBLIC", False)
    monkeypatch.setattr(app_settings, "METRICS_AUTH_TOKEN", "metrics-secret")

    missing = client.get("/metrics")
    wrong = client.get("/metrics", headers={"X-Metrics-Token": "wrong"})
    good = client.get("/metrics", headers={"X-Metrics-Token": "metrics-secret"})
    bearer = client.get("/metrics", headers={"Authorization": "Bearer metrics-secret"})

    assert missing.status_code == 401
    assert wrong.status_code == 401
    assert good.status_code == 200
    assert bearer.status_code == 200


@pytest.mark.asyncio
async def test_plan_aware_ingest_paths(client):
    await _set_site_plan("site-free", "free")
    await _set_site_plan("site-standard", "standard")
    await _set_site_plan("site-pro", "pro")

    for site_id, plan in (("site-free", "free"), ("site-standard", "standard"), ("site-pro", "pro")):
        token_resp = client.post(
            "/api/upload-token",
            json={
                "site_id": site_id,
                "allowed_origin": "https://example.com",
                "epsilon_budget": 1.0,
                "sampling_rate": 1.0,
                "plan": plan,
            },
            headers=ADMIN_HEADERS,
        )
        token = token_resp.json()["token"]
        batch = [
            {
                "site_id": site_id,
                "kind": "pageviews",
                "payload": {"randomized_bit": 1},
                "epsilon_used": 0.1,
                "sampling_rate": 1.0,
                "client_timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ]
        resp = client.post(
            "/api/shuffle",
            json={"token": token, "nonce": f"nonce-{site_id}", "batch": batch},
            headers={"Origin": "https://example.com"},
        )
        if plan == "pro":
            assert resp.status_code == 403
        else:
            assert resp.status_code == 202

    free_raw, free_ldp = await _count_reports("site-free")
    standard_raw, standard_ldp = await _count_reports("site-standard")
    assert free_raw > 0 and free_ldp == 0
    assert standard_raw > 0 and standard_ldp == 0


@pytest.mark.asyncio
async def test_privileged_endpoints_require_internal_tokens(client):
    unauth_upload = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-privileged",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
    )
    assert unauth_upload.status_code == 401

    unauth_revoke = client.post("/api/admin/revoke-tokens", json={"site_id": "site-privileged"})
    assert unauth_revoke.status_code == 401

    collect_payload = {
        "site_id": "site-privileged",
        "server_received_at": datetime.now(timezone.utc).isoformat(),
        "reports": [],
    }
    unauth_collect = client.post("/api/collect", json=collect_payload)
    assert unauth_collect.status_code == 401

    auth_collect = client.post("/api/collect", json=collect_payload, headers=COLLECT_HEADERS)
    assert auth_collect.status_code == 202


@pytest.mark.asyncio
async def test_scheduler_smoke(client):
    async with async_session_factory() as session:
        await reduce_reports(session, days=1)


@pytest.mark.asyncio
async def test_collect_enriches_country_from_ip_lookup_and_timezone_hint(client, monkeypatch):
    monkeypatch.setattr(shuffle_router, "_lookup_country_by_ip", lambda _: "US")
    site_id = "site-geo-timezone"
    now_iso = datetime.now(timezone.utc).isoformat()
    collect_payload = {
        "site_id": site_id,
        "server_received_at": now_iso,
        "reports": [
            {
                "site_id": site_id,
                "kind": "pageviews",
                "payload": {"url": "/"},
                "epsilon_used": 0.0,
                "sampling_rate": 1.0,
                "client_timestamp": now_iso,
            }
        ],
    }
    headers = {
        **COLLECT_HEADERS,
        "X-Forwarded-For": "198.51.100.44",
        "CloudFront-Viewer-Time-Zone": "America/New_York",
        "Origin": "https://example.com",
    }
    resp = client.post("/api/collect", json=collect_payload, headers=headers)
    assert resp.status_code == 202

    async with async_session_factory() as session:
        stmt = select(RawReport).where(RawReport.site_id == site_id)
        row = (await session.execute(stmt)).scalars().first()
        assert row is not None
        assert row.payload.get("_identity_hmac_version") == STANDARD_ID_VERSION
        assert row.payload.get("_session_hmac")
        assert row.payload.get("_visitor_day_hmac")
        assert row.payload.get("_country_code") == "US"
        assert row.payload.get("_timezone_hint") == "America/New_York"


@pytest.mark.asyncio
async def test_collect_drops_likely_bot_user_agent(client, monkeypatch):
    monkeypatch.setattr(shuffle_router.settings, "BOT_FILTER_ENABLED", True)
    site_id = "site-bot-filtered-ua"
    now_iso = datetime.now(timezone.utc).isoformat()
    collect_payload = {
        "site_id": site_id,
        "server_received_at": now_iso,
        "reports": [
            {
                "site_id": site_id,
                "kind": "pageviews",
                "payload": {"url": "/"},
                "epsilon_used": 0.0,
                "sampling_rate": 1.0,
                "client_timestamp": now_iso,
            }
        ],
    }
    headers = {
        **COLLECT_HEADERS,
        "Origin": "https://example.com",
        "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    }
    resp = client.post("/api/collect", json=collect_payload, headers=headers)
    assert resp.status_code == 202

    async with async_session_factory() as session:
        stmt = select(RawReport).where(RawReport.site_id == site_id)
        assert (await session.execute(stmt)).scalars().first() is None


@pytest.mark.asyncio
async def test_collect_drops_likely_bot_by_score_header(client, monkeypatch):
    monkeypatch.setattr(shuffle_router.settings, "BOT_FILTER_ENABLED", True)
    monkeypatch.setattr(shuffle_router.settings, "BOT_FILTER_MIN_CF_SCORE", 30)
    site_id = "site-bot-filtered-score"
    now_iso = datetime.now(timezone.utc).isoformat()
    collect_payload = {
        "site_id": site_id,
        "server_received_at": now_iso,
        "reports": [
            {
                "site_id": site_id,
                "kind": "pageviews",
                "payload": {"url": "/"},
                "epsilon_used": 0.0,
                "sampling_rate": 1.0,
                "client_timestamp": now_iso,
            }
        ],
    }
    headers = {
        **COLLECT_HEADERS,
        "Origin": "https://example.com",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_0)",
        "CF-Bot-Score": "1",
    }
    resp = client.post("/api/collect", json=collect_payload, headers=headers)
    assert resp.status_code == 202

    async with async_session_factory() as session:
        stmt = select(RawReport).where(RawReport.site_id == site_id)
        assert (await session.execute(stmt)).scalars().first() is None


@pytest.mark.asyncio
async def test_collect_keeps_human_traffic_when_bot_filter_enabled(client, monkeypatch):
    monkeypatch.setattr(shuffle_router.settings, "BOT_FILTER_ENABLED", True)
    site_id = "site-human-kept"
    now_iso = datetime.now(timezone.utc).isoformat()
    collect_payload = {
        "site_id": site_id,
        "server_received_at": now_iso,
        "reports": [
            {
                "site_id": site_id,
                "kind": "pageviews",
                "payload": {"url": "/"},
                "epsilon_used": 0.0,
                "sampling_rate": 1.0,
                "client_timestamp": now_iso,
            }
        ],
    }
    headers = {
        **COLLECT_HEADERS,
        "Origin": "https://example.com",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_0) AppleWebKit/537.36",
    }
    resp = client.post("/api/collect", json=collect_payload, headers=headers)
    assert resp.status_code == 202

    async with async_session_factory() as session:
        stmt = select(RawReport).where(RawReport.site_id == site_id)
        row = (await session.execute(stmt)).scalars().first()
        assert row is not None


def test_standard_hmac_session_key_stability_and_rollover():
    base_time = datetime(2026, 3, 18, 12, 5, tzinfo=timezone.utc)
    stable_key_1 = derive_standard_session_key(
        site_id="site-hmac",
        server_received_at=base_time,
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )
    stable_key_2 = derive_standard_session_key(
        site_id="site-hmac",
        server_received_at=base_time + timedelta(minutes=5),
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )
    rollover_key = derive_standard_session_key(
        site_id="site-hmac",
        server_received_at=base_time + timedelta(minutes=35),
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )

    assert stable_key_1 == stable_key_2
    assert stable_key_1 != rollover_key


def test_standard_hmac_v3_uses_full_ephemeral_user_agent_and_timezone_signals():
    base_time = datetime(2026, 3, 18, 12, 5, tzinfo=timezone.utc)
    chrome_ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    chrome_patch_ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_0) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.6422.142 Safari/537.36"
    )
    safari_ua = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4_0) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.4 Safari/605.1.15"
    )

    chrome_key = derive_standard_session_key(
        site_id="site-hmac-v2",
        server_received_at=base_time,
        ip_value="203.0.113.44",
        user_agent=chrome_ua,
        timezone_hint="America/Chicago",
    )
    chrome_patch_key = derive_standard_session_key(
        site_id="site-hmac-v2",
        server_received_at=base_time,
        ip_value="203.0.113.44",
        user_agent=chrome_patch_ua,
        timezone_hint="America/Chicago",
    )
    safari_key = derive_standard_session_key(
        site_id="site-hmac-v2",
        server_received_at=base_time,
        ip_value="203.0.113.44",
        user_agent=safari_ua,
        timezone_hint="America/Chicago",
    )
    denver_key = derive_standard_session_key(
        site_id="site-hmac-v2",
        server_received_at=base_time,
        ip_value="203.0.113.44",
        user_agent=chrome_ua,
        timezone_hint="America/Denver",
    )

    assert chrome_key != chrome_patch_key
    assert chrome_key != safari_key
    assert chrome_key != denver_key


def test_standard_dp_postprocessing_preserves_valid_traffic_order():
    pageviews, sessions, visitors = _coherent_traffic_values(2.0, 0.03, 0.08)

    assert pageviews >= sessions >= visitors
    assert sessions == pytest.approx(0.055)
    assert visitors == pytest.approx(0.055)


def test_daily_visitor_key_rotates_daily():
    base_time = datetime(2026, 3, 18, 12, 5, tzinfo=timezone.utc)
    day_key_1 = derive_daily_visitor_key(
        site_id="site-hmac",
        day=base_time.date(),
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )
    day_key_2 = derive_daily_visitor_key(
        site_id="site-hmac",
        day=base_time.date(),
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )
    next_day_key = derive_daily_visitor_key(
        site_id="site-hmac",
        day=(base_time + timedelta(days=1)).date(),
        ip_value="203.0.113.44",
        user_agent="Mozilla/5.0",
    )

    assert day_key_1 == day_key_2
    assert day_key_1 != next_day_key


def test_daily_visitor_key_uses_ip_specificity_for_standard_id_v2():
    day = date(2026, 3, 18)
    user_agent = (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/18.4 Mobile/15E148 Safari/604.1"
    )
    first = derive_daily_visitor_key(
        site_id="site-hmac-v2",
        day=day,
        ip_value="203.0.113.44",
        user_agent=user_agent,
        timezone_hint="America/Chicago",
    )
    nearby = derive_daily_visitor_key(
        site_id="site-hmac-v2",
        day=day,
        ip_value="203.0.113.45",
        user_agent=user_agent,
        timezone_hint="America/Chicago",
    )

    assert first != nearby


def test_resolve_client_ip_ignores_forwarded_headers_in_direct_mode():
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"x-forwarded-for", b"198.51.100.9, 10.0.0.2"),
            (b"cf-connecting-ip", b"203.0.113.44"),
        ],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert resolve_client_ip(request) == "172.16.0.10"


def test_resolve_client_ip_ignores_untrusted_forwarded_header():
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"forwarded", b'for="198.51.100.22:54321";proto=https'),
        ],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert resolve_client_ip(request) == "172.16.0.10"


@pytest.mark.parametrize("ip", ["203.0.113.44", "2001:db8::1"])
def test_railway_client_ip_uses_only_single_edge_header(monkeypatch, ip):
    monkeypatch.setattr(app_settings, "CLIENT_IP_SOURCE", "railway")
    request = Request({"type": "http", "client": ("10.0.0.1", 1234), "headers": [
        (b"x-real-ip", ip.encode()), (b"cf-connecting-ip", b"198.51.100.1"),
        (b"true-client-ip", b"198.51.100.2"), (b"x-forwarded-for", b"198.51.100.3, 10.0.0.2"),
        (b"forwarded", b"for=198.51.100.4"),
    ]})
    assert resolve_client_ip(request) == ip
    identity = dict(site_id="identity-unchanged", day=date(2026, 12, 3),
                    user_agent="Mozilla/5.0 review", timezone_hint="America/Chicago")
    assert derive_daily_visitor_key(**identity, ip_value=resolve_client_ip(request)) == derive_daily_visitor_key(**identity, ip_value=ip)


@pytest.mark.parametrize("headers", [
    [], [(b"x-real-ip", b"invalid")], [(b"x-real-ip", b"203.0.113.1, 203.0.113.2")],
    [(b"x-real-ip", b"203.0.113.1"), (b"x-real-ip", b"203.0.113.2")],
    [(b"x-forwarded-for", b"203.0.113.1")],
])
def test_railway_client_ip_fails_without_valid_edge_header(monkeypatch, headers):
    from fastapi import HTTPException
    monkeypatch.setattr(app_settings, "CLIENT_IP_SOURCE", "railway")
    request = Request({"type": "http", "client": ("10.0.0.1", 1234), "headers": headers})
    with pytest.raises(HTTPException) as caught:
        resolve_client_ip(request)
    assert caught.value.status_code == 400


@pytest.mark.parametrize("source, environment, expected", [
    ("auto", None, "direct"), ("auto", "production", "railway"),
    ("direct", "production", "direct"), ("railway", None, "railway"),
])
def test_client_ip_source_auto_is_runtime_configuration_not_request_headers(monkeypatch, source, environment, expected):
    monkeypatch.setattr(app_settings, "CLIENT_IP_SOURCE", source)
    monkeypatch.setattr(app_settings, "RAILWAY_ENVIRONMENT", None)
    monkeypatch.setattr(app_settings, "RAILWAY_ENVIRONMENT_NAME", environment)
    assert app_settings.client_ip_source() == expected


def test_rate_limiter_has_opaque_keys_bounded_attempts_and_idle_expiry():
    from app.rate_limiting import EphemeralRateLimiter
    now = [0.0]
    limiter = EphemeralRateLimiter(max_keys=2, clock=lambda: now[0])
    assert limiter.allow("site", "203.0.113.44", limit=2)
    assert limiter.allow("site", "203.0.113.44", limit=2)
    for _ in range(100):
        assert not limiter.allow("site", "203.0.113.44", limit=2)
    assert "203.0.113.44" not in repr(limiter._buckets)
    assert all(isinstance(key, bytes) and len(key) == 32 for key in limiter._buckets)
    assert max(len(bucket.events) for bucket in limiter._buckets.values()) == 3
    assert limiter.allow("other-site", "203.0.113.44", limit=2)
    # Saturation must not evict an active key and allow its rate limit to reset.
    assert not limiter.allow("new-site", "203.0.113.45", limit=2)
    assert len(limiter) == 2
    assert not limiter.allow("site", "203.0.113.44", limit=2)
    now[0] = 61
    limiter.cleanup()
    assert len(limiter) == 0
    assert limiter.allow("site", "203.0.113.44", limit=2)


def test_rate_limiter_sliding_window_and_instance_separation():
    from app.rate_limiting import EphemeralRateLimiter
    now = [0.0]
    first = EphemeralRateLimiter(clock=lambda: now[0])
    second = EphemeralRateLimiter(clock=lambda: now[0])
    assert first.allow("203.0.113.44", limit=2)
    assert second.allow("203.0.113.44", limit=2)
    assert set(first._buckets) != set(second._buckets)
    now[0] = 30
    assert first.allow("203.0.113.44", limit=2)
    now[0] = 59
    assert not first.allow("203.0.113.44", limit=2)
    now[0] = 61
    assert not first.allow("203.0.113.44", limit=2)  # Attempts at 30, 59, 61.
    now[0] = 122
    assert first.allow("203.0.113.44", limit=2)


@pytest.mark.asyncio
async def test_idle_rate_limit_cleanup_runs_without_new_requests(monkeypatch):
    from app import rate_limiting
    now = [0.0]
    limiter = rate_limiting.EphemeralRateLimiter(clock=lambda: now[0])
    limiter.allow("203.0.113.44", limit=1)
    monkeypatch.setattr(rate_limiting, "CLEANUP_INTERVAL_SECONDS", 0.001)
    now[0] = 61
    task = asyncio.create_task(rate_limiting.cleanup_rate_limiters_periodically())
    try:
        for _ in range(100):
            if len(limiter) == 0:
                break
            await asyncio.sleep(0.001)
        assert len(limiter) == 0
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_rate_limit_monitoring_does_not_export_ip(monkeypatch):
    from fastapi import HTTPException
    from prometheus_client import generate_latest
    from app.rate_limiting import EphemeralRateLimiter
    monkeypatch.setattr(shuffle_router, "rate_limiter", EphemeralRateLimiter())
    monkeypatch.setattr(shuffle_router.settings, "FREE_RATE_LIMIT_BUCKET_PER_MIN", 1)
    request = Request({"type": "http", "headers": [], "app": app})
    shuffle_router.apply_rate_limit("no-ip-metric", "203.0.113.44", request, "free")
    with pytest.raises(HTTPException) as caught:
        shuffle_router.apply_rate_limit("no-ip-metric", "203.0.113.44", request, "free")
    assert caught.value.status_code == 429
    metric = app.state.prometheus_counters["requests_rate_limited_total"]
    assert metric._labelnames == ("site_id",)
    text = generate_latest().decode()
    assert 'requests_rate_limited_total{site_id="no-ip-metric"} 1.0' in text
    assert "203.0.113.44" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_ingest_hardening_preserves_daily_identity_and_raw_dimensions(client, monkeypatch, plan):
    monkeypatch.setattr(app_settings, "CLIENT_IP_SOURCE", "railway")
    monkeypatch.setattr(shuffle_router, "_lookup_country_by_ip", lambda ip: "US" if ip == "203.0.113.44" else "CA")
    site_id = f"ip-hardening-{plan}"
    await _set_site_plan(site_id, plan)
    timestamp = datetime.now(timezone.utc)
    user_agent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_4 like Mac OS X) Mobile/15E148"
    response = client.post("/api/collect", headers={**COLLECT_HEADERS, "X-Real-IP": "203.0.113.44",
        "CF-Connecting-IP": "198.51.100.2", "User-Agent": user_agent, "Origin": "https://example.com"}, json={
        "site_id": site_id, "server_received_at": timestamp.isoformat(), "reports": [{
            "site_id": site_id, "kind": "pageviews", "client_timestamp": timestamp.isoformat(),
            "epsilon_used": 0, "sampling_rate": 1,
            "payload": {"url": "/pricing", "utm_source": "google", "utm_medium": "organic"},
        }],
    })
    assert response.status_code == 202, response.text
    async with async_session_factory() as session:
        row = await session.scalar(select(RawReport).where(RawReport.site_id == site_id))
        assert row.payload["_visitor_day_hmac"] == derive_daily_visitor_key(
            site_id=site_id, day=row.day, ip_value="203.0.113.44", user_agent=user_agent)
        assert row.payload["_identity_hmac_version"] == STANDARD_ID_VERSION
        assert row.payload["_country_code"] == "US"
        assert row.payload["_device_bucket"] == "mobile"
        assert row.payload["_hostname"] == "example.com"
        assert row.payload["url"] == "/pricing"
        assert row.payload["utm_source"] == "google"
        assert "203.0.113.44" not in str(row.payload)


def test_derive_country_code_prefers_country_header_over_ip_lookup(monkeypatch):
    monkeypatch.setattr(shuffle_router, "_lookup_country_by_ip", lambda _: "US")
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"cf-ipcountry", b"ca"),
        ],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert _derive_country_code(request, client_ip="198.51.100.22") == "CA"


def test_derive_country_code_falls_back_to_ip_lookup(monkeypatch):
    captured: dict[str, str | None] = {"ip": None}

    def _fake_lookup(ip_value: str | None) -> str | None:
        captured["ip"] = ip_value
        return "GB"

    monkeypatch.setattr(shuffle_router, "_lookup_country_by_ip", _fake_lookup)
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert _derive_country_code(request, client_ip="198.51.100.55") == "GB"
    assert captured["ip"] == "198.51.100.55"


def test_derive_timezone_hint_accepts_valid_iana_headers():
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"cloudfront-viewer-time-zone", b"America/Chicago"),
        ],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert _derive_timezone_hint(request) == "America/Chicago"


def test_derive_timezone_hint_rejects_invalid_values():
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "path": "/",
        "headers": [
            (b"x-timezone", b"Not/ARealZone"),
        ],
        "client": ("172.16.0.10", 12345),
        "server": ("testserver", 80),
        "scheme": "https",
    }
    request = Request(scope)
    assert _derive_timezone_hint(request) is None


def test_geoip_db_bootstrap_downloads_gzip_to_configured_path(monkeypatch, tmp_path):
    target = tmp_path / "geoip.mmdb"
    settings_obj = SimpleNamespace(
        GEOIP_COUNTRY_DB_PATH=str(target),
        GEOIP_COUNTRY_DB_URL="https://download.db-ip.com/free/dbip-country-lite-{year_month}.mmdb.gz",
        GEOIP_COUNTRY_DB_DOWNLOAD_TIMEOUT_SECONDS=10,
    )

    import gzip

    payload = b"fake-mmdb-content"
    gz_bytes = gzip.compress(payload)
    monkeypatch.setattr("app.geoip_db._download_geoip_bytes", lambda url, timeout_seconds: gz_bytes)

    resolved = ensure_geoip_database(settings_obj)
    assert resolved == str(target)
    assert target.read_bytes() == payload


def test_geoip_db_bootstrap_uses_existing_file_without_download(monkeypatch, tmp_path):
    target = tmp_path / "existing.mmdb"
    target.write_bytes(b"already-here")
    settings_obj = SimpleNamespace(
        GEOIP_COUNTRY_DB_PATH=str(target),
        GEOIP_COUNTRY_DB_URL="https://example.com/unused.mmdb.gz",
        GEOIP_COUNTRY_DB_DOWNLOAD_TIMEOUT_SECONDS=10,
    )

    called = {"download": False}

    def _fake_download(url: str, timeout_seconds: int) -> bytes:  # pragma: no cover - assertion below protects behavior
        called["download"] = True
        return b""

    monkeypatch.setattr("app.geoip_db._download_geoip_bytes", _fake_download)
    resolved = ensure_geoip_database(settings_obj)
    assert resolved == str(target)
    assert called["download"] is False


@pytest.mark.asyncio
async def test_standard_session_dedup_replay_resistance(client):
    await _set_site_plan("site-session-dedupe", "standard")

    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-session-dedupe",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
            "plan": "standard",
        },
        headers=ADMIN_HEADERS,
    )
    token = token_resp.json()["token"]
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    payload_day = now_dt.date()
    batch = [
        {
            "site_id": "site-session-dedupe",
            "kind": "sessions",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
        {
            "site_id": "site-session-dedupe",
            "kind": "sessions",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
    ]

    first = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "session-dedupe-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert first.status_code == 202

    replay = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "session-dedupe-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert replay.status_code in (401, 409)

    async with async_session_factory() as session:
        original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
        original_epsilon = reduce_settings.AGGREGATE_DP_EPSILON
        reduce_settings.MIN_REPORTS_PER_WINDOW = 1
        reduce_settings.AGGREGATE_DP_EPSILON = 10.0
        try:
            await reduce_reports(session, start_day=payload_day, end_day=payload_day)
        finally:
            reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports
            reduce_settings.AGGREGATE_DP_EPSILON = original_epsilon
        rows = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == "site-session-dedupe",
                    DpWindow.plan == "standard",
                    DpWindow.metric == "sessions",
                )
            )
        ).scalars().all()
        assert rows
        assert max(row.value for row in rows) <= 1.0


@pytest.mark.asyncio
async def test_standard_reducer_publishes_daily_windows_and_replaces_old_minute_rows(client):
    site_id = "site-standard-daily"
    target_day = date(2026, 5, 4)
    await _set_site_plan(site_id, "standard")
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="pageviews",
        value=99.0,
        window_start=datetime(2026, 5, 4, 12, 30, tzinfo=timezone.utc),
    )
    for minute in (5, 35, 55):
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/daily"},
            day=target_day,
            server_received_at=datetime(2026, 5, 4, 12, minute, tzinfo=timezone.utc),
        )

    async with async_session_factory() as session:
        original_epsilon = reduce_settings.AGGREGATE_DP_EPSILON
        reduce_settings.AGGREGATE_DP_EPSILON = 100.0
        try:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
        finally:
            reduce_settings.AGGREGATE_DP_EPSILON = original_epsilon

        rows = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == site_id,
                    DpWindow.plan == "standard",
                    DpWindow.metric == "pageviews",
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].window_start.replace(tzinfo=timezone.utc) == datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
        assert rows[0].window_end.replace(tzinfo=timezone.utc) == datetime(2026, 5, 5, 0, 0, tzinfo=timezone.utc)
        assert rows[0].value == pytest.approx(3.0, abs=0.1)


@pytest.mark.asyncio
async def test_free_reducer_publishes_sparse_daily_windows_without_minute_threshold(client):
    site_id = "site-free-sparse-daily"
    target_day = date(2026, 5, 4)
    await _set_site_plan(site_id, "free")
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"url": "/solo"},
        day=target_day,
        server_received_at=datetime(2026, 5, 4, 12, 30, tzinfo=timezone.utc),
    )

    async with async_session_factory() as session:
        original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
        reduce_settings.MIN_REPORTS_PER_WINDOW = 40
        try:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
        finally:
            reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports

        rows = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == site_id,
                    DpWindow.plan == "free",
                    DpWindow.metric == "pageviews",
                )
            )
        ).scalars().all()
        assert len(rows) == 1
        assert rows[0].window_start.replace(tzinfo=timezone.utc) == datetime(2026, 5, 4, 0, 0, tzinfo=timezone.utc)
        assert rows[0].window_end.replace(tzinfo=timezone.utc) == datetime(2026, 5, 5, 0, 0, tzinfo=timezone.utc)
        assert rows[0].value == 1.0


@pytest.mark.asyncio
async def test_reducer_publishes_measured_bounce_and_visit_duration(client):
    site_id = "site-measured-engagement"
    target_day = date(2026, 5, 7)
    await _set_site_plan(site_id, "free")
    reports = [
        ("sessions", {"_session_hmac": "sess-a"}, datetime(2026, 5, 7, 9, 0, tzinfo=timezone.utc)),
        ("pageviews", {"url": "/", "_session_hmac": "sess-a", "_client_timestamp": "2026-05-07T09:00:00+00:00"}, datetime(2026, 5, 7, 9, 0, tzinfo=timezone.utc)),
        ("pageviews", {"url": "/pricing", "_session_hmac": "sess-a", "_client_timestamp": "2026-05-07T09:02:00+00:00"}, datetime(2026, 5, 7, 9, 2, tzinfo=timezone.utc)),
        ("sessions", {"_session_hmac": "sess-b"}, datetime(2026, 5, 7, 10, 0, tzinfo=timezone.utc)),
        ("pageviews", {"url": "/contact", "_session_hmac": "sess-b", "_client_timestamp": "2026-05-07T10:00:00+00:00"}, datetime(2026, 5, 7, 10, 0, tzinfo=timezone.utc)),
    ]
    for kind, payload, received_at in reports:
        await _insert_raw_report(
            site_id=site_id,
            kind=kind,
            payload=payload,
            day=target_day,
            server_received_at=received_at,
        )

    async with async_session_factory() as session:
        await reduce_reports(session, start_day=target_day, end_day=target_day)
        rows = (
            await session.execute(select(DpWindow).where(DpWindow.site_id == site_id, DpWindow.plan == "free"))
        ).scalars().all()
        by_metric = {row.metric: row for row in rows}
        assert by_metric["bounced_sessions"].value == 1.0
        assert by_metric["visit_duration_seconds"].value == 120.0
        assert by_metric["bounced_sessions"].window_start.replace(tzinfo=timezone.utc) == datetime(
            2026, 5, 7, 0, 0, tzinfo=timezone.utc
        )


@pytest.mark.asyncio
async def test_reducer_uses_rolling_inactivity_sessions_across_clock_boundaries(client):
    site_id = "site-rolling-sessions"
    target_day = date(2026, 5, 8)
    await _set_site_plan(site_id, "free")
    visitor_key = "daily-visitor-a"
    reports = [
        ("sessions", datetime(2026, 5, 8, 10, 25, tzinfo=timezone.utc)),
        ("pageviews", datetime(2026, 5, 8, 10, 25, tzinfo=timezone.utc)),
        ("sessions", datetime(2026, 5, 8, 10, 35, tzinfo=timezone.utc)),
        ("pageviews", datetime(2026, 5, 8, 10, 35, tzinfo=timezone.utc)),
        ("sessions", datetime(2026, 5, 8, 11, 6, tzinfo=timezone.utc)),
        ("pageviews", datetime(2026, 5, 8, 11, 6, tzinfo=timezone.utc)),
    ]
    for kind, received_at in reports:
        await _insert_raw_report(
            site_id=site_id,
            kind=kind,
            payload={
                "_visitor_day_hmac": visitor_key,
                "_client_timestamp": received_at.isoformat(),
                **({"url": "/"} if kind == "pageviews" else {}),
            },
            day=target_day,
            server_received_at=received_at,
        )

    async with async_session_factory() as session:
        await reduce_reports(session, start_day=target_day, end_day=target_day)
        sessions = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == site_id,
                    DpWindow.plan == "free",
                    DpWindow.metric == "sessions",
                )
            )
        ).scalar_one()

    assert sessions.value == 2.0


@pytest.mark.asyncio
async def test_reducer_rollups_watermark_and_raw_purge_keep_breakdowns_available(client):
    site_id = "site-rollup-purge"
    target_day = date(2026, 5, 6)
    await _set_site_plan(site_id, "standard")

    for index, session_id in enumerate(("sess-a", "sess-b", "sess-c")):
        timestamp = datetime(2026, 5, 6, 14, index, tzinfo=timezone.utc)
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={
                "url": "/rollup",
                "_device_bucket": "mobile",
                "_country_code": "US",
                "_session_hmac": session_id,
                "_visitor_day_hmac": f"visitor-{index}",
                "_hostname": "example.com",
            },
            day=target_day,
            server_received_at=timestamp,
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "referrer_bucket": "direct",
                "_device_bucket": "mobile",
                "_country_code": "US",
                "_session_hmac": session_id,
                "_visitor_day_hmac": f"visitor-{index}",
                "_hostname": "example.com",
            },
            day=target_day,
            server_received_at=timestamp,
        )

    original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
    original_epsilon = reduce_settings.AGGREGATE_DP_EPSILON
    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    reduce_settings.MIN_REPORTS_PER_WINDOW = 1
    reduce_settings.AGGREGATE_DP_EPSILON = 100.0
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
    finally:
        reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports
        reduce_settings.AGGREGATE_DP_EPSILON = original_epsilon
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention

    async with async_session_factory() as session:
        raw_rows = (
            await session.execute(select(RawReport).where(RawReport.site_id == site_id))
        ).scalars().all()
        rollup_rows = (
            await session.execute(
                select(BreakdownRollup).where(
                    BreakdownRollup.site_id == site_id,
                    BreakdownRollup.dimension == "pages",
                    BreakdownRollup.label == "/rollup",
                )
            )
        ).scalars().all()
        watermark = (
            await session.execute(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        ).scalars().first()

    assert raw_rows == []
    assert rollup_rows
    assert watermark is not None
    assert watermark.status == "success"
    assert watermark.raw_purged_at is not None

    response = client.get(
        "/api/breakdown",
        params={
            "site_id": site_id,
            "dimension": "pages",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
            "limit": 10,
        },
    )
    assert response.status_code == 200
    assert response.json()["rows"] == [
        {"label": "/rollup", "value": 3.0, "metrics": {"uniques": 3.0, "sessions": 3.0, "pageviews": 3.0}}
    ]


@pytest.mark.asyncio
async def test_free_raw_purge_keeps_rollup_backed_dashboard_paths_available(client):
    site_id = "site-free-rollup-purge"
    target_day = date(2026, 5, 7)
    await _set_site_plan(site_id, "free")

    for index, session_id in enumerate(("free-sess-a", "free-sess-b", "free-sess-c")):
        timestamp = datetime(2026, 5, 7, 15, index, tzinfo=timezone.utc)
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={
                "url": "/free-rollup",
                "_device_bucket": "desktop",
                "_country_code": "US",
                "_session_hmac": session_id,
                "_visitor_day_hmac": f"free-visitor-{index}",
                "_hostname": "example.com",
            },
            day=target_day,
            server_received_at=timestamp,
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "referrer_bucket": "direct",
                "_device_bucket": "desktop",
                "_country_code": "US",
                "_session_hmac": session_id,
                "_visitor_day_hmac": f"free-visitor-{index}",
                "_hostname": "example.com",
            },
            day=target_day,
            server_received_at=timestamp,
        )
    await _insert_raw_report(
        site_id=site_id,
        kind="revenue",
        payload={"value": 42.5, "_hostname": "example.com"},
        day=target_day,
        server_received_at=datetime(2026, 5, 7, 15, 30, tzinfo=timezone.utc),
    )

    original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    original_free_purge = reduce_settings.FREE_RAW_PURGE_ENABLED
    reduce_settings.MIN_REPORTS_PER_WINDOW = 1
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    reduce_settings.FREE_RAW_PURGE_ENABLED = True
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
    finally:
        reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention
        reduce_settings.FREE_RAW_PURGE_ENABLED = original_free_purge

    async with async_session_factory() as session:
        raw_rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        watermark = (
            await session.execute(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        ).scalars().first()
        assert watermark is not None
        assert watermark.plan == "free"
        assert watermark.status == "success"
        assert watermark.dp_window_count > 0
        assert watermark.breakdown_rollup_count > 0
        assert watermark.raw_purged_at is not None
    assert raw_rows == []

    breakdown_resp = client.get(
        "/api/breakdown",
        params={
            "site_id": site_id,
            "dimension": "pages",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
            "limit": 10,
        },
    )
    assert breakdown_resp.status_code == 200
    assert breakdown_resp.json()["rows"] == [
        {"label": "/free-rollup", "value": 3.0, "metrics": {"uniques": 3.0, "sessions": 3.0, "pageviews": 3.0}}
    ]

    aggregate_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
        },
    )
    assert aggregate_resp.status_code == 200
    assert sum(row["value"] for row in aggregate_resp.json()["windows"]) == pytest.approx(3.0)

    hostname_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "hostname": "example.com",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
        },
    )
    assert hostname_resp.status_code == 200
    assert sum(row["value"] for row in hostname_resp.json()["windows"]) == pytest.approx(3.0)

    hostname_revenue_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "revenue",
            "window": "standard",
            "hostname": "example.com",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
        },
    )
    assert hostname_revenue_resp.status_code == 200
    assert sum(row["value"] for row in hostname_revenue_resp.json()["windows"]) == pytest.approx(42.5)


@pytest.mark.asyncio
async def test_free_source_rollups_preserve_direct_and_organic_counts(client):
    site_id = "site-free-source-rollup-attribution"
    target_day = date(2026, 5, 8)
    await _set_site_plan(site_id, "free")

    source_cases = [
        ("direct-sess-a", "direct-visitor-a", "direct", "direct"),
        ("direct-sess-b", "direct-visitor-b", "direct", "direct"),
        ("organic-sess-a", "organic-visitor-a", "organic", "google.com"),
        ("organic-sess-b", "organic-visitor-b", "organic", "google.com"),
        ("organic-sess-c", "organic-visitor-c", "organic", "google.com"),
    ]
    for index, (session_id, visitor_id, referrer_bucket, referrer_source) in enumerate(source_cases):
        timestamp = datetime(2026, 5, 8, 16, index, tzinfo=timezone.utc)
        common_payload = {
            "_device_bucket": "desktop",
            "_country_code": "US",
            "_session_hmac": session_id,
            "_visitor_day_hmac": visitor_id,
            "_hostname": "neurotypicaltranslator.com",
        }
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                **common_payload,
                "referrer_bucket": referrer_bucket,
                "referrer_source": referrer_source,
            },
            day=target_day,
            server_received_at=timestamp,
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={**common_payload, "url": "/"},
            day=target_day,
            server_received_at=timestamp + timedelta(seconds=10),
        )

    original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
    reduce_settings.MIN_REPORTS_PER_WINDOW = 1
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
    finally:
        reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports

    sources_resp = client.get(
        "/api/breakdown",
        params={
            "site_id": site_id,
            "dimension": "sources",
            "start": target_day.isoformat(),
            "end": target_day.isoformat(),
            "limit": 10,
        },
    )
    assert sources_resp.status_code == 200
    rows_by_label = {row["label"]: row["metrics"] for row in sources_resp.json()["rows"]}
    assert rows_by_label["Google"]["sessions"] == 3.0
    assert rows_by_label["Google"]["pageviews"] == 3.0
    assert rows_by_label["Direct"]["sessions"] == 2.0
    assert rows_by_label["Direct"]["pageviews"] == 2.0


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["free", "standard"])
async def test_segment_rollups_preserve_filtered_aggregates_after_raw_purge(client, monkeypatch, plan):
    site_id = f"site-segment-rollup-purge-{plan}"
    target_day = date(2026, 5, 9)
    await _set_site_plan(site_id, plan)
    monkeypatch.setattr(reduce_settings, "FREE_RAW_PURGE_ENABLED", True)

    cases = [
        ("direct-a", "visitor-direct-a", "direct", "direct", "US", "mobile", "/"),
        ("direct-b", "visitor-direct-b", "direct", "direct", "US", "mobile", "/"),
        ("organic-a", "visitor-organic-a", "organic", "google.com", "US", "mobile", "/lake-level"),
        ("organic-b", "visitor-organic-b", "organic", "google.com", "US", "mobile", "/lake-level"),
        ("organic-c", "visitor-organic-c", "organic", "google.com", "US", "mobile", "/webcam"),
        ("organic-d", "visitor-organic-d", "organic", "google.com", "CA", "desktop", "/webcam"),
    ]
    for index, (session_id, visitor_id, bucket, source, country, device, page) in enumerate(cases):
        timestamp = datetime(2026, 5, 9, 14, index, tzinfo=timezone.utc)
        common_payload = {
            "_device_bucket": device,
            "_country_code": country,
            "_hostname": "golaketravis.com",
            "_session_hmac": session_id,
            "_visitor_day_hmac": visitor_id,
        }
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={**common_payload, "referrer_bucket": bucket, "referrer_source": source},
            day=target_day,
            server_received_at=timestamp,
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={**common_payload, "url": page},
            day=target_day,
            server_received_at=timestamp + timedelta(seconds=10),
        )

    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    original_epsilon = reduce_settings.AGGREGATE_DP_EPSILON
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    reduce_settings.AGGREGATE_DP_EPSILON = 100.0
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=target_day, end_day=target_day)
    finally:
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention
        reduce_settings.AGGREGATE_DP_EPSILON = original_epsilon

    async with async_session_factory() as session:
        raw_rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        segment_rows = (
            await session.execute(
                select(SegmentRollup).where(
                    SegmentRollup.site_id == site_id,
                    SegmentRollup.grain == "channel+country+device",
                    SegmentRollup.channel == "Organic Search",
                    SegmentRollup.country == "US",
                    SegmentRollup.device == "Mobile",
                    SegmentRollup.metric == "pageviews",
                )
            )
        ).scalars().all()
    assert raw_rows == []
    assert len(segment_rows) == 1
    assert segment_rows[0].value == pytest.approx(3.0)

    params = [
        ("site_id", site_id),
        ("metric", "pageviews"),
        ("window", "standard"),
        ("start", target_day.isoformat()),
        ("end", target_day.isoformat()),
        ("filter", "channel:Organic Search"),
        ("filter", "country:US"),
        ("filter", "device:Mobile"),
    ]
    response = client.get("/api/aggregate/segments", params=params)
    assert response.status_code == 200
    assert sum(row["value"] for row in response.json()["windows"]) == pytest.approx(3.0)

    source_medium_response = client.get(
        "/api/aggregate/segments",
        params=[
            ("site_id", site_id),
            ("metric", "sessions"),
            ("window", "standard"),
            ("start", target_day.isoformat()),
            ("end", target_day.isoformat()),
            ("filter", "source_medium:Google/Organic"),
            ("filter", "country:US"),
            ("filter", "device:Mobile"),
        ],
    )
    assert source_medium_response.status_code == 200
    assert sum(row["value"] for row in source_medium_response.json()["windows"]) == pytest.approx(3.0)

    for metric in ("pageviews", "sessions", "uniques"):
        for filters, expected in ((["source:Google"], 4), (["source:Google", "country:US"], 3)):
            response = client.get("/api/aggregate/segments", params=[
                ("site_id", site_id), ("metric", metric),
                ("start", target_day.isoformat()), ("end", target_day.isoformat()),
                *(("filter", value) for value in filters),
            ])
            assert response.status_code == 200, response.text
            assert sum(row["value"] for row in response.json()["windows"]) == expected

    # Common source/country/device drilldowns now have their own exact grain.
    response = client.get("/api/aggregate/segments", params=[
        ("site_id", site_id), ("metric", "uniques"),
        ("start", target_day.isoformat()), ("end", target_day.isoformat()),
        ("filter", "source:Google"), ("filter", "country:US"), ("filter", "device:Mobile"),
    ])
    assert response.status_code == 200
    assert sum(row["value"] for row in response.json()["windows"]) == 3
    response = client.get("/api/aggregate/segments", params=[
        ("site_id", site_id), ("metric", "uniques"), ("filter", "content:banner"), ("filter", "term:lake"),
    ])
    assert response.status_code == 400
    assert "combination is not available" in response.json()["detail"]


def test_acquisition_breakdowns_use_utm_and_paid_click_signals():
    target_day = date(2026, 5, 9)
    reports = [
        _attribution_report(
            kind="sessions",
            minute=0,
            day=target_day,
            payload={
                "_session_hmac": "paid-session",
                "_visitor_day_hmac": "paid-visitor",
                "referrer_bucket": "paid",
                "referrer_source": "google",
                "utm_source": "google",
                "utm_medium": "cpc",
                "utm_campaign": "Summer Launch",
                "paid_click_id": "gclid",
                "_country_code": "US",
                "_device_bucket": "mobile",
            },
        ),
        _attribution_report(
            kind="pageviews",
            minute=1,
            day=target_day,
            payload={
                "_session_hmac": "paid-session",
                "_visitor_day_hmac": "paid-visitor",
                "referrer_bucket": "paid",
                "referrer_source": "google",
                "utm_source": "google",
                "utm_medium": "cpc",
                "utm_campaign": "Summer Launch",
                "paid_click_id": "gclid",
                "url": "/pricing?utm_campaign=Summer+Launch&gclid=secret&page=pricing",
                "_country_code": "US",
                "_device_bucket": "mobile",
            },
        ),
        _attribution_report(
            kind="sessions",
            minute=2,
            day=target_day,
            payload={
                "_session_hmac": "organic-session",
                "_visitor_day_hmac": "organic-visitor",
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
                "_country_code": "US",
                "_device_bucket": "desktop",
            },
        ),
        _attribution_report(
            kind="pageviews",
            minute=3,
            day=target_day,
            payload={
                "_session_hmac": "organic-session",
                "_visitor_day_hmac": "organic-visitor",
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
                "url": "/lake-level",
                "_country_code": "US",
                "_device_bucket": "desktop",
            },
        ),
        _attribution_report(
            kind="sessions",
            minute=4,
            day=target_day,
            payload={
                "_session_hmac": "social-session",
                "_visitor_day_hmac": "social-visitor",
                "referrer_bucket": "social",
                "referrer_source": "facebook",
                "utm_source": "facebook",
                "_country_code": "US",
                "_device_bucket": "mobile",
            },
        ),
        _attribution_report(
            kind="sessions",
            minute=5,
            day=target_day,
            payload={
                "_session_hmac": "ad-source-session",
                "_visitor_day_hmac": "ad-source-visitor",
                "referrer_bucket": "organic",
                "referrer_source": "googleads",
                "_country_code": "US",
                "_device_bucket": "mobile",
            },
        ),
    ]

    channel_buckets = aggregate_reports_for_breakdown(
        reports=reports,
        dimension="channels",
        site_timezone="UTC",
    )
    assert channel_buckets["Paid Search"]["sessions"] == 2.0
    assert channel_buckets["Organic Search"]["sessions"] == 1.0
    assert channel_buckets["Organic Social"]["sessions"] == 1.0

    source_medium_buckets = aggregate_reports_for_breakdown(
        reports=reports,
        dimension="source_medium",
        site_timezone="UTC",
    )
    assert source_medium_buckets["Google/cpc"]["sessions"] == 1.0
    assert source_medium_buckets["Google/Organic"]["sessions"] == 1.0
    assert source_medium_buckets["Google Ads/Paid"]["sessions"] == 1.0
    assert source_medium_buckets["Facebook/Organic Social"]["sessions"] == 1.0

    campaign_buckets = aggregate_reports_for_breakdown(
        reports=reports,
        dimension="campaign",
        site_timezone="UTC",
    )
    assert set(campaign_buckets) == {"Summer Launch"}
    assert campaign_buckets["Summer Launch"]["pageviews"] == 1.0

    page_buckets = aggregate_reports_for_breakdown(
        reports=reports,
        dimension="pages",
        site_timezone="UTC",
    )
    assert "/pricing" in page_buckets
    assert all("utm_" not in label and "gclid" not in label for label in page_buckets)


def test_segment_rollups_include_campaign_filters_and_skip_unknown_campaigns():
    target_day = date(2026, 5, 9)
    common = {
        "_session_hmac": "paid-session",
        "_visitor_day_hmac": "paid-visitor",
        "referrer_bucket": "paid",
        "referrer_source": "google",
        "utm_source": "google",
        "utm_medium": "cpc",
        "utm_campaign": "Summer Launch",
        "paid_click_id": "gclid",
        "_country_code": "US",
        "_device_bucket": "mobile",
    }
    reports = [
        _attribution_report(kind="sessions", minute=0, day=target_day, payload=common),
        _attribution_report(kind="pageviews", minute=1, day=target_day, payload={**common, "url": "/pricing"}),
        _attribution_report(
            kind="sessions",
            minute=2,
            day=target_day,
            payload={
                "_session_hmac": "organic-session",
                "_visitor_day_hmac": "organic-visitor",
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
                "_country_code": "US",
                "_device_bucket": "mobile",
            },
        ),
    ]

    buckets = aggregate_reports_for_segments(reports, max_gap_seconds=1800)
    campaign_key = SegmentKey(
        grain="source_medium+campaign+country",
        source_medium="Google/cpc",
        campaign="Summer Launch",
        country="US",
    )
    assert buckets[campaign_key]["sessions"] == 1.0
    assert buckets[campaign_key]["pageviews"] == 1.0
    assert all(key.campaign != "Unknown" for key in buckets)


@pytest.mark.asyncio
async def test_segment_aggregate_uses_raw_only_for_unreduced_days(client):
    site_id = "site-segment-raw-fallback"
    target_day = date(2026, 5, 10)
    await _set_site_plan(site_id, "free")

    for index, session_id in enumerate(("sess-raw-a", "sess-raw-b")):
        timestamp = datetime(2026, 5, 10, 11, index, tzinfo=timezone.utc)
        payload = {
            "_device_bucket": "mobile",
            "_country_code": "US",
            "_hostname": "example.com",
            "_session_hmac": session_id,
            "_visitor_day_hmac": f"visitor-raw-{index}",
        }
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={**payload, "referrer_bucket": "organic", "referrer_source": "google.com"},
            day=target_day,
            server_received_at=timestamp,
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={**payload, "url": "/raw-fallback"},
            day=target_day,
            server_received_at=timestamp + timedelta(seconds=5),
        )

    response = client.get(
        "/api/aggregate/segments",
        params=[
            ("site_id", site_id),
            ("metric", "pageviews"),
            ("window", "standard"),
            ("start", target_day.isoformat()),
            ("end", target_day.isoformat()),
            ("filter", "channel:Organic Search"),
            ("filter", "country:US"),
            ("filter", "device:Mobile"),
        ],
    )
    assert response.status_code == 200
    assert sum(row["value"] for row in response.json()["windows"]) == pytest.approx(2.0)


@pytest.mark.asyncio
async def test_breakdown_mixes_reduced_rollups_with_unreduced_raw_fallback(client):
    site_id = "site-breakdown-mixed-fallback"
    reduced_day = date(2026, 5, 8)
    unreduced_day = date(2026, 5, 9)
    await _set_site_plan(site_id, "free")

    for index in range(2):
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/reduced", "_hostname": "example.com"},
            day=reduced_day,
            server_received_at=datetime(2026, 5, 8, 12, index, tzinfo=timezone.utc),
        )
    for index in range(2):
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/unreduced", "_hostname": "example.com"},
            day=unreduced_day,
            server_received_at=datetime(2026, 5, 9, 12, index, tzinfo=timezone.utc),
        )

    original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
    reduce_settings.MIN_REPORTS_PER_WINDOW = 1
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=reduced_day, end_day=reduced_day)
    finally:
        reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports

    response = client.get(
        "/api/breakdown",
        params={
            "site_id": site_id,
            "dimension": "pages",
            "start": reduced_day.isoformat(),
            "end": unreduced_day.isoformat(),
            "limit": 10,
        },
    )
    assert response.status_code == 200
    rows = {row["label"]: row for row in response.json()["rows"]}
    assert rows["/reduced"]["value"] == 2.0
    assert rows["/unreduced"]["value"] == 2.0


@pytest.mark.asyncio
async def test_raw_purge_requires_output_counts(client):
    site_id = "site-purge-requires-output-counts"
    day = date(2026, 5, 10)
    reduced_at = datetime(2026, 5, 10, 23, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "standard")
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"url": "/keep"},
        day=day,
        server_received_at=datetime(2026, 5, 10, 12, 0, tzinfo=timezone.utc),
    )
    async with async_session_factory() as session:
        session.add(
            ReducerWatermark(
                site_id=site_id,
                plan="standard",
                day=day,
                reducer_version="rollups-v1",
                status="success",
                raw_report_count=1,
                dp_window_count=0,
                breakdown_rollup_count=1,
                reduced_at=reduced_at,
                raw_purged_at=None,
                error=None,
            )
        )
        await session.commit()

    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    try:
        async with async_session_factory() as session:
            deleted = await purge_reduced_raw_reports(session, now=reduced_at + timedelta(hours=1))
            await session.commit()
    finally:
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention

    async with async_session_factory() as session:
        raw_rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        watermark = (
            await session.execute(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        ).scalars().first()
    assert deleted == 0
    assert len(raw_rows) == 1
    assert watermark is not None
    assert watermark.raw_purged_at is None


@pytest.mark.asyncio
async def test_raw_purge_skips_day_with_raw_after_reduced_at(client):
    site_id = "site-purge-late-raw"
    day = date(2026, 5, 12)
    reduced_at = datetime(2026, 5, 12, 12, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "standard")
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"url": "/before"},
        day=day,
        server_received_at=reduced_at - timedelta(minutes=5),
    )
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"url": "/after"},
        day=day,
        server_received_at=reduced_at + timedelta(minutes=5),
    )
    async with async_session_factory() as session:
        session.add(
            ReducerWatermark(
                site_id=site_id,
                plan="standard",
                day=day,
                reducer_version="rollups-v1",
                status="success",
                raw_report_count=1,
                dp_window_count=1,
                breakdown_rollup_count=1,
                reduced_at=reduced_at,
                raw_purged_at=None,
                error=None,
            )
        )
        await session.commit()

    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    try:
        async with async_session_factory() as session:
            deleted = await purge_reduced_raw_reports(session, now=reduced_at + timedelta(days=1))
            await session.commit()
    finally:
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention

    async with async_session_factory() as session:
        raw_rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        watermark = (
            await session.execute(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        ).scalars().first()
    assert deleted == 0
    assert len(raw_rows) == 2
    assert watermark is not None
    assert watermark.raw_purged_at is None


@pytest.mark.asyncio
async def test_unreduced_recent_raw_days_skips_successful_watermarks(client):
    missing_site_id = "site-catchup-missing-watermark"
    reduced_site_id = "site-catchup-success-watermark"
    late_site_id = "site-catchup-late-raw"
    partially_purged_site_id = "site-catchup-partially-purged"
    today = datetime.now(timezone.utc).date()
    missing_day = today - timedelta(days=2)
    reduced_day = today - timedelta(days=1)
    late_day = today - timedelta(days=3)
    partially_purged_day = today - timedelta(days=4)
    await _set_site_plan(missing_site_id, "standard")
    await _set_site_plan(reduced_site_id, "standard")
    await _set_site_plan(late_site_id, "standard")
    await _set_site_plan(partially_purged_site_id, "standard")

    await _insert_raw_report(
        site_id=missing_site_id,
        kind="pageviews",
        payload={"url": "/needs-catchup"},
        day=missing_day,
        server_received_at=datetime.combine(missing_day, datetime.min.time(), tzinfo=timezone.utc),
    )
    await _insert_raw_report(
        site_id=reduced_site_id,
        kind="pageviews",
        payload={"url": "/already-reduced"},
        day=reduced_day,
        server_received_at=datetime.combine(reduced_day, datetime.min.time(), tzinfo=timezone.utc),
    )
    late_reduced_at = datetime.combine(late_day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)
    await _insert_raw_report(
        site_id=late_site_id,
        kind="pageviews",
        payload={"url": "/late"},
        day=late_day,
        server_received_at=late_reduced_at + timedelta(minutes=5),
    )
    partially_purged_reduced_at = (
        datetime.combine(partially_purged_day, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=12)
    )
    await _insert_raw_report(
        site_id=partially_purged_site_id,
        kind="pageviews",
        payload={"url": "/unsafe-to-reprocess"},
        day=partially_purged_day,
        server_received_at=partially_purged_reduced_at + timedelta(minutes=5),
    )

    async with async_session_factory() as session:
        session.add_all(
            [
                ReducerWatermark(
                    site_id=reduced_site_id,
                    plan="standard",
                    day=reduced_day,
                    reducer_version="rollups-v1",
                    segment_version="segments-v2",
                    status="success",
                    raw_report_count=1,
                    dp_window_count=1,
                    breakdown_rollup_count=1,
                    reduced_at=datetime.combine(reduced_day, datetime.max.time(), tzinfo=timezone.utc),
                    raw_purged_at=None,
                    error=None,
                ),
                ReducerWatermark(
                    site_id=late_site_id,
                    plan="standard",
                    day=late_day,
                    reducer_version="rollups-v1",
                    status="success",
                    raw_report_count=1,
                    dp_window_count=1,
                    breakdown_rollup_count=1,
                    reduced_at=late_reduced_at,
                    raw_purged_at=None,
                    error=None,
                ),
                ReducerWatermark(
                    site_id=partially_purged_site_id,
                    plan="standard",
                    day=partially_purged_day,
                    reducer_version="rollups-v1",
                    status="success",
                    raw_report_count=1,
                    dp_window_count=1,
                    breakdown_rollup_count=1,
                    reduced_at=partially_purged_reduced_at,
                    raw_purged_at=partially_purged_reduced_at + timedelta(days=1),
                    error=None,
                ),
            ]
        )
        await session.commit()

    async with async_session_factory() as session:
        catchup_days = await unreduced_recent_raw_days(session, days=7)

    assert missing_day in catchup_days
    assert late_day in catchup_days
    assert reduced_day not in catchup_days
    assert partially_purged_day not in catchup_days


@pytest.mark.asyncio
async def test_raw_purge_skips_watermark_without_actual_outputs_after_plan_change(client):
    site_id = "site-purge-plan-change"
    day = date(2026, 5, 11)
    reduced_at = datetime(2026, 5, 11, 23, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"url": "/keep-plan-change"},
        day=day,
        server_received_at=datetime(2026, 5, 11, 12, 0, tzinfo=timezone.utc),
    )
    async with async_session_factory() as session:
        session.add(
            ReducerWatermark(
                site_id=site_id,
                plan="free",
                day=day,
                reducer_version="rollups-v1",
                status="success",
                raw_report_count=1,
                dp_window_count=1,
                breakdown_rollup_count=1,
                reduced_at=reduced_at,
                raw_purged_at=None,
                error=None,
            )
        )
        await session.commit()
    await _set_site_plan(site_id, "standard")

    original_retention = reduce_settings.RAW_REPORT_RETENTION_HOURS
    original_free_purge = reduce_settings.FREE_RAW_PURGE_ENABLED
    reduce_settings.RAW_REPORT_RETENTION_HOURS = 0
    reduce_settings.FREE_RAW_PURGE_ENABLED = True
    try:
        async with async_session_factory() as session:
            deleted = await purge_reduced_raw_reports(session, now=reduced_at + timedelta(hours=1))
            await session.commit()
    finally:
        reduce_settings.RAW_REPORT_RETENTION_HOURS = original_retention
        reduce_settings.FREE_RAW_PURGE_ENABLED = original_free_purge

    async with async_session_factory() as session:
        raw_rows = (await session.execute(select(RawReport).where(RawReport.site_id == site_id))).scalars().all()
        watermark = (
            await session.execute(select(ReducerWatermark).where(ReducerWatermark.site_id == site_id))
        ).scalars().first()
    assert deleted == 0
    assert len(raw_rows) == 1
    assert watermark is not None
    assert watermark.raw_purged_at is None


@pytest.mark.asyncio
async def test_free_session_and_unique_dedupe_without_client_storage(client):
    await _set_site_plan("site-free-dedupe", "free")

    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-free-dedupe",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
            "plan": "free",
        },
        headers=ADMIN_HEADERS,
    )
    token = token_resp.json()["token"]
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    payload_day = now_dt.date()

    batch = [
        {
            "site_id": "site-free-dedupe",
            "kind": "sessions",
            "payload": {"randomized_bit": 1, "referrer_bucket": "direct"},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
        {
            "site_id": "site-free-dedupe",
            "kind": "sessions",
            "payload": {"randomized_bit": 1, "referrer_bucket": "direct"},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
        {
            "site_id": "site-free-dedupe",
            "kind": "uniques",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
        {
            "site_id": "site-free-dedupe",
            "kind": "uniques",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": now_iso,
        },
    ]

    ingest_resp = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "free-dedupe-nonce", "batch": batch},
        headers={"Origin": "https://example.com"},
    )
    assert ingest_resp.status_code == 202

    async with async_session_factory() as session:
        original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
        reduce_settings.MIN_REPORTS_PER_WINDOW = 1
        try:
            await reduce_reports(session, start_day=payload_day, end_day=payload_day)
        finally:
            reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports

        session_rows = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == "site-free-dedupe",
                    DpWindow.plan == "free",
                    DpWindow.metric == "sessions",
                )
            )
        ).scalars().all()
        unique_rows = (
            await session.execute(
                select(DpWindow).where(
                    DpWindow.site_id == "site-free-dedupe",
                    DpWindow.plan == "free",
                    DpWindow.metric == "uniques",
                )
            )
        ).scalars().all()

        assert session_rows
        assert unique_rows
        assert sum(row.value for row in session_rows) == 1.0
        assert sum(row.value for row in unique_rows) == 1.0


@pytest.mark.asyncio
async def test_historical_csv_import_requires_dashboard_auth_and_standard_plan(client):
    await _set_site_plan("site-import", "free")
    old_day = (datetime.now(timezone.utc) - timedelta(days=180)).date().isoformat()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "import-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-import-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = "site-import"
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        unauthorized = client.post(
            "/api/import/historical-csv",
            json={"site_id": "site-import", "csv_text": f"day,metric,value\n{old_day},revenue,42\n"},
        )
        assert unauthorized.status_code == 401

        login = client.post("/api/auth/login", json={"username": "import-owner", "password": "secret-pass"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        blocked = client.post(
            "/api/import/historical-csv",
            json={"site_id": "site-import", "csv_text": f"day,metric,value\n{old_day},revenue,42\n"},
            headers=headers,
        )
        assert blocked.status_code == 403
        assert blocked.json()["detail"] == "Historical imports require the Standard plan"

        await _set_site_plan("site-import", "standard")
        imported = client.post(
            "/api/import/historical-csv",
            json={"site_id": "site-import", "csv_text": f"day,metric,value\n{old_day},revenue,42\n"},
            headers=headers,
        )
        assert imported.status_code == 200
        assert imported.json()["imported_rows"] == 1

        async with async_session_factory() as session:
            rows = (
                await session.execute(
                    select(DpWindow).where(
                        DpWindow.site_id == "site-import",
                        DpWindow.plan == "standard",
                        DpWindow.metric == "revenue",
                    )
                )
            ).scalars().all()
            assert rows, "Expected at least one reduced window for imported historical data"
            assert any(row.value > 0 for row in rows)
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_historical_csv_import_is_idempotent_and_rejects_live_overlap(client):
    site_id = "site-import-safety"
    await _set_site_plan(site_id, "standard")
    import_day_date = (datetime.now(timezone.utc) - timedelta(days=220)).date()
    import_day = import_day_date.isoformat()
    overlap_day_date = import_day_date - timedelta(days=1)
    overlap_day = overlap_day_date.isoformat()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "import-safety-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-import-safety-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "import-safety-owner", "password": "secret-pass"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        csv_text = f"day,metric,value\n{import_day},pageviews,10\n"
        first = client.post(
            "/api/import/historical-csv",
            json={"site_id": site_id, "csv_text": csv_text},
            headers=headers,
        )
        assert first.status_code == 200
        assert first.json()["imported_rows"] == 1

        replace_preview = client.post(
            "/api/import/historical-csv/preview",
            json={"site_id": site_id, "csv_text": csv_text},
            headers=headers,
        )
        assert replace_preview.status_code == 200
        replace_payload = replace_preview.json()
        assert replace_payload["valid"] is True
        assert replace_payload["row_count"] == 1
        assert replace_payload["replaceable_import_overlaps"][0]["source"] == "historical_import"

        second = client.post(
            "/api/import/historical-csv",
            json={"site_id": site_id, "csv_text": csv_text},
            headers=headers,
        )
        assert second.status_code == 200
        assert second.json()["imported_rows"] == 1

        async with async_session_factory() as session:
            imported_rows = (
                await session.execute(
                    select(RawReport).where(
                        RawReport.site_id == site_id,
                        RawReport.day == import_day_date,
                        RawReport.kind == "pageviews",
                    )
                )
            ).scalars().all()
        historical_rows = [
            row for row in imported_rows if isinstance(row.payload, dict) and row.payload.get("historical_import")
        ]
        assert len(historical_rows) == 1
        assert historical_rows[0].payload["value"] == 10.0

        duplicate = client.post(
            "/api/import/historical-csv",
            json={"site_id": site_id, "csv_text": f"day,metric,value\n{import_day},sessions,1\n{import_day},sessions,2\n"},
            headers=headers,
        )
        assert duplicate.status_code == 400
        assert "Duplicate import row" in duplicate.json()["detail"]

        duplicate_preview = client.post(
            "/api/import/historical-csv/preview",
            json={"site_id": site_id, "csv_text": f"day,metric,value\n{import_day},sessions,1\n{import_day},sessions,2\n"},
            headers=headers,
        )
        assert duplicate_preview.status_code == 200
        assert duplicate_preview.json()["valid"] is False
        assert "Duplicate import row" in duplicate_preview.json()["errors"][0]

        await _insert_raw_report(site_id=site_id, kind="pageviews", day=overlap_day_date, payload={})
        overlap_preview = client.post(
            "/api/import/historical-csv/preview",
            json={"site_id": site_id, "csv_text": f"day,metric,value\n{overlap_day},pageviews,25\n"},
            headers=headers,
        )
        assert overlap_preview.status_code == 200
        assert overlap_preview.json()["valid"] is False
        assert overlap_preview.json()["live_overlaps"][0]["source"] == "live"
        overlap = client.post(
            "/api/import/historical-csv",
            json={
                "site_id": site_id,
                "csv_text": f"day,metric,value\n{overlap_day},pageviews,25\n",
                "allow_live_overlap": True,
            },
            headers=headers,
        )
        assert overlap.status_code == 409
        assert "overlaps existing Valid-collected or retained aggregate data" in overlap.json()["detail"]
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_historical_import_history_and_rollback(client):
    site_id = "site-import-rollback"
    await _set_site_plan(site_id, "standard")
    import_day_date = (datetime.now(timezone.utc) - timedelta(days=250)).date()
    import_day = import_day_date.isoformat()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "rollback-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-import-rollback-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "rollback-owner", "password": "secret-pass"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        imported = client.post(
            "/api/import/historical-csv",
            json={"site_id": site_id, "csv_text": f"day,metric,value\n{import_day},pageviews,100\n"},
            headers=headers,
        )
        assert imported.status_code == 200
        batch_id = imported.json()["batch_id"]
        assert isinstance(batch_id, int)

        history = client.get("/api/import/history", params={"site_id": site_id}, headers=headers)
        assert history.status_code == 200
        batches = history.json()["batches"]
        assert batches[0]["id"] == batch_id
        assert batches[0]["status"] == "completed"
        assert batches[0]["rollback_available"] is True

        async with async_session_factory() as session:
            batch = await session.get(HistoricalImportBatch, batch_id)
            assert batch is not None
            tagged_rows = (
                await session.execute(
                    select(RawReport).where(
                        RawReport.site_id == site_id,
                        RawReport.import_batch_id == batch_id,
                    )
                )
            ).scalars().all()
            assert len(tagged_rows) == 1

        rollback = client.post(
            f"/api/import/batches/{batch_id}/rollback",
            params={"site_id": site_id},
            headers=headers,
        )
        assert rollback.status_code == 200
        assert rollback.json()["deleted_rows"] == 1
        assert rollback.json()["status"] == "rolled_back"

        async with async_session_factory() as session:
            remaining_rows = (
                await session.execute(
                    select(RawReport).where(
                        RawReport.site_id == site_id,
                        RawReport.import_batch_id == batch_id,
                    )
                )
            ).scalars().all()
            assert remaining_rows == []
            day_start = datetime.combine(import_day_date, datetime.min.time(), tzinfo=timezone.utc)
            windows = (
                await session.execute(
                    select(DpWindow).where(
                        DpWindow.site_id == site_id,
                        DpWindow.plan == "standard",
                        DpWindow.metric == "pageviews",
                        DpWindow.window_start == day_start,
                    )
                )
            ).scalars().all()
            assert windows == []

        rolled_back_history = client.get("/api/import/history", params={"site_id": site_id}, headers=headers)
        assert rolled_back_history.status_code == 200
        rolled_back_batch = rolled_back_history.json()["batches"][0]
        assert rolled_back_batch["status"] == "rolled_back"
        assert rolled_back_batch["rollback_available"] is False
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_site_access_membership_grants_dashboard_access(client):
    site_id = "site-shared-access"
    password_hasher = PasswordHasher()
    async with async_session_factory() as session:
        session.add_all(
            [
                DashboardUser(
                    username="owner-user",
                    email="owner-access@example.com",
                    password_hash=password_hasher.hash("owner-pass"),
                ),
                DashboardUser(
                    username="member-user",
                    email="member-access@example.com",
                    password_hash=password_hasher.hash("member-pass"),
                ),
            ]
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username="owner-user",
                site_name="Shared Site",
                allowed_origin="https://shared.example.com",
                timezone="UTC",
            )
        )
        session.add(SitePlan(site_id=site_id, plan="standard"))
        await session.commit()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-site-access-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        owner_login = client.post("/api/auth/login", json={"username": "owner-user", "password": "owner-pass"})
        member_login = client.post("/api/auth/login", json={"username": "member-user", "password": "member-pass"})
        assert owner_login.status_code == 200
        assert member_login.status_code == 200
        owner_headers = {"Authorization": f"Bearer {owner_login.json()['access_token']}"}
        member_headers = {"Authorization": f"Bearer {member_login.json()['access_token']}"}

        blocked = client.get("/api/site-settings", params={"site_id": site_id}, headers=member_headers)
        assert blocked.status_code == 403

        grant = client.post(
            "/api/site-access",
            json={"site_id": site_id, "username": "member-user"},
            headers=owner_headers,
        )
        assert grant.status_code == 200
        assert {member["username"] for member in grant.json()["members"]} == {"owner-user", "member-user"}

        allowed = client.get("/api/site-settings", params={"site_id": site_id}, headers=member_headers)
        assert allowed.status_code == 200

        listed = client.get("/api/sites", headers=member_headers)
        assert listed.status_code == 200
        assert site_id in {site["site_id"] for site in listed.json()["sites"]}

        member_cannot_grant = client.post(
            "/api/site-access",
            json={"site_id": site_id, "username": "owner-user"},
            headers=member_headers,
        )
        assert member_cannot_grant.status_code == 403

        revoke = client.delete(
            "/api/site-access/member-user",
            params={"site_id": site_id},
            headers=owner_headers,
        )
        assert revoke.status_code == 200
        assert {member["username"] for member in revoke.json()["members"]} == {"owner-user"}

        blocked_again = client.get("/api/site-settings", params={"site_id": site_id}, headers=member_headers)
        assert blocked_again.status_code == 403
        async with async_session_factory() as session:
            access_rows = (
                await session.execute(select(DashboardSiteAccess).where(DashboardSiteAccess.site_id == site_id))
            ).scalars().all()
            assert access_rows == []
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_site_ip_blocks_can_be_managed_from_settings(client):
    site_id = "site-ip-block-settings"
    password_hasher = PasswordHasher()
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username="ip-owner",
                email="ip-owner@example.com",
                password_hash=password_hasher.hash("owner-pass"),
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username="ip-owner",
                site_name="IP Block Site",
                allowed_origin="https://ip-block.example.com",
                timezone="UTC",
            )
        )
        await session.commit()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-ip-block-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "ip-owner", "password": "owner-pass"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        empty = client.get("/api/site-shields/ip-blocks", params={"site_id": site_id}, headers=headers)
        assert empty.status_code == 200
        assert empty.json()["blocks"] == []

        invalid = client.post(
            "/api/site-shields/ip-blocks",
            json={"site_id": site_id, "cidr": "not an ip"},
            headers=headers,
        )
        assert invalid.status_code == 400

        created = client.post(
            "/api/site-shields/ip-blocks",
            json={"site_id": site_id, "cidr": "203.0.113.10", "label": "Office"},
            headers=headers,
        )
        assert created.status_code == 200, created.text
        blocks = created.json()["blocks"]
        assert len(blocks) == 1
        assert blocks[0]["cidr"] == "203.0.113.10/32"
        assert blocks[0]["label"] == "Office"

        duplicate = client.post(
            "/api/site-shields/ip-blocks",
            json={"site_id": site_id, "cidr": "203.0.113.10/32"},
            headers=headers,
        )
        assert duplicate.status_code == 409

        deleted = client.delete(
            f"/api/site-shields/ip-blocks/{blocks[0]['id']}",
            params={"site_id": site_id},
            headers=headers,
        )
        assert deleted.status_code == 200
        assert deleted.json()["blocks"] == []
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_site_ip_block_drops_matching_ingest(client, monkeypatch):
    monkeypatch.setattr(app_settings, "CLIENT_IP_SOURCE", "railway")
    site_id = "site-ip-block-ingest"
    await _set_site_plan(site_id, "free")
    async with async_session_factory() as session:
        session.add(SiteIpBlock(site_id=site_id, cidr="203.0.113.0/24", label="Office"))
        await session.commit()

    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": site_id,
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    assert token_resp.status_code == 200
    token = token_resp.json()["token"]
    now = datetime.now(timezone.utc).isoformat()

    accepted = client.post(
        "/api/shuffle",
        json={
            "token": token,
            "nonce": "nonce-ip-blocked",
            "batch": [
                {
                    "site_id": site_id,
                    "kind": "pageviews",
                    "payload": {"url": "/blocked"},
                    "epsilon_used": 0.5,
                    "sampling_rate": 1.0,
                    "client_timestamp": now,
                }
            ],
        },
        headers={
            "Origin": "https://example.com",
            "X-Real-IP": "203.0.113.25",
            "CF-Connecting-IP": "198.51.100.10",
            "X-Forwarded-For": "198.51.100.10",
            "User-Agent": "Mozilla/5.0",
        },
    )
    assert accepted.status_code == 202, accepted.text
    raw_count, ldp_count = await _count_reports(site_id)
    assert raw_count == 0
    assert ldp_count == 0


@pytest.mark.asyncio
async def test_site_health_reports_tracking_reducer_and_forecast_status(client):
    site_id = "site-health-ok"
    await _set_site_plan(site_id, "standard")
    await _create_site_api_key(site_id, "healthkey", "vsk_healthkey_secretvalue", "https://health.example.com")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    today = now.date()
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        day=today,
        payload={"_hostname": "health.example.com"},
        server_received_at=now,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="pageviews",
        value=12,
        window_start=datetime.combine(today, datetime.min.time(), tzinfo=timezone.utc),
    )
    async with async_session_factory() as session:
        session.add(
            ReducerWatermark(
                site_id=site_id,
                plan="standard",
                day=today,
                reducer_version="rollups-v1",
                status="success",
                raw_report_count=1,
                dp_window_count=1,
                breakdown_rollup_count=0,
                reduced_at=now,
                raw_purged_at=None,
                error=None,
            )
        )
        for metric in ["pageviews", "sessions", "uniques"]:
            session.add(
                Forecast(
                    site_id=site_id,
                    plan="standard",
                    metric=metric,
                    day=today + timedelta(days=1),
                    yhat=10,
                    yhat_lower=8,
                    yhat_upper=12,
                    mape=0.2,
                    has_anomaly=False,
                    z_score=0,
                    trained_at=now,
                    model_id=None,
                )
            )
        await session.commit()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "health-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-health-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "health-owner", "password": "secret-pass"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        health = client.get("/api/site-health", params={"site_id": site_id}, headers=headers)
        assert health.status_code == 200
        body = health.json()
        assert body["overall_status"] == "ok"
        assert body["recent_reports"] == 1
        assert body["active_site_keys"] == 1
        assert body["detected_hostnames"] == ["health.example.com"]
        assert set(body["forecast_metrics_ready"]) == {"pageviews", "sessions", "uniques"}
        assert {check["key"]: check["status"] for check in body["checks"]} == {
            "api_key": "ok",
            "tracking": "ok",
            "reducer": "ok",
            "windows": "ok",
            "forecast": "ok",
        }
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_sdk_bootstrap_success_and_origin_failure(client):
    await _set_site_plan("site-bootstrap", "standard")
    site_key = "vsk_bootstrapid_secretvalue"
    await _create_site_api_key("site-bootstrap", "bootstrapid", site_key, "https://example.com")

    denied = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://unrelated-example.org"},
    )
    assert denied.status_code == 403

    ok = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://example.com"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["upload_token"]
    assert body["config"]["site_id"] == "site-bootstrap"


@pytest.mark.asyncio
async def test_sdk_bootstrap_allows_www_and_subdomains_for_same_base_domain(client):
    await _set_site_plan("site-bootstrap-domain-scope", "free")
    site_key = "vsk_bootstrapscope_secretvalue"
    await _create_site_api_key("site-bootstrap-domain-scope", "bootstrapscope", site_key, "https://example.com")

    ok_www = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://www.example.com"},
    )
    assert ok_www.status_code == 200, ok_www.text

    ok_subdomain = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://app.example.com"},
    )
    assert ok_subdomain.status_code == 200, ok_subdomain.text


@pytest.mark.asyncio
async def test_sdk_bootstrap_www_allowed_pattern_accepts_apex_origin(client):
    await _set_site_plan("site-bootstrap-www-allowed", "free")
    site_key = "vsk_bootstrapwww_secretvalue"
    await _create_site_api_key("site-bootstrap-www-allowed", "bootstrapwww", site_key, "https://www.example.com")

    ok_apex = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://example.com"},
    )
    assert ok_apex.status_code == 200, ok_apex.text


@pytest.mark.asyncio
async def test_sdk_bootstrap_rejects_scheme_mismatch(client):
    await _set_site_plan("site-bootstrap-scheme-mismatch", "free")
    site_key = "vsk_bootstrapscheme_secretvalue"
    await _create_site_api_key("site-bootstrap-scheme-mismatch", "bootstrapscheme", site_key, "https://example.com")

    denied = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "http://example.com"},
    )
    assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_shuffle_allows_subdomain_origin_for_apex_token(client):
    token_resp = client.post(
        "/api/upload-token",
        json={
            "site_id": "site-shuffle-domain-scope",
            "allowed_origin": "https://example.com",
            "epsilon_budget": 1.0,
            "sampling_rate": 1.0,
        },
        headers=ADMIN_HEADERS,
    )
    assert token_resp.status_code == 200, token_resp.text
    token = token_resp.json()["token"]

    batch = [
        {
            "site_id": "site-shuffle-domain-scope",
            "kind": "pageviews",
            "payload": {"randomized_bit": 1},
            "epsilon_used": 0.1,
            "sampling_rate": 1.0,
            "client_timestamp": datetime.now(timezone.utc).isoformat(),
        }
    ]
    resp = client.post(
        "/api/shuffle",
        json={"token": token, "nonce": "nonce-shuffle-domain-scope", "batch": batch},
        headers={"Origin": "https://www.example.com"},
    )
    assert resp.status_code == 202, resp.text


def test_sdk_bootstrap_preflight_allows_customer_https_origin(client):
    resp = client.options(
        "/api/sdk/bootstrap",
        headers={
            "Origin": "https://customer.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code == 204
    allowed_origin = resp.headers.get("access-control-allow-origin")
    assert allowed_origin == "*"
    assert "access-control-allow-credentials" not in resp.headers
    allow_methods = (resp.headers.get("access-control-allow-methods") or "").upper()
    assert "POST" in allow_methods


def test_sdk_bootstrap_preflight_allows_customer_http_origin(client):
    resp = client.options(
        "/api/sdk/bootstrap",
        headers={
            "Origin": "http://customer.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert resp.status_code == 204
    allowed_origin = resp.headers.get("access-control-allow-origin")
    assert allowed_origin == "*"
    assert "access-control-allow-credentials" not in resp.headers
    allow_methods = (resp.headers.get("access-control-allow-methods") or "").upper()
    assert "POST" in allow_methods


def test_dashboard_preflight_is_credentialed_only_for_trusted_origins(client):
    trusted = client.options(
        "/api/auth/login",
        headers={
            "Origin": "https://app.validanalytics.io",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert trusted.status_code == 204
    assert trusted.headers.get("access-control-allow-origin") == "https://app.validanalytics.io"
    assert trusted.headers.get("access-control-allow-credentials") == "true"

    untrusted = client.options(
        "/api/auth/login",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert untrusted.status_code == 400
    assert "access-control-allow-origin" not in untrusted.headers
    assert "access-control-allow-credentials" not in untrusted.headers


def test_dashboard_actual_cors_headers_are_not_reflected_for_untrusted_origins(client):
    trusted = client.get("/api/auth/status", headers={"Origin": "https://app.validanalytics.io"})
    assert trusted.status_code == 200
    assert trusted.headers.get("access-control-allow-origin") == "https://app.validanalytics.io"
    assert trusted.headers.get("access-control-allow-credentials") == "true"

    untrusted = client.get("/api/auth/status", headers={"Origin": "https://evil.example"})
    assert untrusted.status_code == 200
    assert "access-control-allow-origin" not in untrusted.headers
    assert "access-control-allow-credentials" not in untrusted.headers


def test_dashboard_mutations_reject_untrusted_browser_origins(client):
    resp = client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert resp.text == "Origin not allowed"
    assert "access-control-allow-origin" not in resp.headers


@pytest.mark.asyncio
async def test_sdk_bootstrap_rejects_site_id_mismatch(client):
    await _set_site_plan("site-bootstrap-mismatch", "standard")
    site_key = "vsk_bootstrapmismatch_secretvalue"
    await _create_site_api_key("site-bootstrap-mismatch", "bootstrapmismatch", site_key, "https://example.com")

    resp = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key, "site_id": "another-site"},
        headers={"Origin": "https://example.com"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_sdk_bootstrap_rejects_inactive_site_key(client):
    await _set_site_plan("site-inactive-key", "free")
    site_key = "vsk_inactiveid_secretvalue"
    await _create_site_api_key("site-inactive-key", "inactiveid", site_key, "https://example.com", active=False)

    resp = client.post(
        "/api/sdk/bootstrap",
        json={"site_key": site_key},
        headers={"Origin": "https://example.com"},
    )
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_sdk_verify_install_returns_recent_raw_activity(client):
    site_id = "site-verify-install"
    await _set_site_plan(site_id, "free")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    await _insert_raw_report(
        site_id=site_id,
        kind="pageviews",
        payload={"randomized_bit": 1},
        server_received_at=now - timedelta(minutes=2),
    )
    await _insert_raw_report(
        site_id=site_id,
        kind="sessions",
        payload={"randomized_bit": 1},
        server_received_at=now - timedelta(minutes=1),
    )

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-verify-install-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "owner", "password": "secret-pass"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        resp = client.get(
            "/api/sdk/verify-install",
            params={"site_id": site_id, "lookback_minutes": 15},
            headers=headers,
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["site_id"] == site_id
        assert body["has_recent_activity"] is True
        assert body["recent_reports"] >= 2
        assert body["counts_by_kind"].get("pageviews", 0) >= 1
        assert body["counts_by_kind"].get("sessions", 0) >= 1
        assert body["last_report_at"] is not None
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_legacy_history_uses_one_published_version_independent_of_site_plan(client):
    site_id = "site-plan-serving-contract"
    base_start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
        hour=12,
        minute=0,
        second=0,
        microsecond=0,
    )

    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=10.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="sessions",
        value=5.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="conversions",
        value=2.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="pageviews",
        value=100.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="sessions",
        value=50.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="conversions",
        value=25.0,
        window_start=base_start,
    )

    await _set_site_plan(site_id, "free")
    free_aggregate = client.get(
        "/api/aggregate",
        params={"site_id": site_id, "metric": "pageviews", "window": "standard"},
    )
    assert free_aggregate.status_code == 200
    free_windows = free_aggregate.json()["windows"]
    assert free_windows
    assert free_windows[0]["value"] == 100.0

    free_metrics_resp = client.get("/api/metrics", params={"site_id": site_id})
    assert free_metrics_resp.status_code == 200
    free_metrics = {row["metric"]: row for row in free_metrics_resp.json()["metrics"]}
    assert free_metrics["pageviews"]["value"] == 100.0
    assert free_metrics["sessions"]["value"] == 50.0
    assert free_metrics["conversions"]["value"] == 25.0
    assert "conversion_rate" not in free_metrics  # Legacy event totals cannot recover converted sessions.

    await _set_site_plan(site_id, "standard")
    standard_aggregate = client.get(
        "/api/aggregate",
        params={"site_id": site_id, "metric": "pageviews", "window": "standard"},
    )
    assert standard_aggregate.status_code == 200
    standard_windows = standard_aggregate.json()["windows"]
    assert standard_windows
    assert standard_windows[0]["value"] == 100.0

    standard_metrics_resp = client.get("/api/metrics", params={"site_id": site_id})
    assert standard_metrics_resp.status_code == 200
    standard_metrics = {row["metric"]: row for row in standard_metrics_resp.json()["metrics"]}
    assert standard_metrics["pageviews"]["value"] == 100.0
    assert standard_metrics["sessions"]["value"] == 50.0
    assert standard_metrics["conversions"]["value"] == 25.0
    assert "conversion_rate" not in standard_metrics


@pytest.mark.asyncio
async def test_missing_site_plan_does_not_hide_legacy_history(client):
    site_id = "site-default-plan-free"
    base_start = (datetime.now(timezone.utc) - timedelta(days=1)).replace(
        hour=14,
        minute=0,
        second=0,
        microsecond=0,
    )

    # Access defaults to Solo; retained history still uses its published version.
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=7.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="pageviews",
        value=70.0,
        window_start=base_start,
    )

    aggregate_resp = client.get(
        "/api/aggregate",
        params={"site_id": site_id, "metric": "pageviews", "window": "standard"},
    )
    assert aggregate_resp.status_code == 200
    windows = aggregate_resp.json()["windows"]
    assert windows
    assert windows[0]["value"] == 70.0

    metrics_resp = client.get("/api/metrics", params={"site_id": site_id})
    assert metrics_resp.status_code == 200
    metrics_map = {row["metric"]: row for row in metrics_resp.json()["metrics"]}
    assert metrics_map["pageviews"]["value"] == 70.0


@pytest.mark.asyncio
async def test_aggregate_respects_requested_date_window(client):
    site_id = "site-aggregate-date-window"
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=11.0,
        window_start=datetime(2026, 4, 10, 12, 0, tzinfo=timezone.utc),
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=22.0,
        window_start=datetime(2026, 4, 11, 12, 0, tzinfo=timezone.utc),
    )
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=33.0,
        window_start=datetime(2026, 4, 12, 12, 0, tzinfo=timezone.utc),
    )

    aggregate_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": "2026-04-11",
            "end": "2026-04-11",
        },
    )
    assert aggregate_resp.status_code == 200
    windows = aggregate_resp.json()["windows"]
    assert len(windows) == 1
    assert windows[0]["value"] == 22.0

    reversed_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": "2026-04-12",
            "end": "2026-04-11",
        },
    )
    assert reversed_resp.status_code == 200
    assert sum(row["value"] for row in reversed_resp.json()["windows"]) == 55.0

    too_wide_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": "2024-01-01",
            "end": "2026-12-31",
        },
    )
    assert too_wide_resp.status_code == 400


@pytest.mark.asyncio
async def test_solo_aggregate_history_is_available_beyond_12_months(client):
    site_id = "site-solo-retention"
    old_start = (datetime.now(timezone.utc) - timedelta(days=400)).replace(hour=12, minute=0, second=0, microsecond=0)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=9.0,
        window_start=old_start,
    )

    solo_history = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": old_start.date().isoformat(),
            "end": old_start.date().isoformat(),
        },
    )
    assert solo_history.status_code == 200
    assert solo_history.json()["windows"][0]["value"] == 9.0
    from app.entitlements import enforce_aggregate_retention, retention_cutoff_day
    assert retention_cutoff_day("free") is None
    assert retention_cutoff_day("solo") is None
    enforce_aggregate_retention("solo", old_start.date(), old_start.date())

    await _set_site_plan(site_id, "standard")
    await _insert_dp_window(
        site_id=site_id,
        plan="standard",
        metric="pageviews",
        value=9.0,
        window_start=old_start,
    )
    allowed = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "pageviews",
            "window": "standard",
            "start": old_start.date().isoformat(),
            "end": old_start.date().isoformat(),
        },
    )
    assert allowed.status_code == 200
    assert sum(row["value"] for row in allowed.json()["windows"]) == 9.0


@pytest.mark.asyncio
async def test_metrics_sums_windows_within_selected_range(client):
    site_id = "site-metrics-sum"
    start = datetime(2026, 4, 18, 12, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(site_id=site_id, plan="free", metric="pageviews", value=3.0, window_start=start)
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=4.0,
        window_start=start + timedelta(minutes=15),
    )
    await _insert_dp_window(site_id=site_id, plan="free", metric="sessions", value=2.0, window_start=start)
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="sessions",
        value=4.0,
        window_start=start + timedelta(minutes=15),
    )
    await _insert_dp_window(site_id=site_id, plan="free", metric="conversions", value=1.0, window_start=start)
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="conversions",
        value=2.0,
        window_start=start + timedelta(minutes=15),
    )
    for offset, observed in ((0, 2.0), (15, 4.0)):
        for metric, value in (("observed_sessions", observed), ("converted_sessions", 1.0)):
            await _insert_dp_window(site_id=site_id, plan="free", metric=metric, value=value,
                                    window_start=start + timedelta(minutes=offset), variance=0.0)

    metrics_resp = client.get("/api/metrics", params={"site_id": site_id})
    assert metrics_resp.status_code == 200
    metrics_map = {row["metric"]: row for row in metrics_resp.json()["metrics"]}
    assert metrics_map["pageviews"]["value"] == 7.0
    assert metrics_map["sessions"]["value"] == 6.0
    assert metrics_map["conversions"]["value"] == 3.0
    assert metrics_map["conversion_rate"]["value"] == pytest.approx(2.0 / 6.0, rel=1e-6)
    assert "observed_sessions" not in metrics_map
    assert "converted_sessions" not in metrics_map


@pytest.mark.parametrize("plan", ["free", "standard"])
@pytest.mark.asyncio
async def test_session_conversion_rate_dedupes_visits_and_survives_purge(client, monkeypatch, plan):
    from app.scheduler import nightly_reduce

    site_id = f"session-conversion-rate-{plan}"
    day = date(2026, 5, 21)
    start = datetime(2026, 5, 21, 12, tzinfo=timezone.utc)
    await _set_site_plan(site_id, plan)
    monkeypatch.setattr(nightly_reduce, "_laplace_noise", lambda *args: 2.0)
    # A converts repeatedly, then returns after inactivity without converting.
    # B converts twice. C has revenue only, not a qualifying conversion event.
    events = [
        ("a", 0, "sessions", None), ("a", 0, "pageviews", None),
        ("a", 60, "conversions", "form_submit"), ("a", 120, "conversions", "form_submit"),
        ("a", 180, "conversions", "tel_click"), ("a", 240, "conversions", "outbound_click"),
        ("a", 3601, "pageviews", None),
        ("b", 0, "sessions", None), ("b", 0, "pageviews", None),
        ("b", 60, "conversions", "custom_signup"), ("b", 120, "conversions", "custom_signup"),
        ("c", 0, "sessions", None), ("c", 0, "pageviews", None), ("c", 60, "revenue", None),
    ]
    for visitor, seconds, kind, conversion_type in events:
        stamp = start + timedelta(seconds=seconds)
        await _insert_raw_report(
            site_id=site_id, kind=kind, day=day, server_received_at=start + timedelta(hours=2),
            payload={"_visitor_day_hmac": visitor, "_session_hmac": f"{visitor}-{seconds // 1800}",
                     "_client_timestamp": stamp.isoformat(), "url": "/", "_hostname": "example.com",
                     "conversion_type": conversion_type, "value": 20},
        )
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day)
        first = {row.metric: row.value for row in (await session.execute(
            select(DpWindow).where(DpWindow.site_id == site_id)
        )).scalars()}
        await reduce_reports(session, start_day=day, end_day=day)
        repeated = {row.metric: row.value for row in (await session.execute(
            select(DpWindow).where(DpWindow.site_id == site_id)
        )).scalars()}
        assert repeated == first
        assert first["observed_sessions"] == 4
        assert first["converted_sessions"] == 2
        assert first["conversions"] == 6

    response = client.get("/api/metrics", params={"site_id": site_id})
    assert response.status_code == 200, response.text
    metrics = {row["metric"]: row for row in response.json()["metrics"]}
    assert metrics["conversion_rate"]["value"] == 0.5
    assert metrics["conversions"]["value"] == first["conversions"]

    # The existing purge invariant includes both counter rows in its output count.
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_PURGE_ENABLED", True)
    monkeypatch.setattr(reduce_settings, "FREE_RAW_PURGE_ENABLED", True)
    monkeypatch.setattr(reduce_settings, "RAW_REPORT_RETENTION_HOURS", 0)
    async with async_session_factory() as session:
        await purge_reduced_raw_reports(session)
        await session.commit()
    assert (await _count_reports(site_id))[0] == 0
    await _set_site_plan(site_id, "standard" if plan == "free" else "free")
    response = client.get("/api/metrics", params={"site_id": site_id, "metrics": "conversion_rate"})
    assert response.status_code == 200, response.text
    assert [row["metric"] for row in response.json()["metrics"]] == ["conversion_rate"]
    assert response.json()["metrics"][0]["value"] == 0.5


@pytest.mark.parametrize("gap, expected", [(1800, (1.0, 1)), (1801, (2.0, 1))])
def test_session_conversion_rate_uses_existing_inactivity_boundary(gap, expected):
    from app.scheduler.nightly_reduce import _rolling_session_counts

    start = datetime(2026, 5, 21, tzinfo=timezone.utc)
    reports = [SimpleNamespace(kind=kind, payload={"_session_hmac": "legacy-session"},
                               server_received_at=start + timedelta(seconds=seconds))
               for seconds, kind in ((0, "pageviews"), (gap, "conversions"))]
    assert _rolling_session_counts(reports) == expected


@pytest.mark.parametrize("extra", ["none", "unidentified", "import"])
@pytest.mark.asyncio
async def test_session_conversion_rate_distinguishes_zero_from_unknown(client, extra):
    site_id = f"session-conversion-coverage-{extra}"
    day = date(2026, 5, 22)
    await _set_site_plan(site_id, "free")
    for kind in ("sessions", "pageviews"):
        await _insert_raw_report(site_id=site_id, kind=kind, day=day,
                                 payload={"_visitor_day_hmac": "identified", "url": "/"})
    if extra != "none":
        payload = {"historical_import": True, "value": 5} if extra == "import" else {}
        await _insert_raw_report(site_id=site_id, kind="conversions", day=day, payload=payload)
    async with async_session_factory() as session:
        await reduce_reports(session, start_day=day, end_day=day)
    response = client.get("/api/metrics", params={"site_id": site_id})
    assert response.status_code == 200, response.text
    metrics = {row["metric"]: row for row in response.json()["metrics"]}
    if extra == "none":
        assert metrics["conversion_rate"]["value"] == 0
    else:
        assert "conversion_rate" not in metrics


@pytest.mark.asyncio
async def test_session_conversion_rate_requires_complete_range_coverage(client):
    site_id = "session-conversion-mixed-history"
    start = datetime(2026, 5, 23, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    for metric, value in (("pageviews", 10), ("sessions", 10), ("conversions", 8),
                          ("observed_sessions", 10), ("converted_sessions", 2)):
        await _insert_dp_window(site_id=site_id, plan="free", metric=metric, value=value, window_start=start)
    await _insert_dp_window(site_id=site_id, plan="free", metric="sessions", value=100,
                            window_start=start - timedelta(days=1))
    response = client.get("/api/metrics", params={"site_id": site_id, "metrics": "conversion_rate"})
    assert response.status_code == 200, response.text
    assert response.json()["metrics"] == []
    response = client.get("/api/metrics", params={"site_id": site_id, "metrics": "conversion_rate",
                                                 "start": start.isoformat(),
                                                 "end": (start + timedelta(days=1)).isoformat()})
    assert response.status_code == 200, response.text
    assert response.json()["metrics"][0]["value"] == 0.2
    response = client.get("/api/metrics", params={"site_id": site_id, "metrics": "conversion_rate",
                                                 "start": start.date().isoformat(), "end": start.date().isoformat()})
    assert response.status_code == 200, response.text
    assert response.json()["metrics"][0]["value"] == 0.2
    for invalid_range in ({"start": "invalid"}, {"start": "2026-05-25", "end": "2026-05-23"}):
        assert client.get("/api/metrics", params={"site_id": site_id, **invalid_range}).status_code == 400


@pytest.mark.asyncio
async def test_conversion_insight_uses_converted_sessions_not_event_volume(client):
    from app.routers.insights import _conversion_rate_insight, _metric_totals

    site_id = "conversion-insight-session-evidence"
    day = date(2026, 5, 25)
    await _set_site_plan(site_id, "standard")
    for delta, converted, events in ((-1, 10, 30), (0, 20, 30)):
        for metric, value in (("pageviews", 200), ("sessions", 100), ("conversions", events),
                              ("observed_sessions", 100), ("converted_sessions", converted)):
            await _insert_dp_window(site_id=site_id, plan="free", metric=metric, value=value,
                                    window_start=datetime(2026, 5, 25, tzinfo=timezone.utc) + timedelta(days=delta))
    async with async_session_factory() as session:
        current = await _metric_totals(session=session, site_id=site_id, plan="standard", start_day=day, end_day=day)
        previous = await _metric_totals(session=session, site_id=site_id, plan="standard",
                                        start_day=day - timedelta(days=1), end_day=day - timedelta(days=1))
    insight = _conversion_rate_insight(current, previous)
    assert insight is not None
    assert "from 10% to 20%" in insight.text
    assert "converted sessions changed by 10" in insight.text
    current["conversions"] = 3000  # Repeating actions alone cannot change the rate.
    assert _conversion_rate_insight(current, previous) == insight
    current["converted_sessions"] = previous["converted_sessions"]
    assert _conversion_rate_insight(current, previous) is None
    del current["observed_sessions"]
    assert _conversion_rate_insight(current, previous) is None


@pytest.mark.asyncio
async def test_metrics_surface_fresh_forecast_anomaly_flags(client):
    site_id = "site-metric-anomaly-flags"
    now = datetime.now(timezone.utc)
    window_start = now.replace(second=0, microsecond=0) - timedelta(minutes=30)
    await _set_site_plan(site_id, "free")
    for metric in ("pageviews", "revenue", "uniques"):
        await _insert_dp_window(site_id=site_id, plan="free", metric=metric, value=25.0, window_start=window_start)

    async with async_session_factory() as session:
        # Fresh + anomalous -> surfaced as True.
        session.add(
            Forecast(
                site_id=site_id, plan="free", metric="pageviews", day=now.date() + timedelta(days=1),
                yhat=10, yhat_lower=8, yhat_upper=12, mape=0.2, has_anomaly=True, z_score=3.1, trained_at=now, model_id=None,
            )
        )
        # Fresh + normal -> False.
        session.add(
            Forecast(
                site_id=site_id, plan="free", metric="revenue", day=now.date() + timedelta(days=1),
                yhat=10, yhat_lower=8, yhat_upper=12, mape=0.2, has_anomaly=False, z_score=0.4, trained_at=now, model_id=None,
            )
        )
        # Stale + anomalous -> must NOT surface (failed freshness gate).
        session.add(
            Forecast(
                site_id=site_id, plan="free", metric="uniques", day=now.date() + timedelta(days=1),
                yhat=10, yhat_lower=8, yhat_upper=12, mape=0.2, has_anomaly=True, z_score=3.1,
                trained_at=now - timedelta(days=5), model_id=None,
            )
        )
        await session.commit()

    resp = client.get("/api/metrics", params={"site_id": site_id})
    assert resp.status_code == 200
    metrics_map = {row["metric"]: row for row in resp.json()["metrics"]}
    assert metrics_map["pageviews"]["has_anomaly"] is True
    assert metrics_map["revenue"]["has_anomaly"] is False
    assert metrics_map["uniques"]["has_anomaly"] is False


@pytest.mark.asyncio
async def test_reducer_uses_revenue_payload_value_for_live_events(client):
    site_id = "site-revenue-live-events"
    base = datetime(2026, 4, 19, 16, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_raw_report(
        site_id=site_id,
        kind="revenue",
        payload={"value": 39.99, "currency": "USD", "conversion_type": "purchase", "order_id": "ord_1"},
        day=base.date(),
        server_received_at=base,
    )
    await _insert_raw_report(
        site_id=site_id,
        kind="revenue",
        payload={"value": 10.01, "currency": "USD", "conversion_type": "purchase", "order_id": "ord_2"},
        day=base.date(),
        server_received_at=base + timedelta(minutes=5),
    )

    original_min_reports = reduce_settings.MIN_REPORTS_PER_WINDOW
    reduce_settings.MIN_REPORTS_PER_WINDOW = 1
    try:
        async with async_session_factory() as session:
            await reduce_reports(session, start_day=base.date(), end_day=base.date())
    finally:
        reduce_settings.MIN_REPORTS_PER_WINDOW = original_min_reports

    aggregate_resp = client.get(
        "/api/aggregate",
        params={
            "site_id": site_id,
            "metric": "revenue",
            "window": "standard",
            "start": base.date().isoformat(),
            "end": base.date().isoformat(),
        },
    )
    assert aggregate_resp.status_code == 200
    total = sum(row["value"] for row in aggregate_resp.json()["windows"])
    assert total == pytest.approx(50.0, rel=1e-6)


@pytest.mark.asyncio
async def test_hostname_filter_scopes_free_aggregate_and_breakdown(client):
    site_id = "site-hostname-filter"
    day = date(2026, 4, 20)
    await _set_site_plan(site_id, "free")
    original_auth_enabled = dashboard_auth_settings.DASHBOARD_AUTH_ENABLED
    original_allow_unclaimed = dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = False
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = True

    try:
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/", "_hostname": "neurotypicaltranslator.com"},
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 0, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/app", "_hostname": "app.neurotypicaltranslator.com"},
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 15, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/app/settings", "_hostname": "app.neurotypicaltranslator.com"},
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 30, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload={"url": "/old", "_hostname": "app.neurotypicaltranslator.com"},
            day=date(2026, 4, 19),
            server_received_at=datetime(2026, 4, 19, 9, 30, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_session_hmac": "sess-host-a",
                "_visitor_day_hmac": "visitor-host-a",
                "referrer_bucket": "direct",
                "referrer_source": "direct",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 15, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_session_hmac": "sess-host-b",
                "_visitor_day_hmac": "visitor-host-b",
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 45, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_session_hmac": "sess-host-c",
                "_visitor_day_hmac": "visitor-host-c",
                "referrer_bucket": "direct",
                "referrer_source": "direct",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 10, 0, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_session_hmac": "sess-host-d",
                "_visitor_day_hmac": "visitor-host-d",
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 10, 15, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="uniques",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_visitor_day_hmac": "visitor-host-a",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 16, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="uniques",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_visitor_day_hmac": "visitor-host-a",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 9, 46, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="uniques",
            payload={
                "_hostname": "app.neurotypicaltranslator.com",
                "_visitor_day_hmac": "visitor-host-b",
            },
            day=day,
            server_received_at=datetime(2026, 4, 20, 10, 1, tzinfo=timezone.utc),
        )

        agg_resp = client.get(
            "/api/aggregate",
            params={
                "site_id": site_id,
                "metric": "pageviews",
                "window": "standard",
                "hostname": "app.neurotypicaltranslator.com",
                "start": "2026-04-20",
                "end": "2026-04-20",
            },
        )
        assert agg_resp.status_code == 200
        agg_total = sum(row["value"] for row in agg_resp.json()["windows"])
        assert agg_total == 2.0

        uniques_resp = client.get(
            "/api/aggregate",
            params={
                "site_id": site_id,
                "metric": "uniques",
                "window": "standard",
                "hostname": "app.neurotypicaltranslator.com",
                "start": "2026-04-20",
                "end": "2026-04-20",
            },
        )
        assert uniques_resp.status_code == 200
        uniques_total = sum(row["value"] for row in uniques_resp.json()["windows"])
        # Deduped by visitor-day marker, so duplicate unique reports collapse.
        assert uniques_total == 2.0

        hosts_resp = client.get(
            "/api/breakdown",
            params={
                "site_id": site_id,
                "dimension": "hostnames",
                "start": "2026-04-20",
                "end": "2026-04-20",
                "limit": 10,
            },
        )
        assert hosts_resp.status_code == 200
        host_rows = hosts_resp.json()["rows"]
        assert host_rows[0]["label"] == "app.neurotypicaltranslator.com"
        assert host_rows[0]["metrics"]["sessions"] == 4.0

        filtered_sources = client.get(
            "/api/breakdown",
            params={
                "site_id": site_id,
                "dimension": "sources",
                "hostname": "app.neurotypicaltranslator.com",
                "start": "2026-04-20",
                "end": "2026-04-20",
                "limit": 10,
            },
        )
        assert filtered_sources.status_code == 200
        source_rows = filtered_sources.json()["rows"]
        labels = {row["label"] for row in source_rows}
        assert labels == {"Direct", "Google"}
    finally:
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = original_auth_enabled
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = original_allow_unclaimed


@pytest.mark.asyncio
async def test_breakdown_endpoint_returns_real_dimension_rows(client):
    site_id = "site-breakdown-live"
    target_day = date(2026, 4, 11)
    await _set_site_plan(site_id, "standard")

    pageview_payloads = [
        (
            {
                "url": "/",
                "_device_bucket": "mobile",
                "_country_code": "US",
                "_session_hmac": "sess-a",
                "_visitor_day_hmac": "visitor-a",
            },
            datetime(2026, 4, 11, 9, 1, tzinfo=timezone.utc),
        ),
        (
            {
                "url": "/",
                "_device_bucket": "desktop",
                "_country_code": "US",
                "_session_hmac": "sess-b",
                "_visitor_day_hmac": "visitor-b",
            },
            datetime(2026, 4, 11, 9, 6, tzinfo=timezone.utc),
        ),
        (
            {
                "url": "/pricing",
                "_device_bucket": "desktop",
                "_country_code": "CA",
                "_session_hmac": "sess-c",
                "_visitor_day_hmac": "visitor-c",
            },
            datetime(2026, 4, 11, 9, 36, tzinfo=timezone.utc),
        ),
        (
            {
                "url": "https://neurotypicaltranslator.com/blog/post-1?utm_source=test",
                "_device_bucket": "mobile",
                "_country_code": "US",
                "_session_hmac": "sess-a",
                "_visitor_day_hmac": "visitor-a",
            },
            datetime(2026, 4, 11, 9, 20, tzinfo=timezone.utc),
        ),
        (
            {
                "url": "/should-ignore",
                "_device_bucket": "mobile",
                "_country_code": "US",
                "_session_hmac": "sess-z",
                "_visitor_day_hmac": "visitor-z",
                "historical_import": True,
            },
            datetime(2026, 4, 11, 9, 45, tzinfo=timezone.utc),
        ),
    ]
    for payload, received_at in pageview_payloads:
        await _insert_raw_report(
            site_id=site_id,
            kind="pageviews",
            payload=payload,
            day=target_day,
            server_received_at=received_at,
        )

    session_payloads = [
        (
            {
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
                "_session_hmac": "sess-a",
                "_visitor_day_hmac": "visitor-a",
                "_device_bucket": "mobile",
                "_country_code": "US",
            },
            datetime(2026, 4, 11, 9, 0, tzinfo=timezone.utc),
        ),
        (
            {
                "referrer_bucket": "external",
                "_session_hmac": "sess-a",
                "_visitor_day_hmac": "visitor-a",
                "_device_bucket": "mobile",
                "_country_code": "US",
            },
            datetime(2026, 4, 11, 9, 5, tzinfo=timezone.utc),
        ),
        (
            {
                "referrer_bucket": "direct",
                "_session_hmac": "sess-b",
                "_visitor_day_hmac": "visitor-b",
                "_device_bucket": "desktop",
                "_country_code": "US",
            },
            datetime(2026, 4, 11, 9, 6, tzinfo=timezone.utc),
        ),
        (
            {
                "referrer_bucket": "organic",
                "referrer_source": "google.com",
                "_session_hmac": "sess-c",
                "_visitor_day_hmac": "visitor-c",
                "_device_bucket": "desktop",
                "_country_code": "CA",
            },
            datetime(2026, 4, 11, 9, 35, tzinfo=timezone.utc),
        ),
    ]
    for payload, received_at in session_payloads:
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload=payload,
            day=target_day,
            server_received_at=received_at,
        )

    conversion_payloads = [
        (
            {
                "conversion_type": "demo_request",
                "_session_hmac": "sess-a",
                "_visitor_day_hmac": "visitor-a",
                "_device_bucket": "mobile",
                "_country_code": "US",
            },
            datetime(2026, 4, 11, 9, 2, tzinfo=timezone.utc),
        ),
        (
            {
                "conversion_type": "demo_request",
                "_session_hmac": "sess-c",
                "_visitor_day_hmac": "visitor-c",
                "_device_bucket": "desktop",
                "_country_code": "CA",
            },
            datetime(2026, 4, 11, 9, 38, tzinfo=timezone.utc),
        ),
        (
            {
                "conversion_type": "contact_us",
                "_session_hmac": "sess-b",
                "_visitor_day_hmac": "visitor-b",
                "_device_bucket": "desktop",
                "_country_code": "US",
            },
            datetime(2026, 4, 11, 9, 7, tzinfo=timezone.utc),
        ),
        (
            {
                "conversion_type": "",
                "_session_hmac": "sess-z",
                "_visitor_day_hmac": "visitor-z",
                "historical_import": True,
            },
            datetime(2026, 4, 11, 9, 50, tzinfo=timezone.utc),
        ),
    ]
    for payload, received_at in conversion_payloads:
        await _insert_raw_report(
            site_id=site_id,
            kind="conversions",
            payload=payload,
            day=target_day,
            server_received_at=received_at,
        )

    query = {"site_id": site_id, "start": target_day.isoformat(), "end": target_day.isoformat(), "limit": 10}

    pages_resp = client.get("/api/breakdown", params={**query, "dimension": "pages"})
    assert pages_resp.status_code == 200
    pages_body = pages_resp.json()
    assert pages_body["total"] == 4.0
    assert pages_body["primary_metric"] == "pageviews"
    assert pages_body["metric_keys"] == ["uniques", "sessions", "pageviews"]
    assert pages_body["rows"] == [
        {"label": "/", "value": 2.0, "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 2.0}},
        {
            "label": "/blog/post-1",
            "value": 1.0,
            "metrics": {"uniques": 1.0, "sessions": 1.0, "pageviews": 1.0},
        },
        {"label": "/pricing", "value": 1.0, "metrics": {"uniques": 1.0, "sessions": 1.0, "pageviews": 1.0}},
    ]

    sources_resp = client.get("/api/breakdown", params={**query, "dimension": "sources"})
    assert sources_resp.status_code == 200
    assert sources_resp.json()["primary_metric"] == "sessions"
    assert sources_resp.json()["rows"] == [
        {
            "label": "Google",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 3.0, "conversions": 2.0},
        },
        {
            "label": "Direct",
            "value": 1.0,
            "metrics": {"uniques": 1.0, "sessions": 1.0, "pageviews": 1.0, "conversions": 1.0},
        },
    ]

    devices_resp = client.get("/api/breakdown", params={**query, "dimension": "devices"})
    assert devices_resp.status_code == 200
    assert devices_resp.json()["rows"] == [
        {
            "label": "Desktop",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 2.0, "conversions": 2.0},
        },
        {
            "label": "Mobile",
            "value": 2.0,
            "metrics": {"uniques": 1.0, "sessions": 1.0, "pageviews": 2.0, "conversions": 1.0},
        },
    ]

    countries_resp = client.get("/api/breakdown", params={**query, "dimension": "countries"})
    assert countries_resp.status_code == 200
    assert countries_resp.json()["rows"] == [
        {
            "label": "US",
            "value": 3.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 3.0, "conversions": 2.0},
        },
        {
            "label": "CA",
            "value": 1.0,
            "metrics": {"uniques": 1.0, "sessions": 1.0, "pageviews": 1.0, "conversions": 1.0},
        },
    ]

    hour_resp = client.get(
        "/api/breakdown",
        params={**query, "dimension": "hour_of_day", "start": "2026-04-05", "end": target_day.isoformat()},
    )
    assert hour_resp.status_code == 200
    assert hour_resp.json()["rows"] == [
        {
            "label": "9 AM",
            "value": 3.0,
            "metrics": {"uniques": 3.0, "sessions": 3.0, "pageviews": 4.0, "conversions": 3.0},
        },
    ]
    assert hour_resp.json()["total"] == 3.0

    weekday_resp = client.get(
        "/api/breakdown",
        params={**query, "dimension": "day_of_week", "start": "2026-04-05", "end": target_day.isoformat()},
    )
    assert weekday_resp.status_code == 200
    assert weekday_resp.json()["rows"] == [
        {
            "label": "Saturday",
            "value": 3.0,
            "metrics": {"uniques": 3.0, "sessions": 3.0, "pageviews": 4.0, "conversions": 3.0},
        },
    ]
    assert weekday_resp.json()["total"] == 3.0

    conversions_resp = client.get("/api/breakdown", params={**query, "dimension": "conversions"})
    assert conversions_resp.status_code == 200
    assert conversions_resp.json()["rows"] == [
        {
            "label": "Demo Request",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "conversions": 2.0},
        },
        {
            "label": "Contact Us",
            "value": 1.0,
            "metrics": {"uniques": 1.0, "sessions": 1.0, "conversions": 1.0},
        },
    ]


@pytest.mark.asyncio
async def test_time_parting_breakdown_requires_min_range_only(client):
    site_id = "site-time-parting-private"
    await _set_site_plan(site_id, "standard")

    start_day = date(2026, 4, 5)
    end_day = date(2026, 4, 11)
    for offset in range(7):
        day = start_day + timedelta(days=offset)
        for session_index in range(2):
            timestamp = datetime(2026, 4, 5 + offset, 9, 5 + session_index, tzinfo=timezone.utc)
            await _insert_raw_report(
                site_id=site_id,
                kind="sessions",
                payload={
                    "referrer_bucket": "direct",
                    "_session_hmac": f"sess-{offset}-{session_index}",
                    "_visitor_day_hmac": f"visitor-{offset}-{session_index}",
                },
                day=day,
                server_received_at=timestamp,
            )

    short_range_resp = client.get(
        "/api/breakdown",
        params={"site_id": site_id, "dimension": "hour_of_day", "start": "2026-04-11", "end": "2026-04-11"},
    )
    assert short_range_resp.status_code == 200
    assert short_range_resp.json()["rows"] == []

    full_range_resp = client.get(
        "/api/breakdown",
        params={"site_id": site_id, "dimension": "hour_of_day", "start": start_day.isoformat(), "end": end_day.isoformat()},
    )
    assert full_range_resp.status_code == 200
    assert full_range_resp.json()["rows"] == [
        {
            "label": "9 AM",
            "value": 14.0,
            "metrics": {"uniques": 14.0, "sessions": 14.0, "pageviews": 0.0, "conversions": 0.0},
        }
    ]
    assert full_range_resp.json()["total"] == 14.0

    weekday_resp = client.get(
        "/api/breakdown",
        params={"site_id": site_id, "dimension": "day_of_week", "start": start_day.isoformat(), "end": end_day.isoformat()},
    )
    assert weekday_resp.status_code == 200
    assert weekday_resp.json()["rows"] == [
        {
            "label": "Monday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Tuesday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Wednesday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Thursday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Friday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Saturday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
        {
            "label": "Sunday",
            "value": 2.0,
            "metrics": {"uniques": 2.0, "sessions": 2.0, "pageviews": 0.0, "conversions": 0.0},
        },
    ]


@pytest.mark.asyncio
async def test_time_parting_hour_of_day_can_filter_weekdays_and_weekends(client):
    site_id = "site-time-parting-day-type"
    await _set_site_plan(site_id, "standard")
    start_day = date(2026, 4, 5)
    end_day = date(2026, 4, 11)
    for index in range(10):
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "referrer_bucket": "direct",
                "_session_hmac": f"weekday-{index}",
                "_visitor_day_hmac": f"weekday-visitor-{index}",
            },
            day=date(2026, 4, 6),
            server_received_at=datetime(2026, 4, 6, 9, index, tzinfo=timezone.utc),
        )
        await _insert_raw_report(
            site_id=site_id,
            kind="sessions",
            payload={
                "referrer_bucket": "direct",
                "_session_hmac": f"weekend-{index}",
                "_visitor_day_hmac": f"weekend-visitor-{index}",
            },
            day=end_day,
            server_received_at=datetime(2026, 4, 11, 11, index, tzinfo=timezone.utc),
        )

    base_params = {
        "site_id": site_id,
        "dimension": "hour_of_day",
        "start": start_day.isoformat(),
        "end": end_day.isoformat(),
    }
    weekday_resp = client.get("/api/breakdown", params={**base_params, "day_type": "weekday"})
    assert weekday_resp.status_code == 200
    assert weekday_resp.json()["rows"] == [
        {
            "label": "9 AM",
            "value": 10.0,
            "metrics": {"uniques": 10.0, "sessions": 10.0, "pageviews": 0.0, "conversions": 0.0},
        }
    ]

    weekend_resp = client.get("/api/breakdown", params={**base_params, "day_type": "weekend"})
    assert weekend_resp.status_code == 200
    assert weekend_resp.json()["rows"] == [
        {
            "label": "11 AM",
            "value": 10.0,
            "metrics": {"uniques": 10.0, "sessions": 10.0, "pageviews": 0.0, "conversions": 0.0},
        }
    ]

    local_site_id = "site-time-parting-local-day-type"
    await _set_site_plan(local_site_id, "standard")
    for index in range(10):
        await _insert_raw_report(
            site_id=local_site_id,
            kind="sessions",
            payload={
                "referrer_bucket": "direct",
                "_reporting_timezone": "America/Chicago",
                "_session_hmac": f"local-weekday-{index}",
                "_visitor_day_hmac": f"local-weekday-visitor-{index}",
            },
            day=date(2026, 4, 10),
            server_received_at=datetime(2026, 4, 11, 1, index, tzinfo=timezone.utc),
        )

    local_params = {**base_params, "site_id": local_site_id}
    local_weekday_resp = client.get("/api/breakdown", params={**local_params, "day_type": "weekday"})
    assert local_weekday_resp.status_code == 200
    assert local_weekday_resp.json()["rows"] == [
        {
            "label": "8 PM",
            "value": 10.0,
            "metrics": {"uniques": 10.0, "sessions": 10.0, "pageviews": 0.0, "conversions": 0.0},
        }
    ]

    local_weekend_resp = client.get("/api/breakdown", params={**local_params, "day_type": "weekend"})
    assert local_weekend_resp.status_code == 200
    assert local_weekend_resp.json()["rows"] == []


@pytest.mark.asyncio
async def test_dashboard_auth_can_gate_metrics_endpoints(client):
    site_id = "site-dashboard-auth-gate"
    base_start = datetime(2026, 4, 11, 16, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=9.0,
        window_start=base_start,
    )

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "secret-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-test-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        status_resp = client.get("/api/auth/status")
        assert status_resp.status_code == 200
        assert status_resp.json()["enabled"] is True

        unauthorized_metrics = client.get("/api/metrics", params={"site_id": site_id})
        assert unauthorized_metrics.status_code == 401
        unauthorized_breakdown = client.get(
            "/api/breakdown",
            params={"site_id": site_id, "dimension": "pages"},
        )
        assert unauthorized_breakdown.status_code == 401
        unauthorized_jobs = client.get("/api/jobs/status")
        assert unauthorized_jobs.status_code == 401
        unauthorized_checkout = client.post(
            "/api/checkout/session",
            json={"site_id": site_id, "plan": "standard"},
        )
        assert unauthorized_checkout.status_code == 401
        unauthorized_billing = client.get("/api/billing/status", params={"site_id": site_id})
        assert unauthorized_billing.status_code == 401

        bad_login = client.post("/api/auth/login", json={"username": "owner", "password": "wrong"})
        assert bad_login.status_code == 401

        good_login = client.post("/api/auth/login", json={"username": "owner", "password": "secret-pass"})
        assert good_login.status_code == 200
        set_cookie_header = good_login.headers.get("set-cookie", "").lower()
        assert dashboard_auth_settings.DASHBOARD_AUTH_COOKIE_NAME in set_cookie_header
        assert "httponly" in set_cookie_header
        access_token = good_login.json()["access_token"]
        assert access_token

        me_cookie_resp = client.get("/api/auth/me")
        assert me_cookie_resp.status_code == 200
        assert me_cookie_resp.json()["username"] == "owner"

        me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me_resp.status_code == 200
        assert me_resp.json()["username"] == "owner"

        cookie_authorized_metrics = client.get(
            "/api/metrics",
            params={"site_id": site_id},
        )
        assert cookie_authorized_metrics.status_code == 200

        authorized_metrics = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert authorized_metrics.status_code == 200
        authorized_breakdown = client.get(
            "/api/breakdown",
            params={"site_id": site_id, "dimension": "pages"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert authorized_breakdown.status_code == 200
        authorized_jobs = client.get("/api/jobs/status", headers={"Authorization": f"Bearer {access_token}"})
        assert authorized_jobs.status_code == 200
        authorized_checkout = client.post(
            "/api/checkout/session",
            json={"site_id": site_id, "plan": "standard"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        # Access overrides do not establish billing ownership for unclaimed sites.
        assert authorized_checkout.status_code == 404
        authorized_billing = client.get(
            "/api/billing/status",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert authorized_billing.status_code == 200
        billing_body = authorized_billing.json()
        assert billing_body["site_id"] == site_id
        assert billing_body["plan"] == "free"
        assert billing_body["display_plan"] == "Solo"
        assert billing_body["included_sites"] == 1
        assert billing_body["aggregate_retention_days"] is None
        assert billing_body["can_import_historical_data"] is False
        assert billing_body["can_manage_anomaly_alerts"] is False
        assert billing_body["can_manage_site_access"] is False
        assert set(billing_body["forecast_metrics"]) == {"pageviews", "sessions", "uniques"}

        forbidden_metrics = client.get(
            "/api/metrics",
            params={"site_id": "site-not-owned"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert forbidden_metrics.status_code == 403

        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = '{"someone-else":["site-not-owned"]}'
        dashboard_auth_module._parse_site_access_map.cache_clear()
        unmapped_owner = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert unmapped_owner.status_code == 403

        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = f'{{"owner":["{site_id}"]}}'
        dashboard_auth_module._parse_site_access_map.cache_clear()
        mapped_owner = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert mapped_owner.status_code == 200

        logout = client.post("/api/auth/logout")
        assert logout.status_code == 200
        assert "max-age=0" in logout.headers.get("set-cookie", "").lower()
        logged_out_me = client.get("/api/auth/me")
        assert logged_out_me.status_code == 401
        bearer_after_logout = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert bearer_after_logout.status_code == 200
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_dashboard_auth_multi_user_site_isolation(client):
    site_alice = "site-alice-private"
    site_bob = "site-bob-private"
    base_start = datetime(2026, 4, 11, 17, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_alice, "free")
    await _set_site_plan(site_bob, "free")
    await _insert_dp_window(
        site_id=site_alice,
        plan="free",
        metric="pageviews",
        value=11.0,
        window_start=base_start,
    )
    await _insert_dp_window(
        site_id=site_bob,
        plan="free",
        metric="pageviews",
        value=7.0,
        window_start=base_start,
    )

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = '{"alice":"pw-alice","bob":"pw-bob"}'
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-multi-user-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = (
        f'{{"alice":["{site_alice}"],"bob":["{site_bob}"]}}'
    )
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        alice_login = client.post("/api/auth/login", json={"username": "alice", "password": "pw-alice"})
        assert alice_login.status_code == 200
        alice_token = alice_login.json()["access_token"]

        bob_login = client.post("/api/auth/login", json={"username": "bob", "password": "pw-bob"})
        assert bob_login.status_code == 200
        bob_token = bob_login.json()["access_token"]

        wrong_password = client.post("/api/auth/login", json={"username": "alice", "password": "wrong"})
        assert wrong_password.status_code == 401

        alice_own = client.get(
            "/api/metrics",
            params={"site_id": site_alice},
            headers={"Authorization": f"Bearer {alice_token}"},
        )
        assert alice_own.status_code == 200
        alice_other = client.get(
            "/api/metrics",
            params={"site_id": site_bob},
            headers={"Authorization": f"Bearer {alice_token}"},
        )
        assert alice_other.status_code == 403

        bob_own = client.get(
            "/api/metrics",
            params={"site_id": site_bob},
            headers={"Authorization": f"Bearer {bob_token}"},
        )
        assert bob_own.status_code == 200
        bob_other = client.get(
            "/api/metrics",
            params={"site_id": site_alice},
            headers={"Authorization": f"Bearer {bob_token}"},
        )
        assert bob_other.status_code == 403
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_standard_billing_status_reports_site_entitlements(client):
    owner = "standard-owner"
    site_ids = [f"standard-owned-{idx}" for idx in range(1, 5)]
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="standard-owner@example.com",
                password_hash=PasswordHasher().hash("standard-owner-pass"),
            )
        )
        for site_id in site_ids:
            session.add(
                DashboardSite(
                    site_id=site_id,
                    owner_username=owner,
                    site_name=site_id,
                    allowed_origin=f"https://{site_id}.example.com",
                )
            )
            session.add(SitePlan(site_id=site_id, plan="standard"))
        await session.commit()

    response = client.get("/api/billing/status", params={"site_id": site_ids[0]})
    assert response.status_code == 200
    body = response.json()
    assert body["display_plan"] == "Standard"
    assert body["included_sites"] == 3
    assert body["owned_site_count"] == 4
    assert body["additional_site_count"] == 1
    assert body["extra_site_price_usd"] == 5
    assert body["aggregate_retention_days"] is None
    assert body["can_import_historical_data"] is True
    assert body["can_manage_anomaly_alerts"] is True
    assert body["can_manage_site_access"] is True
    assert set(body["forecast_metrics"]) == {"pageviews", "sessions", "uniques", "conversions", "revenue"}


@pytest.mark.asyncio
async def test_dashboard_auth_site_access_map_missing_user_falls_back_to_db_owner(client):
    site_id = "site-db-owner-fallback"
    owner = "owner-fallback"
    base_start = datetime(2026, 4, 11, 18, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=6.0,
        window_start=base_start,
    )
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email=f"{owner}@example.com",
                password_hash=PasswordHasher().hash("pw-owner-fallback"),
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Owner Fallback Site",
                allowed_origin="https://owner-fallback.example.com",
            )
        )
        await session.commit()

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = f'{{"{owner}":"pw-owner-fallback"}}'
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-owner-fallback-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = '{"someone-else":["another-site"]}'
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": owner, "password": "pw-owner-fallback"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        resp = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_dashboard_auth_site_access_map_overrides_global_allowed_site_ids(client):
    site_id = "site-access-map-overrides-allowlist"
    base_start = datetime(2026, 4, 11, 18, 30, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=5.0,
        window_start=base_start,
    )

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = '{"validheather":"pw-heather"}'
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-map-precedence-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = "live-validanalytics-io"
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = (
        '{"validheather":["site-access-map-overrides-allowlist"]}'
    )
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "validheather", "password": "pw-heather"})
        assert login.status_code == 200
        token = login.json()["access_token"]

        resp = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_dashboard_auth_unclaimed_sites_require_explicit_opt_in(client):
    site_id = "site-unclaimed-access"
    base_start = datetime(2026, 4, 11, 17, 0, tzinfo=timezone.utc)
    await _set_site_plan(site_id, "free")
    await _insert_dp_window(
        site_id=site_id,
        plan="free",
        metric="pageviews",
        value=3.0,
        window_start=base_start,
    )

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = '{"alice":"pw-alice"}'
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-unclaimed-site-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = False
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "alice", "password": "pw-alice"})
        assert login.status_code == 200
        token = login.json()["access_token"]

        blocked = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert blocked.status_code == 403

        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = True
        allowed = client.get(
            "/api/metrics",
            params={"site_id": site_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert allowed.status_code == 200
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_site_settings_cannot_bypass_site_creation_limits(client):
    site_id = "site-settings-unclaimed"
    await _set_site_plan(site_id, "free")

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = '{"alice":"pw-alice"}'
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-site-settings-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES = True
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    try:
        login = client.post("/api/auth/login", json={"username": "alice", "password": "pw-alice"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        update = client.put(
            "/api/site-settings",
            params={"site_id": site_id},
            json={"timezone": "America/Chicago", "site_name": "Settings Test Site"},
            headers=headers,
        )
        assert update.status_code == 404, update.text
        async with async_session_factory() as session:
            row = await session.get(DashboardSite, site_id)
            assert row is None
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
            dashboard_auth_settings.DASHBOARD_ALLOW_UNCLAIMED_SITES,
        ) = original


@pytest.mark.asyncio
async def test_insights_identify_source_driver_for_metric_decline(client):
    site_id = "insight-driver-site"
    owner = "insight-owner"
    current_start = date(2026, 7, 8)
    current_end = date(2026, 7, 14)
    previous_start = date(2026, 7, 1)
    previous_end = date(2026, 7, 7)

    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="insight-owner@example.com",
                password_hash="hash",
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Insight Driver Site",
                allowed_origin="https://insights.example.com",
            )
        )
        session.add(SitePlan(site_id=site_id, plan="free"))
        for offset in range(7):
            current_day = current_start + timedelta(days=offset)
            previous_day = previous_start + timedelta(days=offset)
            for day, total_sessions, direct_sessions, organic_sessions in (
                (previous_day, 20.0, 17.0, 3.0),
                (current_day, 10.0, 5.0, 5.0),
            ):
                window_start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
                session.add(
                    DpWindow(
                        site_id=site_id,
                        plan="free",
                        window_start=window_start,
                        window_end=window_start + timedelta(days=1),
                        metric="sessions",
                        value=total_sessions,
                        variance=max(1.0, total_sessions),
                        ci80_low=total_sessions,
                        ci80_high=total_sessions,
                        ci95_low=total_sessions,
                        ci95_high=total_sessions,
                    )
                )
                session.add(
                    ReducerWatermark(
                        site_id=site_id,
                        plan="free",
                        day=day,
                        reducer_version=REDUCER_VERSION,
                        status="success",
                        raw_report_count=10,
                        dp_window_count=1,
                        breakdown_rollup_count=2,
                        reduced_at=window_start,
                    )
                )
                for label, value in (("Direct", direct_sessions), ("Organic Search", organic_sessions)):
                    session.add(
                        BreakdownRollup(
                            site_id=site_id,
                            plan="free",
                            day=day,
                            dimension="sources",
                            hostname="",
                            day_type="all",
                            label=label,
                            metric="sessions",
                            value=value,
                        )
                    )
        await session.commit()

    response = client.get(
        "/api/insights",
        params={
            "site_id": site_id,
            "metric": "sessions",
            "start": current_start.isoformat(),
            "end": current_end.isoformat(),
            "compare_start": previous_start.isoformat(),
            "compare_end": previous_end.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["metric"] == "sessions"
    assert body["insights"]
    first = body["insights"][0]
    assert first["type"] == "change_driver"
    assert first["label"] == "Channel"
    assert first["driver"] == "Direct"
    assert "Direct accounted for" in first["text"]


@pytest.mark.asyncio
async def test_insights_warn_when_metric_spike_is_aggregate_only(client):
    site_id = "insight-aggregate-only-site"
    owner = "insight-aggregate-owner"
    current_start = date(2026, 7, 8)
    current_end = date(2026, 7, 14)
    previous_start = date(2026, 7, 1)
    previous_end = date(2026, 7, 7)

    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="insight-aggregate-owner@example.com",
                password_hash="hash",
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Insight Aggregate Only Site",
                allowed_origin="https://aggregate-only.example.com",
            )
        )
        session.add(SitePlan(site_id=site_id, plan="standard"))
        for offset in range(7):
            current_day = current_start + timedelta(days=offset)
            previous_day = previous_start + timedelta(days=offset)
            for day, value in ((previous_day, 100.0), (current_day, 100.0)):
                window_start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
                session.add(
                    DpWindow(
                        site_id=site_id,
                        plan="standard",
                        window_start=window_start,
                        window_end=window_start + timedelta(days=1),
                        metric="uniques",
                        value=value,
                        variance=value,
                        ci80_low=value,
                        ci80_high=value,
                        ci95_low=value,
                        ci95_high=value,
                    )
                )
                session.add(
                    ReducerWatermark(
                        site_id=site_id,
                        plan="standard",
                        day=day,
                        reducer_version=REDUCER_VERSION,
                        status="success",
                        raw_report_count=10,
                        dp_window_count=1,
                        breakdown_rollup_count=1,
                        reduced_at=window_start,
                    )
                )
                session.add(
                    BreakdownRollup(
                        site_id=site_id,
                        plan="standard",
                        day=day,
                        dimension="sources",
                        hostname="",
                        day_type="all",
                        label="Direct",
                        metric="uniques",
                        value=value,
                    )
                )
            if offset == 6:
                spike_day = current_day
                window_start = datetime.combine(spike_day, datetime.min.time(), tzinfo=timezone.utc)
                session.add(
                    DpWindow(
                        site_id=site_id,
                        plan="standard",
                        window_start=window_start + timedelta(hours=1),
                        window_end=window_start + timedelta(days=1),
                        metric="uniques",
                        value=1000.0,
                        variance=1000.0,
                        ci80_low=1000.0,
                        ci80_high=1000.0,
                        ci95_low=1000.0,
                        ci95_high=1000.0,
                    )
                )
                session.add(
                    DashboardNote(
                        site_id=site_id,
                        day=spike_day,
                        body="Manual aggregate recovery from GA4 after the database capacity incident.",
                        metric=None,
                        created_by=owner,
                    )
                )
        await session.commit()

    response = client.get(
        "/api/insights",
        params={
            "site_id": site_id,
            "metric": "uniques",
            "start": current_start.isoformat(),
            "end": current_end.isoformat(),
            "compare_start": previous_start.isoformat(),
            "compare_end": previous_end.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    insights = response.json()["insights"]
    attribution = next((item for item in insights if item["type"] == "attribution_limited"), None)
    assert attribution is not None
    assert "aggregate KPI data without matching" in attribution["text"]
    note = next((item for item in insights if item["type"] == "annotation"), None)
    assert note is not None
    assert "Manual aggregate recovery" in note["text"]


@pytest.mark.asyncio
async def test_insights_do_not_emit_generic_filler_for_quiet_period(client):
    site_id = "insight-quiet-site"
    owner = "insight-quiet-owner"
    current_start = date(2026, 7, 8)
    current_end = date(2026, 7, 14)
    previous_start = date(2026, 7, 1)
    previous_end = date(2026, 7, 7)

    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="insight-quiet-owner@example.com",
                password_hash="hash",
            )
        )
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username=owner,
                site_name="Insight Quiet Site",
                allowed_origin="https://quiet.example.com",
            )
        )
        session.add(SitePlan(site_id=site_id, plan="free"))
        for offset in range(7):
            for day in (previous_start + timedelta(days=offset), current_start + timedelta(days=offset)):
                window_start = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
                session.add(
                    DpWindow(
                        site_id=site_id,
                        plan="free",
                        window_start=window_start,
                        window_end=window_start + timedelta(days=1),
                        metric="sessions",
                        value=100.0,
                        variance=100.0,
                        ci80_low=100.0,
                        ci80_high=100.0,
                        ci95_low=100.0,
                        ci95_high=100.0,
                    )
                )
                session.add(
                    ReducerWatermark(
                        site_id=site_id,
                        plan="free",
                        day=day,
                        reducer_version=REDUCER_VERSION,
                        status="success",
                        raw_report_count=10,
                        dp_window_count=1,
                        breakdown_rollup_count=1,
                        reduced_at=window_start,
                    )
                )
                session.add(
                    BreakdownRollup(
                        site_id=site_id,
                        plan="free",
                        day=day,
                        dimension="sources",
                        hostname="",
                        day_type="all",
                        label="Direct",
                        metric="sessions",
                        value=100.0,
                    )
                )
        await session.commit()

    response = client.get(
        "/api/insights",
        params={
            "site_id": site_id,
            "metric": "sessions",
            "start": current_start.isoformat(),
            "end": current_end.isoformat(),
            "compare_start": previous_start.isoformat(),
            "compare_end": previous_end.isoformat(),
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["insights"] == []


@pytest.mark.asyncio
async def test_public_signup_solo_returns_checkout_and_keeps_internal_free_plan(client, monkeypatch):
    from app.routers import public_signup as public_signup_router

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
    )
    original_stripe = (
        public_signup_router.settings.STRIPE_SECRET_KEY,
        public_signup_router.settings.STRIPE_SOLO_PRICE_ID,
        public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
        public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-public-signup-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    public_signup_router.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    public_signup_router.settings.STRIPE_SOLO_PRICE_ID = "price_mock_solo"
    public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL = "https://validanalytics.io/signup/complete"
    public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL = "https://validanalytics.io/signup"
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()

    captured_checkout: dict = {}

    class _FakeSession:
        url = "https://checkout.stripe.test/solo_session"

    def _fake_checkout_create(**kwargs):
        captured_checkout.update(kwargs)
        return _FakeSession()

    monkeypatch.setattr(public_signup_router.stripe.checkout.Session, "create", _fake_checkout_create)

    try:
        signup = client.post(
            "/api/public/signup",
            json={
                "username": "signup_solo_user",
                "email": "signup-solo@example.com",
                "password": "strong-pass-123",
                "site_name": "Signup Solo Site",
                "site_domain": "example-signup-solo.com",
                "plan": "solo",
            },
        )
        assert signup.status_code == 201
        body = signup.json()
        assert body["requires_checkout"] is True
        assert body["checkout_url"] == "https://checkout.stripe.test/solo_session"
        assert body["site_id"].startswith("live-example-signup-solo-com")
        assert body["site_key"].startswith("vsk_")
        assert body["access_token"]
        assert captured_checkout["line_items"] == [{"price": "price_mock_solo", "quantity": 1}]
        assert captured_checkout["metadata"]["plan"] == "free"
        assert captured_checkout["metadata"]["checkout_plan"] == "solo"
        assert captured_checkout["subscription_data"]["metadata"]["plan"] == "free"
        assert captured_checkout["subscription_data"]["metadata"]["checkout_plan"] == "solo"

        async with async_session_factory() as session:
            user = await session.get(DashboardUser, "signup_solo_user")
            assert user is not None
            assert user.password_hash != "strong-pass-123"
            site = await session.get(DashboardSite, body["site_id"])
            assert site is not None
            assert site.owner_username == "signup_solo_user"
            plan = await session.get(SitePlan, body["site_id"])
            assert plan is not None
            assert plan.plan == "free"

        login = client.post("/api/auth/login", json={"username": "signup_solo_user", "password": "strong-pass-123"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        assert token

        sites = client.get("/api/sites", headers={"Authorization": f"Bearer {token}"})
        assert sites.status_code == 200
        assert sites.json()["sites"] == [
            {
                "site_id": body["site_id"],
                "site_name": "Signup Solo Site",
                "allowed_origin": "https://example-signup-solo.com",
                "plan": "free",
            }
        ]

        own_metrics = client.get("/api/metrics", params={"site_id": body["site_id"]}, headers={"Authorization": f"Bearer {token}"})
        assert own_metrics.status_code == 200
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        ) = original
        (
            public_signup_router.settings.STRIPE_SECRET_KEY,
            public_signup_router.settings.STRIPE_SOLO_PRICE_ID,
            public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
            public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
        ) = original_stripe


@pytest.mark.asyncio
async def test_public_signup_standard_returns_checkout_url(client, monkeypatch):
    from app.routers import public_signup as public_signup_router

    original_auth = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
    )
    original_stripe = (
        public_signup_router.settings.STRIPE_SECRET_KEY,
        public_signup_router.settings.STRIPE_STANDARD_PRICE_ID,
        public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
        public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-public-signup-standard-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    public_signup_router.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    public_signup_router.settings.STRIPE_STANDARD_PRICE_ID = "price_mock_standard"
    public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL = "https://validanalytics.io/signup/complete"
    public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL = "https://validanalytics.io/signup"
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()

    class _FakeSession:
        url = "https://checkout.stripe.test/session_123"

    captured_checkout: dict = {}

    def _fake_checkout_create(**kwargs):
        captured_checkout.update(kwargs)
        return _FakeSession()

    monkeypatch.setattr(public_signup_router.stripe.checkout.Session, "create", _fake_checkout_create)

    try:
        signup = client.post(
            "/api/public/signup",
            json={
                "username": "signup_standard_user",
                "email": "signup-standard@example.com",
                "password": "strong-pass-456",
                "site_name": "Signup Standard Site",
                "site_domain": "example-signup-standard.com",
                "plan": "standard",
            },
        )
        assert signup.status_code == 201
        body = signup.json()
        assert body["requires_checkout"] is True
        assert body["checkout_url"] == "https://checkout.stripe.test/session_123"
        assert body["site_key"].startswith("vsk_")
        assert captured_checkout["line_items"] == [{"price": "price_mock_standard", "quantity": 1}]
        assert captured_checkout["metadata"]["plan"] == "standard"
        assert captured_checkout["metadata"]["checkout_plan"] == "standard"
        assert captured_checkout["subscription_data"]["metadata"]["plan"] == "standard"
        assert captured_checkout["subscription_data"]["metadata"]["checkout_plan"] == "standard"

        async with async_session_factory() as session:
            plan = await session.get(SitePlan, body["site_id"])
            assert plan is not None
            # Standard activates after Stripe webhook completes.
            assert plan.plan == "free"
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        ) = original_auth
        (
            public_signup_router.settings.STRIPE_SECRET_KEY,
            public_signup_router.settings.STRIPE_STANDARD_PRICE_ID,
            public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
            public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
        ) = original_stripe


@pytest.mark.asyncio
async def test_public_signup_early_adopter_standard_uses_early_price_and_standard_entitlement(client, monkeypatch):
    from app.routers import public_signup as public_signup_router

    original_auth = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
    )
    original_stripe = (
        public_signup_router.settings.STRIPE_SECRET_KEY,
        public_signup_router.settings.STRIPE_EARLY_ADOPTER_STANDARD_PRICE_ID,
        public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
        public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "admin"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = None
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "dashboard-auth-public-signup-early-secret"
    dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS = 3600
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = None
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    public_signup_router.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    public_signup_router.settings.STRIPE_EARLY_ADOPTER_STANDARD_PRICE_ID = "price_mock_early"
    public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL = "https://validanalytics.io/signup/complete"
    public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL = "https://validanalytics.io/signup"
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()

    captured_checkout: dict = {}

    class _FakeSession:
        url = "https://checkout.stripe.test/early_session"

    def _fake_checkout_create(**kwargs):
        captured_checkout.update(kwargs)
        return _FakeSession()

    monkeypatch.setattr(public_signup_router.stripe.checkout.Session, "create", _fake_checkout_create)

    try:
        signup = client.post(
            "/api/public/signup",
            json={
                "username": "signup_early_user",
                "email": "signup-early@example.com",
                "password": "strong-pass-789",
                "site_name": "Signup Early Site",
                "site_domain": "example-signup-early.com",
                "plan": "early_adopter_standard",
            },
        )
        assert signup.status_code == 201
        body = signup.json()
        assert body["requires_checkout"] is True
        assert body["checkout_url"] == "https://checkout.stripe.test/early_session"
        assert captured_checkout["line_items"] == [{"price": "price_mock_early", "quantity": 1}]
        assert captured_checkout["metadata"]["plan"] == "standard"
        assert captured_checkout["metadata"]["checkout_plan"] == "early_adopter_standard"
        assert captured_checkout["subscription_data"]["metadata"]["plan"] == "standard"
        assert captured_checkout["subscription_data"]["metadata"]["checkout_plan"] == "early_adopter_standard"

        async with async_session_factory() as session:
            plan = await session.get(SitePlan, body["site_id"])
            assert plan is not None
            # The paid entitlement flips to Standard after Stripe confirms checkout.
            assert plan.plan == "free"
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_AUTH_TTL_SECONDS,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        ) = original_auth
        (
            public_signup_router.settings.STRIPE_SECRET_KEY,
            public_signup_router.settings.STRIPE_EARLY_ADOPTER_STANDARD_PRICE_ID,
            public_signup_router.settings.STRIPE_SIGNUP_SUCCESS_URL,
            public_signup_router.settings.STRIPE_SIGNUP_CANCEL_URL,
        ) = original_stripe


def test_collect_token_dependency_rejects_admin_token_fallback():
    from fastapi import HTTPException

    from app.access_control import require_collect_endpoint_token

    # The admin token must no longer be accepted as a fallback on the collect endpoint.
    with pytest.raises(HTTPException) as exc:
        require_collect_endpoint_token(x_collect_token=os.environ["ADMIN_API_TOKEN"])
    assert exc.value.status_code == 401

    # The dedicated collect token still works.
    require_collect_endpoint_token(x_collect_token=os.environ["COLLECT_ENDPOINT_TOKEN"])


def test_alert_webhook_requires_token(client):
    payload = {"source": "reducer", "severity": "warning", "message": "stale reducer", "metadata": {}}

    missing = client.post("/api/alert/webhook", json=payload)
    assert missing.status_code == 401

    wrong = client.post("/api/alert/webhook", json=payload, headers={"X-Alert-Token": "not-the-token"})
    assert wrong.status_code == 401


def test_alert_webhook_accepts_valid_token(client, monkeypatch):
    import app.routers.alert_webhook as alert_webhook_module

    delivered: list = []

    async def _fake_deliver(payload):
        delivered.append(payload)

    monkeypatch.setattr(alert_webhook_module, "deliver_ops_alert_payload", _fake_deliver)

    payload = {"source": "reducer", "severity": "critical", "message": "no events", "metadata": {"site_id": "x"}}
    resp = client.post(
        "/api/alert/webhook",
        json=payload,
        headers={"X-Alert-Token": os.environ["ALERT_WEBHOOK_TOKEN"]},
    )
    assert resp.status_code == 202
    assert len(delivered) == 1


def test_login_is_rate_limited(client):
    import app.routers.auth as auth_router

    original = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.LOGIN_RATE_LIMIT_PER_MINUTE,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "rl-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "rl-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "login-rate-limit-secret"
    dashboard_auth_settings.LOGIN_RATE_LIMIT_PER_MINUTE = 3
    dashboard_auth_module._parse_auth_users.cache_clear()
    auth_router.login_rate_limiter.clear()
    try:
        statuses = [
            client.post("/api/auth/login", json={"username": "rl-owner", "password": "wrong"}).status_code
            for _ in range(4)
        ]
        # First 3 attempts are processed (and rejected for bad credentials),
        # the 4th trips the per-IP limiter.
        assert statuses[:3] == [401, 401, 401]
        assert statuses[3] == 429
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        auth_router.login_rate_limiter.clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.LOGIN_RATE_LIMIT_PER_MINUTE,
        ) = original


@pytest.mark.asyncio
async def test_checkout_rejects_disallowed_redirect_url(client, monkeypatch):
    import app.routers.stripe_billing as stripe_billing

    site_id = "site-redirect-allowlist"
    await _set_site_plan(site_id, "free")
    async with async_session_factory() as session:
        session.add(DashboardSite(site_id=site_id, owner_username="redir-owner", site_name="Redirect test",
                                  allowed_origin="https://example.com", timezone="UTC"))
        await session.commit()

    original_auth = (
        dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
        dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
        dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
        dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
        dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
        dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
        dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
    )
    original_stripe = (
        stripe_billing.settings.STRIPE_SECRET_KEY,
        stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
        stripe_billing.settings.STRIPE_STANDARD_PRICE_ID,
    )
    dashboard_auth_settings.DASHBOARD_AUTH_ENABLED = True
    dashboard_auth_settings.DASHBOARD_AUTH_USERNAME = "redir-owner"
    dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD = "redir-pass"
    dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON = None
    dashboard_auth_settings.DASHBOARD_AUTH_SECRET = "redirect-allowlist-secret"
    dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS = site_id
    dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON = None
    stripe_billing.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    stripe_billing.settings.STRIPE_WEBHOOK_SECRET = "whsec_mock"
    stripe_billing.settings.STRIPE_STANDARD_PRICE_ID = "price_mock_standard"
    dashboard_auth_module._parse_auth_users.cache_clear()
    dashboard_auth_module._parse_site_access_map.cache_clear()
    stripe_billing._allowed_redirect_origins.cache_clear()

    created: dict = {}

    def _fake_checkout_create(**kwargs):
        created.update(kwargs)
        return SimpleNamespace(url="https://stripe.test/session", id="cs_test_123")

    monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "create", _fake_checkout_create)
    try:
        login = client.post("/api/auth/login", json={"username": "redir-owner", "password": "redir-pass"})
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        bad = client.post(
            "/api/checkout/session",
            json={"site_id": site_id, "plan": "standard", "success_url": "https://evil.example.com/win"},
            headers=headers,
        )
        assert bad.status_code == 400

        good = client.post(
            "/api/checkout/session",
            json={
                "site_id": site_id,
                "plan": "standard",
                "success_url": "https://app.validanalytics.io/billing/success",
            },
            headers=headers,
        )
        assert good.status_code == 200
        assert created["success_url"].startswith("https://app.validanalytics.io/billing/success")
    finally:
        dashboard_auth_module._parse_auth_users.cache_clear()
        dashboard_auth_module._parse_site_access_map.cache_clear()
        stripe_billing._allowed_redirect_origins.cache_clear()
        (
            dashboard_auth_settings.DASHBOARD_AUTH_ENABLED,
            dashboard_auth_settings.DASHBOARD_AUTH_USERNAME,
            dashboard_auth_settings.DASHBOARD_AUTH_PASSWORD,
            dashboard_auth_settings.DASHBOARD_AUTH_USERS_JSON,
            dashboard_auth_settings.DASHBOARD_AUTH_SECRET,
            dashboard_auth_settings.DASHBOARD_ALLOWED_SITE_IDS,
            dashboard_auth_settings.DASHBOARD_SITE_ACCESS_JSON,
        ) = original_auth
        (
            stripe_billing.settings.STRIPE_SECRET_KEY,
            stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
            stripe_billing.settings.STRIPE_STANDARD_PRICE_ID,
        ) = original_stripe


@pytest.mark.asyncio
async def test_billing_portal_session_returns_stripe_url(client, monkeypatch):
    import app.routers.stripe_billing as stripe_billing

    site_id = "site-billing-portal"
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username="portal-owner",
                email="portal-owner@example.com",
                password_hash=PasswordHasher().hash("portal-pass"),
            )
        )
        await session.flush()
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username="portal-owner",
                site_name="Portal Site",
                allowed_origin="https://portal.example.com",
            )
        )
        session.add(
            SitePlan(
                site_id=site_id,
                plan="free",
                stripe_customer_id="cus_portal",
                stripe_subscription_id="sub_portal",
                stripe_subscription_status="active",
            )
        )
        await session.commit()

    original = (
        stripe_billing.settings.STRIPE_SECRET_KEY,
        stripe_billing.settings.STRIPE_CUSTOMER_PORTAL_RETURN_URL,
    )
    stripe_billing.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    stripe_billing.settings.STRIPE_CUSTOMER_PORTAL_RETURN_URL = "https://app.validanalytics.io/settings?panel=billing"
    stripe_billing._allowed_redirect_origins.cache_clear()

    created: dict = {}

    def _fake_portal_create(**kwargs):
        created.update(kwargs)
        return SimpleNamespace(url="https://billing.stripe.test/session", id="bps_test_123")

    monkeypatch.setattr(stripe_billing.stripe.billing_portal.Session, "create", _fake_portal_create)
    try:
        response = client.post(
            "/api/billing/portal",
            json={
                "site_id": site_id,
                "return_url": f"https://app.validanalytics.io/site/{site_id}/settings?panel=billing",
            },
        )
        assert response.status_code == 200
        assert response.json()["portal_url"] == "https://billing.stripe.test/session"
        assert created["customer"] == "cus_portal"
        assert created["return_url"].endswith("/settings?panel=billing")
    finally:
        stripe_billing._allowed_redirect_origins.cache_clear()
        (
            stripe_billing.settings.STRIPE_SECRET_KEY,
            stripe_billing.settings.STRIPE_CUSTOMER_PORTAL_RETURN_URL,
        ) = original


@pytest.mark.asyncio
async def test_stripe_webhook_event_idempotency_prevents_replay(client, monkeypatch):
    import app.routers.stripe_billing as stripe_billing

    original = (
        stripe_billing.settings.STRIPE_SECRET_KEY,
        stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
    )
    stripe_billing.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    stripe_billing.settings.STRIPE_WEBHOOK_SECRET = "whsec_mock"
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_current_standard")
    async with async_session_factory() as session:
        session.add(SitePlan(site_id="site-stripe-idempotent", plan="free"))
        await session.commit()

    async def retrieve(_):
        return {"id": "sub_idempotent", "customer": "cus_idempotent", "status": "active",
                "items": {"data": [{"price": {"id": "price_current_standard"}}]}}

    monkeypatch.setattr(stripe_billing, "_retrieve_current_subscription", retrieve)

    async def _no_extra_site_sync(session, record):
        return None

    event = {
        "id": "evt_duplicate_checkout",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "metadata": {"site_id": "site-stripe-idempotent", "plan": "standard"},
                "client_reference_id": "site-stripe-idempotent",
                "customer": "cus_idempotent",
                "subscription": "sub_idempotent",
                "payment_status": "no_payment_required",
            }
        },
    }

    monkeypatch.setattr(stripe_billing, "_sync_extra_site_subscription_item", _no_extra_site_sync)
    monkeypatch.setattr(stripe_billing.stripe.Webhook, "construct_event", lambda **_: event)
    try:
        first = client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}")
        second = client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}")
        assert first.status_code == 200
        assert first.json()["status"] == "ok"
        assert second.status_code == 200
        assert second.json()["status"] == "duplicate"

        async with async_session_factory() as session:
            plan = await session.get(SitePlan, "site-stripe-idempotent")
            assert plan is not None
            assert plan.plan == "standard"
            assert plan.stripe_customer_id == "cus_idempotent"
            assert plan.stripe_subscription_id == "sub_idempotent"
            assert plan.stripe_subscription_status == "active"
            stripe_event = await session.get(StripeEvent, "evt_duplicate_checkout")
            assert stripe_event is not None
            assert stripe_event.event_type == "checkout.session.completed"
    finally:
        (
            stripe_billing.settings.STRIPE_SECRET_KEY,
            stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
        ) = original


@pytest.mark.asyncio
async def test_payment_failed_grace_then_effective_plan_downgrades(client, monkeypatch):
    import app.routers.stripe_billing as stripe_billing

    site_id = "site-payment-failed"
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username="payment-owner",
                email="payment-owner@example.com",
                password_hash=PasswordHasher().hash("payment-pass"),
            )
        )
        await session.flush()
        session.add(
            DashboardSite(
                site_id=site_id,
                owner_username="payment-owner",
                site_name="Payment Site",
                allowed_origin="https://payment.example.com",
            )
        )
        session.add(
            SitePlan(
                site_id=site_id,
                plan="standard",
                stripe_customer_id="cus_payment",
                stripe_subscription_id="sub_payment",
                stripe_subscription_status="active",
            )
        )
        await session.commit()

    original = (
        stripe_billing.settings.STRIPE_SECRET_KEY,
        stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
        stripe_billing.settings.STRIPE_PAYMENT_FAILURE_GRACE_DAYS,
    )
    stripe_billing.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    stripe_billing.settings.STRIPE_WEBHOOK_SECRET = "whsec_mock"
    stripe_billing.settings.STRIPE_PAYMENT_FAILURE_GRACE_DAYS = 7
    monkeypatch.setattr(stripe_billing.settings, "STRIPE_STANDARD_PRICE_ID", "price_current_standard")

    async def retrieve(_):
        return {"id": "sub_payment", "customer": "cus_payment", "status": "past_due",
                "items": {"data": [{"price": {"id": "price_current_standard"}}]}}

    monkeypatch.setattr(stripe_billing, "_retrieve_current_subscription", retrieve)
    event = {
        "id": "evt_payment_failed",
        "type": "invoice.payment_failed",
        "data": {"object": {"id": "in_failed", "customer": "cus_payment", "subscription": "sub_payment"}},
    }
    monkeypatch.setattr(stripe_billing.stripe.Webhook, "construct_event", lambda **_: event)
    try:
        response = client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}")
        assert response.status_code == 200

        grace_response = client.get("/api/billing/status", params={"site_id": site_id})
        assert grace_response.status_code == 200
        grace_body = grace_response.json()
        assert grace_body["plan"] == "standard"
        assert grace_body["payment_status"] == "grace"
        assert grace_body["billing_grace_ends_at"]

        async with async_session_factory() as session:
            record = await session.get(SitePlan, site_id)
            assert record is not None
            record.billing_grace_ends_at = datetime.now(timezone.utc) - timedelta(days=1)
            await session.commit()

        downgraded_response = client.get("/api/billing/status", params={"site_id": site_id})
        assert downgraded_response.status_code == 200
        downgraded_body = downgraded_response.json()
        assert downgraded_body["plan"] == "free"
        assert downgraded_body["display_plan"] == "Solo"
        assert downgraded_body["payment_status"] == "downgraded"
        assert downgraded_body["can_import_historical_data"] is False
        assert downgraded_body["collection_active"] is False
        event["id"] = "evt_payment_retry_after_grace"
        assert client.post("/api/stripe/webhook", headers={"Stripe-Signature": "sig"}, content=b"{}").status_code == 200
        retry_body = client.get("/api/billing/status", params={"site_id": site_id}).json()
        assert retry_body["collection_active"] is False
        assert retry_body["billing_grace_ends_at"] == downgraded_body["billing_grace_ends_at"]
    finally:
        (
            stripe_billing.settings.STRIPE_SECRET_KEY,
            stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
            stripe_billing.settings.STRIPE_PAYMENT_FAILURE_GRACE_DAYS,
        ) = original


@pytest.mark.asyncio
async def test_standard_checkout_includes_additional_site_line_item(client, monkeypatch):
    import app.routers.stripe_billing as stripe_billing

    owner = "additional-site-owner"
    site_ids = [f"additional-site-{idx}" for idx in range(1, 5)]
    async with async_session_factory() as session:
        session.add(
            DashboardUser(
                username=owner,
                email="additional-site-owner@example.com",
                password_hash=PasswordHasher().hash("additional-pass"),
            )
        )
        await session.flush()
        for site_id in site_ids:
            session.add(
                DashboardSite(
                    site_id=site_id,
                    owner_username=owner,
                    site_name=site_id,
                    allowed_origin=f"https://{site_id}.example.com",
                )
            )
            session.add(SitePlan(site_id=site_id, plan="free"))
        await session.commit()

    original = (
        stripe_billing.settings.STRIPE_SECRET_KEY,
        stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
        stripe_billing.settings.STRIPE_STANDARD_PRICE_ID,
        stripe_billing.settings.STRIPE_ADDITIONAL_SITE_PRICE_ID,
    )
    stripe_billing.settings.STRIPE_SECRET_KEY = "sk_test_mock"
    stripe_billing.settings.STRIPE_WEBHOOK_SECRET = "whsec_mock"
    stripe_billing.settings.STRIPE_STANDARD_PRICE_ID = "price_mock_standard"
    stripe_billing.settings.STRIPE_ADDITIONAL_SITE_PRICE_ID = "price_mock_additional_site"

    created: dict = {}

    def _fake_checkout_create(**kwargs):
        created.update(kwargs)
        return SimpleNamespace(url="https://checkout.stripe.test/standard_extra", id="cs_extra_sites")

    monkeypatch.setattr(stripe_billing.stripe.checkout.Session, "create", _fake_checkout_create)
    try:
        response = client.post("/api/checkout/session", json={"site_id": site_ids[0], "plan": "standard"})
        assert response.status_code == 200
        assert created["line_items"] == [
            {"price": "price_mock_standard", "quantity": 1},
            {"price": "price_mock_additional_site", "quantity": 1},
        ]
    finally:
        (
            stripe_billing.settings.STRIPE_SECRET_KEY,
            stripe_billing.settings.STRIPE_WEBHOOK_SECRET,
            stripe_billing.settings.STRIPE_STANDARD_PRICE_ID,
            stripe_billing.settings.STRIPE_ADDITIONAL_SITE_PRICE_ID,
        ) = original

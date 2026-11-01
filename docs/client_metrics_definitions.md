# Metrics Definitions

This document defines how API/dashboard metrics are calculated for all plan tiers.

## Plan resolution

- Serving plan is resolved from `site_plan.site_id`.
- If no `site_plan` row exists, serving defaults to `free`, which is the current internal representation for customer-facing Solo.
- `/api/metrics`, `/api/aggregate`, and `/api/forecast` use the resolved plan.
- `/api/aggregate` accepts optional `start` and `end` ISO dates. If omitted, it defaults to a recent bounded window; requests over 730 days are rejected to avoid expensive unbounded reads.

## Metric formulas

- `pageviews`: sum of reduced `pageviews` windows.
- `sessions`:
  - Solo/internal `free`: rolling visits split after `SESSION_WINDOW_MINUTES` of inactivity, using the same daily server-derived identity as Standard, without aggregate DP noise.
  - Standard: rolling visits split after `SESSION_WINDOW_MINUTES` of inactivity. Events are joined during short-lived processing with a daily server-derived `standard-id-v3` HMAC, rolled into daily aggregate buckets, then central-DP Laplace noise is added at aggregate publish time.
  - Pro: reduced LDP estimate from `sessions` randomized-response reports.
- `uniques` / dashboard `Visitors`: reduced estimate from daily presence events. Solo and Standard use a daily `standard-id-v3` HMAC for dedupe. The HMAC input includes site/reporting-day, request IP prefix, full User-Agent, and a browser/edge timezone hint when available. Raw IP and raw User-Agent are used transiently and are not persisted. Multi-day visitor totals sum daily visitors, not deduplicated people over the entire range.
- `conversions`: sum of reduced `conversions` events.
- `conversion_rate`: sessions containing at least one accepted `conversions` event divided by observed sessions in the same reporting windows. The API returns a fraction (0.10 = 10%), not conversions per session. See the coverage rules below.
- `revenue`: sum of reduced `revenue` events.

Dashboard-derived engagement metrics:

- `avg_pages_per_visit`: `pageviews / sessions`
- `bounce_rate`: `bounced_sessions / sessions`. A bounce has exactly one pageview and no conversion or revenue interaction within that visit. A form submission on a single page is not a bounce. Bookkeeping presence/session signals do not count as engagement.
- `visit_duration`: `visit_duration_seconds / sessions`. Duration is the time from the first to the last measured pageview/conversion/revenue interaction in each visit, split after 30 minutes of inactivity by default. There is no inferred time after the final interaction and no heartbeat-based active-time measurement. A single-interaction visit contributes zero seconds. Older raw rows without event timestamps fall back to server receipt timestamps. Site KPI and segment rollups share this calculation.

These engagement corrections apply to newly reduced days and rebuildable retained raw days. Purged history keeps its previously published values; it cannot be recomputed exactly.

## Session conversion rate

For Solo and Standard, every existing conversion type qualifies, including explicit custom conversions, form submissions, telephone clicks, and outbound clicks. No new key-event configuration is required. Pageviews and standalone revenue events do not qualify; a purchase qualifies when its conversion event is sent. This does not change what is captured or verify that an automatically captured form submission became a successful lead.

- A visit with three form submissions and one telephone click contributes four conversion events but **one converted session**. Overall converted sessions are deduplicated across conversion types, not summed from type-level counts.
- Session boundaries use the existing daily identity and `SESSION_WINDOW_MINUTES` inactivity timeout (30 minutes by default). The client event timestamp is used where available, with server receipt time as the legacy fallback. Returning after the inactivity timeout is another session.
- The reducer persists two matched daily counts in `dp_windows`: `observed_sessions` and `converted_sessions`. They contain no visitor/session identifiers and survive raw purge. Both are observed counts without DP noise; the rate does not divide by Standard's separately noised displayed sessions. Existing conversion-event totals and their publication behavior are unchanged.
- The period rate is `sum(converted_sessions) / sum(observed_sessions)`, not an average of daily percentages. A fully measured period with sessions but no conversions has a rate of zero. A period with no sessions has no rate.
- Missing session identities, aggregate-only imports, and old windows without both counters make the period's rate unavailable. `/api/metrics` omits `conversion_rate` rather than treating missing evidence as zero or silently reporting only the covered days. Existing counts remain available. Purged event totals alone cannot reconstruct converted sessions.
- `/api/metrics` supports `metrics=conversion_rate` on its own. Date-only `start`/`end` bounds include both named reporting dates; explicit datetime bounds select fully contained windows. The internal counter names are not added to its metric list.
- Insights use the same counts and require complete conversion-rate coverage in both periods before describing a change in session conversion rate. Their significance/volume checks remain separate from reporting an observed rate.

Rollout: deploy the API and worker together. No Alembic migration or SDK change is required. New reductions write the counters; an explicit reducer rerun can populate retained, complete raw days. Do not rebuild already-purged days, infer converted sessions from imported event totals, or remove purge safeguards to backfill. The LDP/Pro path and visitor-based conversion rates are unchanged and do not gain this metric.

## GA4 comparison reference

This section is for support, QA, and migration review. It should not be surfaced as a warning in the dashboard UI.

Google Analytics 4 and Valid use similar top-level concepts, but the collection and identity models are different:

| Valid metric | Closest GA4 metric | Comparison notes |
|---|---|---|
| `pageviews` | Views | Closest match. GA4 Views counts repeated page or screen views. Valid counts accepted pageview events after Valid script execution, bot filtering, and origin checks. Pro/LDP may still apply utility thresholds before publishing. |
| `sessions` | Sessions | Similar concept, different identity. GA4 sessions use GA identifiers and default to a 30-minute inactivity timeout. Valid uses a daily rotating, server-derived `standard-id-v3` HMAC and the same rolling inactivity concept, then publishes daily aggregate windows. |
| Visitors (`uniques`) | Total users or Users/Active users | Directionally comparable, not equivalent. GA4 Total users counts unique user IDs that triggered events, while GA4 Reports often show Active users as Users. Valid does not use cookies or persistent browser identifiers; Standard visitors use a daily server-derived HMAC and may still differ from GA4 because Valid does not set a persistent client ID. |
| `conversions` | Key events / configured conversion events | Comparable only when both products are configured to fire on the same actions. GA4 key events depend on GA4 event configuration; Valid conversions depend on explicit or auto-conversion capture in the Valid SDK. |
| `conversion_rate` | Session key event rate | Same session-based formula when the qualifying actions match. Valid counts a session once even if several conversion events fire. Identity/session definitions still differ; this is not GA4's user key event rate. |
| `revenue` | Purchase revenue / event value | Comparable only when both products receive the same commerce or value events. GA4 purchase revenue is tied to purchase/refund semantics; Valid revenue is the sum of accepted `revenue` events. |

Expected investigation checklist for large aggregate gaps:

1. Confirm date boundaries and timezone match.
2. Compare the same hostname/subdomain scope.
3. Confirm Valid script and GA4 tag are present on the same templates.
4. Check whether consent, ad blockers, tag managers, or CSP rules affect one script but not the other.
5. Confirm conversion/revenue events are configured on the same user actions.
6. Check bot filtering and data-center traffic differences.
7. For Standard, account for aggregate noise, daily publishing, and metric definition differences.

Primary GA4 reference: [Google Analytics dimensions and metrics](https://support.google.com/analytics/answer/9143382).

## Dimension breakdowns

- Endpoint: `GET /api/breakdown`
- Serving path: reduced `breakdown_rollups` when available; raw fallback only for unreduced windows.
- Dimensions: `pages`, `channels`, `sources`, `source_medium`, `campaign`, `content`, `term`, `devices`, `countries`, `conversions`, `hour_of_day`, `day_of_week`, `hostnames`
- Query params:
  - `site_id` (required)
  - `dimension` (required)
  - `start`, `end` (optional ISO dates; if omitted, defaults to last 30 days)
  - `limit` (optional, default `10`)
  - `hostname` (optional exact host filter, for subdomain/site-section views)
  - `day_type` (optional for `hour_of_day`/`day_of_week`; `all`, `weekday`, or `weekend`)

Breakdown definitions:

- `pages`: from pageview `payload.url`, normalized to a path. Attribution and ad click parameters are stripped before page URLs are stored or published, including `utm_*`, `source`, `ref`, `medium`, `gclid`, `msclkid`, and `fbclid`.
- `channels`: from backend attribution classification. Paid channels require explicit paid evidence; plain social/search referrals stay organic.
- `sources`: from captured `utm_source`/`source`/`ref` when present, otherwise from referrer host/bucket.
- `source_medium`: from captured `utm_source` + `utm_medium` when present, otherwise from source plus inferred medium. Examples: `Google/cpc`, `Google/Organic`, `Facebook/Organic Social`, `Direct/None`.
- `campaign`, `content`, `term`: from `utm_campaign`, `utm_content`, and `utm_term`. Rows without the corresponding UTM value are omitted instead of shown as `Unknown`.
  - Common normalization examples: `google.com -> Google`, `duckduckgo.com -> DuckDuckGo`, `reddit.com -> Reddit`, `x.com`/`t.co -> X`, `linkedin.com -> LinkedIn`, `chatgpt.com -> ChatGPT`, `perplexity.ai -> Perplexity`
  - Fallback bucket mapping: `direct -> Direct`, `external/referral -> Referral`, `organic -> Organic`, `social -> Social`, `email -> Email`, `paid -> Paid`, `ai -> AI Assistants`
  - Paid Search requires paid UTM medium on a search source, Google/Bing paid click IDs (`gclid`, `gbraid`, `wbraid`, `msclkid`), or known ad-source labels such as `googleads`/`bingads`.
  - `fbclid` is stripped from page URLs but does not by itself classify traffic as Paid Social because Facebook also appends it to ordinary organic shares.
  - Reddit web referrals and the Android app referrer `android-app://com.reddit.frontpage` normalize to Reddit / Organic Social unless explicit paid attribution is present.
- `devices`: from coarse server-derived User-Agent bucket (`mobile`, `desktop`, `tablet`).
- `countries`: from coarse reverse-proxy country headers (for example `CF-IPCountry`) and, when headers are unavailable, optional server-side GeoIP country lookup from request IP. Fallback `Unknown`.
- `hostnames`: from normalized request hostname (`_hostname`) for subdomain-aware reporting.
- `hour_of_day`: from event time in the server-stamped reporting timezone, aggregated across the selected range. The visitor's browser timezone does not set the reporting clock.
- `day_of_week`: from the same event timestamp and reporting timezone, including weekday/weekend selection.

Current caveats:

- Existing historical data may show `Unknown` for device/country until new traffic is ingested.
- Historical import rows are excluded from breakdown dimensions.
- Breakdown rollups are aggregate reporting tables, not raw event storage. They preserve low-dimensional counts by day for customer-facing reporting.
- Time-parting (`hour_of_day`, `day_of_week`) has a minimum range guard:
  - minimum selected range: 7 days
  - `day_type=weekday` and `day_type=weekend` filter rows before aggregation.
- Low-dimensional breakdown rows are not hidden behind k-threshold suppression gates.
- Pro plan currently returns empty dimension rows (aggregate totals only). v2 target: local-DP sparse histograms with top-N + "Insufficient data for privacy" gating.

## Segment filters

- Endpoint: `GET /api/aggregate/segments`
- Serving path: reduced `segment_rollups` when available; raw fallback only for unreduced windows.
- Purpose: exact KPI/trend values for supported dashboard filters, replacing the previous dashboard-only share multiplier.
- Supported dimensions: `hostname`, `channel`, `source`, `source_medium`, `campaign`, `content`, `term`, `country`, `device`, `page`, `conversion_type` (`goal` is accepted as a dashboard alias for `conversion_type`).
- Supported combinations are intentionally finite and low-dimensional. Common product cases such as `channel + country`, `source_medium + country + device`, `source_medium + campaign + country`, and `channel + country + device + conversion_type` are stored durably; hostname can combine with the same supported filter grains. Arbitrary ad hoc combinations should wait for a warehouse/ClickHouse decision.
- Segment rollups dedupe `sessions` and dashboard `Visitors` during reduction using the same short-lived HMAC markers used for KPI windows, then persist only aggregate values.
- Segment forecasts are not generated ad hoc. When a segment filter is active, the dashboard hides site-level forecasts instead of scaling them.

Quality notes:

- Pro/LDP metrics publish only after minimum volume and SNR checks in reducers/routes.
- Solo and Standard retain aggregate history while subscribed; neither has a 12-month read cutoff. Queries still have bounded date ranges. Raw processing retention is separate and unchanged.
- Standard aggregate windows publish daily. Independently noised Pageviews, Sessions, and Visitors are projected onto the valid order `Pageviews >= Sessions >= Visitors`; deterministic post-processing preserves the central-DP guarantee while avoiding impossible-looking output on small sites.
- Dashboard date labels preserve the date stamped on full-day aggregate windows. Shorter free/live windows are grouped into days using the site's reporting timezone.
- From the October 24 reporting-timezone release onward, new events and daily identity rotation use the site's active reporting day. Forecasts exclude the incomplete site-local day. Historical UTC aggregates retain their existing date labels; neither a settings change nor the migration rebuckets purged history. Timezone changes take effect at a scheduled local midnight after the current reporting day; the transition day can be shorter or longer than 24 hours. The settings API exposes the active timezone and pending effective time.
- `conversion_rate` is derived from matched observed session counts, not conversion-event totals or noised KPI values. `bounce_rate` and `visit_duration` retain their existing published-aggregate calculations.
- Standard sessionization is replay-resistant and uses daily, server-derived `standard-id-v3` HMAC keys plus event timestamps to split visits after the configured inactivity timeout.
- Standard differential privacy claims apply to selected KPI aggregate windows. Breakdown rows use aggregate rollups unless a future dimension-level DP mechanism is added.
- Forecast training uses completed daily aggregate windows only; the current partial day is excluded from training and backtest scoring.
- Forecast fitting detects large completed-day spikes/drops and excludes those anomaly days from normal seasonality fitting. If the latest completed day is anomalous, `/api/forecast/{metric}` returns `has_anomaly=true`.
- Forecast accuracy is based on count-domain backtesting after any model transform. The dashboard should display an accuracy percentage only when recent backtests are within a useful range; otherwise it should show a building/unstable state.
- Dashboard notes are customer-authored annotations for business context. They do not change aggregate metrics, forecasts, or reducer output.

## Insights

Insights are deterministic summaries derived from the selected KPI period, its comparison period, and reduced aggregate breakdowns.

- Valid only states a driver when one channel, source, page, device, country, or goal-completion type clears contribution and volume thresholds.
- Source rows are also grouped into channel-level evidence so a category such as Organic Search can explain a change even when no single source is dominant.
- If aggregate KPI rows exist for days where matching breakdown rollups are missing, Valid returns an attribution-limited insight instead of ranking incomplete drivers.
- Chart notes can appear as context when they overlap a highlighted period, but notes do not change the analytics totals or the driver calculation.
- If no useful driver or material change is present, `/api/insights` may return an empty list. The dashboard should not replace that with generic filler copy.

## Privacy/data handling summary

- No cookies required.
- No raw IP/UA/referrer persistence.
- Standard processing uses a rotating server-side HMAC from site/day scope, request IP prefix, transient full User-Agent, and optional timezone hint. Sessions are split by rolling inactivity gaps; the raw IP and User-Agent are discarded.
- Pro remains zero-access local-DP path (no server-side HMAC stitching for Pro).
- Origin checks enforced at token bootstrap and ingest.
- Upload tokens are short-lived.
- Site keys are hashed at rest.

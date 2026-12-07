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
  - Standard: the same rolling visits and daily server-derived `standard-id-v3` HMAC as Solo. New publications use observed counts without added DP noise. Historical Standard days retain their original publication method; see the transition below.
  - Pro: frozen, disabled LDP estimate path from `sessions` randomized-response reports; not a launch offering.
- `uniques` / dashboard `Visitors`: reduced estimate from daily presence events. Solo and Standard use a daily `standard-id-v3` HMAC for dedupe. The HMAC input includes site/reporting-day, request IP prefix, full User-Agent, and a browser/edge timezone hint when available. Raw IP and raw User-Agent are processed transiently rather than copied into analytics rows. Operational state and infrastructure logs have separate boundaries described in the privacy data contract. Multi-day visitor totals sum daily visitors, not deduplicated people over the entire range.
- `conversions`: sum of reduced `conversions` events.
- `conversion_rate`: sessions containing at least one accepted `conversions` event divided by observed sessions in the same reporting windows. The API returns a fraction (0.10 = 10%), not conversions per session. See the coverage rules below.
- `revenue`: sum of reduced `revenue` events.

Dashboard-derived engagement metrics:

- `avg_pages_per_visit`: `pageviews / sessions`
- `bounce_rate`: `bounced_sessions / sessions`. A bounce has exactly one pageview and no conversion or revenue interaction within that visit. A form submission on a single page is not a bounce. Bookkeeping presence/session signals do not count as engagement.
- `visit_duration`: `visit_duration_seconds / sessions`. Duration is the time from the first to the last measured pageview/conversion/revenue interaction in each visit, split after 30 minutes of inactivity by default. There is no inferred time after the final interaction and no heartbeat-based active-time measurement. A single-interaction visit contributes zero seconds. Older raw rows without event timestamps fall back to server receipt timestamps. Segment engagement uses the same helper over the matching visit context, not just events on the selected page or of the selected conversion type. It is visit duration, not time spent on that page.

These engagement corrections apply to newly reduced days and rebuildable retained raw days. Purged history keeps its previously published values; it cannot be recomputed exactly.

## Session conversion rate

For Solo and Standard, every existing conversion type qualifies, including explicit custom conversions, form submissions, telephone clicks, and outbound clicks. No new key-event configuration is required. Pageviews and standalone revenue events do not qualify; a purchase qualifies when its conversion event is sent. This does not change what is captured or verify that an automatically captured form submission became a successful lead.

- A visit with three form submissions and one telephone click contributes four conversion events but **one converted session**. Overall converted sessions are deduplicated across conversion types, not summed from type-level counts.
- Session boundaries use the existing daily identity and `SESSION_WINDOW_MINUTES` inactivity timeout (30 minutes by default). The client event timestamp is used where available, with server receipt time as the legacy fallback. Returning after the inactivity timeout is another session.
- The reducer persists two matched daily counts in `dp_windows`: `observed_sessions` and `converted_sessions`. They contain no visitor/session identifiers and survive raw purge. Both are observed counts without DP noise; the rate never divides by a legacy noised session KPI. Conversion counts still count events, not converted sessions; new Standard publications no longer add noise to those event totals.
- The period rate is `sum(converted_sessions) / sum(observed_sessions)`, not an average of daily percentages. A fully measured period with sessions but no conversions has a rate of zero. A period with no sessions has no rate.
- Missing session identities, aggregate-only imports, and old windows without both counters make the period's rate unavailable. `/api/metrics` omits `conversion_rate` rather than treating missing evidence as zero or silently reporting only the covered days. Existing counts remain available. Purged event totals alone cannot reconstruct converted sessions.
- `/api/metrics` supports `metrics=conversion_rate` on its own. Date-only `start`/`end` bounds include both named reporting dates; explicit datetime bounds select fully contained windows. The internal counter names are not added to its metric list.
- Insights use the same counts and require complete conversion-rate coverage in both periods before describing a change in session conversion rate. Their significance/volume checks remain separate from reporting an observed rate.

The earlier conversion-rate correction needed no migration or SDK change. The subsequent publication-method transition below requires a migration and matching API/worker deployment. New reductions write the counters; an explicit reducer rerun can populate retained, complete raw days. Do not rebuild already-purged days, infer converted sessions from imported event totals, or remove purge safeguards to backfill. The LDP/Pro path and visitor-based conversion rates are unchanged and do not gain this metric.

## Observed reporting and frozen DP

After the publication-method release is deployed, first publication under the new reducer is the effective boundary for each site/reporting day. A day already published by an older worker is not silently converted, even when its raw rows are still retained. The reducer pins the method transactionally in `reducer_watermarks.publication_mechanism` and records each window's method in `dp_windows.publication_mechanism`.

- `observed-v1`: new Solo/Standard reporting. Accepted counts and revenue sums use existing deduplication and metric definitions, without Laplace noise, noise-specific session clipping, or traffic-count projection. An explicitly observed zero is published; an absent day is not invented as zero.
- `standard-dp-v1`: selected historical Standard KPI windows. The frozen implementation remains available for replaying complete retained days under their original method. Historical values are not de-noised. Keep the original epsilon/noise-secret settings for consistent replay.
- `legacy-observed-v1`: historical unnoised windows with the previous uncertainty metadata, including Solo and engagement counters. The migration preserves all values and interval bounds.
- `pro-ldp-v1`: the frozen LDP path, still disabled for public ingestion by default.

New observed windows have variance zero and equal interval endpoints: these fields describe added publication noise, not perfect measurement, a guarantee that every browser event arrived, or population-estimation confidence. Forecast prediction intervals remain separate and unchanged. Session conversion counters are observed even on legacy DP days; the whole dashboard must not be described as differentially private.

`/api/aggregate` returns `publication_mechanism` on each window. `/api/metrics` returns the contributing `publication_mechanisms` for each metric, including mixed-history ranges. Solo/Standard metrics are no longer hidden by SNR/value thresholds or capped against pageviews. Pro thresholds and forecast/insight statistical gates remain. Supported segment/hostname aggregates are unnoised and do not acquire synthetic count variance.

There is no new environment flag or SDK installation requirement. Future DP work must deliberately introduce a new publication policy, not reuse billing changes or mutate existing method pins. Deployment and rollback restrictions: [publication-method release](release_2026_12_02.md).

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
7. Account for daily publishing and metric definition differences. Standard noise is relevant only to historical `standard-dp-v1` publications, not new `observed-v1` counts.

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
  - `filter` (optional repeated `dimension:value` selections): applies the same AND scope as `/api/aggregate/segments`, including to full totals and exact-label comparisons. The requested breakdown requires a stored combination of the active dimensions plus the breakdown dimension.
  - `day_type` (optional for `hour_of_day`/`day_of_week`; `all`, `weekday`, or `weekend`)
  - `label` (optional repeated exact labels, at most 50, each at most 500 characters): retrieve the visible rows for comparison even when they are outside the other period's top N. This selects rows, not the totals denominator.

Shares and comparisons:

- Bars use the displayed metric share, not a ratio to the largest row. The denominator comes from the full dimension's metric totals before top-N or exact-label selection. Campaign shares are among rows with campaign attribution, not all site traffic. Overlapping visitor memberships are not represented as a partition of distinct people.
- `truncated` describes whether the selected result set exceeded `limit`; `matched_labels` records the explicit lookup. An absent row is zero only after a successful, non-truncated exact lookup with reporting coverage. A missing/failed lookup is unavailable, not "New".
- `coverage_complete` requires successful reduction with breakdown evidence on every requested reporting day (only eligible weekdays/weekends for dayparting). Hostname comparisons also require hostname-scoped rollup evidence. Unreduced days, aggregate-only imports, and unknown days do not prove a zero breakdown. This describes stored reporting coverage, not guaranteed capture of every visit.
- Partial prior-period results remain inspectable, but percentage changes are withheld. Dashboard comparison dates are not silently shortened to the available history. Comparison trends align by calendar offset, preserving missing dates; KPI comparisons with missing metric days are unavailable rather than comparisons against partial totals.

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
- Unfiltered time-parting (`hour_of_day`, `day_of_week`) has a minimum range guard:
  - minimum selected range: 7 days
  - `day_type=weekday` and `day_type=weekend` filter rows before aggregation.
- Low-dimensional breakdown rows are not hidden behind k-threshold suppression gates.
- The frozen Pro path returns empty dimension rows (aggregate totals only). It is not a supported launch tier or a commitment to dimension-level LDP.

## Segment filters

- Endpoints: `GET /api/aggregate/segments` for KPI/trends; `GET /api/breakdown?filter=...` for dimension tables. `GET /api/aggregate/segment-capabilities` returns the version, supported dimension sets, and aliases. All endpoints require dashboard/site authorization.
- Serving path: current-version, coverage-certified `segment_rollups` for reduced days. Bounded raw fallback is allowed only for days without a successful publication, and remains provisional. Old successful publications are never silently rescanned. A worker rebuild is required while their complete raw rows still exist.
- Purpose: matching counts, never site totals multiplied by dimension shares. Filters propagate to all supported tables and comparisons. Unsupported panels explicitly report unavailable rather than showing unfiltered counts.
- Supported dimensions: `hostname`, `channel`, `source`, `source_medium`, `campaign`, `content`, `term`, `country`, `device`, `page`, `conversion_type` (`goal` is accepted as a dashboard alias for `conversion_type`).
- Supported combinations remain finite. Source + country + device, their page/conversion drilldowns, and common source/channel/source-medium/campaign combinations are stored explicitly; hostname can combine with each supported base grain. Capabilities drive selectable dashboard combinations. Unsupported API selections fail with 400; unsupported breakdown expansions return `status=unsupported` and no rows. No OR/NOT/contains or several values of one dimension.
- Version `segments-v2` counts full inactivity sessions before selection. Each matching session is counted once per segment; visitors are deduplicated within each day/segment. Longer ranges sum daily visitors. Overlapping page/type memberships must not be summed to reconstruct coarser visitors or sessions; queries read their exact stored grain.
- Acquisition is first-touch within the reconstructed session, preferring the earliest session-start signal and falling back to the first event. Hostname/country/device constrain matching event context within that session. A hostname filter does not turn a gap between events on that host into another session.
- A page filter selects visits containing that page in the selected context. Pageviews count only that page; conversions/revenue include actions from the matching visit context. Those actions are not necessarily on that page and are not proof of causation.
- A conversion-type filter selects visits containing that type in the selected context. Pageviews include the matching visits; conversions/revenue count only the selected type. Multiple events of that type still count as multiple conversions, but only one session. Page + type requires both within the same context, not necessarily on the same event. Neither filter splits the session again.
- `coverage_complete`, `unavailable_days`, `provisional_days`, and `segment_version` accompany segment responses. A covered day with no matching segment returns a known zero. Missing/old-version, unidentified, and aggregate-only import history is unavailable, not zero. Mixed live/import days are conservatively unavailable too. Current-day and unreduced raw results are provisional. Coverage describes retained evidence, not certainty that tracking captured every visit.
- The dashboard keeps available chart dates but withholds whole-period KPIs/tables when filtered history is missing. Comparisons require complete non-provisional coverage. CSV exports include filter scope and day coverage, with blank actuals for missing days. Selected dates do not shrink to available data.
- Segment forecasts are not generated ad hoc: site-wide forecasts, anomaly Insights, and target pacing are withheld for filtered views, including CSV forecasts. Notes remain site/date annotations. Filtered hourly dayparting is unavailable; the API can group covered daily segments by weekday, but the combined dashboard timing panel is withheld when its hourly part is unavailable.

See the [filtering release](release_2026_12_07_filtering.md) for migration and retained-history rebuild requirements. Already-purged events cannot reconstruct corrected session relationships; their unfiltered KPI and breakdown history remains intact.

Quality notes:

- Pro/LDP metrics publish only after minimum volume and SNR checks in reducers/routes.
- Solo and Standard retain aggregate history while subscribed; neither has a 12-month read cutoff. Queries still have bounded date ranges. Raw processing retention is separate and unchanged.
- Standard aggregate windows publish daily. New observed publications do not force a numeric ordering between traffic metrics. Noise-specific traffic projection remains only for legacy Standard replay; a discrepancy in new counts must be investigated, not cosmetically corrected.
- Dashboard date labels preserve the date stamped on full-day aggregate windows. Shorter free/live windows are grouped into days using the site's reporting timezone.
- From the October 24 reporting-timezone release onward, new events and daily identity rotation use the site's active reporting day. Forecasts exclude the incomplete site-local day. Historical UTC aggregates retain their existing date labels; neither a settings change nor the migration rebuckets purged history. Timezone changes take effect at a scheduled local midnight after the current reporting day; the transition day can be shorter or longer than 24 hours. The settings API exposes the active timezone and pending effective time.
- `conversion_rate` is derived from matched observed session counts, not conversion-event totals or noised KPI values. `bounce_rate` and `visit_duration` retain their existing published-aggregate calculations.
- Standard sessionization is replay-resistant and uses daily, server-derived `standard-id-v3` HMAC keys plus event timestamps to split visits after the configured inactivity timeout.
- No new Standard DP claim applies to observed reporting. Historical DP-method metadata describes selected past KPI releases only; breakdowns, segments, and matched session conversion counters are not DP outputs.
- Forecast training uses completed daily aggregate windows only; the current partial day is excluded from training and backtest scoring.
- Missing dates are excluded from training, never zero-filled. Explicit published zeros remain observations. The 60-day gate counts distinct observed reporting dates, not rows or the calendar span between a few events. Historical outages and incomplete imports therefore cannot manufacture training history. A successful site/day watermark alone does not establish that every absent metric was zero. Daily chart lines also leave unknown dates as gaps rather than creating zero-traffic observations.
- The model waits when the latest metric observation is older than yesterday in the site's reporting timezone. All-zero histories have insufficient signal. Anomaly/baseline lookbacks and fallback trend elapsed time use calendar dates, including gaps. This is not the broader matched-model backtesting/calibration project.
- `GET /api/forecast/{metric}` returns HTTP 200 with an explicit `status`: `ready`, `pending`, `insufficient_history`, `insufficient_signal`, `awaiting_data`, `stale`, or `failed`. Non-ready responses contain `forecast: []`, not stale points; unavailable scores are `null`. The old ambiguous 204 response is retired. Authorization/entitlement errors remain 401/403.
- Refresh outcomes persist in `forecast_refreshes` across process restarts, with attempt time, last observed day, distinct observed-day count, and interior missing-day count. Exception details remain in operator logs, not the customer response. A failed attempt is distinct from insufficient history; a fresh subsequent success clears it. Pre-migration forecasts without refresh metadata still use their training freshness until refreshed. Ready means current output exists, not a certified accuracy level.
- Forecast fitting detects large completed-day spikes/drops and excludes those anomaly days from normal seasonality fitting. If the latest completed day is anomalous, `/api/forecast/{metric}` returns `has_anomaly=true`.
- Forecast scoring is internal. Keep prediction intervals and truthful ready/building/stale behavior rather than adding a dashboard accuracy percentage. Matched baseline backtests and interval calibration remain acceptance work in the commercial readiness plan.
- Dashboard notes are customer-authored annotations for business context. They do not change aggregate metrics, forecasts, or reducer output.

## Insights

Insights are deterministic summaries derived from the selected KPI period, its comparison period, and reduced aggregate breakdowns.

- Valid only states a driver when one channel, source, page, device, country, or goal-completion type clears contribution and volume thresholds.
- Source rows are also grouped into channel-level evidence so a category such as Organic Search can explain a change even when no single source is dominant.
- If aggregate KPI rows exist for days where matching breakdown rollups are missing, Valid returns an attribution-limited insight instead of ranking incomplete drivers.
- Chart notes can appear as context when they overlap a highlighted period, but notes do not change the analytics totals or the driver calculation.
- If no useful driver or material change is present, `/api/insights` may return an empty list. The dashboard should not replace that with generic filler copy.

## Privacy/data handling summary

- No visitor tracking cookies or persistent browser identifiers; dashboard login uses a separate authentication cookie.
- Raw request IP/UA and full referrer URLs are not intended analytics fields. Infrastructure logs and customer-entered IP-block rules are separate from analytics retention.
- Solo and Standard processing use a rotating server-side HMAC from site/day scope, request IP prefix, transient full User-Agent, and optional timezone hint. Sessions are split by rolling inactivity gaps. The December 3 monitoring/rate-limit hardening does not change that formula or secret.
- Pro/LDP remains frozen and disabled as a commercial offering.
- Origin checks enforced at token bootstrap and ingest.
- Upload tokens are short-lived.
- Site keys are hashed at rest.

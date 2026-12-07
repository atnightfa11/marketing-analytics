# Consistent Dashboard Filtering

Local implementation and verification, December 7, 2026. Not deployed by this task.

## Changes

- Full visits are identified before page/conversion selection. Activity on intervening pages no longer manufactures extra filtered sessions. Page/type semantics, event counts, engagement, and overlapping membership are defined in [metric definitions](client_metrics_definitions.md#segment-filters).
- Common source + country + device queries and their page/type drilldowns have explicit aggregate grains. Source/channel/source-medium/campaign drilldowns use shared attribution classification with unfiltered tables.
- Filtered tables and trends use one coverage-aware reader. Comparisons carry identical selections and dates; exports carry scope and coverage and omit site-level forecasts. URL hostname selections are preserved while options load. Custom ranges are never silently shortened to available filtered history.
- The capabilities endpoint defines selectable combinations. Unsupported expansions return no rows with an explicit unavailable state. Site-wide Insights/forecasts/target pacing are not displayed as filtered results. Hourly filtered timing is not implemented; the dashboard withholds the combined timing panel rather than using unfiltered hours.
- `reducer_watermarks` gains `segment_version`, `segment_rollup_count`, and `segment_coverage_complete`. Old rows are not certified. Current certified days with no matching segment are known zero; missing, imported, unidentified, or old-version history is unavailable. Unreduced/current-day data is provisional.
- Purge still runs under its existing feature flags and retention interval. It now also requires current segment version/count and reconciliation against stored rows. Raw fallback cannot bypass successful publication. No raw identities are added to durable output; no retention extension or SDK change is needed.

## Deployment Order

1. Confirm a recent recoverable backup and the API service's pre-deploy command: `alembic -c alembic.ini upgrade head`. Use this single migration runner in Railway with the new build, not local `railway run` against private database DNS. It applies revision `2026_12_03_segment_coverage` (created when this work began; parent `2026_12_02_forecast_refresh`) before the new API starts. It adds metadata only and does not rewrite analytics.
2. Deploy matching API and worker code, then dashboard. Avoid leaving an older reducer running after the new reducer starts publishing versioned segments. Do not enable a second scheduler or disable purge for this rollout.
3. The worker runs reduction on startup, then on its existing interval. Its recent-raw catch-up now recognizes old segment versions within `PROD_REDUCER_LOOKBACK_DAYS` (default seven days). This is the normal backfill: no separate manual command should be necessary for retained days in that window. Verify completion in worker logs and watermark metadata. If older complete raw days remain outside the lookback, first inspect their dates/counts, then authorize a bounded reducer run with `reduce_reports(session, start_day=..., end_day=..., site_id=...)`. Do not run an indiscriminate all-history rebuild. Use the existing worker environment and secrets, including legacy publication secrets for historical replay.
4. Verify watermark version/count/coverage, compare Google + US + Mobile KPI/trend/table results for matching dates, and check a page revisited within a continuous visit plus multiple conversions in that visit. Repeat after ordinary retention-driven purge. Confirm the last successful reducer and forecasts remain current.
5. Verify old/import-only history is labeled unavailable under corrected filters and still appears in unfiltered history. Migration cannot recreate data that has already been purged. The retained raw boundary is the earliest possible corrected segment history, not the migration date alone.

No production migration, backfill, configuration change, deployment, or customer data mutation was performed in this task. Keep the previous IP-handling work in the same working tree intact when preparing the eventual commit.

### GitHub-Linked Deployment

From the repository root, review and commit the release files. The unrelated existing `.gitignore` edit is not staged by these commands:

```sh
cd /Users/heathergrass/marketing-analytics/marketing-analytics
git diff --check
git add dashboard docs server
git diff --cached --stat
git commit -m "Fix filtered reporting and session counts; harden IP handling"
git push origin main
```

GitHub-linked services deploy from that push; a second `railway up` is not needed. Confirm the API pre-deploy migration succeeds, then all API/worker/dashboard deployments show the same commit. The worker deliberately refuses to start if the schema is behind; if its automatic deployment races the API migration, redeploy the worker after the API migration succeeds. A dashboard that deployed early may need a reload once the API is ready. Do not run Alembic independently on both services. If strictly sequential rollout is needed, temporarily disable automatic deployment for worker/dashboard, then deploy that commit after the API migration completes.

Also honor the [IP-handling deployment prerequisites](release_2026_12_03_ip_handling.md#deployment-preconditions) included in this working tree: the API must use Railway HTTP ingress with its trusted `X-Real-IP` and no direct TCP bypass. `CLIENT_IP_SOURCE=auto` detects Railway; no HMAC secret rotation is required. Verify login, SDK bootstrap, event freshness, and 400/429 rates after rollout. No SDK reinstall or marketing-site upload is needed.

## Verification

Tests cover one visit across pages, repeated conversions, genuine inactivity gaps, hostname boundaries, exact source/country/device combinations, pre/post-purge parity on Solo/Standard, missing-versus-zero coverage, legacy catch-up, import-only/mixed history, invalid filters, and segment reconciliation preventing unsafe purge. PostgreSQL tests exercise migration roundtrip/repeated upgrade, preservation of old publications, and real reduction/purge. Browser tests cover desktop/mobile-dark filtering, comparison requests, unavailable panels, exports, and retained hostname/custom-date selections.

Final local results: **224 backend tests**, **15 PostgreSQL 17 release tests** (also passed on PostgreSQL 14), **19 Vitest tests**, and **24 Cypress tests** passed. Dashboard typecheck, ESLint, build, Python Ruff, OpenAPI JSON validation, single Alembic head, and `git diff --check` passed. Desktop/mobile-dark screenshots were inspected. Existing framework deprecation warnings and the Vite bundle-size warning remain. Disposable databases and the preview server were stopped. Browser fixtures are not production acceptance evidence.

The finite combination list increases durable rows. A local synthetic check with 1,000 identical-shape visits (7,000 reports) produced 187 dimension buckets / 935 positive metric rows in about 3.7 seconds for in-memory segment aggregation, excluding database writes. The previous implementation on the same fixture took about 4.5 seconds and produced 85 buckets / 393 positive metric rows. This is a correctness/performance smoke, not a production capacity guarantee: real page/campaign cardinality and DB write costs need production observation. Retained visits are not stored individually, and no fine-grained visitor totals are summed to reconstruct a coarser filter.

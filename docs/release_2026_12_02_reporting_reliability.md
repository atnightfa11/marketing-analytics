# Reporting Reliability Release

Prepared December 2, 2026. **Local implementation only; not deployed.** This follows the deployed [Standard DP-freeze release](release_2026_12_02.md) and preserves that publication contract.

## Changes

- Breakdown bars use the displayed metric's share of the full dimension total, not its size relative to the largest visible row. Missing/invalid denominators are unavailable, not invented from the top N. Existing count and share labels remain explicit (for example, Visitors alongside Share of sessions).
- Prior breakdown queries request the current rows' exact labels, including labels outside the prior top 50. Totals are calculated before label selection. The response reports truncation, requested labels, and completed-day breakdown coverage. A failed lookup is unavailable; partial coverage is labeled; an absent label becomes zero only after an explicit, untruncated, covered lookup.
- Comparison ranges no longer clamp to the first/last available observation. Trend comparisons align by calendar offset, not array position. Missing prior days stay missing; incomplete KPI comparison coverage does not produce a full-period percentage. Date labels include both month/day endpoints consistently.
- Forecast training preserves explicitly published zeroes but excludes absent observations. Sixty distinct completed reporting dates are required, not sixty raw rows or an artificial zero-filled calendar. Recent-history/anomaly lookbacks use calendar days. Missing recent completed data produces `awaiting_data`; today is excluded using the site's reporting timezone. The chart also stops creating zero observations for unknown days or inventing today's forecast from tomorrow's point.
- `/api/forecast/{metric}` returns HTTP 200 with `ready`, `pending`, `insufficient_history`, `insufficient_signal`, `awaiting_data`, `stale`, or `failed`. Non-ready responses contain an empty forecast and nullable score rather than ambiguous 204. Permission errors remain 401/403. The updated client tolerates old 204 responses during rollout as pending.
- `forecast_refreshes` stores the latest refresh outcome, attempt time, completed data-through date, and observed/missing-day counts per site/plan/metric. The chart, metrics anomaly flags, and installation review use the same freshness/outcome gate. Older attempts cannot overwrite newer outcome records. No visitor data or exception text is stored in this table.

Coverage is evidence of retained reporting, not proof every visit was captured. `missing_days` counts interior missing dates in the observed history, not all dates since site signup. A valid zero row is retained; an absent row is not inferred to be zero merely because another metric exists that day. This is intentionally conservative for sparse conversion/revenue history and aggregate-only imports.

## Deployment Order

1. Commit all release files, including the new migration and helper/test files. Capture a protected consistent backup and verify current production readiness before applying changes.
2. Use the API's existing Railway pre-deploy command, `alembic -c alembic.ini upgrade head`, with the new build. It must apply `2026_12_02_forecast_refresh`, chained after `2026_12_02_publication_method`, before the updated API/worker start. The migration only creates a status table; it does not rewrite analytics history. Keep one migration runner. A local `railway run` alone does not make private Railway DNS reachable.
3. Deploy the matching API and worker release, then the rebuilt dashboard. Keep the API scheduler disabled and the separate worker as the scheduler owner. Confirm their release identities and schema readiness; do not assume updating the API updates the worker.
4. Check forecast states on representative Solo/Standard sites, run or observe the next authorized worker refresh, and verify status survives a process restart. Existing trained rows remain freshness-gated until refreshed; no blanket forecast backfill or analytics rebuild is required. No SDK reinstall or marketing-site rebuild is required for this patch.
5. In the signed-in dashboard verify a percentage bar, prior-row tooltip, partial/unavailable comparison, and applicable forecast state. Confirm current counts still load, known history is unchanged, and worker failures still reach ops alerts. Do not inject failures into production to exercise these states; use the local fixtures/sandbox.

Leave the additive table in place for an application rollback. Never roll back past the method-aware DP-freeze release or remove publication pins after observed days exist. Do not drop a table while code that queries it is running.

## Verification

Local verification on December 2:

| Check | Result |
| --- | --- |
| Backend `pytest server/tests -q` | 196 passed |
| Isolated PostgreSQL 17 migration/concurrency/persistence suite | 15 passed |
| Dashboard Vitest | 17 passed |
| Cypress Electron browser suite | 22 passed |
| Dashboard typecheck, ESLint, production build | Passed |
| Changed Python files Ruff, OpenAPI JSON parsing, `git diff --check` | Passed |

Coverage includes exact labels outside the top 50, full-denominator shares, incomplete/failed comparisons, custom dates beyond available history, missing dates in chart lines and comparison alignment, explicit zeroes, sparse imports, recent outages, failed refresh recovery, and monotonic PostgreSQL outcome upserts. Desktop and narrow dark-mode screenshots were inspected. The Vite test configuration no longer forces React's production runtime during unit tests; the production build remains unchanged in mode.

Browser tests use synthetic API fixtures; they are not a signed-in production check. PostgreSQL tests use a disposable local PostgreSQL 17 cluster and block external Stripe calls. The temporary database and browser preview server were stopped after the checks. Existing Pydantic/FastAPI deprecation warnings and the Vite bundle-size warning remain; no unrelated framework upgrade or bundle refactor is included.

## Boundaries

- This fixes reporting math, absent-day handling, and state reporting, not model calibration. Matched-horizon backtesting, fallback evaluation, and interval calibration remain separate acceptance work. Published forecast bands are not a guarantee of accuracy.
- Persisted refresh outcomes are not a distributed training lock or a complete worker heartbeat. If a process dies before recording an outcome, the last completed outcome remains and forecast freshness still expires; a database outage can also prevent recording a failure. Independent ops monitoring remains necessary.
- No production deployment, storage purchase, retention-policy change, live payment, customer-history correction, or backup upload was performed in this pass.
- Owner decisions and participation are detailed in [Launch Operating Decisions](launch_operating_decisions.md). Native imports, geography, broader scope reconciliation, and revenue validation remain on the [commercial readiness plan](commercial_readiness_plan.md).

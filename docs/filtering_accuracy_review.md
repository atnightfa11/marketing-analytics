# Dashboard Filtering Accuracy Review

Reviewed locally on December 3, 2026. No filter schema, reducer behavior, or dashboard behavior was changed during this review. The accompanying IP-handling patch is independent.

**Follow-up, December 7:** the findings below are the original review, not current implementation status. The [filtering release](release_2026_12_07_filtering.md) implements the bounded follow-up: session-aware selection, expanded finite combinations, shared filtered tables/trends, explicit coverage, UI capability checks, and purge reconciliation. Production migration/deployment and retained-history verification remain separate acceptance steps. Hourly filtered timing and arbitrary combinations remain unsupported.

## Conclusion

Valid can answer supported filtered KPI/trend queries from durable segment counts after raw purge. It no longer estimates those counts by multiplying site totals by a dimension share. It cannot yet provide a consistent, arbitrary full-dashboard drilldown. Aggregation itself is not the blocker; the dimensions, session semantics, and coverage retained before purge determine what queries remain answerable.

[Plausible's guided tour](https://plausible.io/docs/guided-tour) describes clicking report entries to filter the dashboard. Valid's current breakdown-to-trend behavior is narrower and should not be presented as equivalent.

## Supported Counts

`server/app/segment_rollups.py` declares a finite set of stored combinations. `/api/aggregate/segments` retrieves exactly the matching combination; it does not silently approximate an unsupported one.

| Selection | Current behavior |
|---|---|
| Source = Google | Stored KPI/trend counts |
| Google + United States | Stored KPI/trend counts |
| Google + Mobile | Stored KPI/trend counts |
| Google + United States + Mobile | HTTP 400: combination unavailable |
| Organic Search + United States + Mobile | Supported channel/country/device combination |
| Google/Organic + United States + Mobile | Supported source-medium/country/device combination |
| Hostname + an otherwise supported base combination | Supported |
| Several values in one dimension, OR/NOT/contains | Not supported by this endpoint |

The post-purge integration fixture now runs for Solo/internal `free` and Standard. It verifies source-only, source/country, channel/country/device, and source-medium/country/device results after deleting reduced raw reports. It also verifies that the unsupported source/country/device combination returns 400. This proves the tested stored combinations survive purge, not that every real site's history is complete.

## Open Reporting Defects

### 1. Filters Do Not Propagate To Other Breakdowns

`dashboard/src/app.tsx` passes active dimension filters to `fetchSegmentAggregate` for KPIs/trends. Its `fetchBreakdown` calls pass dates, hostname, and day-type only. `/api/breakdown` has no active multi-dimension filter input.

After selecting Google, Countries, Devices, Pages, and other breakdowns therefore still describe the date/hostname scope, not just Google traffic. Insights are withheld for active dimension filters; site forecasts are hidden rather than scaled. This avoids inventing a filtered forecast but does not solve breakdown scope.

### 2. Selectable Combinations Exceed Stored Combinations

The UI permits adding filters that the server rejects. Google + US works; adding Mobile fails, even though the equivalent source-medium combination exists. This needs server-defined capabilities reflected in the UI, or a deliberate expansion of the durable query model. It is not a reason to restore percentage approximations.

### 3. Page/Conversion Filtering Changes Session Boundaries

The reducer calculates full-session markers, but then builds each segment's session count by splitting its filtered timestamps again. A continuous visit can appear as multiple filtered sessions when intervening activity happened outside that segment.

Local reproduction, one daily visitor, Google source, 30-minute inactivity timeout:

| Minutes from start | Event |
|---|---|
| 0 | Session signal and pageview on `/pricing` |
| 10 | Form Submit on `/pricing` |
| 20 | Pageview on `/other` |
| 40 | Pageview on `/other` |
| 55 | Form Submit on `/other` |
| 60 | Pageview on `/pricing` |

The full event stream has **one session**, four pageviews, and two conversions. The source segment agrees. The current `/pricing` segment returns **two sessions**, two pageviews, and two conversions. The Form Submit segment also returns **two sessions**, two conversions, and no pageviews. This was reproduced against `aggregate_reports_for_segments` and `_rolling_session_markers` without modifying customer data.

Two distinct concerns must be resolved:

- Count matching full sessions once instead of re-sessionizing a selected event subset. Engagement must use an explicitly defined event/session scope too.
- Define filter meaning: page currently counts matching pageviews but credits conversions/revenue to every page touched in the visit; conversion type retains conversion/revenue events rather than selecting all events in converting visits. Consequently, "Google visits that submitted a form" is not currently a uniform full-session cohort query. Keep event counts distinct from converted-session counts.

### 4. Missing Segment Coverage Is Not Explicit

The endpoint uses successful site/day watermarks to choose rollups over raw rows, without checking whether that day's required segment combination/version was produced. Its response has no segment-coverage metadata, and zero metric rows are generally omitted.

No result can therefore mean zero matching activity, absent/not-backfilled segment history, or aggregate-only imported data. Existing breakdown coverage flags do not solve this endpoint's ambiguity. Already-purged days cannot be reconstructed from KPI totals or unrelated single-dimension totals.

## Recommended Bounded Follow-Up

1. Define one filter contract: supported operators/combinations; event versus session selection for page/conversion filters; how attribution, daily visitors, engagement, and comparisons use that scope.
2. Use full-session markers before aggregation. Persist the necessary deduplicated counts for each supported query shape, with a reducer/semantic version and per-day coverage. Rebuild only complete retained raw days; label older unsupported history as unavailable rather than rewriting it.
3. Apply the same filters to breakdowns and their totals/comparisons. Expose capabilities so the UI cannot offer a query it cannot answer. Until a panel supports the scope, show an explicit unavailable state instead of unrelated site-wide data.
4. Test one visitor across pages, multiple conversions in one session, separate sessions, multiple sources, mixed coverage, imports, and raw purge on both plans. Verify the same results before and after purge.

Keep raw purge. Retaining every visitor event indefinitely is not necessary for a defined supported filter model. More arbitrary filtering requires preserving richer joint information before purge, with measured storage/query costs. Do not simply sum fine-grained visitor or session totals: overlapping memberships can double-count. A warehouse move alone would not fix the current scope or session-definition bugs.

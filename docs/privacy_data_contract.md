# Privacy Data Contract

This contract defines what each analytics table is allowed to contain and how it should be treated.

## Data Classes

- **Processing material**: short-lived data used to derive aggregate outputs. It may include coarse payload fields and rotating HMAC keys, but not raw IP addresses, raw User-Agent strings, cookies, browser storage IDs, or upload token IDs copied into analytics rows.
- **Durable analytics output**: aggregate reporting tables used by dashboards and forecasts.
- **Customer-authored context**: notes or annotations written by dashboard users to explain business events. These records are not analytics events and must not contain raw visitor data.
- **Security/operational data**: authentication, authorization, token, nonce, job status, and billing records.

## Tables

| Table | Class | Allowed contents | Retention target |
|---|---|---|---|
| `raw_reports` | Processing material | Site, metric kind, event day, short-lived event timestamp, coarse payload fields, rotating `standard-id-v3` session/day HMACs, device bucket, country code, timezone hint, hostname, normalized page/source/conversion fields, and campaign/source/medium labels. Page URLs must not retain UTM/query attribution parameters or click-id values. Raw IP and raw User-Agent may be processed transiently to derive the HMACs but are not persisted. | Rows purge after successful reducer watermark and retention window. Default primary retention is 72 hours after reduction. Solo/internal `free` raw purge is guarded by `FREE_RAW_PURGE_ENABLED` until verified in production. |
| `ldp_reports` | Processing material | Local-DP randomized-response payloads for Pro when enabled | Retention policy to be finalized before Pro public claims. |
| `dp_windows` | Durable analytics output | Daily/windowed KPI aggregates, publication method/version, variance and interval metadata, plan, metric; matched observed session and converted-session counts for session conversion rate, without identifiers. The historical table name does not imply all rows use DP. | Business reporting retention. |
| `breakdown_rollups` | Durable analytics output | Low-dimensional aggregate rows by site, plan, day, dimension, hostname scope, day type, label, metric, value | Business reporting retention. This table must not contain raw payloads, IPs, User-Agent strings, visitor IDs, session IDs, upload token IDs, full referrer URLs, or full query strings. |
| `segment_rollups` | Durable analytics output | Daily aggregate rows for supported filter combinations such as channel, source, source/medium, campaign, content, term, country, device, page, conversion type, and hostname, plus metric/value | Business reporting retention. This table must not contain raw payloads, IPs, User-Agent strings, visitor IDs, session IDs, upload token IDs, full referrer URLs, full query strings, or paid click-id values. |
| `reducer_watermarks` | Operational accountability | Site/day/plan reducer status, reducer version, pinned publication method, raw count, output counts, reduction time, purge time | Operational retention. |
| `reducer_runs` | Operational accountability | Last site/day attempt status, duration, report/segment counts, process-lifetime peak RSS, and sanitized error type | Operational retention; no event payloads or visitor identifiers. |
| `account_usage` | Billing operations | Owner account/site, period boundaries, period basis, accepted pageview count, first/last recording time | Independent of raw purge; retained for usage reconciliation. Not a dashboard analytics metric and never DP-noised. |
| `ingest_receipts` | Processing material | SHA-256 of site/event nonce (exact event envelope for legacy clients), expiry | At least 24 hours, or out-of-order acceptance window plus one hour if longer; deleted by token maintenance after expiry. No raw payload, IP, or visitor key is stored. |
| `historical_import_batches` | Operational accountability | Import batch ID, site, source, status, aggregate row count, date range, metric names, dashboard username, timestamps, error text | Operational retention. This table must not contain imported raw payloads, visitor data, IPs, User-Agent strings, or customer analytics values. |
| `forecasts` / `model_store` | Durable analytics output | Forecast outputs and model metadata derived from aggregate windows | Business reporting retention. |
| `forecast_refreshes` | Operational accountability | Latest refresh status per site/plan/metric, attempt time, last observed aggregate date, observed-day and interior missing-day counts. No exception messages, payloads, or visitor identifiers. | One overwritten row per site/plan/metric, retained with site operational records. |
| `dashboard_notes` | Customer-authored context | Site, date, optional metric, note body, dashboard username, timestamps | Customer-controlled business context retention. Notes must not store raw visitor identifiers, raw payloads, IPs, User-Agent strings, or upload token IDs. |
| `site_goals` | Customer-authored context | Site, metric, target, period, repeat cadence, dashboard usernames, timestamps | Customer-controlled performance target retention. Goals are business settings, not analytics events, and must not store raw visitor identifiers, raw payloads, IPs, User-Agent strings, or upload token IDs. |
| `dashboard_site_access` | Security/operational data | Site ID, dashboard username, role, creator username, creation timestamp | Retain while access is active; delete when access is revoked. |
| `site_ip_blocks` | Customer-configured security data | Explicitly entered IP/CIDR exclusions and labels, not observed visitor histories | Retain until the customer removes the rule or the site is deleted. This is separate from transient visitor-IP handling. |
| `upload_tokens` / `token_nonce` | Security/operational data | Token revocation records and replay nonces | Tokens purge after expiry grace; nonces purge after short replay window. Never copy token IDs into analytics rollups. |

## Transient Request And Monitoring State

The December 3 IP-handling code removes raw IP labels from `requests_rate_limited_total`. The counter retains site-level totals; it is not an input to visitor or session counts. Already-scraped IP-labeled series are not erased by this change and must expire or be removed under the monitoring provider's retention policy. Infrastructure access logs are a separate retention surface, not covered by the analytics-table purge.

Ingest, SDK bootstrap, login, signup, and password-recovery rate limiters use process-local keyed digests, with an independent random secret per limiter. These digests are operational pseudonyms, not the analytics HMAC, and never enter analytics tables. Attempt timestamps are bounded to the configured limit plus one. Each limiter accepts at most 10,000 active keys; at capacity, new keys are rejected rather than evicting active abuse protection. Limits remain per process, not shared across replicas.

Inactive keys expire after their window: 60 seconds for ordinary request limits, one hour for the password-reset email limit. A background task removes expired keys every 30 seconds, including during idle traffic; expiration is also checked on use. Continued requests, including denied attempts, extend the inactivity expiry. Restarting the process discards both keys and state. This is not a claim of secure erasure from process memory.

`CLIENT_IP_SOURCE=auto` selects Railway's edge-provided `X-Real-IP` in Railway environments and the ASGI client address elsewhere. Railway mode requires exactly one valid IP and fails closed rather than using a shared proxy address. It assumes all public API traffic enters through Railway HTTP ingress and private-environment callers are trusted; a direct public TCP listener is incompatible. Other client-supplied forwarding headers are ignored. See [deployment checks](release_2026_12_03_ip_handling.md).

The analytics `standard-id-v3` algorithm, persistent HMAC secret, daily site/reporting-timezone scope, IP prefix lengths, User-Agent input, and session timeout are unchanged. Daily output rotation does not mean an independent daily secret is destroyed. The visitor SDK's DNT/GPC default is also unchanged.

## Dashboard Output Rules

The server-stamped reporting timezone and per-event timestamp are short-lived processing fields in `raw_reports`, under the same purge policy as the rest of the row. They support site-local dayparting and measured engagement. Browser timezone hints do not choose the reporting clock. Daily identity keys rotate on the active reporting-day boundary; no persistent visitor identifier is introduced. Site timezone changes preserve existing aggregate date labels and take effect prospectively, with a recorded cutover in `dashboard_sites`.

- KPI trend endpoints read from `dp_windows`.
- Breakdown endpoints read from `breakdown_rollups` for days with successful reducer watermarks, falling back to bounded `raw_reports` only for unreduced days.
- Filtered KPI/trend endpoints read from `segment_rollups` for supported segment combinations, falling back to bounded `raw_reports` only for unreduced days.
- Segment storage does not yet provide arbitrary combinations or full-dashboard filter propagation. Missing segment coverage and filtered session semantics need the corrections recorded in the [filtering review](filtering_accuracy_review.md); a successful KPI watermark alone does not prove complete segment coverage.
- Low-dimensional breakdown output is served from aggregate rollups without k-threshold response gates.
- Historical import rows are aggregate-only and excluded from dimension rollups.
- Session conversion rate uses matched `observed_sessions` and `converted_sessions` daily counts computed before raw purge. Each qualifying session counts once regardless of conversion type or repeated actions. The counts contain no identifiers, have no additional DP noise, and are included in reducer output-count reconciliation. Missing identities or aggregate-only history must not be presented as a zero or inferred conversion rate.
- Historical import rollback is available only while tagged processing rows remain in `raw_reports`. After purge, `historical_import_batches` is an audit record only.
- Insight endpoints may use `dp_windows`, `breakdown_rollups`, and dashboard notes. If KPI aggregates exist without matching breakdown coverage for the selected period, Insights must say attribution is limited instead of inventing a driver from incomplete data.
- Dashboard notes are displayed as annotations only. They must not alter KPI aggregates, breakdown rollups, forecasts, or anomaly scoring.
- Site goals are displayed as pacing targets only. They must not alter KPI aggregates, breakdown rollups, forecasts, anomaly scoring, or import reduction.

## Plan Retention Boundary

Solo and Standard retain durable aggregate analytics history while subscribed. There is no plan-specific age cutoff on aggregate reads; per-request range limits remain. Raw-processing purge is unchanged. Cancellation/deletion policy is separate; this change does not implement a new deletion schedule or restore previously deleted data. The current database value `free` is the internal Solo representation.

`capacity_requests` contains owner account key, site/subscription reference, requested additional millions, quoted monthly increment, request status, and timestamps. It is billing administration material, not visitor analytics. Requests contain no event payloads or visitor identifiers and are owner-only or admin-token-only. Resolution never authorizes a payment by itself. Retain with account billing records under the account-deletion policy.

## Differential Privacy Claim Boundary

The publication-method release freezes Standard DP for new reporting. New Solo and Standard days use `observed-v1`, without added DP noise or privacy-based display suppression. The legacy DP and LDP implementation is preserved, not deleted or offered as an Enterprise feature. Deployment is a separate step; see [the release runbook](release_2026_12_02.md).

Each successfully published day retains its recorded method through retries, imports, raw purge, and billing changes. The migration tags historical methods without modifying values, variances, or interval bounds. Already-published Standard KPI days keep the frozen `standard-dp-v1` replay path where complete raw rows remain. No de-noising or reconstructed history is implied. The effective boundary is first publication by the new reducer, not an arbitrary rewrite of all retained dates.

The observed session counters used for session conversion rate are not differentially private, including on historical Standard days. Breakdown and segment outputs are not DP outputs either. Method tags record provenance, not a formal product-wide privacy guarantee. New observed variance is zero because no publication noise is added; this does not eliminate identity, delivery, or collection limitations. Forecast prediction intervals are unrelated to DP and remain intact.

Collection minimization, transient IP/UA processing, daily scoped pseudonymous identifiers, guarded raw purge, authorization, bot/abuse filtering, and statistical reliability checks are unchanged. Removing DP does not justify a blanket anonymity or consent-exemption claim. Preserve legacy epsilon and noise-secret settings for historical replay; future DP work requires an explicit versioned policy rather than a billing-tier toggle.

## Purge Invariant

`raw_reports` may be purged only when:

1. A successful `reducer_watermarks` row exists for the same `site_id`, `plan`, `day`, and reducer version.
2. The reducer wrote KPI windows and breakdown rollups for that day.
3. The retention window has elapsed.
4. Only rows received at or before the successful reduction time are deleted.
5. Stored KPI, breakdown, and segment row counts match the watermark. Segment output must carry the current semantic version and a recorded row count. The publication plan governs history; later billing changes must not strand raw rows or hide durable history.

The segment coverage flag records whether complete identified event material was available for corrected filtering. It is not permission to retain unidentified/import processing rows indefinitely: those days can still purge after all applicable output/count guards pass, but cannot be presented as complete filtered history. No IP, visitor/session identifier, or event timestamp is added to durable segments by the `segments-v2` change. Old publications start uncertified; only complete retained raw days can be rebuilt. Already-purged days remain unchanged.

This prevents late-arriving rows from being deleted before a later reducer pass can include them.

## Backup Boundary

After raw purge, `dp_windows`, `breakdown_rollups`, `segment_rollups`, `reducer_watermarks`, `forecasts`, `historical_import_batches`, dashboard notes, site goals, and access/billing records are the durable source of truth. They must be covered by database backups before broad commercial launch.

Backup retention is separate from primary-table raw retention. Backups may contain rows that have already been purged from the primary database, so privacy language must describe the backup retention window and limit backup restores to operational recovery.

## Account Recovery And Publication Continuity

`password_resets` is security processing material: token digest, username, expiry, and consumption time. Tokens expire after 30 minutes, are single-use, and expired records are deleted during token maintenance. Plaintext secrets/passwords must not enter analytics or logs. Password changes increment `dashboard_users.auth_version` to invalidate earlier dashboard sessions.

`site_provisioning` is account/billing administration: owner, site/domain, subscription reference, approved slot quantity, operation state, and timestamps. It contains no visitor analytics or plaintext installation keys. Retain with billing records for reconciliation and account-deletion handling.

Solo/Standard reads choose one published version per site/day. Upgrading does not retroactively privatize Solo history; downgrading does not de-noise Standard history. A purged day cannot be rebuilt from a partial import. This preserves aggregates, not deleted raw history.

# Commercial Readiness Plan

Drafted November 1, 2026; revised December 1 after the external plan review. This is the proposed execution plan following the product-direction review, not a statement that the changes are deployed. It supersedes the priorities in the older [readiness checklist](v1_readiness_checklist.md) and [privacy-tier roadmap](privacy_tiers_next_steps.md). Those documents remain historical implementation records until reconciled during execution.

## 1. Product Decision

Valid is privacy-first web analytics for marketing teams and businesses that want reliable measurement, useful explanations of changes, and forward-looking planning without a complex analytics stack. Forecasts, anomaly detection, annotations, and target pacing are the distinguishing product experience. The product is not being rebuilt into GA4, a customer-tracking platform, or a general-purpose warehouse.

Recommended launch contract:

- Solo and Standard use the same collection and metric definitions. Privacy is the baseline, not an upgrade mechanism.
- Remove added Standard DP noise prospectively, along with DP-specific suppression and count adjustments on ordinary private reporting surfaces. Do not remove collection validation, abuse protection, deduplication, or statistical checks on forecasts and insights.
- Preserve cookie-free visitor tracking, transient IP/UA processing, daily scoped pseudonymous identities, guarded raw purge, and durable aggregate reporting. Dashboard authentication cookies remain separate from visitor tracking.
- Freeze LDP development and keep the existing machinery disabled and isolated. Security fixes and regression coverage still apply; do not delete it or expose it to new customers.
- Future Enterprise is a separate organizational offering: SSO, auditability, access controls, residency, contractual support, and service commitments. Do not reuse the internal LDP `pro` plan for it. Do not build or sell those capabilities as part of this launch.
- Include country, region, and city together in the geography work. Do not deliberately ship region with city left as a separate temporary gap.
- Native GA4 and Plausible imports are part of the intended public-launch product. CSV remains useful, but is not a substitute for that commitment.

This is a reporting and positioning correction, not a reason to discard the collection, billing, dashboard, or forecasting work already completed.

December 2 execution update: the bounded production preflight and observed-publication/DP-freeze implementation are recorded in the [release runbook](release_2026_12_02.md). The migration and matching API/worker release are now deployed. This includes removal of private Solo/Standard metric suppression, preserved legacy methods, local migration/concurrency tests, a production-copy restore/migration rehearsal, successful production reduction/forecast refresh, and confirmed ops email delivery. Already-published days keep their legacy method; the first whole-day observed publication awaits the next previously unpublished reporting day. This does not mark broader geography, forecast-quality, revenue-validation, native imports, or automated backup/PITR work complete.

December 2 reporting-reliability update (local, not deployed): full-denominator share bars, exact-label/coverage-aware comparisons, calendar-aligned comparisons, missing-day handling, and persisted explicit forecast outcomes are implemented. See the [reporting release](release_2026_12_02_reporting_reliability.md) for tests and rollout order. These complete bounded items in Steps 2-3, not geography, all filter-scope acceptance, forecast calibration, or the full launch plan. [Owner operating decisions](launch_operating_decisions.md) separate backup authorization, recovery targets, and sandbox payment acceptance from genuine future paid-subscription evidence.

## 2. Keep The Agreed Commercial Model

Use [pricing and entitlements](pricing_and_entitlements.md) as the detailed source of truth. Do not reopen pricing during this implementation pass.

| | Solo | Standard |
|---|---|---|
| Monthly base price | $10 | $29 |
| Websites | 1 | 3; additional sites $5/month |
| Advisory monthly pageview capacity | 100K | 1M pooled; approved additional capacity $15/million/month |
| Aggregate history | While subscribed | While subscribed |
| Notes and performance targets | Included | Included |
| Forecast metrics | Pageviews, visitors, sessions | Also conversions and revenue |
| Historical imports | Not included | Included |
| Slack/email anomaly alerts and team access | Not included | Included |

The upgrade reason is operating a business with additional forecasting, imports, alerts, capacity, and collaboration, not losing history or buying a different measurement method. No automatic overage charges or silent good-faith traffic shutdowns. Early-adopter offers are not a launch dependency.

## 3. Existing Work To Preserve

These are implemented locally; production acceptance is a separate requirement:

- Measured engagement, reporting-timezone corrections, Reddit attribution, and SDK delivery/retry improvements.
- Daily aggregate history, supported exact segment rollups, watermark-gated raw fallback, guarded purge, and published-history preservation across plan changes.
- CSV preview, overlap protection, import history, and rollback while the necessary complete processing batch remains retained.
- HttpOnly dashboard sessions, site authorization, credentialed/public CORS separation, dedicated ingestion credentials, and rate limiting.
- Stripe event idempotency, subscription reconciliation, customer portal, payment-failure grace, and approved additional-site provisioning.
- Password reset, installation review, persistent targets, notes, anomaly alerts, and internal ops-alert delivery paths.
- Corrected session conversion rate: each session with an existing conversion event counts once; event totals remain unchanged. Matched daily counters survive raw purge. Missing historical evidence does not become an invented rate.

Latest local verification from the conversion-rate work: 181 backend tests and 12 isolated PostgreSQL checks passed, with backend lint clean. The PostgreSQL run used the available local PostgreSQL 14 tools; it is not evidence of a production-major-version or live deployment check. The prior release recorded 17 Cypress tests, 4 dashboard unit tests, and 36 SDK tests; those were not rerun for this draft. Do not describe these suites as empty or just three auth tests.

## 4. Execution Order

### Step 0: Confirm The Production Baseline

Perform a bounded, read-only check before changing measurement behavior:

- After the domain-expiration incident, first confirm authoritative/public DNS, HTTPS on marketing/dashboard/API hosts, Proton mail records, and real collection/email delivery have recovered. A successful Railway deployment does not prove the public service is reachable. Record any resulting collection gap; do not interpret it as zero traffic.
- Compare deployed API, worker, dashboard, and hosted SDK release identities with the intended source revision. Verify schema head and that one worker owns scheduled reduction/forecasting.
- Inspect actual Solo and Standard purge settings, successful watermarks, purge timestamps, retained raw ages, database storage, and recent job failures. Do not blindly flip `FREE_RAW_PURGE_ENABLED` or shorten retention based on a stale checklist.
- Verify retained KPIs, breakdowns, and supported filtered trends load after purge on representative Solo and Standard sites.
- Record known historical gaps, imported replacements, and reporting-timezone cutovers without rewriting them.

**Done when:** there is a small release-evidence record identifying what is actually running and whether retention and scheduled processing are working. Production defects found here take priority over feature work.

### Step 1: Finalize Measurement And Privacy Behavior

1. Remove Standard noise for new publications with an explicit effective boundary and persisted publication/mechanism version. Reducer retries must not silently switch an already-published day between old and new mechanisms.
2. Remove DP-only clipping/projection and display suppression where they would change or hide observed counts. Audit all private report endpoints, not only the reducer: `/api/metrics` still has an SNR/value gate. The Solo `MIN_REPORTS_PER_WINDOW` reducer floor is already gone; the remaining use is in the frozen Pro path.
3. Preserve old published history. Do not claim to recover exact counts from noisy aggregates or purged raw data. Rebuild only complete retained raw days under an explicit, documented policy; distinguish these from historical releases that remain unchanged.
4. Update count variance/interval metadata so new observed counts do not retain a claim of DP uncertainty. Preserve forecast prediction intervals: they address a different uncertainty.
5. Consolidate metric definitions and fixtures across site totals, filtered reports, exports, and insights. Preserve the corrected session conversion rate. Document visitors as summed daily visitors over longer ranges, not period-wide deduplicated people. Keep definitions in docs, not a dashboard explainer panel.
6. Verify revenue semantics before presenting it as commerce reporting: consistent currency/unit handling, duplicate purchase submissions, and whether values include refunds. Do not imply a financial ledger, automatic currency conversion, or refund accounting that is not implemented.
7. Rewrite the privacy contract and public claim inventory. Be explicit that daily HMACs are short-lived pseudonymous processing identifiers, not "no stored identifiers." Daily output rotation is not proof that independent daily secrets are destroyed. Describe the real primary-retention and backup boundaries; no blanket anonymity or consent-exemption promises. Audit paths, referrers, attribution labels, event names, and custom payload fields for accidental personal data, including values submitted directly to ingestion without the SDK's sanitization. Test that disallowed data cannot survive in rollups, logs, or exports.
8. Record the LDP freeze in configuration, tests, docs, and product visibility. Preserve statistical gates for forecast/anomaly reliability, while keeping zero observed counts distinct from unavailable data.

**Done when:** repeated reduction is stable; small and zero counts are not hidden by privacy gates; history and plan changes preserve their publication contract; metric fixtures pass without adjusting results to match another vendor.

### Step 2: Make Reporting Scope And Dimensions Trustworthy

- **Hostname:** test root domain, `www`, and related subdomains with controlled visits. Reconcile site identity, self-referrals, hostname filters, and the legacy Solo-only hostname aggregate path. Compare Neurotypical Translator only with matched hostname/date/timezone scope. Do not assume the historical vendor gap has one proven cause.
- **Filters:** the [December 7 filtering pass](release_2026_12_07_filtering.md) fixes the four defects from the [December 3 review](filtering_accuracy_review.md): filters now reach supported breakdowns/comparisons, capabilities constrain selection, full visits determine session counts, and segment history has explicit coverage/versioning. Raw purge remains guarded. Pending release acceptance: migrate, deploy matching API/worker/dashboard, rebuild only complete retained raw days, and verify representative production filters. This is a bounded filter model, not arbitrary combinations: hourly filtered timing, site-wide Insights/forecasts/target pacing remain explicitly unavailable or hidden under filters. Older purged segment history cannot acquire corrected semantics; unfiltered publications remain intact.
- **Tables:** make the displayed count, share label, denominator, and bar length agree. A percentage bar should use that percentage, not the largest row. Do not present overlapping visitor memberships as a partition of unique visitors. Calculate shares before top-N truncation using the appropriate metric denominator.
- **Comparisons:** a failed or truncated prior-period lookup is unavailable, not zero or "New." Fetch the needed prior rows and preserve explicit partial/error states.
- **Geography:** implement country/region/city as one coherent pipeline, with stable geographic codes, unambiguous labels, unknown handling, durable aggregate fields, filters, and tests. Derive location from transient processing; do not add stored IPs or precise coordinates. Historical geography that was never retained cannot be reconstructed. Review sparse combinations of city, page, campaign, and conversion type alongside tenant access and export controls. No stored identifiers does not itself establish anonymity. This review does not silently reintroduce blanket count suppression; any necessary collection/generalization restriction must be explicit and approved before release.
- **Capacity:** measure geography/segment cardinality, retained storage growth, reducer memory/runtime, and filtered-query latency using representative traffic and long date ranges. Set acceptance budgets before testing. Use the results to decide whether the exposed filter model fits PostgreSQL; do not promise arbitrary combinations or move to ClickHouse without evidence.

**Done when:** controlled visits reconcile across the exposed reporting surfaces, shares and comparisons are mathematically honest, geography works end to end, and representative load checks meet agreed budgets. This is a substantive schema/reducer/reporting task, not a cosmetic pass.

### Step 3: Finish Forecast And Insight Reliability

- Return distinct forecast states for ready, insufficient history, insufficient signal, stale, and failed refresh. Do not show "needs 60 days" when the real issue is an operational failure. Preserve a usable early-model path only where its actual gates pass.
- Keep forecasting based on completed reporting days. Show today's actual-so-far without suggesting the forecast baseline limits observed traffic. Preserve prediction bands and chart anomaly markers; do not restore a prominent accuracy percentage or duplicate freshness labels.
- Distinguish a verified zero-traffic day from missing collection, failed reduction, and unavailable imported history before building the training calendar. `_daily_dataframe` currently fills every interior missing date with zero. Replace that assumption with coverage-aware handling; exclude or explicitly model unknown observations rather than silently inventing zeros. Test domain outages, restored backups, and partial imports as well as genuine zero days.
- Keep site-level forecasts out of filtered views unless a genuinely filtered model is available. Ad hoc multi-dimensional forecasting is not a launch dependency and must not be simulated by scaling a site forecast.
- Make deterministic insights use the selected period and scope, including existing channel, source/medium, campaign, device, geographic, and conversion evidence where coverage supports them. Use notes as customer-authored context. State measured contributions directly; do not turn correlation into an asserted external cause or fill gaps with generic speculation.
- Suppress unsupported explanations, not real counts. Aggregate-only imports can support a trend/forecast while lacking the dimensions needed to explain a change.
- Keep target pacing distinct from model-based attainment. `GoalsProgressCard` currently compares selected-period actuals with a prorated target; it does not predict month-end results. Verify calendar boundaries and incomplete-period pacing. A predicted period-end total must combine completed actuals with a forecast for the matching remaining period and metric. Do not fabricate conversion-type attainment from an all-conversions forecast, sum daily interval bounds into a claimed period-level confidence interval, or publish an uncomputed probability of reaching a target. Use existing pacing in launch examples unless a validated attainment calculation is actually shipped.

#### Predictive Quality Acceptance

Existing scoring is a starting point, not proof of forecast quality: `prophet_job.py` performs seven-day Prophet cross-validation and compares it with a recent rolling baseline on different scoring dates/horizons. The EWMA fallback stores that baseline score rather than a matched out-of-sample score of its own predictions. Some anomaly dates are excluded from scoring. Extend this work rather than claiming validation is absent or already complete.

- Use rolling-origin backtests with the same training cutoffs, target dates, and forecast horizons for Prophet, the actual fallback, a last-week/same-weekday baseline, and a trailing-average baseline. Fit preprocessing and anomaly handling only on each training portion; score genuine held-out spikes as well as normal days. Do not confuse an outage with a legitimate traffic spike.
- Cover representative customer volumes, sparse conversions/revenue, seasonal and irregular traffic, and each offered horizon (including 30/90 days if retained). Split imported/live history and measurement-version cutovers explicitly. A seven-day score must not certify a 90-day forecast.
- Record absolute error, signed bias, and an appropriately normalized error such as WAPE where its denominator is nonzero. Keep all-zero series explicit. Do not rely on MAPE alone or present `100 - MAPE` as a probability of accuracy.
- Measure empirical prediction-interval coverage and width by metric/horizon, including the fallback. The requested 80% interval is a nominal model setting, not evidence that held-out outcomes fall inside it 80% of the time. Record sample sizes and sampling uncertainty before making a calibration claim.
- Evaluate proposed model selection on later held-out cutoffs, not the same observations used to choose the winner. Prefer a simple baseline when it is more reliable; where no supported model has useful evidence, preserve observed reports and return an honest insufficient-signal state. Do not demand that Prophet beat every baseline on every site.
- Store a reproducible internal evaluation report with dataset provenance, model/configuration version, cutoffs, horizons, errors, coverage, runtime, and the release decision. Define acceptable error, bias, interval usefulness, and calibration tolerances before inspecting the final holdout. Use historical aggregate data and controlled fixtures; no added visitor retention is needed.

**Done when:** a stale worker, sparse metric, imported spike, outage, incomplete day, and filtered view each produce the right behavior without misleading copy; retained forecast horizons have recorded out-of-sample and interval-quality evidence against matched baselines. Target-pacing claims match the implemented calculation. No new forecasting engine or AI insight layer is required for this pass.

### Step 4: Build Imports On One Durable Job Pipeline

Build the asynchronous foundation first, then the GA4 connector, then the Plausible connector. Reuse current preview, overlap, access, and history safeguards.

- Persist import jobs, progress, checkpoints, retries, cancellation, and errors. Reduction and forecast refresh must run in the worker, not hold an HTTP request open. Retries must not duplicate accepted data or release a partially completed import as finished.
- Separate collection authentication from connector credentials. Use least-privilege provider access, protect credentials at rest, redact logs, and support disconnection. Include provider approval/configuration requirements in the rollout checklist rather than assuming they are already satisfied.
- Map supported aggregate metrics explicitly, with property/site selection, source, reporting timezone, date range, and provenance. Do not silently equate GA4 active users with Valid visitors or infer converted sessions from conversion-event totals.
- Preserve imported/live measurement boundaries and coverage in forecast inputs. Detect definition/timezone discontinuities rather than treating a provider switch as a business trend. Imports accelerate access to history; they do not make different providers' metrics identical.
- Keep durable import batch lineage and imported aggregate contributions so batch removal can target the correct data without depending on visitor-level raw records. Until that capability exists, retain the current honest rollback boundary; never imply a purged batch is fully reversible.
- Default to pre-install history. Preview conflicts; do not enable summing overlapping live and imported data as a "merge." An intentional replacement must be explicit, scoped, recoverable, and audited.
- Trigger forecast training after the validated import is committed. Historical imports reduce the cold-start wait; they do not guarantee a useful forecast for every sparse, discontinuous, or incompatible series.
- Use "Import historical data" as the main label, with GA4, Plausible, and CSV as source choices. Keep provider comparison/definition material in docs or FAQ, not warning links scattered through onboarding.

**Done when:** a customer can connect each provider, preview/import a representative history, survive a worker restart or provider error, inspect status, safely remove an eligible batch, and obtain either a current forecast or an accurate reason it is unavailable.

### Step 5: Prove Paid-Customer And Operational Readiness

These checks can be prepared while Steps 1-4 are built. Complete them before broad public launch:

- Run clean-browser Solo and Standard signup, checkout, return, installation verification, first data, login, and password recovery in an isolated Stripe sandbox. Observe genuine live paid subscriptions separately; do not manufacture live card transactions for testing. A coupon-only checkout is not proof of card charging. Confirm the marketing-site completion flow as part of the same customer journey; follow [the payment acceptance procedure](launch_operating_decisions.md#payment-acceptance-and-participation).
- Verify portal cancellation/payment updates, the approved extra-site charge, site limits, payment-failure grace, and retry/out-of-order webhook behavior. Use controlled test-mode scenarios for disruptive payment failures; do not deliberately interrupt real customer subscriptions. Public signup creates a new account and one site, so an existing-account cap bypass must be demonstrated before adding another gate.
- Keep the capacity-increase flow operationally explicit: request, customer approval of recurring price/effective date, Stripe update, webhook reconciliation. Validate the existing manual workflow instead of silently turning it into metered billing.
- Preserve strict dashboard origin checks and credential-less ingest CORS. Close any cookie-authenticated mutation gaps, including the missing-Origin policy and necessary server-to-server exceptions. Do not weaken protection to SameSite alone. Verify tenant boundaries and reset/session revocation.
- Persist worker/job health that the API can read after restarts. Reuse site/day reducer records; a durable replacement for the API's in-memory dictionary must also receive worker updates. Verify notifications for failed/stale reduction and forecasting, delivery failures, storage/headroom, and imports.
- Use the direct ops-alert path as canonical. Remove the legacy sidecar only after confirming no deployed dependency still uses it. Keep infrastructure health out of the main customer dashboard.
- Add external DNS/HTTPS reachability and certificate-expiry checks, domain auto-renew/payment verification, and registrar MFA/recovery procedures. At least one outage notification/recovery destination must not depend on `validanalytics.io` mail or the same API/worker being healthy. Verify registrar renewal dates after payment instead of assuming a deployment repairs a DNS outage.
- Complete an isolated backup restore drill, covering durable analytics, imports, accounts, targets, notes, and billing records. Confirm actual backup/PITR availability and retention rather than assuming Railway provides a particular recovery guarantee. Record recovery time/data-loss expectations and reconciliation steps after restore.
- For recovery from a broader provider/account failure, choose an encrypted backup copy in a separate administrative failure domain. A second permanently running analytics database is not required: an isolated temporary PostgreSQL instance can be the restore target. Primary raw purge and backup expiry must have truthful, separate policies.
- Extend existing tests around corrected math, filters/denominators, conversion coverage, import jobs, and ready/stale/error forecasts. Re-run SDK/mobile lifecycle, browser workflows, builds, and PostgreSQL checks on the production major version for the release candidate.

**Done when:** payment and recovery evidence is recorded, a restore succeeds, API/worker releases match, alerts reach the intended destination, and representative sites continue reporting correctly through reduction and purge.

### Step 6: Align The Website And Launch Evidence

- Update homepage, pricing, FAQ, terms/privacy material, docs, signup, and presentation notes from the implemented measurement contract. Stop selling Standard DP or an available LDP tier. Avoid claiming all sites can forecast immediately or that analytics proves off-site causes.
- Retain the forecasting/anomaly/decision-support positioning and the agreed Solo/Standard distinction. Lead with the business workflow: measure performance, understand the change, compare progress with targets, and plan the next period. Privacy remains a baseline benefit; accuracy and usefulness must carry the product demonstration. Do not lead with being cheaper or promise predictive quality with an unsupported accuracy number or tagline.
- Preserve sourced market-size research and speculative valuation notes in the business presentation, clearly separated from current product capabilities and validated operating results.
- Use real, approved examples with known dates, scope, and data provenance. Do not invent case-study outcomes or use repaired/imported history as if all of it was collected natively.
- Recruit a small initial cohort (for example, 5-8 marketing-led businesses or consultants) while implementation proceeds, not only at the end. Start with one repeatable weekly reporting/planning workflow, including representative lead-generation and publishing sites; validate commerce revenue before using that use case as proof. The feedback's audience-fit ratings are hypotheses, not customer evidence.
- Record the current tool/workflow, switching objection, acceptable setup effort, and whether a real forecast, explanation, or pacing result changes a decision or saves measurable reporting time. Track installation success, time to a useful report/forecast, voluntary repeat use, target/alert adoption, actual willingness to pay, support time, and infrastructure cost. Friends on coupons validate onboarding but not paid demand. Collect feedback with consent and avoid exporting visitor data for interviews.
- Set the pilot review window and success criteria before recruitment; review after several weekly reporting cycles. If usefulness is weak, record the specific failing workflow and make a bounded correction rather than reopening every tier or adding unrelated features. Maintain technical and commercial evidence separately: passing tests is not proof of product-market fit.

**Done when:** the public promise matches the shipped product, signup and installation are clear, and the release evidence supports taking paying customers without relying on manual database repairs for normal workflows.

## 5. Release Gates And Scope Boundaries

**Continued controlled beta:** current implemented flows may continue where production verification supports them; clearly identify unavailable connector/geography functionality. Step 0 and customer-data/payment/recovery risks cannot be excused as cosmetic work.

**Broad public launch:** Steps 1-6 meet their acceptance checks, including the intended geography and native imports scope. An explicit decision is required to launch with a narrower promise; do not quietly defer city or replace API imports with CSV.

**Deferred:** LDP development; persistent cross-day visitor tracking; Enterprise procurement features; funnels/journeys/recordings; browser/OS expansion; arbitrary segment forecasting; full frontend rewrite; a wholesale theme-token migration; and a warehouse move not justified by measured requirements. Shared-store rate limiting becomes required before multiple API replicas, not an untracked future assumption.

Extract components and improve dark-mode/accessibility only as needed for the affected workflows. Do not let broad refactoring become a launch gate.

## 6. What Is Needed From The Owner

- Confirm this direction and the historical-publication transition policy before the Standard measurement cutover.
- Provide appropriate test-property access and provider configuration for GA4/Plausible connections; use secure configuration, not secrets pasted into chat. Confirm the geography dataset/provider licence and budget.
- Participate in sandbox payment acceptance and confirm Stripe portal configuration. Validate live charge evidence when genuine customers buy, not through artificial real-card tests. Existing coupon tests remain useful but cover a different case.
- Choose/authorize backup storage and recovery retention, then approve the isolated restore drill. No second always-on database needs to be created now.
- Provide deployment access when needed and deploy the separately hosted marketing site in coordination with the product release. Confirm transactional email reaches real inboxes; a marketing CRM is not a prerequisite for password reset or ops alerts.
- Review final customer-facing privacy, terms, and commercial promises, obtaining legal review where needed. Enterprise-style assurances are not to be promised before delivery is possible.
- Recruit the initial validation cohort and agree on its reporting workflow and success criteria. Decide separately whether a limited Solo onboarding import should be tested; do not change entitlements or Stripe as an incidental consequence of this review.

The bounded Step 0/observed-publication work is deployed; the next reporting-reliability pass is implemented locally. Next, release and verify that pass, then complete the remaining measurement/scope and forecast-quality acceptance checks alongside authorized backup/payment operations. This is not another pricing exercise, a new Enterprise architecture, or a full dashboard redesign.

## 7. December 1 Review Decisions

- **Adopt:** matched forecast backtesting and interval calibration as release evidence, early customer validation alongside engineering, payload/sparse-geography privacy review, and business-decision positioning rather than price-led positioning.
- **Keep:** both native GA4 and Plausible connectors in the agreed public-launch scope; country/region/city together; LDP frozen; Enterprise, funnels, journeys, and a speculative warehouse migration deferred. Any narrower launch requires an explicit scope decision.
- **Keep:** metric definitions in docs. Do not add the suggested visitor-definition tooltip or explanatory dashboard copy against the owner's existing preference. Use accurate labels and precise documentation; do not call daily-summed visitors period-wide unique people.
- **Evaluate without changing:** a one-time Solo onboarding import could address forecast cold start without making ongoing imports a Solo feature. Test whether lack of history actually blocks adoption before approving that entitlement. If approved, specify permitted sources/history/metrics, durable eligibility and retry rules, cleanup/rollback, upgrade behavior, and support cost; do not implement a fragile browser-only "used once" flag. Standard retains additional forecast metrics, alerts, collaboration, sites, and capacity as upgrade reasons even if this acquisition experiment is later approved.
- **Do not treat as evidence:** qualitative scores, audience ratings, competitor subscriber totals/prices, and illustrative conversion projections. Recheck primary sources before publishing competitor claims; use real product/operating/customer evidence for our own claims. The review did not validate the deployment, cost model, or forecast quality.

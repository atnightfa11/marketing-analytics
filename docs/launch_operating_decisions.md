# Launch Operating Decisions

Prepared December 2, 2026. These are proposed operating choices and owner actions, not claims that storage, payments, or monitoring have been configured. The reporting-reliability code pass can be completed independently.

## Owner Decisions

| Decision | Recommended starting point | What approval enables |
| --- | --- | --- |
| Independent recovery storage | A private Amazon S3 bucket in a separately secured AWS account, in an approved US region; keep production Postgres on Railway | Account/bucket setup and a scoped backup uploader. No second always-on database is needed. |
| Backup retention | 14 daily copies and 8 weekly copies, with explicit expiry | A scheduled backup job and storage lifecycle policy. Full backups can retain purged raw processing material for up to roughly eight weeks; approve and disclose this separately from primary raw retention. |
| Recovery objectives | Initially target at most 24 hours of data loss and recovery within 4 hours | An internal recovery plan and measured restore drills. These are proposed targets, not a customer SLA or proven guarantee. |
| Spending | Approve a backup budget and alert threshold; a $10/month alert is a reasonable initial control, not a cost estimate or automatic spending cap | Storage setup without an open-ended infrastructure commitment. Confirm actual storage, requests, transfer, and key-management costs before purchase. |
| Recovery ownership | Heather owns account recovery; MFA and a recovery/alert address independent of `validanalytics.io` | Recovery that still works during a domain, email, or Railway outage. Never store the sole decryption/recovery key in Railway. |
| Billing operations | Keep the existing 7-day failed-payment grace; no unapproved capacity charges; record any complimentary account explicitly | A written support procedure and sandbox acceptance checks, not new prices. Confirm Stripe retry/customer-email settings match this policy. |

After grace expires, current code restricts paid entitlements and stops collection for the unpaid subscription. It does not grant unlimited free ongoing collection. Existing history is not deleted by the billing-state transition. Explain this policy in customer billing/support material before broad launch.

## Backup Setup And Participation

Allow about 20-30 minutes for account/region/retention decisions and MFA setup; scheduling and restore verification are separate engineering work.

1. Authorize the provider, account, region, budget alert, and retention. An existing independently secured AWS account is fine. Do not create a second production database.
2. Provide access through an approved credential store or environment configuration, not chat. Separate the upload identity from the operator's restore identity; use a bucket-scoped role, no public access, TLS, and encryption. Prefer a writer that cannot delete existing backups and bucket-managed expiration rather than broad delete credentials on the application.
3. Configure daily backups and weekly retention classes, verify checksums/completion, and alert on failure or a stale last-success timestamp. S3 encrypts new objects by default; this does not replace access controls or a recovery-key plan. [S3 encryption documentation](https://docs.aws.amazon.com/AmazonS3/latest/userguide/default-bucket-encryption.html).
4. Configure expiry for every retained copy. With versioning, expiring the current object is not enough: old versions and delete markers need deliberate lifecycle rules. Verify deletion behavior and incomplete-upload cleanup. [S3 lifecycle documentation](https://docs.aws.amazon.com/AmazonS3/latest/userguide/intro-lifecycle-rules.html).
5. Separately inspect and record Railway's actual scheduled backup and PITR settings, retention, and restore options. Do not infer that these are enabled from the plan name. [Railway backup documentation](https://docs.railway.com/volumes/backups).
6. Approve a temporary isolated restore using the copied backup. Compare recorded table counts and analytics totals; validate account authorization and report reads with staging-only credentials. Keep billing, collection, scheduled jobs, and outbound email disabled. Record restore duration and any gap against the recovery targets, then remove the temporary instance.

The December 2 production-copy local restore passed, but does not prove scheduled backups, PITR, off-provider recovery, or a four-hour recovery objective. See [the backup runbook](ops_backup_restore.md). Review/remove the temporary manual backup by December 16 unless an explicitly documented retention extension is required.

`scripts/backup_db.sh` is a legacy helper, not an approved launch backup job: it uses a 30-day prune loop rather than the proposed daily/weekly policy, places an unencrypted dump in `/tmp`, and lacks independent stale-backup monitoring. Do not schedule it unchanged. Harden and test the backup implementation after storage authorization; no new storage or upload was created in this reporting pass.

## Payment Acceptance And Participation

Correction to older checklists: do not make artificial live charges with a real card to test the integration. Stripe directs integration testing to sandbox/test keys and prohibits live-mode tests using real payment details. [Stripe testing guidance](https://docs.stripe.com/testing).

Allow about 30-45 minutes for the initial interactive sandbox walkthrough. The engineering checks around renewal/failure recovery may take longer.

1. Select a Stripe sandbox and configure a separate test environment, test prices, webhook secret, and portal configuration. Never replace the live API/worker keys or connect test billing to production customer records. Sandbox price/configuration IDs are separate from live IDs.
2. Walk through Solo and Standard signup with Stripe's test payment details. Verify the returned dashboard, installation instructions, subscription/customer linkage, and webhook-confirmed plan. Solo stays internal `free` but has an active paid subscription. A coupon-only checkout remains useful evidence but does not exercise charging.
3. Exercise portal payment updates/cancellation, additional-site approval and its $5 recurring line item, failed payment, grace expiry, recovery, duplicate/out-of-order webhook delivery, and approved capacity changes in the sandbox. Use Stripe's [Billing testing tools](https://docs.stripe.com/billing/testing) where appropriate. Do not deliberately fail a real customer's payment or cancel their subscription for testing.
4. Read-only live preflight: confirm live prices, webhook destination/signature configuration, portal return URL, tax/receipt/support settings, and app configuration. Do not submit a live charge merely to complete a checklist.
5. When genuine paying customers subscribe, record the actual successful charge/invoice, webhook receipt, correct entitlement, and completion flow for each sold plan. The customer knowingly approves the real subscription and enters their own payment details directly in Stripe Checkout. This live evidence stays pending until real purchases occur; do not manufacture it with self-charges and refunds.

Owner participation is selecting/accessing the sandbox and portal, confirming billing policy, doing the customer-facing walkthrough, and approving any genuine business transaction. No card numbers, passwords, or Stripe secrets need to be shared in chat. This code pass neither charges customers nor changes Stripe configuration.

## What Can Continue Without These Decisions

Local code fixes, synthetic backend/browser tests, PostgreSQL migration rehearsals, documentation, and read-only release preparation. Scheduled external backups, storage spending, a production restore, billing changes, and the next deployment require their own authorization. Keep geography and native import work in the agreed public-launch plan; this checklist does not silently remove them.

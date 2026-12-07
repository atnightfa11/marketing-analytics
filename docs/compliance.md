# Privacy Implementation Notes And Notice Draft

These notes describe the code, not a completed DPIA, legal opinion, or certification. Deployment and infrastructure retention must be verified separately. The authoritative table-level boundary is the [privacy data contract](privacy_data_contract.md).

## Implemented Collection Boundary

- **Purpose:** aggregate marketing reports, anomaly detection, and forecasts. Privacy safeguards are a baseline, not a promise that one paid tier is anonymous.
- **Visitor collection:** the SDK does not set visitor tracking cookies or persistent browser identifiers. It honors DNT/GPC by default; the December 3 IP-handling work does not change that behavior. Dashboard authentication uses a separate first-party HttpOnly cookie.
- **Short-lived identity:** Solo and Standard use site/reporting-day-scoped `standard-id-v3` HMACs from transient IP/UA and optional timezone input. These are pseudonymous processing identifiers, not proof of anonymity. Daily output rotation does not imply daily destruction of the underlying persistent secret. Sessions use event timestamps and the configured inactivity timeout.
- **Payload minimization:** page URLs exclude attribution/click-id parameters; attribution labels are captured separately. Paid click-id values are not intended stored fields. Raw request IP and full User-Agent are not copied into analytics rows. URL paths, campaign labels, custom event fields, and direct ingest payloads still require the payload-minimization review in the commercial readiness plan; do not assume all user-supplied text is non-identifying.
- **Reporting:** new Solo and Standard days use `observed-v1`, without added DP noise or privacy-based display thresholds. Historical Standard days retain their recorded publication method. The DP/LDP machinery is frozen for possible future work, not offered or described as product-wide protection. Forecast intervals and statistical reliability gates are distinct from DP.

## Operational Boundary

- Request IP is transiently needed for identity, local country lookup where configured, IP-block checks, and abuse protection. The shared resolver uses configured ingress trust rather than arbitrary forwarded headers.
- In-memory rate-limit keys are process-keyed digests, distinct from visitor HMACs, bounded and expired after the relevant inactivity window. Request limits are still per process; shared storage is required before relying on them across multiple API replicas.
- The December 3 code removes IP labels from the rate-limit Prometheus counter. That does not remove historical scrapes or provider access logs. Review their actual retention and access controls independently; do not claim that no system anywhere stores IP addresses.
- Customer-entered IP/CIDR exclusion rules, account details, alert email recipients, and billing records are separate operational data. They are not visitor analytics and have their own access/deletion requirements.
- Short-lived signed upload tokens, origin checks, replay protection, tenant authorization, dashboard cookie/CSRF protections, and protected monitoring remain in place. Rate-limit state and telemetry are not inputs to visitor counts.

## Retention And Legal Review

Raw analytics rows are processing material. Purge requires successful reduction and the configured retention window (`RAW_REPORT_RETENTION_HOURS`, default 72 hours after reduction). Solo/internal `free` additionally uses `FREE_RAW_PURGE_ENABLED`. Both plans retain durable aggregate history while subscribed; cancellation/deletion rules are separate. Copies in backups and monitoring can outlive primary raw rows and need explicit retention policies.

Cookie-free collection and HMAC pseudonymization do not by themselves establish a lawful basis, anonymity, or an exemption from consent requirements. Review actual purposes, jurisdiction, customer configuration, provider contracts, access logs, and backup policy before publishing legal claims. These notes do not change the SDK's DNT/GPC defaults.

## Customer Notice Draft

> Valid measures website activity without visitor tracking cookies or persistent browser identifiers. It uses transient request information to derive daily, site-scoped pseudonymous identifiers and coarse reporting dimensions. Short-lived processing records are reduced to aggregate reports and deleted under our retention policy. Reports support performance monitoring, forecasts, and anomaly alerts. By default, the tracking SDK honors Do Not Track and Global Privacy Control signals. Dashboard account, security, billing, and backup data are handled separately under their stated policies.

This draft requires an approved retention schedule and legal review before publication. Do not market current Standard reporting as differentially private, promise irreversible anonymity, or describe the IP-handling patch as deleting existing monitoring/log history.

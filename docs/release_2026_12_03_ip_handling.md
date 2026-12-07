# December 3 IP-Handling Hardening

Status: implemented and tested locally; not deployed by this work. No database migration, SDK replacement, or dashboard build is required. Do not rotate `SESSION_HMAC_SECRET` for this release.

## Changes

- Remove the `ip` label from `requests_rate_limited_total`; retain `site_id` counts.
- Replace raw-IP rate-limit dictionary keys with per-limiter process-keyed digests for ingestion, bootstrap, login, signup, and password recovery. Bound keys/attempts and run periodic idle expiry. This is still per-process protection, not shared-store limiting.
- Use one configured client-IP resolver. `CLIENT_IP_SOURCE=auto` selects `railway` when `RAILWAY_ENVIRONMENT` or `RAILWAY_ENVIRONMENT_NAME` is present, otherwise `direct`. Explicit values override that choice.
- Railway mode accepts exactly one valid `X-Real-IP`. Missing, invalid, combined, or duplicate values fail with 400. It ignores `CF-Connecting-IP`, `True-Client-IP`, `X-Forwarded-For`, and `Forwarded` rather than guessing a trusted chain. Direct mode uses the ASGI client address.

The analytics HMAC formula/version, secret, prefix lengths, site/reporting-day scope, timezone/UA inputs, metric definitions, and raw purge rules are unchanged. For an unchanged legitimate client IP, the derived identity is unchanged. Correcting a previously spoofed or wrongly selected client IP can change deduplication, local country lookup, and IP-block/rate-limit outcomes; this is intentional, not a promise that every published number will remain identical. DNT/GPC defaults are unchanged.

## Deployment Preconditions

Railway documents [`X-Real-IP` as its client-IP header](https://docs.railway.com/networking/public-networking/specs-and-limits). The implementation relies on Railway HTTP ingress supplying that header and on the private environment being a trusted boundary. Merely naming a header is not authentication on an arbitrary network.

1. Confirm the API is reached through Railway HTTP ingress and has no public TCP proxy/direct listener bypass. Treat other services in the Railway private environment as trusted callers, or isolate them. Do not use Railway mode on a generic publicly reachable server.
2. Confirm the runtime Railway environment variables exist, or explicitly set `CLIENT_IP_SOURCE=railway` on the API. Local tests use `direct`. Outside Railway, configure a known reverse proxy/ASGI trust list before using the ASGI client address; do not trust all forwarded senders with `FORWARDED_ALLOW_IPS=*` on an exposed listener.
3. In a controlled edge check, verify the delivered header is a single client IP and cannot be replaced by client-supplied forwarding headers. Check IPv4/IPv6 as applicable. Do not add an unauthenticated header-echo/debug endpoint or log visitor IPs to do this. Unit tests validate application selection, not the deployed edge's overwrite behavior.
4. Deploy the API and verify dashboard login, SDK bootstrap, and accepted events on an authorized test site. Watch 400/429 rates, last-event freshness, and known IP-block behavior. Internal collection callers must supply the trusted edge field when using Railway mode; do not replace missing IPs with the shared proxy address.
5. Confirm Prometheus no longer exports an `ip` label for this counter. Update external queries grouped by `ip` to site-level queries. Existing scrape history and provider logs need their own retention/deletion review.

The worker does not resolve visitor request IPs. It can be released from the same commit for code parity, but it needs no new identity setting or secret for this change. Existing historical aggregates and processing rows are not rewritten.

## Verification

- `.venv/bin/pytest server/tests -q`: **214 passed**, with existing FastAPI/Pydantic deprecation warnings.
- Focused tests cover spoofed forwarding headers, IPv4/IPv6, invalid/missing/duplicate Railway headers, opaque bounded rate-limit state, idle cleanup, IP-free monitoring, IP-block enforcement, and unchanged daily identity/dimensions for Solo and Standard fixtures.
- Purge/filter tests verify supported stored combinations on both plans. The separate [filtering review](filtering_accuracy_review.md) records open reporting defects, not fixes shipped in this patch.

No production ingress smoke, PostgreSQL restore drill, or deployment was performed for this release. Limiter capacity is 10,000 active keys per instance; new keys receive the usual 429 at capacity. Shared-store limits remain required before multi-replica scale.

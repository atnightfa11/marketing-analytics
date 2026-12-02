"""Versioned reporting methods, independent of the customer's current tier."""

OBSERVED_V1 = "observed-v1"
LEGACY_OBSERVED_V1 = "legacy-observed-v1"
STANDARD_DP_V1 = "standard-dp-v1"
PRO_LDP_V1 = "pro-ldp-v1"
PUBLICATION_MECHANISMS = {OBSERVED_V1, LEGACY_OBSERVED_V1, STANDARD_DP_V1, PRO_LDP_V1}
OBSERVED_SESSION_METRICS = {"observed_sessions", "converted_sessions"}
ENGAGEMENT_METRICS = {"bounced_sessions", "visit_duration_seconds"}


def legacy_publication_mechanism(plan: str) -> str:
    return {"standard": STANDARD_DP_V1, "pro": PRO_LDP_V1}.get(plan, LEGACY_OBSERVED_V1)


def window_publication_mechanism(row) -> str:
    if row.publication_mechanism:
        return row.publication_mechanism
    if row.metric in OBSERVED_SESSION_METRICS:
        return OBSERVED_V1
    if row.metric in ENGAGEMENT_METRICS:
        return LEGACY_OBSERVED_V1
    return legacy_publication_mechanism(row.plan)

from __future__ import annotations

import ipaddress

from fastapi import HTTPException, Request

from .config import get_settings

settings = get_settings()


def parse_ip_candidate(raw_value: str | None) -> str | None:
    if not isinstance(raw_value, str):
        return None
    candidate = raw_value.strip().strip('"')
    if not candidate or candidate.lower() == "unknown":
        return None
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1:candidate.index("]")]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        pass
    if candidate.count(":") == 1 and "." in candidate:
        host, _, port = candidate.rpartition(":")
        if port.isdigit():
            try:
                return str(ipaddress.ip_address(host))
            except ValueError:
                pass
    return None


def resolve_client_ip(request: Request) -> str:
    if settings.client_ip_source() == "railway":
        # Railway's HTTP edge supplies X-Real-IP. Private-network callers are
        # inside this trust boundary; never expose this listener via a TCP proxy.
        values = request.headers.getlist("x-real-ip")
        if len(values) == 1:
            try:
                return str(ipaddress.ip_address(values[0].strip()))
            except ValueError:
                pass
        # Falling back to the proxy IP would silently merge unrelated visitors.
        raise HTTPException(400, "A valid edge client IP is required")
    return parse_ip_candidate(request.client.host if request.client else None) or "unknown"

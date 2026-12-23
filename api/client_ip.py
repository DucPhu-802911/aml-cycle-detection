"""The caller's address, for per-IP rate limits."""
from __future__ import annotations

import ipaddress
import os

from fastapi import HTTPException, Request

from .scorer import SlidingWindowRateLimiter

# Every /api/v1 call costs a database or Supabase Auth lookup, also with a made-up key or token. A tenant's own
# limit is per key (60 a minute); this one only stops a single address from flooding those lookups.
v1_limiter = SlidingWindowRateLimiter(max_requests=240, window_seconds=60)


def client_ip(request: Request) -> str:
    """The rate-limit key: an address the caller cannot choose.

    Render puts Cloudflare in front of every public web service. X-Forwarded-For is only appended to there, so
    its first entry is the caller's to invent and its last one is a rotating proxy; and Render sets
    FORWARDED_ALLOW_IPS=*, which makes uvicorn copy that first entry into request.client. CF-Connecting-IP is
    the address Cloudflare saw, and Cloudflare answers 403 to a caller that sends its own
    (https://render.com/articles/host-pocketbase-on-render). Anywhere else no header is trusted.
    """
    if os.environ.get("RENDER") == "true":
        raw = request.headers.get("cf-connecting-ip", "").strip()
    else:
        raw = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return "unknown"  # one shared bucket: never a value to rotate
    if ip.version == 6 and ip.ipv4_mapped is None:
        return str(ipaddress.ip_network((ip, 64), strict=False))  # one IPv6 customer holds a whole /64
    return str(ip)


async def limit_v1_calls(request: Request) -> None:
    """Router dependency: 429 before any lookup once an address exceeds v1_limiter."""
    allowed, retry_after = v1_limiter.check(client_ip(request))
    if not allowed:
        raise HTTPException(status_code=429, detail="Too many requests from this address.",
                            headers={"Retry-After": str(retry_after)})

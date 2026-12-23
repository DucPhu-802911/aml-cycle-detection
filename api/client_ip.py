"""The caller's address, for per-IP rate limits."""
from __future__ import annotations

import ipaddress
import os

from fastapi import Request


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

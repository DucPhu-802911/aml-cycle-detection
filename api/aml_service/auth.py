"""Analyst authentication: a Supabase Auth access token (Bearer) identifies the user.

The token is checked server-side against Supabase Auth `/auth/v1/user` on the AML project
(`AML_SUPABASE_URL`, with `AML_SUPABASE_ANON_KEY` as the apikey). The user's role in a tenant comes
only from `tenant_members`, through `aml_my_memberships`, never from token metadata.
"""
from __future__ import annotations

import os
import uuid
from typing import Callable

from fastapi import HTTPException

Verifier = Callable[[str], str]  # access token -> user id (uuid string); raises HTTPException

_VERIFIER: Verifier | None = None


def _supabase_verify(token: str) -> str:
    import httpx

    url = os.environ.get("AML_SUPABASE_URL", "").strip().rstrip("/")
    key = os.environ.get("AML_SUPABASE_ANON_KEY", "").strip()
    if not url or not key:
        raise HTTPException(status_code=503, detail="Sign-in is not configured on this server.")
    try:
        resp = httpx.get(f"{url}/auth/v1/user", headers={"apikey": key, "Authorization": f"Bearer {token}"}, timeout=10.0)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="The sign-in service is unreachable.") from exc
    if resp.status_code in (401, 403):
        raise HTTPException(status_code=401, detail="Invalid or expired sign-in token.")
    if resp.status_code >= 300:
        raise HTTPException(status_code=503, detail="The sign-in service returned an error.")
    try:
        user_id = str(uuid.UUID(str(resp.json().get("id"))))
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="The sign-in service returned no user id.") from exc
    return user_id


def set_verifier(verifier: Verifier | None) -> None:
    """Install a token verifier (tests) or restore the Supabase Auth one (None)."""
    global _VERIFIER
    _VERIFIER = verifier


def user_from_authorization(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Sign in first (Authorization: Bearer <access token>).")
    token = authorization[7:].strip()
    # Bearer tokens are printable ASCII without spaces; anything else is a bad token (401), not a 500/503.
    if not token or len(token) > 4096 or any(not ("\x21" <= ch <= "\x7e") for ch in token):
        raise HTTPException(status_code=401, detail="Invalid sign-in token.")
    return (_VERIFIER or _supabase_verify)(token)

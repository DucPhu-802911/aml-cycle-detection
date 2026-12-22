"""Onboard a tenant of the monitoring service: create it, issue an API key, add analysts/reviewers.

    python scripts/aml_onboard.py --tenant NeoViet360 --currency VND --key-label prod \
        --member <supabase-user-uuid>:analyst --member <uuid>:reviewer

The database is reached like the API: AML_SUPABASE_URL + AML_SUPABASE_SERVICE_ROLE_KEY (PostgREST), or
AML_DATABASE_URL (direct, as service_role). The API key is printed once and only its SHA-256 is stored;
whoever runs this must hand it to the tenant over a secure channel.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import secrets
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.aml_service.repo import Repo, get_repo  # noqa: E402

_PREFIX_RE = re.compile(r"^[A-Za-z0-9_]{6,16}$")


def new_api_key(prefix: str) -> tuple[str, str]:
    """(plain key, sha256 hex). The plain key matches the format the API accepts."""
    if not _PREFIX_RE.fullmatch(prefix):
        raise ValueError("prefix must be 6 to 16 letters, digits or underscores")
    key = f"amlk_{prefix}_{secrets.token_urlsafe(32)}"
    return key, hashlib.sha256(key.encode()).hexdigest()


class OnboardingError(RuntimeError):
    """A step failed after the tenant existed; carries the tenant id so the run can be resumed."""

    def __init__(self, message: str, tenant_id: str | None):
        super().__init__(message)
        self.tenant_id = tenant_id


_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ROLES = ("analyst", "reviewer", "admin")


def validate(tenant: str, currency: str, members: list[tuple[str, str]], prefix: str | None,
             tenant_id: str | None) -> list[tuple[str, str]]:
    """Check every input before anything is written, so a typo never leaves a half-onboarded tenant."""
    if tenant_id is not None:
        tenant_id = str(uuid.UUID(tenant_id))
    elif not (1 <= len(tenant.strip()) <= 120):
        raise ValueError("tenant name must be 1 to 120 characters")
    if not _CURRENCY_RE.fullmatch(currency):
        raise ValueError("currency must be an ISO 4217 code such as VND")
    if prefix is not None and not _PREFIX_RE.fullmatch(prefix):
        raise ValueError("prefix must be 6 to 16 letters, digits or underscores")
    checked = []
    for user_id, role in members:
        if role not in _ROLES:
            raise ValueError(f"role must be one of {', '.join(_ROLES)}")
        checked.append((str(uuid.UUID(user_id)), role))
    return checked


def onboard(repo: Repo, tenant: str, currency: str, key_label: str, members: list[tuple[str, str]],
            prefix: str | None = None, tenant_id: str | None = None) -> dict:
    """Create the tenant (unless tenant_id is given), add members, then issue one key.

    Members go in before the key (adding a member is an upsert, so a rerun with --tenant-id is safe) and the
    key is the last write: if anything fails, no live key exists that nobody has seen.
    """
    members = validate(tenant, currency, members, prefix, tenant_id)
    prefix = prefix or ("k" + secrets.token_hex(4))
    key, digest = new_api_key(prefix)
    if tenant_id is None:
        try:
            tenant_id = str(repo.call("aml_create_tenant", {"p_name": tenant.strip(), "p_base_currency": currency}))
        except Exception as exc:
            raise OnboardingError(f"{type(exc).__name__}: {exc}", None) from exc
    try:
        for user_id, role in members:
            repo.call("aml_add_member", {"p_tenant_id": tenant_id, "p_user_id": user_id, "p_role": role})
        repo.call("aml_create_api_key", {"p_tenant_id": tenant_id, "p_prefix": prefix, "p_key_sha256": digest,
                                         "p_label": key_label})
    except Exception as exc:
        raise OnboardingError(f"{type(exc).__name__}: {exc}", tenant_id) from exc
    return {"tenant_id": tenant_id, "api_key": key, "key_prefix": prefix, "members": members}


def _member(value: str) -> tuple[str, str]:
    user, _, role = value.partition(":")
    try:
        user = str(uuid.UUID(user))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("member must be <user-uuid>:analyst|reviewer|admin") from exc
    if role not in _ROLES:
        raise argparse.ArgumentTypeError("member must be <user-uuid>:analyst|reviewer|admin")
    return user, role


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tenant", required=True)
    ap.add_argument("--tenant-id", help="issue a key for an existing tenant instead of creating one")
    ap.add_argument("--currency", default="VND")
    ap.add_argument("--key-label", default="default")
    ap.add_argument("--member", action="append", type=_member, default=[])
    args = ap.parse_args(argv)
    try:
        out = onboard(get_repo(), args.tenant, args.currency, args.key_label, args.member, tenant_id=args.tenant_id)
    except ValueError as exc:
        ap.error(str(exc))
    except OnboardingError as exc:
        print(f"onboarding stopped: {exc}", file=sys.stderr)
        if exc.tenant_id is None:
            print("no tenant was created and no API key was issued; rerun the same command", file=sys.stderr)
        else:
            print(f"tenant_id: {exc.tenant_id} (no API key was issued; rerun with --tenant-id {exc.tenant_id})",
                  file=sys.stderr)
        return 1
    print(f"tenant_id: {out['tenant_id']}")
    print(f"api_key (shown once, store it in the tenant's secret store): {out['api_key']}")
    for user, role in out["members"]:
        print(f"member: {user} as {role}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

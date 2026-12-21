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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.aml_service.repo import Repo, get_repo  # noqa: E402

_PREFIX_RE = re.compile(r"^[A-Za-z0-9_]{6,16}$")


def new_api_key(prefix: str) -> tuple[str, str]:
    """(plain key, sha256 hex). The plain key matches the format the API accepts."""
    if not _PREFIX_RE.match(prefix):
        raise ValueError("prefix must be 6 to 16 letters, digits or underscores")
    key = f"amlk_{prefix}_{secrets.token_urlsafe(32)}"
    return key, hashlib.sha256(key.encode()).hexdigest()


def onboard(repo: Repo, tenant: str, currency: str, key_label: str, members: list[tuple[str, str]],
            prefix: str | None = None, tenant_id: str | None = None) -> dict:
    """Create the tenant (unless tenant_id is given), issue one key and add members."""
    if tenant_id is None:
        tenant_id = str(repo.call("aml_create_tenant", {"p_name": tenant, "p_base_currency": currency}))
    prefix = prefix or ("k" + secrets.token_hex(4))
    key, digest = new_api_key(prefix)
    repo.call("aml_create_api_key", {"p_tenant_id": tenant_id, "p_prefix": prefix, "p_key_sha256": digest,
                                     "p_label": key_label})
    for user_id, role in members:
        repo.call("aml_add_member", {"p_tenant_id": tenant_id, "p_user_id": user_id, "p_role": role})
    return {"tenant_id": tenant_id, "api_key": key, "key_prefix": prefix, "members": members}


def _member(value: str) -> tuple[str, str]:
    user, _, role = value.partition(":")
    if role not in ("analyst", "reviewer", "admin"):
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
    out = onboard(get_repo(), args.tenant, args.currency, args.key_label, args.member, tenant_id=args.tenant_id)
    print(f"tenant_id: {out['tenant_id']}")
    print(f"api_key (shown once, store it in the tenant's secret store): {out['api_key']}")
    for user, role in out["members"]:
        print(f"member: {user} as {role}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

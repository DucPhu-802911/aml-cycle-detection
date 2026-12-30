"""Independent data-access layer for continuous detection (same call(fn, args) interface).

Supports:
  - PostgrestRepo: calls Supabase PostgREST RPCs with AML_SUPABASE_URL and AML_SUPABASE_SERVICE_ROLE_KEY.
  - PsycopgRepo: calls the same SECURITY DEFINER RPCs over PostgreSQL as service_role (tests/local).
"""
from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

_TAG_STATUS = {
    "AML_VALIDATION": 422,
    "AML_CONFLICT": 409,
    "AML_FORBIDDEN": 403,
    "AML_NOT_FOUND": 404,
}
_TAG_RE = re.compile(r"\[(AML_[A-Z_]+)\]\s*(.*)", re.S)


class RepoError(Exception):
    """A tagged database error, or an unavailable backend (status 503)."""

    def __init__(self, status: int, message: str, tag: str | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.tag = tag


def _from_db_message(message: str) -> RepoError:
    m = _TAG_RE.search(message or "")
    if m and m.group(1) in _TAG_STATUS:
        return RepoError(_TAG_STATUS[m.group(1)], m.group(2).strip().splitlines()[0], m.group(1))
    return RepoError(503, "The monitoring database rejected the request.")


class Repo(Protocol):
    def call(self, fn: str, args: dict[str, Any]) -> Any: ...


def _jsonable(value: Any) -> Any:
    """JSON-ready RPC arguments: datetimes, UUIDs and Decimals (also inside lists/dicts) become strings."""
    import uuid as _uuid
    from decimal import Decimal as _Decimal

    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (_uuid.UUID, _Decimal)):
        return str(value)
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    return value


class PostgrestRepo:
    """Calls SECURITY DEFINER functions via Supabase PostgREST using the service-role key."""

    def __init__(self, url: str, service_key: str, timeout_s: float = 30.0):
        import httpx

        self._base = url.rstrip("/") + "/rest/v1/rpc/"
        self._client = httpx.Client(
            timeout=timeout_s,
            # Opening the connection only: a request that was sent is never repeated.
            transport=httpx.HTTPTransport(retries=4),
            headers={
                "apikey": service_key,
                "Authorization": f"Bearer {service_key}",
                "Content-Type": "application/json",
            },
        )

    def call(self, fn: str, args: dict[str, Any]) -> Any:
        import httpx

        if not re.fullmatch(r"aml_[a-z_]+", fn):
            raise ValueError(f"not an AML function: {fn}")
        payload = json.dumps({k: _jsonable(v) for k, v in args.items()})
        try:
            resp = self._client.post(self._base + fn, content=payload)
        except httpx.HTTPError as exc:
            raise RepoError(503, f"Monitoring database unreachable: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
                message = str(body.get("message") or body)
            except ValueError:
                message = resp.text
            raise _from_db_message(message)
        return json.loads(resp.text, parse_float=Decimal) if resp.content else None

    def close(self) -> None:
        self._client.close()


class PsycopgRepo:
    """Calls SECURITY DEFINER functions directly over PostgreSQL as service_role."""

    def __init__(self, dsn: str):
        import psycopg

        try:
            self._conn = psycopg.connect(dsn, autocommit=True, connect_timeout=10)
            self._conn.execute("set role service_role")
        except psycopg.Error as exc:
            raise RepoError(503, "Monitoring database unreachable.") from exc
        self._lock = threading.Lock()

    def call(self, fn: str, args: dict[str, Any]) -> Any:
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb

        if not re.fullmatch(r"aml_[a-z_]+", fn):
            raise ValueError(f"not an AML function: {fn}")
        params = {
            k: (Jsonb(v) if isinstance(v, (dict, list)) else v)
            for k, v in args.items()
        }
        if params:
            named = sql.SQL(", ").join(
                sql.SQL("{} => {}").format(sql.Identifier(k), sql.Placeholder(k)) for k in params
            )
            query = sql.SQL("select * from {}({})").format(sql.Identifier(fn), named)
        else:
            query = sql.SQL("select * from {}()").format(sql.Identifier(fn))
        with self._lock:
            try:
                cur = self._conn.execute(query, params)
                cols = [c.name for c in cur.description] if cur.description else []
                rows = cur.fetchall() if cur.description else []
            except psycopg.Error as exc:
                raise _from_db_message(str(exc)) from exc
        if len(cols) == 1 and cols[0] == fn:
            return rows[0][0] if rows else None
        return [dict(zip(cols, r)) for r in rows]

    def close(self) -> None:
        self._conn.close()


def get_repo() -> Repo:
    """Build a repository from environment variables.

    Uses AML_SUPABASE_URL + AML_SUPABASE_SERVICE_ROLE_KEY (PostgREST) when set,
    otherwise AML_DATABASE_URL (direct PostgreSQL).
    """
    url = os.environ.get("AML_SUPABASE_URL", "").strip()
    key = os.environ.get("AML_SUPABASE_SERVICE_ROLE_KEY", "").strip()
    dsn = os.environ.get("AML_DATABASE_URL", "").strip()
    if url and key:
        return PostgrestRepo(url, key)
    if dsn:
        return PsycopgRepo(dsn)
    raise RepoError(
        503,
        "Detection database is not configured (set AML_SUPABASE_URL + AML_SUPABASE_SERVICE_ROLE_KEY or AML_DATABASE_URL).",
    )

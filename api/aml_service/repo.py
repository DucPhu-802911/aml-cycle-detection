"""Data access for the monitoring service: the SECURITY DEFINER functions of supabase/migrations.

Two interchangeable backends:
- ``PostgrestRepo`` calls the functions through Supabase PostgREST with the service-role key
  (production, on Render). It needs ``AML_SUPABASE_URL`` and ``AML_SUPABASE_SERVICE_ROLE_KEY``.
- ``PsycopgRepo`` calls the same functions over a direct connection that switches to the
  ``service_role`` role, which gives it the same privileges. Tests and local runs use it.

Database errors carry a tag ([AML_VALIDATION], [AML_CONFLICT], ...) that maps to an HTTP status.
"""
from __future__ import annotations

import json
import os
from decimal import Decimal
import re
import threading
from datetime import datetime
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
    def __init__(self, url: str, service_key: str, timeout_s: float = 20.0):
        import httpx

        self._base = url.rstrip("/") + "/rest/v1/rpc/"
        self._client = httpx.Client(
            timeout=timeout_s,
            # Opening the connection only: a request that was sent is never repeated.
            transport=httpx.HTTPTransport(retries=2),
            headers={"apikey": service_key, "Authorization": f"Bearer {service_key}", "Content-Type": "application/json"},
        )

    def call(self, fn: str, args: dict[str, Any]) -> Any:
        import httpx

        try:
            resp = self._client.post(self._base + fn, content=json.dumps({k: _jsonable(v) for k, v in args.items()}))
        except httpx.HTTPError as exc:
            raise RepoError(503, f"Monitoring database unreachable: {type(exc).__name__}") from exc
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
            message = str(body.get("message") or body) if isinstance(body, dict) else str(body)
            raise _from_db_message(message)
        # Exact decimals (amounts), as psycopg returns them: never floats.
        try:
            return json.loads(resp.text, parse_float=Decimal) if resp.content else None
        except ValueError as exc:
            raise RepoError(503, "Monitoring database returned an unreadable response.") from exc


class PsycopgRepo:
    """Same functions over a direct connection, executed as service_role (tests, local runs).

    A closed or broken connection is replaced under the lock before the next call, and the new
    connection switches to service_role again: one lost connection is a single 503, never a
    permanent one.
    """

    def __init__(self, dsn: str):
        self._dsn = dsn
        self._lock = threading.Lock()
        self._conn = self._connect()

    def _connect(self) -> Any:
        import psycopg

        conn = None
        try:
            conn = psycopg.connect(self._dsn, autocommit=True, connect_timeout=10)
            conn.execute("set role service_role")
        except psycopg.Error as exc:
            if conn is not None:
                conn.close()
            raise RepoError(503, "Monitoring database unreachable.") from exc
        return conn

    def _usable_conn(self) -> Any:
        """The connection, replaced first if it is closed or broken (call with the lock held)."""
        if self._conn is None or self._conn.closed or self._conn.broken:
            if self._conn is not None:
                self._conn.close()
            self._conn = None
            self._conn = self._connect()
        return self._conn

    def call(self, fn: str, args: dict[str, Any]) -> Any:
        import psycopg
        from psycopg import sql
        from psycopg.types.json import Jsonb

        if not re.fullmatch(r"aml_[a-z_]+", fn):
            raise ValueError(f"not an AML function: {fn}")
        params = {k: (Jsonb(v) if isinstance(v, (dict, list)) and not _is_text_array(k) else v) for k, v in args.items()}
        named = sql.SQL(", ").join(
            sql.SQL("{} => {}").format(sql.Identifier(k), sql.Placeholder(k)) for k in params
        )
        query = sql.SQL("select * from {}({})").format(sql.Identifier(fn), named)
        with self._lock:
            conn = self._usable_conn()
            try:
                cur = conn.execute(query, params)
                cols = [c.name for c in cur.description] if cur.description else []
                rows = cur.fetchall() if cur.description else []
            except psycopg.Error as exc:
                raise _from_db_message(str(exc)) from exc
        # Mirror PostgREST: a scalar function returns its value, a set-returning one a list of objects.
        if len(cols) == 1 and cols[0] == fn:
            return rows[0][0] if rows else None
        return [dict(zip(cols, r)) for r in rows]

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()


_TEXT_ARRAY_ARGS = {"p_accounts", "p_alert_ids", "p_external_ids"}  # SQL arrays, not jsonb


def _is_text_array(name: str) -> bool:
    return name in _TEXT_ARRAY_ARGS


_REPO: Repo | None = None
_REPO_LOCK = threading.Lock()


def get_repo() -> Repo:
    """The process-wide repository, built from the environment on first use."""
    global _REPO
    with _REPO_LOCK:
        if _REPO is None:
            url = os.environ.get("AML_SUPABASE_URL", "").strip()
            key = os.environ.get("AML_SUPABASE_SERVICE_ROLE_KEY", "").strip()
            dsn = os.environ.get("AML_DATABASE_URL", "").strip()
            if url and key:
                _REPO = PostgrestRepo(url, key)
            elif dsn:
                _REPO = PsycopgRepo(dsn)
            else:
                raise RepoError(503, "The monitoring service is not configured (no database).")
        return _REPO


def set_repo(repo: Repo | None) -> None:
    """Install a repository (tests) or reset to the environment default (None)."""
    global _REPO
    with _REPO_LOCK:
        _REPO = repo

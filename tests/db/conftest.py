"""Fixtures for the AML service schema tests on PostgreSQL 16.

The tests run when ``AML_TEST_DATABASE_URL`` is set (CI job ``test-db-postgres``, or a local
PostgreSQL) and skip otherwise. Every test gets its own disposable database. The fixtures refuse
to connect to any Supabase host.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "supabase" / "migrations"
SCHEMA_SQL_PATH = REPO_ROOT / "supabase" / "schema.sql"
_FORBIDDEN_HOST_SUFFIXES = (".supabase.co", ".supabase.com", ".supabase.net")
SUPABASE_DEFAULT_PRIVILEGES = """
alter default privileges in schema public grant all on tables to anon, authenticated, service_role;
alter default privileges in schema public grant all on sequences to anon, authenticated, service_role;
alter default privileges in schema public grant all on functions to anon, authenticated, service_role;
grant usage on schema public to anon, authenticated, service_role;
"""


def migration_paths() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("*.sql"))


def _assert_disposable(url: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    if not url.startswith(("postgres://", "postgresql://")):
        raise ValueError("AML_TEST_DATABASE_URL must use the postgres/postgresql scheme")
    params = conninfo_to_dict(url)
    hosts = [h.strip().lower().rstrip(".") for h in params.get("host", "").split(",")]
    if not all(hosts):
        raise ValueError("AML_TEST_DATABASE_URL needs an explicit host")
    if any(h == s.lstrip(".") or h.endswith(s) for h in hosts for s in _FORBIDDEN_HOST_SUFFIXES):
        raise RuntimeError("Refusing to run disposable AML DB tests against a Supabase host")
    return url


def _with_db(url: str, dbname: str) -> str:
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    params = conninfo_to_dict(url)
    params["dbname"] = dbname
    return make_conninfo(**params)


@pytest.fixture(autouse=True)
def _fresh_address_limit():
    """The whole suite calls the API from one address: each test starts with an unused limit."""
    from api.client_ip import v1_limiter

    v1_limiter.reset()


@pytest.fixture(autouse=True)
def _lists_changed_recently(monkeypatch):
    """Tests must not start to warn when the committed snapshot gets old; the age rule has its own tests."""
    from api.aml_service import screening

    monkeypatch.setattr(screening, "snapshot_age_warning", lambda *_, **__: None)


@pytest.fixture()
def pg_admin_url() -> str:
    url = os.getenv("AML_TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("AML_TEST_DATABASE_URL is not set; PostgreSQL schema tests run in CI (postgres:16)")
    return _assert_disposable(url)


@pytest.fixture()
def pg_db(pg_admin_url: str) -> Iterator[str]:
    """A fresh database with every migration applied, dropped afterwards."""
    import psycopg
    from psycopg import sql

    name = f"aml_test_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(pg_admin_url, autocommit=True) as admin:
        admin.execute(
            """
            DO $$ BEGIN
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN CREATE ROLE anon NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
              IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN CREATE ROLE service_role NOLOGIN BYPASSRLS; END IF;
            END $$;
            """
        )
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = _with_db(pg_admin_url, name)
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            # Supabase grants every new table, sequence and function in public to the API roles by
            # default; the migration must hold up against that, so the test database does the same.
            conn.execute(SUPABASE_DEFAULT_PRIVILEGES)
            for path in migration_paths():
                conn.execute(path.read_text(encoding="utf-8"))
        yield url
    finally:
        with psycopg.connect(pg_admin_url, autocommit=True) as admin:
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (name,),
            )
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))

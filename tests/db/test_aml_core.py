"""AML service schema on PostgreSQL 16: isolation, idempotency, four-eyes cases, append-only audit."""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.db.conftest import MIGRATIONS_DIR, SCHEMA_SQL_PATH, migration_paths

psycopg = pytest.importorskip("psycopg")

TABLES = (
    "tenants", "tenant_members", "api_keys", "ingest_batches", "transactions", "alerts", "cases",
    "case_alerts", "case_events", "sanctions_list_versions",
)


def _sha(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _tx(ext: str, **over) -> dict:
    row = {
        "external_id": ext, "ts": "2026-12-01T09:00:00+07:00", "from_account": "A1", "to_account": "B1",
        "amount": "1500000", "currency": "VND", "payment_format": "transfer",
    }
    row.update(over)
    return row


@pytest.fixture()
def db(pg_db):
    with psycopg.connect(pg_db, autocommit=True) as conn:
        yield conn


def _tenant(db, name: str) -> str:
    return str(db.execute("insert into tenants (name) values (%s) returning id", (name,)).fetchone()[0])


def _member(db, tenant: str, role: str) -> str:
    user = str(uuid.uuid4())
    db.execute("insert into tenant_members (tenant_id, user_id, role) values (%s, %s, %s)", (tenant, user, role))
    return user


def _ingest(db, tenant: str, rows: list[dict], key: str | None = None, source: str = "api") -> dict:
    key = key or str(uuid.uuid4())
    return db.execute(
        "select aml_ingest_batch(%s, %s, %s, %s, %s::jsonb)", (tenant, key, _sha(rows), source, json.dumps(rows))
    ).fetchone()[0]


def _alert(db, tenant: str, key: str, **over) -> str:
    a = {"source": "typology", "dedupe_key": key, "severity": "high", "account": "A1",
         "as_of": "2026-12-01T10:00:00+07:00", "reasons": ["fan_out"]}
    a.update(over)
    res = db.execute("select aml_upsert_alerts(%s, %s::jsonb)", (tenant, json.dumps([a]))).fetchone()[0]
    if res["created"]:
        return res["created"][0]
    return str(db.execute("select id from alerts where tenant_id = %s and dedupe_key = %s", (tenant, key)).fetchone()[0])


# -- security --------------------------------------------------------------------------------------
def test_rls_is_on_and_clients_have_no_table_privileges(db):
    for t in TABLES:
        assert db.execute("select relrowsecurity from pg_class where oid = %s::regclass", (f"public.{t}",)).fetchone()[0]
        for role in ("anon", "authenticated", "service_role"):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                assert not db.execute("select has_table_privilege(%s, %s, %s)", (role, f"public.{t}", priv)).fetchone()[0], (role, t, priv)


def test_functions_are_definer_owned_by_aml_owner_with_fixed_search_path(db):
    rows = db.execute(
        """select p.proname, p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'public' and p.proname like 'aml\\_%'"""
    ).fetchall()
    assert len(rows) >= 15
    for name, secdef, owner, config in rows:
        assert secdef and owner == "aml_owner", name
        assert config and "search_path=pg_catalog, public" in config, name


def test_only_service_role_executes_entry_points_and_nobody_executes_helpers(db):
    entry = "aml_ingest_batch(uuid, uuid, text, text, jsonb)"
    assert db.execute("select has_function_privilege('service_role', %s, 'EXECUTE')", (entry,)).fetchone()[0]
    for role in ("anon", "authenticated"):
        assert not db.execute("select has_function_privilege(%s, %s, 'EXECUTE')", (role, entry)).fetchone()[0]
    for helper in ("aml_require_role(uuid, uuid, text[])", "aml_lock_case(uuid, uuid, integer)",
                   "aml_append_case_event(uuid, uuid, uuid, text, text, jsonb)"):
        for role in ("anon", "authenticated", "service_role"):
            assert not db.execute("select has_function_privilege(%s, %s, 'EXECUTE')", (role, helper)).fetchone()[0], (role, helper)


def test_schema_sql_contains_every_migration_verbatim():
    schema = SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    paths = migration_paths()
    assert paths, MIGRATIONS_DIR
    for path in paths:
        assert path.read_text(encoding="utf-8").strip() in schema, path.name


# -- api keys --------------------------------------------------------------------------------------
def test_api_keys_resolve_only_when_active(db):
    t = _tenant(db, "neoviet")
    h1, h2 = hashlib.sha256(b"k1").hexdigest(), hashlib.sha256(b"k2").hexdigest()
    db.execute("insert into api_keys (tenant_id, prefix, key_sha256) values (%s, 'nv_live1', %s)", (t, h1))
    db.execute("insert into api_keys (tenant_id, prefix, key_sha256, revoked_at) values (%s, 'nv_old01', %s, now())", (t, h2))
    assert str(db.execute("select tenant_id from aml_resolve_api_key(%s)", (h1,)).fetchone()[0]) == t
    assert db.execute("select * from aml_resolve_api_key(%s)", (h2,)).fetchone() is None
    db.execute("update tenants set disabled_at = now() where id = %s", (t,))
    assert db.execute("select * from aml_resolve_api_key(%s)", (h1,)).fetchone() is None


# -- ingestion -------------------------------------------------------------------------------------
def test_ingest_inserts_and_an_identical_replay_returns_the_stored_result(db):
    t = _tenant(db, "neoviet")
    rows = [_tx("T1"), _tx("T2", amount="2000000")]
    key = str(uuid.uuid4())
    first = _ingest(db, t, rows, key)
    assert first["inserted"] == ["T1", "T2"] and not first["replayed"]
    again = _ingest(db, t, rows, key)
    assert again["replayed"] and again["inserted"] == ["T1", "T2"] and again["batch_id"] == first["batch_id"]
    assert db.execute("select count(*) from transactions where tenant_id = %s", (t,)).fetchone()[0] == 2


def test_reusing_an_idempotency_key_with_another_payload_is_a_conflict(db):
    t = _tenant(db, "neoviet")
    key = str(uuid.uuid4())
    _ingest(db, t, [_tx("T1")], key)
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        _ingest(db, t, [_tx("T1", amount="9")], key)


def test_a_known_external_id_is_a_duplicate_when_identical_and_a_conflict_when_changed(db):
    t = _tenant(db, "neoviet")
    _ingest(db, t, [_tx("T1")])
    res = _ingest(db, t, [_tx("T1"), _tx("T1b")])
    assert res["duplicates"] == ["T1"] and res["inserted"] == ["T1b"]
    res = _ingest(db, t, [_tx("T1", amount="9999999")])
    assert res["conflicts"] == ["T1"] and res["inserted"] == []
    stored = db.execute("select amount from transactions where tenant_id = %s and external_id = 'T1'", (t,)).fetchone()[0]
    assert stored == 1500000  # never overwritten


def test_tenants_are_isolated(db):
    a, b = _tenant(db, "a"), _tenant(db, "b")
    _ingest(db, a, [_tx("T1")])
    res = _ingest(db, b, [_tx("T1", amount="7")])
    assert res["inserted"] == ["T1"]
    alert_a = _alert(db, a, "k1")
    assert db.execute("select count(*) from aml_read_alerts(%s, null, 50, null, null)", (b,)).fetchone()[0] == 0
    reviewer_b = _member(db, b, "analyst")
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        db.execute("select aml_case_open(%s, %s, %s::uuid[], 'x')", (b, reviewer_b, [alert_a]))


@pytest.mark.parametrize("bad", [
    {"currency": "vnd"}, {"currency": "VNDX"}, {"amount": "0"}, {"amount": "-5"}, {"amount": "abc"},
    {"ts": "not a time"}, {"from_account": None}, {"external_id": ""},
    {"ts": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()},
])
def test_invalid_rows_reject_the_whole_batch(db, bad):
    t = _tenant(db, "neoviet")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        _ingest(db, t, [_tx("OK"), _tx("BAD", **bad)])
    assert db.execute("select count(*) from transactions").fetchone()[0] == 0
    assert db.execute("select count(*) from ingest_batches").fetchone()[0] == 0


def test_an_external_id_twice_in_one_batch_is_rejected(db):
    t = _tenant(db, "neoviet")
    with pytest.raises(psycopg.Error, match="appears twice"):
        _ingest(db, t, [_tx("T1"), _tx("T1")])


# -- alerts ----------------------------------------------------------------------------------------
def test_alerts_are_deduplicated_per_tenant(db):
    t = _tenant(db, "neoviet")
    a1 = _alert(db, t, "cycle:A1:2026-12-01")
    a2 = _alert(db, t, "cycle:A1:2026-12-01")
    assert a1 == a2 and db.execute("select count(*) from alerts").fetchone()[0] == 1


def test_an_alert_dated_in_the_future_is_rejected(db):
    t = _tenant(db, "neoviet")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        _alert(db, t, "k", as_of=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat())


# -- cases -----------------------------------------------------------------------------------------
@pytest.fixture()
def case_env(db):
    t = _tenant(db, "neoviet")
    analyst, reviewer, other = _member(db, t, "analyst"), _member(db, t, "reviewer"), _member(db, t, "reviewer")
    a1, a2 = _alert(db, t, "k1"), _alert(db, t, "k2")
    case = str(db.execute("select aml_case_open(%s, %s, %s::uuid[], 'Fan-out A1')", (t, analyst, [a1, a2])).fetchone()[0])
    return db, t, analyst, reviewer, other, case, (a1, a2)


def _rev(db, case):
    return db.execute("select revision from cases where id = %s", (case,)).fetchone()[0]


def test_case_open_moves_alerts_into_the_case_and_an_alert_joins_one_case_only(case_env):
    db, t, analyst, _, _, case, (a1, _a2) = case_env
    assert db.execute("select count(*) from alerts where status = 'in_case'").fetchone()[0] == 2
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        db.execute("select aml_case_open(%s, %s, %s::uuid[], 'again')", (t, analyst, [a1]))


def test_four_eyes_the_proposer_can_never_close_the_case(case_env):
    db, t, analyst, reviewer, _, case, _ = case_env
    db.execute("select aml_case_propose(%s, %s, %s, 'str_filed', 'Structuring below threshold', %s)",
               (t, reviewer, case, _rev(db, case)))
    with pytest.raises(psycopg.Error, match="must differ"):
        db.execute("select aml_case_review(%s, %s, %s, 'approve', 'Looks right to me', %s)",
                   (t, reviewer, case, _rev(db, case)))


def test_an_analyst_cannot_review_and_a_reviewer_closes_with_the_proposed_decision(case_env):
    db, t, analyst, reviewer, _, case, (a1, a2) = case_env
    db.execute("select aml_case_propose(%s, %s, %s, 'str_filed', 'Structuring below threshold', %s)",
               (t, analyst, case, _rev(db, case)))
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN"):
        db.execute("select aml_case_review(%s, %s, %s, 'approve', 'Self approval attempt', %s)",
                   (t, analyst, case, _rev(db, case)))
    db.execute("select aml_case_review(%s, %s, %s, 'approve', 'Evidence supports an STR', %s)",
               (t, reviewer, case, _rev(db, case)))
    row = db.execute("select status, decision, decided_by from cases where id = %s", (case,)).fetchone()
    assert row[0] == "closed" and row[1] == "str_filed" and str(row[2]) == reviewer
    assert db.execute("select count(*) from alerts where status = 'closed'").fetchone()[0] == 2


def test_a_returned_proposal_reopens_the_case_and_needs_a_reason(case_env):
    db, t, analyst, reviewer, _, case, _ = case_env
    db.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Payroll pattern, explained', %s)",
               (t, analyst, case, _rev(db, case)))
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        db.execute("select aml_case_review(%s, %s, %s, 'return', 'short', %s)", (t, reviewer, case, _rev(db, case)))
    db.execute("select aml_case_review(%s, %s, %s, 'return', 'Need the payroll contract', %s)",
               (t, reviewer, case, _rev(db, case)))
    assert db.execute("select status, proposed_by from cases where id = %s", (case,)).fetchone() == ("open", None)


def test_a_stale_revision_is_rejected(case_env):
    db, t, analyst, _, _, case, _ = case_env
    stale = _rev(db, case)
    db.execute("select aml_case_assign(%s, %s, %s, %s, %s)", (t, analyst, case, analyst, stale))
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        db.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Explained by payroll', %s)",
                   (t, analyst, case, stale))


def test_non_members_and_other_tenants_cannot_act_on_a_case(case_env):
    db, t, _, _, _, case, _ = case_env
    outsider = str(uuid.uuid4())
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN"):
        db.execute("select aml_case_note(%s, %s, %s, 'hello')", (t, outsider, case))
    t2 = _tenant(db, "other")
    other_analyst = _member(db, t2, "analyst")
    with pytest.raises(psycopg.Error, match="AML_NOT_FOUND"):
        db.execute("select aml_case_note(%s, %s, %s, 'hello')", (t2, other_analyst, case))
    assert db.execute("select aml_read_case(%s, %s)", (t2, case)).fetchone()[0] is None


def test_case_events_record_every_step_and_are_append_only(case_env):
    db, t, analyst, reviewer, _, case, _ = case_env
    db.execute("select aml_case_note(%s, %s, %s, 'Called the customer')", (t, analyst, case))
    detail = db.execute("select aml_read_case(%s, %s)", (t, case)).fetchone()[0]
    assert [e["event_type"] for e in detail["events"]] == ["case_opened", "note"]
    assert len(detail["alerts"]) == 2
    for stmt in ("update case_events set payload = '{}'", "delete from case_events", "truncate case_events"):
        with pytest.raises(psycopg.Error) as exc:
            db.execute(stmt)
        assert exc.value.sqlstate == "55000"

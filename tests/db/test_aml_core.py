"""AML service schema on PostgreSQL 16 with Supabase's default privileges.

Setup rows are written by the superuser (``env.sql``); every function call runs as ``service_role``
(``env.rpc``), exactly like the API. Covered: privileges, tenant isolation, idempotent and race-free
ingestion, duplicate vs conflict on every stored field, point in time, four-eyes cases with
revisions, keyset reads and the append-only audit.
"""
from __future__ import annotations

import hashlib
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from tests.db.conftest import MIGRATIONS_DIR, SCHEMA_SQL_PATH, migration_paths

psycopg = pytest.importorskip("psycopg")

TABLES = (
    "tenants", "tenant_members", "api_keys", "ingest_batches", "transactions", "alerts", "cases",
    "case_alerts", "case_events", "sanctions_list_versions", "batch_screenings", "aml_detection_runs", "batch_screening_queue",
    "aml_alert_events", "aml_workflow_dispatches",
)
ENTRY_POINTS = (
    "aml_resolve_api_key(text)",
    "aml_ingest_batch(uuid, uuid, text, text, jsonb)",
    "aml_upsert_alerts(uuid, jsonb)",
    "aml_record_screening(uuid, uuid, jsonb)",
    "aml_screen_commit(uuid, uuid, jsonb, jsonb)",
    "aml_read_batch_screening(uuid, uuid)",
    "aml_case_open(uuid, uuid, uuid[], text)",
    "aml_case_assign(uuid, uuid, uuid, uuid, integer)",
    "aml_case_note(uuid, uuid, uuid, text, integer)",
    "aml_case_propose(uuid, uuid, uuid, text, text, integer)",
    "aml_case_review(uuid, uuid, uuid, text, text, integer)",
    "aml_read_alerts(uuid, text, integer, timestamptz, uuid)",
    "aml_read_case(uuid, uuid)",
    "aml_read_account_history(uuid, uuid, text[], timestamptz, timestamptz, timestamptz, text, integer)",
    "aml_batch_received_at(uuid, uuid)",
    "aml_create_tenant(text, text)",
    "aml_create_api_key(uuid, text, text, text)",
    "aml_add_member(uuid, uuid, text)",
    "aml_list_active_tenants(uuid, integer)",
    "aml_read_tenant_window(uuid, timestamptz, timestamptz, timestamptz, timestamptz, uuid, integer)",
    "aml_record_detection_run(uuid, timestamptz, timestamptz, timestamptz, integer, integer, integer, integer, text, jsonb)",
    "aml_db_now()",
    "aml_my_memberships(uuid)",
    "aml_read_cases(uuid, text, integer, timestamptz, uuid)",
    "aml_read_transactions(uuid, text[])",
    "aml_defer_screening(uuid, uuid, integer)",
    "aml_claim_pending_screening(integer, integer, text)",
    "aml_record_screening_failure(uuid, uuid, text)",
    "aml_read_batch_names(uuid, uuid, text, integer)",
    "aml_read_screening_status(uuid, uuid)",
    "aml_read_job_health()",
    "aml_late_transaction_days(uuid, timestamptz, timestamptz, timestamptz, integer)",
)
HELPERS = (
    "aml_reject_mutation()", "aml_guard_case_events()", "aml_reset_demo()",
    "aml_member_role(uuid, uuid)",
    "aml_require_role(uuid, uuid, text[])",
    "aml_append_case_event(uuid, uuid, uuid, text, text, jsonb)",
    "aml_lock_case(uuid, uuid, integer)",
    "aml_assign_batch_seq()",
    "aml_stamp_received_at()",
)


class Env:
    def __init__(self, url: str):
        self.url = url
        self.sql = psycopg.connect(url, autocommit=True)
        self.rpc = psycopg.connect(url, autocommit=True)
        self.rpc.execute("set role service_role")

    def close(self):
        self.sql.close()
        self.rpc.close()


@pytest.fixture()
def env(pg_db):
    e = Env(pg_db)
    yield e
    e.close()


def _sha(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _tx(ext: str, **over) -> dict:
    row = {
        "external_id": ext, "ts": "2026-12-01T09:00:00+07:00", "from_account": "A1", "to_account": "B1",
        "amount": "1500000", "currency": "VND", "payment_format": "transfer",
        "counterparty_name": "Nguyen Van A", "counterparty_country": "VN",
    }
    row.update(over)
    return {k: v for k, v in row.items() if v is not ...}


def _tenant(env, name: str) -> str:
    return str(env.sql.execute("insert into tenants (name) values (%s) returning id", (name,)).fetchone()[0])


def _member(env, tenant: str, role: str) -> str:
    user = str(uuid.uuid4())
    env.sql.execute("insert into tenant_members (tenant_id, user_id, role) values (%s, %s, %s)", (tenant, user, role))
    return user


def _ingest(conn, tenant: str, rows: list[dict], key: str | None = None, source: str = "api") -> dict:
    key = key or str(uuid.uuid4())
    return conn.execute(
        "select aml_ingest_batch(%s, %s, %s, %s, %s::jsonb)", (tenant, key, _sha(rows), source, json.dumps(rows))
    ).fetchone()[0]


def _alert(env, tenant: str, key: str, **over) -> str:
    a = {"source": "typology", "dedupe_key": key, "severity": "high", "account": "A1",
         "as_of": "2026-12-01T10:00:00+07:00", "reasons": ["fan_out"]}
    a.update(over)
    res = env.rpc.execute("select aml_upsert_alerts(%s, %s::jsonb)", (tenant, json.dumps([a]))).fetchone()[0]
    if res["created"]:
        return res["created"][0]
    return str(env.sql.execute("select id from alerts where tenant_id = %s and dedupe_key = %s", (tenant, key)).fetchone()[0])


# -- security --------------------------------------------------------------------------------------
def test_rls_is_on_and_no_api_role_has_table_or_sequence_privileges(env):
    for t in TABLES:
        assert env.sql.execute("select relrowsecurity from pg_class where oid = %s::regclass", (f"public.{t}",)).fetchone()[0]
        for role in ("anon", "authenticated", "service_role"):
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert not env.sql.execute("select has_table_privilege(%s, %s, %s)", (role, f"public.{t}", priv)).fetchone()[0], (role, t, priv)
    seqs = [r[0] for r in env.sql.execute(
        "select c.oid::regclass::text from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where n.nspname = 'public' and c.relkind = 'S'").fetchall()]
    assert "case_events_id_seq" in seqs
    for seq in seqs:
        for role in ("anon", "authenticated", "service_role"):
            for priv in ("USAGE", "SELECT", "UPDATE"):
                assert not env.sql.execute("select has_sequence_privilege(%s, %s, %s)", (role, seq, priv)).fetchone()[0], (role, seq, priv)


def test_functions_are_definer_owned_by_aml_owner_with_pg_temp_last(env):
    rows = env.sql.execute(
        """select p.proname, p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig
           from pg_proc p join pg_namespace n on n.oid = p.pronamespace
           where n.nspname = 'public' and p.proname like 'aml\\_%'"""
    ).fetchall()
    assert len(rows) == len(ENTRY_POINTS) + len(HELPERS)
    for name, secdef, owner, config in rows:
        assert secdef and owner == "aml_owner", name
        assert config == ["search_path=pg_catalog, pg_temp"], (name, config)


def test_only_service_role_executes_entry_points_and_nobody_executes_helpers(env):
    for fn in ENTRY_POINTS:
        assert env.sql.execute("select has_function_privilege('service_role', %s, 'EXECUTE')", (fn,)).fetchone()[0], fn
        for role in ("anon", "authenticated", "public"):
            if role == "public":
                continue
            assert not env.sql.execute("select has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0], (role, fn)
    for fn in HELPERS:
        for role in ("anon", "authenticated", "service_role"):
            assert not env.sql.execute("select has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0], (role, fn)


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_client_roles_are_denied_at_runtime(env, role):
    t = _tenant(env, "neoviet")
    with psycopg.connect(env.url, autocommit=True) as conn:
        conn.execute(f"set role {role}")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _ingest(conn, t, [_tx("T1")])
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("select * from transactions")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("select nextval('case_events_id_seq')")


def test_schema_sql_is_exactly_the_migrations_in_order():
    paths = migration_paths()
    assert paths, MIGRATIONS_DIR
    assert SCHEMA_SQL_PATH.read_text(encoding="utf-8") == "\n".join(p.read_text(encoding="utf-8") for p in paths)


def test_migrations_can_be_re_run_on_a_migrated_database(env):
    t = _tenant(env, "neoviet")
    _ingest(env.rpc, t, [_tx("T1")])
    for path in migration_paths():
        env.sql.execute(path.read_text(encoding="utf-8"))
    assert env.sql.execute("select count(*) from transactions").fetchone()[0] == 1
    test_functions_are_definer_owned_by_aml_owner_with_pg_temp_last(env)


# -- api keys --------------------------------------------------------------------------------------
def test_api_keys_resolve_only_when_active(env):
    t = _tenant(env, "neoviet")
    h1, h2 = hashlib.sha256(b"k1").hexdigest(), hashlib.sha256(b"k2").hexdigest()
    env.sql.execute("insert into api_keys (tenant_id, prefix, key_sha256) values (%s, 'nv_live1', %s)", (t, h1))
    env.sql.execute("insert into api_keys (tenant_id, prefix, key_sha256, revoked_at) values (%s, 'nv_old01', %s, now())", (t, h2))
    assert str(env.rpc.execute("select tenant_id from aml_resolve_api_key(%s)", (h1,)).fetchone()[0]) == t
    assert env.rpc.execute("select * from aml_resolve_api_key(%s)", (h2,)).fetchone() is None
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t,))
    assert env.rpc.execute("select * from aml_resolve_api_key(%s)", (h1,)).fetchone() is None


# -- ingestion -------------------------------------------------------------------------------------
def test_ingest_inserts_and_an_identical_replay_returns_the_stored_result(env):
    t = _tenant(env, "neoviet")
    rows = [_tx("T1"), _tx("T2", amount="2000000")]
    key = str(uuid.uuid4())
    first = _ingest(env.rpc, t, rows, key)
    assert first["inserted"] == ["T1", "T2"] and not first["replayed"]
    again = _ingest(env.rpc, t, rows, key)
    assert again["replayed"] and again["inserted"] == ["T1", "T2"] and again["batch_id"] == first["batch_id"]
    assert env.sql.execute("select count(*) from transactions where tenant_id = %s", (t,)).fetchone()[0] == 2


def test_reusing_an_idempotency_key_with_another_payload_is_a_conflict(env):
    t = _tenant(env, "neoviet")
    key = str(uuid.uuid4())
    _ingest(env.rpc, t, [_tx("T1")], key)
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        _ingest(env.rpc, t, [_tx("T1", amount="9")], key)


def test_concurrent_replays_of_one_batch_insert_once(env):
    t = _tenant(env, "neoviet")
    rows = [_tx(f"C{i}") for i in range(200)]
    key = str(uuid.uuid4())
    results: list[dict] = []

    def worker():
        with psycopg.connect(env.url, autocommit=True) as conn:
            conn.execute("set role service_role")
            results.append(_ingest(conn, t, rows, key))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(results) == 4 and sum(not r["replayed"] for r in results) == 1
    assert {r["batch_id"] for r in results} == {results[0]["batch_id"]}
    assert env.sql.execute("select count(*) from transactions").fetchone()[0] == 200


def test_a_known_external_id_is_a_duplicate_when_identical(env):
    t = _tenant(env, "neoviet")
    _ingest(env.rpc, t, [_tx("T1", amount="1.2345", amount_received="0.5", currency_received="USD")])
    res = _ingest(env.rpc, t, [_tx("T1", amount="1.23450", amount_received="0.50", currency_received="USD"), _tx("T1b")])
    assert res["duplicates"] == ["T1"] and res["inserted"] == ["T1b"] and res["conflicts"] == []


def test_received_amount_and_currency_are_each_compared(env):
    t = _tenant(env, "neoviet")
    base = _tx("T1", amount_received="60", currency_received="USD")
    _ingest(env.rpc, t, [base])
    for change in ({"amount_received": "61"}, {"currency_received": "EUR"}, {"amount_received": ..., "currency_received": ...}):
        res = _ingest(env.rpc, t, [_tx("T1", **{"amount_received": "60", "currency_received": "USD", **change})])
        assert res["conflicts"] == ["T1"], change


@pytest.mark.parametrize("change", [
    {"ts": "2026-12-01T09:00:01+07:00"}, {"from_account": "A2"}, {"to_account": "B2"}, {"amount": "1500001"},
    {"currency": "USD"}, {"amount_received": "60", "currency_received": "USD"}, {"payment_format": "cash"},
    {"payment_format": ...}, {"counterparty_name": "Tran Van B"}, {"counterparty_name": ...},
    {"counterparty_country": "US"}, {"counterparty_country": ...},
])
def test_a_known_external_id_with_any_changed_field_is_a_conflict_and_never_overwritten(env, change):
    t = _tenant(env, "neoviet")
    _ingest(env.rpc, t, [_tx("T1")])
    before = env.sql.execute("select to_jsonb(x) - 'batch_id' - 'received_at' from transactions x").fetchone()[0]
    res = _ingest(env.rpc, t, [_tx("T1", **change)])
    assert res["conflicts"] == ["T1"] and res["duplicates"] == [] and res["inserted"] == []
    after = env.sql.execute("select to_jsonb(x) - 'batch_id' - 'received_at' from transactions x").fetchone()[0]
    assert after == before


def test_tenants_are_isolated(env):
    a, b = _tenant(env, "a"), _tenant(env, "b")
    _ingest(env.rpc, a, [_tx("T1")])
    assert _ingest(env.rpc, b, [_tx("T1", amount="7")])["inserted"] == ["T1"]
    alert_a = _alert(env, a, "k1")
    assert env.rpc.execute("select count(*) from aml_read_alerts(%s, null, 50, null, null)", (b,)).fetchone()[0] == 0
    analyst_b = _member(env, b, "analyst")
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        env.rpc.execute("select aml_case_open(%s, %s, %s::uuid[], 'x')", (b, analyst_b, [alert_a]))


def _future(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


@pytest.mark.parametrize("bad", [
    {"currency": "vnd"}, {"currency": "VNDX"}, {"currency": ...}, {"amount": "0"}, {"amount": "-5"},
    {"amount": "abc"}, {"amount": "NaN"}, {"amount": "1.23456"}, {"amount_received": "NaN", "currency_received": "USD"},
    {"amount_received": "5"}, {"currency_received": "USD"}, {"counterparty_country": "VNM"},
    {"ts": "not a time"}, {"ts": ...}, {"from_account": None}, {"from_account": "   "}, {"external_id": ""},
    {"ts": "FUTURE_1"}, {"amount": "1e20"}, {"amount": "100000000000000000000.5"}, {"amount": "Infinity"},
    {"amount_received": "Infinity", "currency_received": "USD"}, {"ts": "-infinity"}, {"external_id": {"x": 1}},
    {"counterparty_name": ["Nguyen"]}, {"from_account": 12345}, {"amount": True},
    {"amount_received": "1e20", "currency_received": "USD"},
    {"amount_received": "100000000000000000000.5", "currency_received": "USD"},
])
def test_invalid_rows_reject_the_whole_batch(env, bad):
    t = _tenant(env, "neoviet")
    bad = {k: (_future(1) if v == "FUTURE_1" else v) for k, v in bad.items()}
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _ingest(env.rpc, t, [_tx("OK"), _tx("BAD", **bad)])
    assert exc.value.sqlstate == "22023"
    assert env.sql.execute("select count(*) from transactions").fetchone()[0] == 0
    assert env.sql.execute("select count(*) from ingest_batches").fetchone()[0] == 0


@pytest.mark.parametrize("bad", [
    {"amount": "-1"}, {"amount": "abc"}, {"amount": "1e20"}, {"amount": "Infinity"}, {"amount": "NaN"},
    {"currency": "vnd"}, {"counterparty_country": "VNM"}, {"amount_received": "5"}, {"ts": "-infinity"},
    {"payment_format": {"a": 1}}, {"from_account": ["A1"]},
    {"amount_received": "1e20", "currency_received": "USD"},
    {"amount_received": "100000000000000000000.5", "currency_received": "USD"},
])
def test_an_invalid_row_for_a_known_external_id_is_still_rejected(env, bad):
    t = _tenant(env, "neoviet")
    _ingest(env.rpc, t, [_tx("T1")])
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _ingest(env.rpc, t, [_tx("T2"), _tx("T1", **bad)])
    assert exc.value.sqlstate == "22023"
    assert env.sql.execute("select count(*) from transactions").fetchone()[0] == 1


@pytest.mark.parametrize("rows", [
    [_tx("T1"), _tx("T1")], [_tx("T1"), _tx(" T1 ")], ["not an object"],
])
def test_malformed_batches_are_rejected(env, rows):
    t = _tenant(env, "neoviet")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        _ingest(env.rpc, t, rows)


def test_a_null_source_is_a_validation_error(env):
    t = _tenant(env, "neoviet")
    rows = [_tx("T1")]
    with pytest.raises(psycopg.Error, match="source must be") as exc:
        env.rpc.execute("select aml_ingest_batch(%s, %s, %s, null, %s::jsonb)", (t, str(uuid.uuid4()), _sha(rows), json.dumps(rows)))
    assert exc.value.sqlstate == "22023"


# -- alerts ----------------------------------------------------------------------------------------
def test_alerts_are_deduplicated_per_tenant(env):
    t = _tenant(env, "neoviet")
    assert _alert(env, t, "cycle:A1:2026-12-01") == _alert(env, t, "cycle:A1:2026-12-01")
    assert env.sql.execute("select count(*) from alerts").fetchone()[0] == 1


@pytest.mark.parametrize("bad", [
    {"as_of": "FUTURE_1"}, {"as_of": "nope"}, {"source": "magic"}, {"severity": None}, {"dedupe_key": ""},
    {"score": "NaN"}, {"score": "x"}, {"tx_external_ids": "T1"}, {"reasons": {"a": 1}}, {"evidence": [1]},
    {"dedupe_key": 12345}, {"dedupe_key": {"k": 1}}, {"dedupe_key": " \t\n"}, {"account": 12345}, {"account": ["A1"]},
    {"score": {"v": 1}}, {"score": True}, {"tx_external_ids": [1]}, {"tx_external_ids": [None]},
])
def test_invalid_alerts_are_validation_errors(env, bad):
    t = _tenant(env, "neoviet")
    bad = {k: (_future(1) if v == "FUTURE_1" else v) for k, v in bad.items()}
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _alert(env, t, "k", **bad)
    assert exc.value.sqlstate == "22023"


_EVIDENCE = {"list": "OFAC_SDN", "entry_id": "1001", "listed_name": "HOANG, Minh Quang",
             "matched_name": "HOANG, Minh Quang", "screened_name": "Hoang Minh Quang"}


def test_a_complete_sanctions_alert_is_stored(env):
    t = _tenant(env, "neoviet")
    assert _alert(env, t, "s1", source="sanctions", score=1.0, evidence=_EVIDENCE)


@pytest.mark.parametrize("over", [
    {"evidence": None}, {"score": None}, {"score": 1.01}, {"score": -0.1},
    {"evidence": {**_EVIDENCE, "list": "EU"}}, {"evidence": {**_EVIDENCE, "list": None}},
    *({"evidence": {k: v for k, v in _EVIDENCE.items() if k != missing}} for missing in _EVIDENCE),
    *({"evidence": {**_EVIDENCE, k: bad}} for k in ("entry_id", "matched_name") for bad in (" ", 7, None, ["x"])),
])
def test_a_sanctions_alert_without_its_evidence_is_rejected(env, over):
    t = _tenant(env, "neoviet")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _alert(env, t, "s1", **{"source": "sanctions", "score": 0.95, "evidence": _EVIDENCE, **over})
    assert exc.value.sqlstate == "22023"
    assert env.sql.execute("select count(*) from alerts").fetchone()[0] == 0


def test_json_null_lists_are_stored_as_empty(env):
    t = _tenant(env, "neoviet")
    _alert(env, t, "k", tx_external_ids=None, reasons=None, evidence=None)
    row = env.sql.execute("select tx_external_ids, reasons, evidence from alerts").fetchone()
    assert row == ([], [], {})


def test_alert_reads_page_with_ties_filter_by_status_and_need_a_full_cursor(env):
    t = _tenant(env, "neoviet")
    ids = [_alert(env, t, f"k{i}") for i in range(5)]
    env.sql.execute("update alerts set created_at = '2026-12-02T00:00:00Z'")  # every row ties on created_at
    page1 = env.rpc.execute("select id, created_at from aml_read_alerts(%s, 'open', 2, null, null)", (t,)).fetchall()
    seen = [str(r[0]) for r in page1]
    last = page1[-1]
    while True:
        page = env.rpc.execute("select id, created_at from aml_read_alerts(%s, 'open', 2, %s, %s)", (t, last[1], last[0])).fetchall()
        if not page:
            break
        seen += [str(r[0]) for r in page]
        last = page[-1]
    assert sorted(seen) == sorted(ids) and len(seen) == 5
    assert env.rpc.execute("select count(*) from aml_read_alerts(%s, 'closed', 50, null, null)", (t,)).fetchone()[0] == 0
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select * from aml_read_alerts(%s, null, 2, now(), null)", (t,))


def test_a_disabled_tenant_reads_nothing(env):
    t = _tenant(env, "neoviet")
    analyst = _member(env, t, "analyst")
    a = _alert(env, t, "k1")
    case = env.rpc.execute("select aml_case_open(%s, %s, %s::uuid[], 'x')", (t, analyst, [a])).fetchone()[0]
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t,))
    assert env.rpc.execute("select count(*) from aml_read_alerts(%s, null, 50, null, null)", (t,)).fetchone()[0] == 0
    assert env.rpc.execute("select aml_read_case(%s, %s)", (t, case)).fetchone()[0] is None


# -- cases -----------------------------------------------------------------------------------------
@pytest.fixture()
def case_env(env):
    t = _tenant(env, "neoviet")
    analyst, reviewer = _member(env, t, "analyst"), _member(env, t, "reviewer")
    a1, a2 = _alert(env, t, "k1"), _alert(env, t, "k2")
    case = str(env.rpc.execute("select aml_case_open(%s, %s, %s::uuid[], 'Fan-out A1')", (t, analyst, [a1, a2])).fetchone()[0])
    return env, t, analyst, reviewer, case, (a1, a2)


def _rev(env, case):
    return env.sql.execute("select revision from cases where id = %s", (case,)).fetchone()[0]


def test_case_open_moves_alerts_into_the_case_and_an_alert_joins_one_case_only(case_env):
    env, t, analyst, _, case, (a1, _a2) = case_env
    assert env.sql.execute("select count(*) from alerts where status = 'in_case'").fetchone()[0] == 2
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        env.rpc.execute("select aml_case_open(%s, %s, %s::uuid[], 'again')", (t, analyst, [a1]))


@pytest.mark.parametrize("title", [None, "", "   ", "x" * 201])
def test_case_titles_are_validated(env, title):
    t = _tenant(env, "neoviet")
    analyst = _member(env, t, "analyst")
    a = _alert(env, t, "k1")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_open(%s, %s, %s::uuid[], %s)", (t, analyst, [a], title))


def test_four_eyes_the_proposer_can_never_close_the_case(case_env):
    env, t, _, reviewer, case, _ = case_env
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'str_filed', 'Structuring below threshold', %s)", (t, reviewer, case, _rev(env, case)))
    with pytest.raises(psycopg.Error, match="must differ"):
        env.rpc.execute("select aml_case_review(%s, %s, %s, 'approve', 'Looks right to me', %s)", (t, reviewer, case, _rev(env, case)))


def test_the_table_itself_refuses_a_closed_case_without_a_proposer(case_env):
    env, _, _, reviewer, case, _ = case_env
    with pytest.raises(psycopg.errors.CheckViolation):
        env.sql.execute(
            "update cases set status = 'closed', decision = 'no_action', decided_by = %s, closed_at = now() where id = %s",
            (reviewer, case),
        )


def test_an_analyst_cannot_review_and_a_reviewer_closes_with_the_proposed_decision(case_env):
    env, t, analyst, reviewer, case, _ = case_env
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'str_filed', 'Structuring below threshold', %s)", (t, analyst, case, _rev(env, case)))
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN"):
        env.rpc.execute("select aml_case_review(%s, %s, %s, 'approve', 'Self approval attempt', %s)", (t, analyst, case, _rev(env, case)))
    env.rpc.execute("select aml_case_review(%s, %s, %s, 'approve', 'Evidence supports an STR', %s)", (t, reviewer, case, _rev(env, case)))
    row = env.sql.execute("select status, decision, decided_by from cases where id = %s", (case,)).fetchone()
    assert row[0] == "closed" and row[1] == "str_filed" and str(row[2]) == reviewer
    assert env.sql.execute("select count(*) from alerts where status = 'closed'").fetchone()[0] == 2


@pytest.mark.parametrize("decision", [None, "maybe"])
def test_a_proposal_needs_a_valid_decision(case_env, decision):
    env, t, analyst, _, case, _ = case_env
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_propose(%s, %s, %s, %s, 'A long enough reason', %s)", (t, analyst, case, decision, _rev(env, case)))


def test_an_analyst_who_did_not_propose_still_cannot_review(case_env):
    env, t, analyst, reviewer, case, _ = case_env
    second_analyst = _member(env, t, "analyst")
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Payroll pattern, explained', %s)", (t, analyst, case, _rev(env, case)))
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN") as exc:
        env.rpc.execute("select aml_case_review(%s, %s, %s, 'approve', 'Looks fine to me', %s)", (t, second_analyst, case, _rev(env, case)))
    assert exc.value.sqlstate == "42501"


def test_a_returned_proposal_reopens_the_case_and_needs_a_reason(case_env):
    env, t, analyst, reviewer, case, _ = case_env
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Payroll pattern, explained', %s)", (t, analyst, case, _rev(env, case)))
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_review(%s, %s, %s, 'return', 'short', %s)", (t, reviewer, case, _rev(env, case)))
    env.rpc.execute("select aml_case_review(%s, %s, %s, 'return', 'Need the payroll contract', %s)", (t, reviewer, case, _rev(env, case)))
    assert env.sql.execute("select status, proposed_by from cases where id = %s", (case,)).fetchone() == ("open", None)


def test_a_stale_revision_is_rejected(case_env):
    env, t, analyst, _, case, _ = case_env
    stale = _rev(env, case)
    env.rpc.execute("select aml_case_assign(%s, %s, %s, %s, %s)", (t, analyst, case, analyst, stale))
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Explained by payroll', %s)", (t, analyst, case, stale))


# Tabs, line feeds, carriage returns, vertical tabs and form feeds around 9 visible characters.
_PADDED_SHORT = "\t\n\r\x0b\x0c  123456789 \t\n\r\x0b\x0c"


@pytest.mark.parametrize("blank", ["\t\n\t\n\t\n\t\n\t\n\t\n", "\r\n" * 8, "\x0b\x0c" * 6, _PADDED_SHORT])
def test_a_proposal_reason_of_whitespace_is_rejected_whatever_the_whitespace(case_env, blank):
    env, t, analyst, _, case, _ = case_env
    rev = _rev(env, case)
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', %s, %s)", (t, analyst, case, blank, rev))
    assert exc.value.sqlstate == "22023"
    assert env.sql.execute("select status, revision from cases where id = %s", (case,)).fetchone() == ("open", rev)


@pytest.mark.parametrize("action", ["approve", "return"])
@pytest.mark.parametrize("blank", ["\t\n\t\n\t\n\t\n\t\n\t\n", _PADDED_SHORT])
def test_a_review_reason_of_whitespace_is_rejected_whatever_the_whitespace(case_env, action, blank):
    env, t, analyst, reviewer, case, _ = case_env
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Payroll pattern, explained', %s)", (t, analyst, case, _rev(env, case)))
    rev = _rev(env, case)
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_review(%s, %s, %s, %s, %s, %s)", (t, reviewer, case, action, blank, rev))
    assert env.sql.execute("select status, revision from cases where id = %s", (case,)).fetchone() == ("under_review", rev)


def test_a_reason_with_whitespace_around_ten_visible_characters_is_accepted_and_stored_verbatim(case_env):
    env, t, analyst, _, case, _ = case_env
    reason = "\t\n 1234567890 \r\n"
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', %s, %s)", (t, analyst, case, reason, _rev(env, case)))
    assert env.sql.execute("select proposal_reason from cases where id = %s", (case,)).fetchone()[0] == reason


def test_a_note_of_line_breaks_is_rejected(case_env):
    env, t, analyst, _, case, _ = case_env
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_note(%s, %s, %s, %s, %s)", (t, analyst, case, "\n\t\r\n", _rev(env, case)))


def test_a_note_added_after_the_reviewer_read_the_case_invalidates_the_approval(case_env):
    env, t, analyst, reviewer, case, _ = case_env
    env.rpc.execute("select aml_case_propose(%s, %s, %s, 'no_action', 'Payroll pattern, explained', %s)", (t, analyst, case, _rev(env, case)))
    read_by_reviewer = _rev(env, case)
    new_rev = env.rpc.execute("select aml_case_note(%s, %s, %s, 'Customer sent new documents', %s)",
                              (t, analyst, case, read_by_reviewer)).fetchone()[0]
    assert new_rev == read_by_reviewer + 1
    with pytest.raises(psycopg.Error, match="AML_CONFLICT"):
        env.rpc.execute("select aml_case_review(%s, %s, %s, 'approve', 'Approved after reading', %s)", (t, reviewer, case, read_by_reviewer))


def test_non_members_and_other_tenants_cannot_act_on_a_case(case_env):
    env, t, analyst, _, case, _ = case_env
    outsider = str(uuid.uuid4())
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN"):
        env.rpc.execute("select aml_case_note(%s, %s, %s, 'hello', %s)", (t, outsider, case, _rev(env, case)))
    t2 = _tenant(env, "other")
    other_analyst, other_reviewer = _member(env, t2, "analyst"), _member(env, t2, "reviewer")
    rev = _rev(env, case)
    for stmt, args in [
        ("select aml_case_note(%s, %s, %s, 'hello', %s)", (t2, other_analyst, case, rev)),
        ("select aml_case_assign(%s, %s, %s, %s, %s)", (t2, other_analyst, case, other_analyst, rev)),
        ("select aml_case_propose(%s, %s, %s, 'no_action', 'A long enough reason', %s)", (t2, other_analyst, case, rev)),
        ("select aml_case_review(%s, %s, %s, 'approve', 'A long enough reason', %s)", (t2, other_reviewer, case, rev)),
    ]:
        with pytest.raises(psycopg.Error, match="AML_NOT_FOUND"):
            env.rpc.execute(stmt, args)
    assert env.rpc.execute("select aml_read_case(%s, %s)", (t2, case)).fetchone()[0] is None
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_case_assign(%s, %s, %s, %s, %s)", (t, analyst, case, other_analyst, rev))


def test_case_events_record_every_step_and_are_append_only(case_env):
    env, t, analyst, _, case, _ = case_env
    env.rpc.execute("select aml_case_note(%s, %s, %s, 'Called the customer', %s)", (t, analyst, case, _rev(env, case)))
    detail = env.rpc.execute("select aml_read_case(%s, %s)", (t, case)).fetchone()[0]
    assert [e["event_type"] for e in detail["events"]] == ["case_opened", "note"]
    assert len(detail["alerts"]) == 2
    for stmt in ("update case_events set payload = '{}'", "delete from case_events", "truncate case_events"):
        with pytest.raises(psycopg.Error) as exc:
            env.sql.execute(stmt)
        assert exc.value.sqlstate == "55000"


def test_the_audit_trail_records_who_did_what_through_return_and_approval(case_env):
    env, t, analyst, reviewer, case, alerts = case_env

    def step(fn, actor, *args):
        marks = ", ".join(["%s"] * (len(args) + 4))
        env.rpc.execute(f"select {fn}({marks})", (t, actor, case, *args, _rev(env, case)))

    step("aml_case_assign", reviewer, analyst)
    step("aml_case_propose", analyst, "no_action", "Payroll pattern, explained")
    step("aml_case_review", reviewer, "return", "Need the payroll contract")
    step("aml_case_propose", analyst, "str_filed", "No contract was provided")
    step("aml_case_review", reviewer, "approve", "Evidence supports an STR")
    events = env.rpc.execute("select aml_read_case(%s, %s)", (t, case)).fetchone()[0]["events"]
    assert [(e["event_type"], e["actor_id"], e["actor_role"]) for e in events] == [
        ("case_opened", analyst, "analyst"), ("case_assigned", reviewer, "reviewer"),
        ("decision_proposed", analyst, "analyst"), ("proposal_returned", reviewer, "reviewer"),
        ("decision_proposed", analyst, "analyst"), ("case_closed", reviewer, "reviewer")]
    assert sorted(events[0]["payload"]["alert_ids"]) == sorted(alerts)
    assert [e["payload"] for e in events[1:]] == [
        {"assignee": analyst}, {"decision": "no_action", "reason": "Payroll pattern, explained"},
        {"reason": "Need the payroll contract"}, {"decision": "str_filed", "reason": "No contract was provided"},
        {"decision": "str_filed", "reason": "Evidence supports an STR"}]


# -- round 2: point-in-time references, screening trace, tenant disabled while waiting -------------
def test_alerts_may_only_reference_the_tenants_transactions_up_to_as_of(env):
    a, b = _tenant(env, "a"), _tenant(env, "b")
    _ingest(env.rpc, a, [_tx("T1", ts="2026-12-01T09:00:00+07:00"), _tx("T2", ts="2026-12-01T11:00:00+07:00")])
    _ingest(env.rpc, b, [_tx("B1", ts="2026-12-01T08:00:00+07:00")])
    now = datetime.now(timezone.utc).isoformat()
    assert _alert(env, a, "ok", tx_external_ids=["T1"], as_of=now)
    # T1 happened at 09:00 but was only received now: an alert dated 10:00 cannot use it.
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _alert(env, a, "late_arrival", tx_external_ids=["T1"], as_of="2026-12-01T10:00:00+07:00")
    assert exc.value.sqlstate == "22023"
    for ids, key in ((["NOPE"], "missing"), (["B1"], "other_tenant")):
        with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
            _alert(env, a, key, tx_external_ids=ids, as_of=now)
    env.sql.execute("update transactions set received_at = '2026-12-01T12:00:00+07:00' where external_id in ('T1', 'T2')")
    for ids, key in ((["T2"], "after"), (["T1", "T2"], "mixed")):  # T2 happened after as_of
        with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
            _alert(env, a, key, tx_external_ids=ids, as_of="2026-12-01T10:00:00+07:00")


def test_an_infinite_alert_as_of_is_rejected(env):
    t = _tenant(env, "neoviet")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        _alert(env, t, "k", as_of="-infinity")


def _versions(hits=0):
    return [{"list": "OFAC_SDN", "version": "2026-12-17", "sha256": "a" * 64, "entry_count": 19635,
             "fetched_at": "2026-12-21T15:16:00Z", "names_screened": 2, "hits": hits},
            {"list": "UN", "version": "2026-12-20", "sha256": "b" * 64, "entry_count": 1008,
             "fetched_at": "2026-12-21T15:16:00Z", "names_screened": 2, "hits": 0}]


def test_every_batch_records_the_list_versions_that_screened_it_even_without_hits(env):
    a, b = _tenant(env, "a"), _tenant(env, "b")
    batch = _ingest(env.rpc, a, [_tx("T1")])["batch_id"]
    assert env.rpc.execute("select aml_record_screening(%s, %s, %s::jsonb)", (a, batch, json.dumps(_versions()))).fetchone()[0] == 2
    env.rpc.execute("select aml_record_screening(%s, %s, %s::jsonb)", (a, batch, json.dumps(_versions())))  # idempotent
    rows = env.sql.execute(
        "select v.list, v.version, s.hits from batch_screenings s join sanctions_list_versions v on v.id = s.list_version_id "
        "where s.batch_id = %s order by v.list", (batch,)).fetchall()
    assert rows == [("OFAC_SDN", "2026-12-17", 0), ("UN", "2026-12-20", 0)]
    with pytest.raises(psycopg.Error, match="AML_NOT_FOUND"):
        env.rpc.execute("select aml_record_screening(%s, %s, %s::jsonb)", (b, batch, json.dumps(_versions())))
    bad = _versions()
    bad[0]["entry_count"] = "many"
    with pytest.raises(psycopg.Error, match="AML_VALIDATION"):
        env.rpc.execute("select aml_record_screening(%s, %s, %s::jsonb)", (a, batch, json.dumps(bad)))


def _record(env, tenant, batch, versions):
    return env.rpc.execute("select aml_record_screening(%s, %s, %s::jsonb)", (tenant, batch, json.dumps(versions))).fetchone()[0]


@pytest.mark.parametrize("over", [
    {"fetched_at": "FUTURE_1"}, {"fetched_at": "infinity"}, {"fetched_at": "-infinity"}, {"fetched_at": None},
    {"fetched_at": "2026-12-21T15:16:00+99:00"}, {"version": ""}, {"version": " \t"}, {"version": None},
    {"version": "x" * 121}, {"version": 7}, {"names_screened": -1}, {"hits": None}, {"list": "EU"},
])
def test_an_invalid_list_version_is_never_recorded(env, over):
    t = _tenant(env, "neoviet")
    batch = _ingest(env.rpc, t, [_tx("T1")])["batch_id"]
    bad = _versions()
    bad[1].update({k: (_future(1) if v == "FUTURE_1" else v) for k, v in over.items()})
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        _record(env, t, batch, bad)
    assert exc.value.sqlstate == "22023"
    assert env.sql.execute("select count(*) from batch_screenings").fetchone()[0] == 0
    assert env.sql.execute("select count(*) from sanctions_list_versions").fetchone()[0] == 0


@pytest.mark.parametrize("over", [{"names_screened": 3}, {"hits": 1}])
def test_recording_a_batch_again_with_other_counts_is_a_conflict(env, over):
    t = _tenant(env, "neoviet")
    batch = _ingest(env.rpc, t, [_tx("T1")])["batch_id"]
    _record(env, t, batch, _versions())
    changed = _versions()
    changed[0].update(over)
    with pytest.raises(psycopg.Error, match="AML_CONFLICT") as exc:
        _record(env, t, batch, changed)
    assert exc.value.sqlstate == "P0409"
    assert env.sql.execute("select distinct names_screened, hits from batch_screenings").fetchall() == [(2, 0)]


def test_a_tenant_disabled_while_an_ingest_waits_for_the_lock_is_refused(env):
    t = _tenant(env, "neoviet")
    holder = psycopg.connect(env.url)
    holder.execute("select pg_advisory_xact_lock(hashtextextended('aml_ingest:' || %s, 0))", (t,))
    outcome: dict = {}

    def waiter():
        with psycopg.connect(env.url, autocommit=True) as conn:
            conn.execute("set role service_role")
            try:
                outcome["result"] = _ingest(conn, t, [_tx("T1")])
            except psycopg.Error as exc:
                outcome["error"] = str(exc)

    th = threading.Thread(target=waiter)
    th.start()
    import time
    time.sleep(1.0)
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t,))
    holder.commit()
    holder.close()
    th.join(timeout=30)
    assert "AML_FORBIDDEN" in outcome.get("error", ""), outcome
    assert env.sql.execute("select count(*) from transactions").fetchone()[0] == 0


# -- T3 follow-up: replay tenant check, whole seconds before the existing-row lookup --------------
def test_a_replay_for_a_tenant_disabled_while_it_waits_for_the_lock_is_refused(env):
    t = _tenant(env, "neoviet")
    rows, key = [_tx("T1")], str(uuid.uuid4())
    first = _ingest(env.rpc, t, rows, key)
    assert not first["replayed"]
    holder = psycopg.connect(env.url)
    holder.execute("select pg_advisory_xact_lock(hashtextextended('aml_ingest:' || %s, 0))", (t,))
    outcome: dict = {}

    def waiter():
        with psycopg.connect(env.url, autocommit=True) as conn:
            conn.execute("set role service_role")
            try:
                outcome["result"] = _ingest(conn, t, rows, key)
            except psycopg.Error as exc:
                outcome["error"] = str(exc)

    th = threading.Thread(target=waiter)
    th.start()
    import time
    time.sleep(1.0)
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t,))
    holder.commit()
    holder.close()
    th.join(timeout=30)
    assert "AML_FORBIDDEN" in outcome.get("error", ""), outcome
    assert "result" not in outcome


def test_a_fractional_second_ts_for_a_known_external_id_is_rejected_not_a_conflict(env):
    t = _tenant(env, "neoviet")
    _ingest(env.rpc, t, [_tx("T1")])
    with pytest.raises(psycopg.Error, match="AML_VALIDATION.*whole seconds"):
        _ingest(env.rpc, t, [_tx("T1", ts="2026-12-01T09:00:00.500+07:00")])
    assert env.sql.execute("select count(*) from ingest_batches").fetchone()[0] == 1

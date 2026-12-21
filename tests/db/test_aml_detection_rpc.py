"""PostgreSQL 16 tests for the AML T4 detection RPCs and append-only run log.

Uses only psycopg + pytest so CI job ``test-db-postgres`` runs it without DuckDB/PyYAML.
Every RPC runs as ``service_role`` under Supabase's default privileges.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")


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


def _tenant(env: Env, name: str) -> str:
    return str(env.sql.execute("insert into tenants (name) values (%s) returning id", (name,)).fetchone()[0])


def _tx(ext: str, ts: str, **over) -> dict:
    row = {
        "external_id": ext,
        "ts": ts,
        "from_account": "A1",
        "to_account": "B1",
        "amount": "1000",
        "currency": "USD",
        "payment_format": "ACH",
    }
    row.update(over)
    return row


def _ingest(env: Env, tenant: str, rows: list[dict]) -> dict:
    return env.rpc.execute(
        "select aml_ingest_batch(%s, %s, %s, 'api', %s::jsonb)",
        (tenant, str(uuid.uuid4()), _sha(rows), json.dumps(rows)),
    ).fetchone()[0]


def test_list_active_tenants_excludes_disabled(env):
    t1 = _tenant(env, "alpha")
    t2 = _tenant(env, "beta")
    t3 = _tenant(env, "gamma")
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t2,))

    active = [str(r[0]) for r in env.rpc.execute("select id from aml_list_active_tenants(null, 1000)").fetchall()]
    assert active == sorted([t1, t3])  # keyset order by id
    first = active[0]
    rest = [str(r[0]) for r in env.rpc.execute("select id from aml_list_active_tenants(%s, 1000)", (first,)).fetchall()]
    assert rest == active[1:]


def test_read_tenant_window_isolation_window_and_received_at_cut(env):
    ta = _tenant(env, "tenant_a")
    tb = _tenant(env, "tenant_b")

    _ingest(
        env,
        ta,
        [
            _tx("A_BEFORE", "2026-12-01T00:00:00Z"),
            _tx("A_START", "2026-12-02T00:00:00Z"),
            _tx("A_MID", "2026-12-03T12:00:00Z"),
            _tx("A_LATE_RX", "2026-12-03T13:00:00Z"),
            _tx("A_END", "2026-12-04T00:00:00Z"),
            _tx("A_AFTER", "2026-12-04T00:00:01Z"),
        ],
    )
    _ingest(env, tb, [_tx("B_MID", "2026-12-03T12:00:00Z")])

    # Control received_at explicitly to test the point-in-time cut
    env.sql.execute(
        "update transactions set received_at = '2026-12-04T00:00:00Z' where external_id not in ('A_LATE_RX', 'A_AFTER')"
    )
    # A row cannot be received before it happened (check ts <= received_at): A_AFTER arrives at its own time.
    env.sql.execute("update transactions set received_at = '2026-12-04T00:00:01Z' where external_id = 'A_AFTER'")
    env.sql.execute(
        "update transactions set received_at = '2026-12-04T00:05:00Z' where external_id = 'A_LATE_RX'"
    )

    rows_a = env.rpc.execute(
        "select external_id from aml_read_tenant_window(%s, %s, %s, %s, null, null, 1000)",
        (ta, "2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z"),
    ).fetchall()
    # Newest first, inclusive window [A_START..A_END], excluding A_BEFORE, A_AFTER, A_LATE_RX, and B_MID
    assert [r[0] for r in rows_a] == ["A_END", "A_MID", "A_START"]

    # Advancing received_by includes A_LATE_RX
    rows_a_later = env.rpc.execute(
        "select external_id from aml_read_tenant_window(%s, %s, %s, %s, null, null, 1000)",
        (ta, "2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:05:00Z"),
    ).fetchall()
    assert [r[0] for r in rows_a_later] == ["A_END", "A_LATE_RX", "A_MID", "A_START"]

    # Tenant B sees only its own row
    rows_b = env.rpc.execute(
        "select external_id from aml_read_tenant_window(%s, %s, %s, %s, null, null, 1000)",
        (tb, "2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:05:00Z"),
    ).fetchall()
    assert [r[0] for r in rows_b] == ["B_MID"]

    # Disabled tenant reads nothing
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (ta,))
    rows_disabled = env.rpc.execute(
        "select external_id from aml_read_tenant_window(%s, %s, %s, %s, null, null, 1000)",
        (ta, "2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:05:00Z"),
    ).fetchall()
    assert rows_disabled == []


def test_read_tenant_window_keyset_paging_with_ties_and_1000_cap(env):
    t = _tenant(env, "paged")
    # 7 rows sharing the same timestamp (ties) + 3 rows at earlier/later timestamps
    rows = [_tx(f"TIE_{i}", "2026-12-03T10:00:00Z") for i in range(7)] + [
        _tx("EARLIER", "2026-12-03T09:00:00Z"),
        _tx("LATER_1", "2026-12-03T11:00:00Z"),
        _tx("LATER_2", "2026-12-03T12:00:00Z"),
    ]
    _ingest(env, t, rows)
    now = env.sql.execute("select now()").fetchone()[0]

    seen: list[str] = []
    before_ts = None
    before_id = None
    pages = 0
    while True:
        page = env.rpc.execute(
            "select id, external_id, ts from aml_read_tenant_window(%s, %s, %s, %s, %s, %s, 3)",
            (t, "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z", now, before_ts, before_id),
        ).fetchall()
        if not page:
            break
        pages += 1
        assert len(page) <= 3
        seen.extend(r[1] for r in page)
        before_ts, before_id = page[-1][2], page[-1][0]

    assert pages == 4
    assert len(seen) == 10 and len(set(seen)) == 10
    assert seen[:2] == ["LATER_2", "LATER_1"]
    assert seen[-1] == "EARLIER"

    # Verify the 1000-row cap even when p_limit > 1000
    many = [_tx(f"M_{i}", "2026-12-03T08:00:00Z") for i in range(1050)]
    _ingest(env, t, many)
    now2 = env.sql.execute("select now()").fetchone()[0]
    first_big_page = env.rpc.execute(
        "select id from aml_read_tenant_window(%s, %s, %s, %s, null, null, 5000)",
        (t, "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z", now2),
    ).fetchall()
    assert len(first_big_page) == 1000


@pytest.mark.parametrize(
    "since,until,received_by,before_ts,before_id",
    [
        ("2026-11-01T00:00:00Z", "2026-12-03T00:00:00Z", "2026-12-04T00:00:00Z", None, None),  # 32 days > 31
        ("2026-12-05T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-05T00:00:00Z", None, None),  # inverted
        ("-infinity", "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z", None, None),
        ("2026-12-01T00:00:00Z", "infinity", "2026-12-04T00:00:00Z", None, None),
        ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z", "infinity", None, None),
        ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-03T00:00:00Z", None),
        ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z", None, str(uuid.uuid4())),
        ("2026-12-01T00:00:00Z", "2026-12-04T00:00:00Z", "2026-12-04T00:00:00Z", "infinity", str(uuid.uuid4())),
    ],
)
def test_read_tenant_window_rejects_invalid_windows_infinites_and_half_cursors(
    env, since, until, received_by, before_ts, before_id
):
    t = _tenant(env, "val")
    with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
        env.rpc.execute(
            "select * from aml_read_tenant_window(%s, %s, %s, %s, %s, %s, 100)",
            (t, since, until, received_by, before_ts, before_id),
        )
    assert exc.value.sqlstate == "22023"


def test_record_detection_run_and_append_only_immutability(env):
    t = _tenant(env, "runs")
    as_of = env.sql.execute("select now() - interval '5 seconds'").fetchone()[0]
    since = as_of - timedelta(hours=72)

    run_id = env.rpc.execute(
        "select aml_record_detection_run(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
        (t, since, as_of, as_of, 100, 12, 3, 2, "ok", json.dumps({"skipped_non_ach": 10})),
    ).fetchone()[0]
    assert isinstance(run_id, int) and run_id >= 1

    stored = env.sql.execute(
        "select rows_read, rows_skipped, detections, alerts_created, status, details "
        "from aml_detection_runs where id = %s",
        (run_id,),
    ).fetchone()
    assert stored == (100, 12, 3, 2, "ok", {"skipped_non_ach": 10})

    # Append-only: UPDATE, DELETE, TRUNCATE must raise SQLSTATE 55000
    for stmt in (
        "update aml_detection_runs set status = 'error'",
        "delete from aml_detection_runs",
        "truncate aml_detection_runs",
    ):
        with pytest.raises(psycopg.Error) as exc:
            env.sql.execute(stmt)
        assert exc.value.sqlstate == "55000"


def test_record_detection_run_validations_and_role_isolation(env):
    t = _tenant(env, "val_runs")
    as_of = env.sql.execute("select now() - interval '5 seconds'").fetchone()[0]
    since = as_of - timedelta(hours=72)
    future = env.sql.execute("select now() + interval '5 minutes'").fetchone()[0]

    bad_cases = [
        (t, since, as_of, future, 10, 0, 0, 0, "ok", "{}"),  # future as_of
        (t, since, as_of + timedelta(seconds=1), as_of, 10, 0, 0, 0, "ok", "{}"),  # until > as_of
        (t, as_of - timedelta(days=32), as_of, as_of, 10, 0, 0, 0, "ok", "{}"),  # > 31 days
        (t, "-infinity", as_of, as_of, 10, 0, 0, 0, "ok", "{}"),  # infinite
        (t, since, as_of, as_of, 10, 11, 0, 0, "ok", "{}"),  # skipped > read
        (t, since, as_of, as_of, -1, 0, 0, 0, "ok", "{}"),  # negative
        (t, since, as_of, as_of, 10, 0, 0, 0, "unknown", "{}"),  # invalid status
        (t, since, as_of, as_of, 10, 0, 0, 0, "ok", "[1,2]"),  # non-object details
    ]
    for params in bad_cases:
        with pytest.raises(psycopg.Error, match="AML_VALIDATION") as exc:
            env.rpc.execute(
                "select aml_record_detection_run(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)",
                params,
            )
        assert exc.value.sqlstate == "22023"

    # Disabled tenant rejected with AML_FORBIDDEN
    env.sql.execute("update tenants set disabled_at = now() where id = %s", (t,))
    with pytest.raises(psycopg.Error, match="AML_FORBIDDEN") as exc:
        env.rpc.execute(
            "select aml_record_detection_run(%s, %s, %s, %s, 0, 0, 0, 0, 'ok', '{}'::jsonb)",
            (t, since, as_of, as_of),
        )
    assert exc.value.sqlstate == "42501"

    # anon and authenticated roles cannot execute new RPCs or access table/sequence
    for role in ("anon", "authenticated"):
        with psycopg.connect(env.url, autocommit=True) as conn:
            conn.execute(f"set role {role}")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("select * from aml_list_active_tenants(null, 1000)")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("select * from aml_detection_runs")
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("select nextval('aml_detection_runs_id_seq')")

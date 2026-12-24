"""The demo tenant is reset every night; the case log of every other tenant stays append-only."""
from __future__ import annotations

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.db.test_cases_api import _h, env  # noqa: E402,F401


def _open(client, tenant, alert, title="Fan-out"):
    r = client.post(f"/api/v1/tenants/{tenant}/cases", headers=_h("analyst"), json={"alert_ids": [alert], "title": title})
    assert r.status_code == 201, r.text
    return r.json()["case_id"]


def test_reset_clears_the_demo_and_leaves_three_example_cases(env):  # noqa: F811
    client, admin, tenant, _, _, alerts, _ = env
    _open(client, tenant, alerts[0], "Left by a visitor")
    assert admin.execute("select aml_reset_demo()").fetchone()[0] == 0  # not a demo tenant: nothing happens
    assert admin.execute("select count(*) from cases where title = 'Left by a visitor'").fetchone()[0] == 1

    admin.execute("update tenants set is_demo = true where id = %s", (tenant,))
    for _ in range(2):
        assert admin.execute("select aml_reset_demo()").fetchone()[0] == 1
        rows = admin.execute("select status, title from cases where tenant_id = %s order by status", (tenant,)).fetchall()
        assert [r[0] for r in rows] == ["closed", "open", "under_review"]
        assert all(r[1].startswith("Example: account ACC-1") for r in rows)
        assert admin.execute("select count(*) from alerts where status = 'open'").fetchone()[0] == 0
    case = admin.execute("select id from cases where status = 'under_review'").fetchone()[0]
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/review", headers=_h("reviewer"),
                    json={"action": "approve", "reason": "Agreed, clear pattern.", "expected_revision": 2})
    assert r.status_code == 200, r.text


def test_the_log_of_a_real_tenant_cannot_be_deleted(env):  # noqa: F811
    client, admin, tenant, _, _, alerts, _ = env
    _open(client, tenant, alerts[0])
    for sql in ("delete from case_events", "update case_events set event_type = 'x'", "truncate case_events"):
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
            admin.execute(sql)
    admin.execute("update tenants set is_demo = true where id = %s", (tenant,))
    with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        admin.execute("update case_events set event_type = 'x'")
    admin.execute("delete from case_events")


def test_api_roles_cannot_reset_or_mark_a_demo(env, pg_db):  # noqa: F811
    for role in ("anon", "authenticated", "service_role"):
        with psycopg.connect(pg_db, autocommit=True) as conn:
            conn.execute(f"set role {role}")
            for sql in ("select aml_reset_demo()", "update tenants set is_demo = true"):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(sql)


def test_the_demo_has_a_daily_limit_of_case_actions(env):  # noqa: F811
    client, admin, tenant, _, users, alerts, _ = env
    case = _open(client, tenant, alerts[0])
    admin.execute("insert into case_events (tenant_id, case_id, actor_id, actor_role, event_type) "
                  "select %s, %s, %s, 'analyst', 'note' from generate_series(1, 500)", (tenant, case, users["analyst"]))
    note = {"note": "one more", "expected_revision": 1}
    admin.execute("update tenants set is_demo = true where id = %s", (tenant,))
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/notes", headers=_h("analyst"), json=note)
    assert r.status_code == 409 and "reset every night" in r.text
    admin.execute("update tenants set is_demo = false where id = %s", (tenant,))
    r = client.post(f"/api/v1/tenants/{tenant}/cases/{case}/notes", headers=_h("analyst"), json=note)
    assert r.status_code == 200, r.text

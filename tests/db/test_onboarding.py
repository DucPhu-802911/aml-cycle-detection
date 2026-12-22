"""Onboarding and the demo replay against the real migrations on PG16 (through the API)."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402
from scripts.aml_onboard import OnboardingError, new_api_key, onboard  # noqa: E402
from scripts.aml_replay_demo import default_anchor, load_rows, replay, to_api_rows  # noqa: E402


@pytest.fixture()
def repo(pg_db):
    r = PsycopgRepo(pg_db)
    set_repo(r)
    yield r
    set_repo(None)
    r.close()


def test_new_keys_match_the_api_format_and_only_the_hash_is_stored(repo, pg_db):
    key, digest = new_api_key("nv_live1")
    assert key.startswith("amlk_nv_live1_") and hashlib.sha256(key.encode()).hexdigest() == digest
    reviewer = str(uuid.uuid4())
    out = onboard(repo, "NeoViet360", "VND", "prod", [(reviewer, "reviewer")], prefix="nv_live1")
    with psycopg.connect(pg_db) as admin:
        stored = admin.execute("select prefix, key_sha256 from api_keys").fetchall()
        members = admin.execute("select user_id::text, role from tenant_members").fetchall()
    assert stored == [("nv_live1", hashlib.sha256(out["api_key"].encode()).hexdigest())]
    assert out["api_key"] not in str(stored) and members == [(reviewer, "reviewer")]
    with pytest.raises(ValueError):
        new_api_key("bad prefix!")


def test_a_second_key_for_an_existing_tenant(repo):
    first = onboard(repo, "NeoViet360", "VND", "prod", [])
    second = onboard(repo, "NeoViet360", "VND", "rotation", [], tenant_id=first["tenant_id"])
    assert second["tenant_id"] == first["tenant_id"] and second["api_key"] != first["api_key"]


def test_the_demo_replay_is_stored_once_and_scored(repo, pg_db):
    out = onboard(repo, "Demo", "VND", "demo", [])
    rows, skipped = to_api_rows(load_rows(300), default_anchor(datetime.now(timezone.utc)))
    assert rows and all(r["ts"].endswith("+07:00") for r in rows)
    with TestClient(app) as client:
        first = replay(client, out["api_key"], rows, batch_size=100, slice_id="t")
        again = replay(client, out["api_key"], rows, batch_size=100, slice_id="t")
    assert not first["errors"], first["errors"]
    assert first["inserted"] == len(rows) and first["scored"] > 0
    assert again["replayed_batches"] == again["batches"] == first["batches"] and again["inserted"] == 0
    with psycopg.connect(pg_db) as admin:
        assert admin.execute("select count(*) from transactions").fetchone()[0] == len(rows)
    assert sum(skipped.values()) == 300 - len(rows)


# -- review round 1 --------------------------------------------------------------------------------
@pytest.mark.parametrize("kwargs", [
    {"prefix": "bad prefix!"},
    {"members": [("not-a-uuid", "analyst")]},
    {"members": [(str(uuid.uuid4()), "owner")]},
    {"currency": "vnd"},
    {"tenant_id": "nope"},
])
def test_invalid_onboarding_input_writes_nothing(repo, pg_db, kwargs):
    args = {"tenant": "NeoViet360", "currency": "VND", "key_label": "prod", "members": []}
    args.update(kwargs)
    with pytest.raises(ValueError):
        onboard(repo, **args)
    with psycopg.connect(pg_db) as admin:
        assert admin.execute("select count(*) from tenants").fetchone()[0] == 0
        assert admin.execute("select count(*) from api_keys").fetchone()[0] == 0


def test_a_failure_after_the_tenant_exists_issues_no_key_and_names_the_tenant(repo, pg_db):
    class FailingMember:
        def call(self, fn, args):
            if fn == "aml_add_member":
                raise RuntimeError("network down")
            return repo.call(fn, args)

    with pytest.raises(OnboardingError) as exc:
        onboard(FailingMember(), "NeoViet360", "VND", "prod", [(str(uuid.uuid4()), "analyst")])
    with psycopg.connect(pg_db) as admin:
        assert [str(r[0]) for r in admin.execute("select id from tenants").fetchall()] == [exc.value.tenant_id]
        assert admin.execute("select count(*) from api_keys").fetchone()[0] == 0
    # Resuming with the printed tenant id completes onboarding.
    out = onboard(repo, "NeoViet360", "VND", "prod", [(str(uuid.uuid4()), "analyst")], tenant_id=exc.value.tenant_id)
    assert out["tenant_id"] == exc.value.tenant_id


def test_the_replay_is_deterministic_for_an_anchor_and_never_stores_twice(repo, pg_db):
    out = onboard(repo, "Demo", "VND", "demo", [])
    raw = load_rows(120)
    anchor = default_anchor(datetime.now(timezone.utc))
    rows_a, _ = to_api_rows(raw, anchor)
    assert rows_a == to_api_rows(raw, anchor)[0]  # same anchor, same payload, same keys
    later, _ = to_api_rows(raw, anchor - timedelta(hours=2))
    with TestClient(app) as client:
        first = replay(client, out["api_key"], rows_a, batch_size=50, slice_id=f"t:{anchor.isoformat()}")
        again = replay(client, out["api_key"], rows_a, batch_size=50, slice_id=f"t:{anchor.isoformat()}")
        other = replay(client, out["api_key"], later, batch_size=50, slice_id=f"t:{(anchor - timedelta(hours=2)).isoformat()}")
    assert not first["errors"] and not again["errors"] and not other["errors"]
    assert again["replayed_batches"] == again["batches"]
    assert other["inserted"] == 0 and other["conflicts"] == len(later)  # same ids, new times: never stored again
    with psycopg.connect(pg_db) as admin:
        assert admin.execute("select count(*) from transactions").fetchone()[0] == len(rows_a)


class _Resp:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self._body, self.headers, self.text = status, body or {}, headers or {}, str(body)

    def json(self):
        return self._body


def test_transient_failures_are_retried_with_the_same_key_and_a_persistent_one_stops_the_replay():
    ok = {"replayed": False, "inserted": 1, "duplicates": [], "conflicts": [], "scored": 1, "alerts_created": 0}
    sent, sleeps = [], []

    class Flaky:
        def post(self, path, content, headers):
            sent.append(headers["Idempotency-Key"])
            if len(sent) == 1:
                return _Resp(429, headers={"Retry-After": "3"})
            if len(sent) == 2:
                raise ConnectionError("reset")
            if len(sent) == 3:
                return _Resp(503, {"detail": {"unfinished": ["sanctions_screening"]}})
            if len(sent) == 4:
                return _Resp(201, ok)
            return _Resp(500)

    rows = [{"external_id": f"x{i}"} for i in range(3)]
    totals = replay(Flaky(), "k", rows, batch_size=1, attempts=4, backoff=1.0, sleep=sleeps.append)
    assert sent[0] == sent[1] == sent[2] == sent[3]  # batch 0: one key across its retries
    assert sleeps[0] == 3.0  # honours Retry-After
    assert totals["inserted"] == 1 and totals["stopped_at_batch"] == 1
    assert len(set(sent[4:])) == 1 and sent[4] != sent[0] and len(sent) == 8  # batch 1 tried 4 times; batch 2 never sent


def test_replay_rejects_batch_sizes_the_api_would_refuse():
    for size in (0, -1, 5_001):
        with pytest.raises(ValueError):
            replay(object(), "k", [{"external_id": "x"}], batch_size=size)


def test_a_trailing_newline_never_passes_validation(repo):
    with pytest.raises(ValueError):
        onboard(repo, "NeoViet360", "VND", "prod", [], prefix="nv_live1\n")
    with pytest.raises(ValueError):
        onboard(repo, "NeoViet360", "VND\n", "prod", [])

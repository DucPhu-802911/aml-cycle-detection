"""Onboarding and the demo replay against the real migrations on PG16 (through the API)."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

import pytest

psycopg = pytest.importorskip("psycopg")
from fastapi.testclient import TestClient  # noqa: E402

from api.aml_service.repo import PsycopgRepo, set_repo  # noqa: E402
from api.main import app  # noqa: E402
from scripts.aml_onboard import new_api_key, onboard  # noqa: E402
from scripts.aml_replay_demo import load_rows, replay, to_api_rows  # noqa: E402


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
    rows, skipped = to_api_rows(load_rows(300), datetime.now(timezone.utc))
    assert rows and all(r["ts"].endswith("+07:00") for r in rows)
    with TestClient(app) as client:
        first = replay(client, out["api_key"], rows, batch_size=100, slice_id="t")
        again = replay(client, out["api_key"], rows, batch_size=100, slice_id="t")
    assert not first["errors"], first["errors"]
    assert first["inserted"] == len(rows) and first["scored"] > 0
    assert again["replayed_batches"] == again["batches"] == first["batches"] and again["inserted"] == 0
    with psycopg.connect(pg_db) as admin:
        assert admin.execute("select count(*) from transactions").fetchone()[0] == len(rows)
    assert skipped == 300 - len(rows)

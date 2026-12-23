"""/api/v1 lookups (API key, sign-in token) are limited per address before they reach Supabase."""
from __future__ import annotations

from fastapi.testclient import TestClient

from api import client_ip
from api.aml_service import auth, routes
from api.main import app


def test_unknown_keys_and_tokens_stop_reaching_supabase_after_the_limit(monkeypatch):
    lookups = []

    class Repo:
        def call(self, fn, args):
            lookups.append(fn)
            return []

    monkeypatch.setattr(routes, "get_repo", Repo)
    monkeypatch.setattr(client_ip.v1_limiter, "max_requests", 4)
    client_ip.v1_limiter.reset()
    auth.set_verifier(lambda token: lookups.append("token") or "00000000-0000-4000-8000-000000000001")
    try:
        client = TestClient(app)
        key = {"X-API-Key": "amlk_unknown1_" + "x" * 30}
        batch = "/api/v1/batches/00000000-0000-4000-8000-000000000001/screening"
        assert [client.get(batch, headers=key).status_code for _ in range(4)] == [401] * 4
        blocked = client.get(batch, headers=key)
        assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1
        assert client.get("/api/v1/me", headers={"Authorization": "Bearer abc"}).status_code == 429
        assert lookups == ["aml_resolve_api_key"] * 4
    finally:
        auth.set_verifier(None)
        client_ip.v1_limiter.reset()

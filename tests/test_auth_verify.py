"""Supabase Auth token verification against a mocked Auth server (no network)."""
from __future__ import annotations

import uuid

import pytest

httpx = pytest.importorskip("httpx")
from fastapi import HTTPException  # noqa: E402

from api.aml_service import auth  # noqa: E402

USER = str(uuid.uuid4())


@pytest.fixture()
def auth_server(monkeypatch):
    """Route auth's httpx.get through a MockTransport; returns a function that sets the handler."""
    monkeypatch.setenv("AML_SUPABASE_URL", "https://auth.invalid/")
    monkeypatch.setenv("AML_SUPABASE_ANON_KEY", "anon-key")
    auth.set_verifier(None)

    def install(handler):
        def get(url, **kwargs):
            with httpx.Client(transport=httpx.MockTransport(handler)) as client:
                return client.get(url, **kwargs)

        monkeypatch.setattr(httpx, "get", get)

    return install


def _status(header: str = "Bearer token-1") -> int:
    with pytest.raises(HTTPException) as exc:
        auth.user_from_authorization(header)
    return exc.value.status_code


def test_a_valid_token_gives_the_user_id_and_is_sent_with_the_anon_key(auth_server):
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers["authorization"], key=request.headers["apikey"])
        return httpx.Response(200, json={"id": USER, "user_metadata": {"role": "admin"}})

    auth_server(handler)
    assert auth.user_from_authorization("Bearer token-1") == USER
    assert seen == {"url": "https://auth.invalid/auth/v1/user", "auth": "Bearer token-1", "key": "anon-key"}


@pytest.mark.parametrize("upstream, expected", [(401, 401), (403, 401), (404, 503), (429, 503), (500, 503), (302, 503)])
def test_auth_server_errors_are_401_only_for_a_refused_token(auth_server, upstream, expected):
    auth_server(lambda request: httpx.Response(upstream, json={"msg": "x"}))
    assert _status() == expected


@pytest.mark.parametrize("body", [b"not json", b"[]", b"{}", b'{"id": "not-a-uuid"}', b"null"])
def test_a_reply_without_a_user_id_is_503(auth_server, body):
    auth_server(lambda request: httpx.Response(200, content=body))
    assert _status() == 503


def test_an_unreachable_auth_server_is_503(auth_server):
    def handler(request):
        raise httpx.ConnectTimeout("timed out", request=request)

    auth_server(handler)
    assert _status() == 503


@pytest.mark.parametrize("missing", ["AML_SUPABASE_URL", "AML_SUPABASE_ANON_KEY"])
def test_sign_in_that_is_not_configured_is_503_without_a_request(auth_server, monkeypatch, missing):
    auth_server(lambda request: pytest.fail("no request expected"))
    monkeypatch.delenv(missing)
    assert _status() == 503

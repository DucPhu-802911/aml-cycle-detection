"""Security headers, and which browser origins may read which part of the API."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.main import app

ROOT = Path(__file__).resolve().parent.parent
WEB = "https://aml-cycle-web.onrender.com"


@pytest.mark.parametrize("path, status", [("/openapi.json", 200), ("/api/v1/me", 401), ("/api/nope", 404)])
def test_every_answer_carries_the_security_headers(path, status):
    r = TestClient(app).get(path)
    assert r.status_code == status
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "max-age=" in r.headers["strict-transport-security"]


@pytest.mark.parametrize("path, origin, allowed", [
    ("/api/v1/me", WEB, WEB),
    ("/api/v1/me", "https://evil.example", None),
    ("/api/score", "https://evil.example", "*"),
])
def test_only_the_web_app_may_call_the_monitoring_api_from_a_browser(path, origin, allowed):
    ask = {"Origin": origin, "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "authorization"}
    client = TestClient(app)
    assert client.options(path, headers=ask).headers.get("access-control-allow-origin") == allowed
    assert client.get(path, headers={"Origin": origin}).headers.get("access-control-allow-origin") == allowed


@pytest.mark.parametrize("file", ["render.yaml", "web/nginx.conf"])
def test_the_web_app_cannot_be_framed(file):
    text = (ROOT / file).read_text(encoding="utf-8")
    assert "frame-ancestors 'none'" in text and "X-Frame-Options" in text and "nosniff" in text

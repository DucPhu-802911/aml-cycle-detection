"""The read-only research API on the committed processed data."""
from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from api import main as api_main


@pytest.fixture(scope="module")
def client():
    with TestClient(api_main.app, raise_server_exceptions=False) as c:
        yield c


def test_accounts_marked_published_have_a_profile_and_the_others_do_not(client):
    alerts = client.get("/api/typologies").json()["alerts"]
    by_flag = {flag: sorted({a["account"] for a in alerts if a["account_published"] is flag}) for flag in (True, False)}
    assert by_flag[True] and by_flag[False]
    assert all(client.get(f"/api/accounts/{a}").status_code == 200 for a in by_flag[True])
    assert all(client.get(f"/api/accounts/{a}").status_code == 404 for a in by_flag[False])


def test_account_page_marks_which_counterparties_have_a_profile(client):
    top = client.get("/api/accounts/top").json()[0]["account"]
    d = client.get(f"/api/accounts/{top}").json()
    nodes = {n["id"]: n["published"] for n in d["network"]["nodes"]}
    assert nodes[top] is True and False in nodes.values()
    for t in d["transactions"]:
        assert t["counterparty_published"] is nodes[t["dst"] if t["direction"] == "out" else t["src"]]
    for acc in [a for a, ok in nodes.items() if not ok][:3]:
        assert client.get(f"/api/accounts/{acc}").status_code == 404

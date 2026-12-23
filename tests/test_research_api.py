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


@pytest.mark.parametrize("path", [
    "cycles?page=99999999999999999999", "cycles?min_score=" + "9" * 45, "cycles?sort=nope", "cycles?order=up",
    "cycles?laundering=maybe", "cycles?day=yesterday", "typologies?typology=nope", "cycles/export.csv?sort=nope",
])
def test_invalid_query_values_are_422(client, path):
    assert client.get(f"/api/{path}").status_code == 422


def test_cycle_amounts_sort_and_filter_in_usd(client):
    rows = client.get("/api/cycles?sort=amount_usd&order=desc&page_size=200&min_amount_usd=1000").json()["rows"]
    usd = [r["amount_usd"] for r in rows]
    assert len({r["currency_out"] for r in rows}) > 1
    assert usd == sorted(usd, reverse=True) and min(usd) >= 1000


def test_every_sort_the_api_offers_is_a_column():
    from typing import get_args

    from api import service

    assert set(get_args(api_main.CycleSort)) == service.SORTS

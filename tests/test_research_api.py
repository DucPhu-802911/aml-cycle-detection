"""The read-only research API on the committed processed data."""
from __future__ import annotations

import re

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


def test_alert_queue_holds_the_full_top_of_both_scores(client):
    from api import db

    d = client.get("/api/alerts?window=24&limit=300").json()
    got = {r["cycle_id"] for r in d["rows"]}
    top = {}
    for a, b in (("pit", "batch"), ("batch", "pit")):
        top[a] = [r["cycle_id"] for r in db.query(
            f"SELECT cycle_id FROM cycles WHERE max_gap_h <= 24 "
            f"ORDER BY risk_score_{a} DESC, risk_score_{b} DESC, end_ts, cycle_id LIMIT 300")]
    assert got == set(top["pit"]) | set(top["batch"]) and set(top["batch"]) - set(top["pit"])
    # What the UI does: a stable sort by the batch score, cut at the limit, gives the batch queue in order.
    ui = sorted(d["rows"], key=lambda r: -r["risk_score_batch"])[: d["limit"]]
    assert [r["cycle_id"] for r in ui] == top["batch"]


@pytest.mark.parametrize("mode, column", [("batch", "precision_at_k"), ("pit", "precision_at_k_pit")])
def test_simulator_default_weights_reproduce_the_published_curve(client, mode, column):
    d = client.get("/api/alerts?window=24&limit=1").json()
    ranked = sorted(d["sim_pool"], key=lambda r: -(45 * r[f"rep_{mode}"] + 30 * r["ach"] + 15 * r["h3"] + 10 * r["fast"]))
    for p in d["precision_curve"]:
        assert sum(r["laund"] for r in ranked[: p["k"]]) / p["k"] == pytest.approx(p[column]), p["k"]


def test_ties_have_one_fixed_order(client):
    """Static snapshots and live answers list equal rows in the same order, so nothing jumps on load."""
    a = client.get("/api/typologies").json()["alerts"]
    assert a == sorted(a, key=lambda r: (-r["tx_count"], -r["amount_usd"], r["day"], r["alert_id"]))
    t = client.get("/api/accounts/top").json()
    assert t == sorted(t, key=lambda r: (-r["cycles_24h"], -r["max_risk_pit"], r["account"]))
    q = client.get("/api/alerts").json()["rows"]
    assert [b["band"] for b in client.get("/api/alerts").json()["bands"]] == ["High", "Low", "Medium"]
    assert q == sorted(q, key=lambda r: (-r["risk_score_pit"], -r["risk_score_batch"], r["end_ts"], r["cycle_id"]))


def test_dbt_test_counts_match_the_dbt_project(client):
    from pathlib import Path

    import yaml

    dbt = Path(__file__).resolve().parent.parent / "dbt"
    counts = {}
    for m in yaml.safe_load((dbt / "models" / "schema.yml").read_text(encoding="utf-8"))["models"]:
        counts[m["name"]] = len(m.get("tests", [])) + sum(len(c.get("tests", [])) for c in m.get("columns", []))
    for singular in (dbt / "tests").glob("*.sql"):
        counts[re.findall(r"FROM \{\{ ref\('(\w+)'\)", singular.read_text(encoding="utf-8"))[-1]] += 1  # the model it checks
    assert {m["name"]: m["tests"] for m in client.get("/api/pipeline").json()["dbt_models"]} == counts
    assert sum(counts.values()) == 38


# ---------------- Money is counted once per transaction ----------------

def _captured(d, k, mode="pit"):
    """What the simulator does: distinct labelled transactions of the first k cases of the ranking."""
    ranked = sorted(d["sim_pool"], key=lambda r: -(45 * r[f"rep_{mode}"] + 30 * r["ach"] + 15 * r["h3"] + 10 * r["fast"]))
    return sum(d["sim_tx_usd"][i] for i in {i for r in ranked[:k] for i in r["tx"]})


def _usd_from_rows(edges, cycle_ids=None):
    """Independent of the API's SQL: pandas over the raw Parquet rows."""
    from pipeline.config import FX_TO_USD

    e = edges if cycle_ids is None else edges[edges["cycle_id"].isin(cycle_ids)]
    e = e[e["label"] == 1].drop_duplicates("tx_id")
    return float((e["amount_paid"] * e["currency_paid"].map(FX_TO_USD)).sum())


@pytest.fixture(scope="module")
def edges_24h():
    import pandas as pd

    from api import db

    c = pd.read_parquet(f"{db.DATA_DIR}/cycles.parquet", columns=["cycle_key", "cycle_id", "start_day", "max_gap_h"])
    e = pd.read_parquet(f"{db.DATA_DIR}/cycle_edges.parquet")
    return e.merge(c[c["max_gap_h"] <= 24], on="cycle_key")


@pytest.mark.parametrize("k", [10, 200, 600, None])
def test_simulator_counts_every_transaction_once(client, edges_24h, k):
    d = client.get("/api/alerts?window=24&limit=1").json()
    ranked = sorted(d["sim_pool"], key=lambda r: -(45 * r["rep_pit"] + 30 * r["ach"] + 15 * r["h3"] + 10 * r["fast"]))
    want = _usd_from_rows(edges_24h, [r["cycle_id"] for r in ranked[:k]])
    assert _captured(d, k) == pytest.approx(want, abs=2)
    if k is None:
        assert sum(r["usd"] for r in d["sim_pool"] if r["laund"]) > 3 * want  # what adding up cases would give


def test_simulator_agrees_with_the_typology_page(client, edges_24h):
    """All hold-out cases plus the development day's own transactions = the round-trip row of the rule comparison."""
    d = client.get("/api/alerts?window=24&limit=1").json()
    summary = {r["typology"]: r for r in client.get("/api/typologies").json()["summary"]}
    held_out = set(edges_24h.loc[edges_24h["start_day"] != "2022-09-05", "tx_id"])
    dev_only = _usd_from_rows(edges_24h[~edges_24h["tx_id"].isin(held_out)])
    assert _captured(d, None) + dev_only == pytest.approx(summary["ROUND_TRIP"]["amount_usd_laundering"], abs=2)


def test_overview_money_agrees_with_the_typology_page(client):
    d = client.get("/api/overview?window=24").json()
    rt = next(r for r in d["typologies"] if r["typology"] == "ROUND_TRIP")
    assert d["pit_summary"]["usd_flagged"] == pytest.approx(rt["amount_usd_flagged"], abs=1)
    assert d["pit_summary"]["usd_laundering"] == pytest.approx(rt["amount_usd_laundering"], abs=1)


def test_overview_says_how_many_cases_precision_covers(client):
    assert client.get("/api/overview?window=24").json()["pit_summary"]["top_k"] == 200
    assert 0 < client.get("/api/overview?window=1").json()["pit_summary"]["top_k"] < 200


# ---------------- Lists say how much there is, and give all of it ----------------

@pytest.mark.parametrize("typology", ["FAN_OUT", "PASS_THROUGH"])
def test_every_typology_alert_can_be_paged_to(client, typology):
    total = next(r["alerts"] for r in client.get("/api/typologies").json()["summary"] if r["typology"] == typology)
    got, page = [], None
    while page is None or page:
        d = client.get(f"/api/typologies?typology={typology}&limit=150&offset={len(got)}").json()
        assert d["offset"] == len(got)
        page = d["alerts"]
        got += [a["alert_id"] for a in page]
    assert len(got) == len(set(got)) == total
    # The first page of the unfiltered list starts the filtered one too: the UI pages on from there.
    first = [a["alert_id"] for a in client.get("/api/typologies").json()["alerts"] if a["typology"] == typology]
    assert first == got[: len(first)]


def test_account_search_reports_and_pages_all_matches(client):
    first = client.get("/api/accounts/search?q=Saudi").json()
    total = first[0]["total_matches"]
    assert len(first) == 20 < total
    rest = client.get("/api/accounts/search?q=Saudi&limit=200&offset=20").json()
    assert len({r["account"] for r in first + rest}) == len(first + rest) == total


def test_cycles_are_found_by_the_account_number_the_table_shows(client):
    def total(q):
        return client.get("/api/cycles", params={"q": q}).json()["total"]

    assert total("222_811B83280") == total("811B83280") == total("811b83280") == total("811B83280\u00b7222") == 39
    assert total("811B8328") == 0  # an account number matches whole, not in part
    assert client.get("/api/accounts/search", params={"q": "811B83280\u00b7222"}).json()[0]["account"] == "222_811B83280"


def test_neither_order_nor_ids_of_typology_alerts_give_the_label_away(client):
    for typology in ("FAN_OUT", "PASS_THROUGH"):
        rows = []
        for offset in (0, 500):
            rows += client.get(f"/api/typologies?typology={typology}&limit=500&offset={offset}").json()["alerts"]
        laundering = sum(r["is_laundering"] for r in rows)
        for order in (rows, sorted(rows, key=lambda r: r["alert_id"])):
            assert sum(r["is_laundering"] for r in order[:laundering]) < 0.8 * laundering

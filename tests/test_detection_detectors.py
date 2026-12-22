"""Unit tests for the pure DuckDB AML typology detection library (aml_detection/).

Covers:
  - config/detection.yml loading and defaults matching pipeline/config.py
  - Round-trip 2-hop and 3-hop cycles (positive, negative, exact boundaries, dedupe, hubs, self-transfers)
  - Fan-out (positive, boundary 4 vs 5, multi-day timezone split, non-ACH skip counting)
  - Pass-through / gather-scatter (positive, boundary in=2/3 & out=1/2, non-ACH skip, combined alert)
  - Currency conversion strictly via pipeline.config.FX_TO_USD (no 1.0 fallback; unknown skipped & counted)
  - Alert payloads, stable dedupe keys (incl. long-ID SHA-256 fallback), USD evidence, human-readable reasons
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from aml_detection import (
    DEFAULT_CONFIG_PATH,
    ISO_TO_MODEL_CURRENCY,
    DetectionConfig,
    build_alerts,
    currency_to_usd_rate,
    detect_all,
    detect_cycles,
    detect_typologies,
    load_config,
)
from aml_detection.alerts import cycle_dedupe_key, fan_out_dedupe_key, pass_through_dedupe_key
from pipeline.config import FX_TO_USD
from pipeline.tx_features import PAYMENT_FORMATS

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)


def _row(
    ext: str,
    src: str,
    dst: str,
    *,
    ts: datetime | str,
    amount: float = 1000.0,
    currency: str = "USD",
    payment_format: str | None = "ACH",
    currency_received: str | None = None,
) -> dict:
    r = {
        "external_id": ext,
        "from_account": src,
        "to_account": dst,
        "ts": ts,
        "amount": amount,
        "currency": currency,
        "payment_format": payment_format,
    }
    if currency_received is not None:
        r["currency_received"] = currency_received
    return r


def test_default_config_matches_research_pipeline():
    cfg = load_config(DEFAULT_CONFIG_PATH)
    assert cfg.window_hours == 24
    assert cfg.fan_out_min_peers == 5
    assert cfg.pass_through_min_in == 3
    assert cfg.pass_through_min_out == 2
    assert cfg.hub_threshold == 1000
    assert cfg.since_hours == 72


def test_cycles_positive_negative_and_exact_boundaries():
    rows = [
        # 2-hop within window (5h) -> POSITIVE
        _row("c2_1", "A", "B", ts=T0),
        _row("c2_2", "B", "A", ts=T0 + timedelta(hours=5)),
        # 2-hop at exact 24h boundary -> POSITIVE
        _row("b2_1", "B1", "B2", ts=T0),
        _row("b2_2", "B2", "B1", ts=T0 + timedelta(hours=24)),
        # 2-hop at 24h + 1s -> NEGATIVE
        _row("slow_1", "F", "G", ts=T0),
        _row("slow_2", "G", "F", ts=T0 + timedelta(hours=24, seconds=1)),
        # 2-hop same timestamp (0h gap) -> POSITIVE (deduplicated once)
        _row("zero_1", "Z1", "Z2", ts=T0 + timedelta(hours=2)),
        _row("zero_2", "Z2", "Z1", ts=T0 + timedelta(hours=2)),
        # 3-hop within window (10h + 10h) -> POSITIVE (reported once, not 3 rotations)
        _row("c3_1", "C", "D", ts=T0),
        _row("c3_2", "D", "E", ts=T0 + timedelta(hours=10)),
        _row("c3_3", "E", "C", ts=T0 + timedelta(hours=20)),
        # 3-hop with non-ACH format (Wire is accepted for cycles) -> POSITIVE
        _row("w3_1", "W1", "W2", ts=T0, payment_format="Wire"),
        _row("w3_2", "W2", "W3", ts=T0 + timedelta(hours=1), payment_format="Wire"),
        _row("w3_3", "W3", "W1", ts=T0 + timedelta(hours=2), payment_format="Wire"),
        # 3-node loop with no chronological rotation -> NEGATIVE
        _row("oob_1", "P", "Q", ts=T0 + timedelta(hours=5)),
        _row("oob_2", "Q", "R", ts=T0 + timedelta(hours=1)),
        _row("oob_3", "R", "P", ts=T0 + timedelta(hours=6)),
        # Open 2-hop path -> NEGATIVE
        _row("open_1", "J", "K", ts=T0),
        _row("open_2", "K", "L", ts=T0 + timedelta(hours=1)),
        # Self-transfers -> NEGATIVE (skipped)
        _row("self_1", "SELF", "SELF", ts=T0),
        _row("self_2", "SELF", "SELF", ts=T0 + timedelta(hours=1)),
    ]
    res = detect_all(rows, DetectionConfig(window_hours=24))
    keys = {(c.hops, c.cycle_key) for c in res.cycles}
    assert keys == {
        (2, ("c2_1", "c2_2")),
        (2, ("b2_1", "b2_2")),
        (2, ("zero_1", "zero_2")),
        (3, ("c3_1", "c3_2", "c3_3")),
        (3, ("w3_1", "w3_2", "w3_3")),
    }
    assert res.stats.skipped_self_transfer == 2
    assert res.stats.skipped_non_ach == 3  # the 3 Wire rows

    # Widening window to 25h picks up slow_1/slow_2
    wider = detect_cycles(rows, window_hours=25)
    assert (2, ("slow_1", "slow_2")) in {(c.hops, c.cycle_key) for c in wider}


def test_fan_out_boundary_local_day_and_format_skipping():
    # Using Asia/Ho_Chi_Minh (+07:00):
    # 2026-12-01T16:30Z = 2026-12-01 23:30+07 (day 2026-12-01)
    # 2026-12-01T17:30Z = 2026-12-02 00:30+07 (day 2026-12-02)
    rows = [
        # FO_HIT: 5 distinct ACH recipients on 2026-12-01 local -> POSITIVE
        *[_row(f"fo_{i}", "FO_HIT", f"R{i}", ts=f"2026-12-01T09:0{i}:00+07:00", amount=200.0) for i in range(5)],
        # FO_4: 4 distinct ACH recipients (6 total tx repeating R0) -> NEGATIVE (below 5)
        *[_row(f"f4_{i}", "FO_4", f"U{i}", ts=f"2026-12-01T10:0{i}:00+07:00") for i in range(4)],
        _row("f4_dup1", "FO_4", "U0", ts="2026-12-01T10:10:00+07:00"),
        _row("f4_dup2", "FO_4", "U1", ts="2026-12-01T10:11:00+07:00"),
        # FO_SPLIT: 3 before local midnight + 2 after local midnight -> NEGATIVE (split across local days)
        *[_row(f"sp_a{i}", "FO_SPLIT", f"SA{i}", ts=f"2026-12-01T16:3{i}:00Z") for i in range(3)],
        *[_row(f"sp_b{i}", "FO_SPLIT", f"SB{i}", ts=f"2026-12-01T17:3{i}:00Z") for i in range(2)],
        # FO_NON_ACH: 5 distinct Cheque recipients -> NEGATIVE, counted in skipped_non_ach
        *[
            _row(f"chq_{i}", "FO_CHQ", f"C{i}", ts=f"2026-12-01T11:0{i}:00+07:00", payment_format="Cheque")
            for i in range(5)
        ],
        # Unsupported payment format (not in PAYMENT_FORMATS) -> skipped by ACH rules & counted
        _row("other_1", "FO_OTH", "O1", ts="2026-12-01T12:00:00+07:00", payment_format="transfer"),
        _row("other_2", "FO_OTH", "O2", ts="2026-12-01T12:01:00+07:00", payment_format=None),
    ]
    res = detect_all(rows, DetectionConfig(local_tz="Asia/Ho_Chi_Minh"))
    assert len(res.fan_out) == 1
    hit = res.fan_out[0]
    assert hit.account == "FO_HIT"
    assert hit.day == "2026-12-01"
    assert hit.out_peers == 5
    assert hit.tx_count == 5
    assert hit.amount_usd == 1000.0
    assert hit.tx_ids == ("fo_0", "fo_1", "fo_2", "fo_3", "fo_4")
    assert res.stats.skipped_non_ach == 7  # 5 Cheque + 2 unsupported/null
    assert res.stats.skipped_unsupported_format == 2


def test_pass_through_boundaries_and_combined_with_fan_out():
    rows = [
        # PT_HIT: 3 ACH senders, 2 ACH recipients on same day -> POSITIVE
        *[_row(f"pt_in_{i}", f"S{i}", "PT_HIT", ts=f"2026-12-01T08:0{i}:00+07:00", amount=1000.0) for i in range(3)],
        *[_row(f"pt_out_{i}", "PT_HIT", f"D{i}", ts=f"2026-12-01T09:0{i}:00+07:00", amount=1400.0) for i in range(2)],
        # PT_LOW_IN: 2 senders, 2 recipients -> NEGATIVE
        *[_row(f"li_in_{i}", f"LS{i}", "PT_LOW_IN", ts=f"2026-12-01T08:0{i}:00+07:00") for i in range(2)],
        *[_row(f"li_out_{i}", "PT_LOW_IN", f"LD{i}", ts=f"2026-12-01T09:0{i}:00+07:00") for i in range(2)],
        # PT_LOW_OUT: 3 senders, 1 recipient (2 tx to same recipient) -> NEGATIVE
        *[_row(f"lo_in_{i}", f"OS{i}", "PT_LOW_OUT", ts=f"2026-12-01T08:0{i}:00+07:00") for i in range(3)],
        _row("lo_out_1", "PT_LOW_OUT", "ONLY_D", ts="2026-12-01T09:00:00+07:00"),
        _row("lo_out_2", "PT_LOW_OUT", "ONLY_D", ts="2026-12-01T09:05:00+07:00"),
        # BOTH: 3 ACH senders AND 5 ACH recipients -> triggers BOTH FAN_OUT and PASS_THROUGH
        *[_row(f"b_in_{i}", f"BS{i}", "BOTH", ts=f"2026-12-01T10:0{i}:00+07:00", amount=500.0) for i in range(3)],
        *[_row(f"b_out_{i}", "BOTH", f"BD{i}", ts=f"2026-12-01T11:0{i}:00+07:00", amount=300.0) for i in range(5)],
    ]
    fo, pt = detect_typologies(rows, local_tz="Asia/Ho_Chi_Minh")
    assert {f.account for f in fo} == {"BOTH"}
    assert {p.account for p in pt} == {"PT_HIT", "BOTH"}

    pt_by_acc = {p.account: p for p in pt}
    assert pt_by_acc["PT_HIT"].in_peers == 3
    assert pt_by_acc["PT_HIT"].out_peers == 2
    assert pt_by_acc["PT_HIT"].tx_count == 5
    assert pt_by_acc["PT_HIT"].amount_usd == 5800.0
    assert pt_by_acc["BOTH"].tx_count == 8
    assert pt_by_acc["BOTH"].amount_usd == 3000.0


def test_fx_rates_strict_and_unknown_currency_skipped_never_1_0():
    # Every ISO currency and every FX_TO_USD canonical currency resolves identically
    for iso, model_name in ISO_TO_MODEL_CURRENCY.items():
        assert currency_to_usd_rate(iso) == FX_TO_USD[model_name]
        assert currency_to_usd_rate(model_name) == FX_TO_USD[model_name]
    assert currency_to_usd_rate("ZZZ") is None
    assert currency_to_usd_rate("THB") is None
    assert currency_to_usd_rate("") is None
    assert currency_to_usd_rate(None) is None

    # 2-hop cycle in VND + 2-hop cycle in unknown currency ZZZ
    rows = [
        _row("vnd_1", "VA", "VB", ts=T0, amount=2595900.0, currency="VND"),
        _row("vnd_2", "VB", "VA", ts=T0 + timedelta(hours=1), amount=2595900.0, currency="VND"),
        _row("zzz_1", "ZA", "ZB", ts=T0, amount=1000000.0, currency="ZZZ"),
        _row("zzz_2", "ZB", "ZA", ts=T0 + timedelta(hours=1), amount=1000000.0, currency="ZZZ"),
        _row("bad_recv", "RA", "RB", ts=T0, amount=100.0, currency="USD", currency_received="ZZZ"),
    ]
    res = detect_all(rows)
    assert len(res.cycles) == 1
    assert res.cycles[0].cycle_key == ("vnd_1", "vnd_2")
    assert res.cycles[0].total_amount_usd == pytest.approx(200.0, abs=0.01)
    assert res.stats.skipped_unknown_currency == 3
    assert res.stats.rows_skipped == 3


def test_hub_filter_excludes_high_degree_accounts():
    # Hub account H has 6 transactions (> hub_threshold=5) -> excluded
    rows = [
        _row("h1", "H", "A", ts=T0),
        _row("h2", "A", "H", ts=T0 + timedelta(hours=1)),
        *[_row(f"hx_{i}", "H", f"P{i}", ts=T0 + timedelta(minutes=i)) for i in range(4)],
        # Separate normal cycle X <-> Y should still be found
        _row("xy1", "X", "Y", ts=T0),
        _row("xy2", "Y", "X", ts=T0 + timedelta(hours=1)),
    ]
    res = detect_all(rows, DetectionConfig(hub_threshold=5))
    assert "H" in res.stats.hub_accounts
    assert res.stats.skipped_hub_rows == 6
    assert [c.cycle_key for c in res.cycles] == [("xy1", "xy2")]


def test_alert_building_dedupe_keys_and_evidence():
    cfg = DetectionConfig(local_tz="Asia/Ho_Chi_Minh")
    rows = [
        _row("tx_b", "B", "A", ts="2026-12-01T11:00:00+07:00", amount=1000.0, currency="EUR"),
        _row("tx_a", "A", "B", ts="2026-12-01T09:00:00+07:00", amount=1000.0, currency="EUR"),
        *[_row(f"fo_{i}", "FO1", f"R{i}", ts=f"2026-12-01T10:0{i}:00+07:00", amount=100.0, currency="USD") for i in range(5)],
    ]
    res = detect_all(rows, cfg)
    as_of = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    alerts = build_alerts(
        res,
        as_of=as_of,
        window_since=as_of - timedelta(hours=72),
        window_until=as_of,
        config=cfg,
    )
    assert len(alerts) == 2
    by_key = {a["dedupe_key"]: a for a in alerts}

    cyc_key = cycle_dedupe_key(["tx_b", "tx_a"])
    assert cyc_key == "typology:cycle:tx_a,tx_b"
    assert cyc_key in by_key
    ca = by_key[cyc_key]
    assert ca["source"] == "typology"
    assert ca["tx_external_ids"] == ["tx_a", "tx_b"]
    assert ca["as_of"] == as_of.isoformat()
    assert ca["evidence"]["total_amount_usd"] == pytest.approx(2343.6, abs=0.01)
    assert ca["evidence"]["thresholds"]["window_hours"] == 24
    assert "window" in ca["evidence"]
    assert ca["reasons"] and "round-trip cycle" in ca["reasons"][0]

    fo_key = fan_out_dedupe_key("FO1", "2026-12-01")
    assert fo_key in by_key
    fa = by_key[fo_key]
    assert fa["source"] == "typology"
    assert fa["account"] == "FO1"
    assert fa["evidence"]["total_amount_usd"] == 500.0
    assert fa["evidence"]["thresholds"]["fan_out_min_peers"] == 5
    assert fa["reasons"] and "ACH fan-out" in fa["reasons"][0]

    # Long cycle IDs fall back to deterministic SHA-256 <= 256 chars
    long_ids = ["x" * 100, "y" * 100, "z" * 100]
    long_key = cycle_dedupe_key(long_ids)
    assert len(long_key) <= 256
    assert long_key == cycle_dedupe_key(list(reversed(long_ids)))
    assert pass_through_dedupe_key("MULE", "2026-12-01") == "typology:pass_through:MULE:2026-12-01"

    # All PAYMENT_FORMATS are recognized
    assert "ACH" in PAYMENT_FORMATS


# -- follow-ups (T4 round 3) ------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [0, -1, True])
def test_hub_threshold_must_be_positive_none_disables(bad):
    with pytest.raises(ValueError, match="hub_threshold"):
        DetectionConfig(hub_threshold=bad)
    assert DetectionConfig(hub_threshold=None).hub_threshold is None
    assert DetectionConfig(hub_threshold=1).hub_threshold == 1


def test_explicit_local_tz_wins_over_the_env_and_load_config_applies_the_env_once(monkeypatch, tmp_path):
    from aml_detection import resolve_local_tz

    monkeypatch.setenv("AML_LOCAL_TZ", "Asia/Tokyo")
    assert resolve_local_tz("UTC").key == "UTC"
    assert resolve_local_tz(None).key == "Asia/Tokyo"
    cfg_path = tmp_path / "detection.yml"
    cfg_path.write_text("local_tz: UTC\n", encoding="utf-8")
    assert load_config(cfg_path).local_tz == "Asia/Tokyo"

    # 20:00 UTC is the next day in Tokyo: grouping must follow the config's zone, not the env.
    rows = [_row(f"f{i}", "FO", f"P{i}", ts=T0 + timedelta(hours=20, minutes=i)) for i in range(5)]
    res_utc = detect_all(rows, DetectionConfig(local_tz="UTC"))
    assert [d.day for d in res_utc.fan_out] == ["2026-12-01"]
    res_env = detect_all(rows, load_config(cfg_path))
    assert [d.day for d in res_env.fan_out] == ["2026-12-02"]


def test_usd_amounts_round_half_up_like_spark():
    from aml_detection.detectors import _usd

    # round() on the binary double gives 2.67 / 1.00 / 0.12 here; Spark F.round (HALF_UP) gives:
    assert _usd(2.675) == 2.68
    assert _usd(1.005) == 1.01
    assert _usd(0.125) == 0.13
    assert _usd(-2.675) == -2.68
    assert _usd(1000.0) == 1000.0


def test_half_cent_totals_match_spark_half_up_in_detections():
    rows = [_row(f"h{i}", "HC", f"P{i}", ts=T0 + timedelta(minutes=i), amount=a)
            for i, a in enumerate([0.125, 0.125, 0.125, 0.125, 2.175])]
    res = detect_all(rows, DetectionConfig(local_tz="UTC"))
    (fo,) = res.fan_out
    # sum = 2.675 -> Spark F.round(out_usd, 2) = 2.68 (Python round() = 2.67)
    assert fo.amount_usd == 2.68
    assert fo.tx_amounts_usd["h0"] == 0.13

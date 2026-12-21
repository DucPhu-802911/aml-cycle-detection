"""Unit and integration tests for aml_sanctions.match."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from aml_sanctions.config import DEFAULT_CONFIG_PATH, DEFAULT_PARQUET_PATH, load_config
from aml_sanctions.match import Hit, SanctionsScreener, get_default_screener, screen
from aml_sanctions.parse import parse_ofac_sdn, parse_un_consolidated

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sanctions"


@pytest.fixture(scope="module")
def fixture_screener() -> SanctionsScreener:
    ofac = parse_ofac_sdn(
        FIXTURE_DIR / "sdn.csv",
        FIXTURE_DIR / "alt.csv",
        FIXTURE_DIR / "add.csv",
        list_version="2026-12-17",
    )
    un = parse_un_consolidated(FIXTURE_DIR / "consolidated.xml")
    return SanctionsScreener(ofac + un, config=load_config(DEFAULT_CONFIG_PATH))


def test_vietnamese_diacritics_and_d_stroke_matching(fixture_screener: SanctionsScreener):
    hits = fixture_screener.screen("Đỗ Phi Khánh", entity_type="individual")
    assert len(hits) == 1
    hit = hits[0]
    assert isinstance(hit, Hit)
    assert hit.list == "OFAC_SDN"
    assert hit.entry_id == "1002"
    assert hit.score == 1.0
    assert "diacritics_normalized" in hit.reasons
    assert "exact_normalized_match" in hit.reasons


def test_token_order_invariance_matching(fixture_screener: SanctionsScreener):
    hits = fixture_screener.screen("Minh Quang Hoang", entity_type="individual")
    assert len(hits) == 1
    assert hits[0].entry_id == "1001"
    assert hits[0].score == 1.0
    assert "token_order_invariant" in hits[0].reasons


def test_vietnamese_legal_suffix_and_alias_matching(fixture_screener: SanctionsScreener):
    hits_vn = fixture_screener.screen("Công ty TNHH Thịnh Cường", entity_type="entity")
    assert len(hits_vn) == 1
    assert hits_vn[0].entry_id == "1003"
    assert hits_vn[0].score == 1.0

    hits_en = fixture_screener.screen("Thinh Cuong Co., Ltd.", entity_type="entity")
    assert len(hits_en) == 1
    assert hits_en[0].entry_id == "1003"

    hits_un_alias = fixture_screener.screen("Choson Taesong Unhaeng", entity_type="entity")
    assert len(hits_un_alias) == 1
    assert hits_un_alias[0].list == "UN"
    assert hits_un_alias[0].entry_id == "900002"
    assert hits_un_alias[0].is_alias is True
    assert "alias_match" in hits_un_alias[0].reasons


def test_negatives_do_not_match(fixture_screener: SanctionsScreener):
    for clean_name, etype in [
        ("Nguyễn Văn An", "individual"),
        ("Trần Thị Bình", "individual"),
        ("Công ty Cổ phần Sữa Việt Nam", "entity"),
        ("John Michael Smith", "individual"),
        ("Northwind Logistics Solutions Ltd.", "entity"),
    ]:
        assert fixture_screener.screen(clean_name, entity_type=etype) == []


def test_entity_type_filter_and_dob_adjustment(fixture_screener: SanctionsScreener):
    # Wrong entity_type returns no hit
    assert fixture_screener.screen("Hoàng Minh Quang", entity_type="entity") == []

    # Exact DOB match adds reason; mismatched DOB applies penalty and lowers score
    hits_match = fixture_screener.screen(
        "Hoang Minh Quong", entity_type="individual", dob="1993-11-16", threshold=0.80
    )
    assert hits_match
    assert "dob_exact_match" in hits_match[0].reasons

    hits_mismatch = fixture_screener.screen(
        "Hoang Minh Quong", entity_type="individual", dob="1970-01-01", threshold=0.80
    )
    assert hits_mismatch
    assert "dob_mismatch" in hits_mismatch[0].reasons
    assert hits_mismatch[0].score < hits_match[0].score


def test_threshold_comes_from_config_yaml(tmp_path: Path):
    # Write a custom config with a strict 0.99 threshold and confirm screener honours it
    cfg_text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    strict_cfg_path = tmp_path / "strict_sanctions.yml"
    strict_cfg_path.write_text(
        cfg_text.replace("threshold: 0.93", "threshold: 0.99"),
        encoding="utf-8",
    )
    ofac = parse_ofac_sdn(FIXTURE_DIR / "sdn.csv", FIXTURE_DIR / "alt.csv", FIXTURE_DIR / "add.csv")
    strict_screener = SanctionsScreener(ofac, config_path=strict_cfg_path)
    assert strict_screener.config.matching.threshold == 0.99
    # A 1-char typo should not pass 0.99, while exact normalized match still passes
    assert strict_screener.screen("Hoang Minh Queng", entity_type="individual") == []
    assert len(strict_screener.screen("Hoàng Minh Quang", entity_type="individual")) == 1


def test_full_snapshot_blocking_and_latency_under_50ms():
    """Verify full OFAC SDN + UN committed snapshot screens well under 50 ms/call."""
    assert DEFAULT_PARQUET_PATH.exists(), "Committed snapshot data/sanctions/entries.parquet missing"
    screener = get_default_screener()
    assert screener.entry_count >= 15000

    # Warm-up
    screen("Hoàng Minh Quang", entity_type="individual")

    sample_queries = [
        ("Hoàng Minh Quang", "individual"),
        ("Đỗ Phi Khánh", "individual"),
        ("Công ty TNHH Thịnh Cường", "entity"),
        ("Ngân hàng Liên doanh Việt - Nga", "entity"),
        ("Eric Badege", "individual"),
        ("Aerocaribean Airlines", "entity"),
        ("Nguyễn Văn An", "individual"),
        ("Công ty Cổ phần Sữa Việt Nam", "entity"),
        ("John Robert Smith", "individual"),
        ("Korea Global Trade Bank", "entity"),
    ]

    latencies_ms: list[float] = []
    for name, etype in sample_queries:
        t0 = time.perf_counter()
        _ = screen(name, entity_type=etype)
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

    # Confirm positive hits work on the full snapshot
    vn_hits = screen("Đỗ Phi Khánh", entity_type="individual")
    assert any(h.list == "OFAC_SDN" and h.entry_id == "57054" for h in vn_hits)

    un_hits = screen("Eric Badege", entity_type="individual")
    assert any(h.list == "UN" and h.entry_id == "6907993" for h in un_hits)

    # Every single call must be well under 50 ms
    assert max(latencies_ms) < 50.0, f"Slow screening call: max={max(latencies_ms):.2f} ms"

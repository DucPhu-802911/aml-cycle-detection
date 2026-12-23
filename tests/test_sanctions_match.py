"""Unit and integration tests for aml_sanctions.match."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from aml_sanctions.config import DEFAULT_CONFIG_PATH, DEFAULT_PARQUET_PATH, load_config
from aml_sanctions.match import Hit, SanctionsScreener, get_default_screener, load_entries_parquet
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


@pytest.fixture(scope="module")
def full_screener() -> SanctionsScreener:
    """The committed snapshot, with the entries these tests look for pinned in a fixture: OFAC or the UN may
    delist any of them, and that must break neither the daily refresh nor a later CI run."""
    pinned = json.loads((FIXTURE_DIR / "pinned_entries.json").read_text(encoding="utf-8"))
    ids = {(e["list"], e["entry_id"]) for e in pinned}
    current = [e for e in load_entries_parquet(DEFAULT_PARQUET_PATH) if (e["list"], e["entry_id"]) not in ids]
    return SanctionsScreener(current + pinned, config=load_config(DEFAULT_CONFIG_PATH))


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


def test_full_snapshot_blocking_and_latency_under_50ms(full_screener: SanctionsScreener):
    """Verify full OFAC SDN + UN committed snapshot screens well under 50 ms/call."""
    screen = full_screener.screen
    assert full_screener.entry_count >= 15000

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


def test_original_script_unicode_matching():
    entries = [
        {
            "list": "UN",
            "entry_id": "6908048",
            "entity_type": "individual",
            "primary_name": "SADDAM HUSSEIN AL-TIKRITI",
            "aliases": ["صدام حسين التكريتي"],
            "alias_dobs": [""],
            "alias_qualities": ["good"],
            "dob": "1937-04-28",
            "nationality": "Iraq",
            "programs": ["Iraq"],
        },
        {
            "list": "UN",
            "entry_id": "999001",
            "entity_type": "individual",
            "primary_name": "IVAN PETROV",
            "aliases": ["Иван Петров"],
            "alias_dobs": [""],
            "alias_qualities": ["good"],
            "dob": None,
            "nationality": "Russia",
            "programs": ["TEST"],
        },
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))
    hits_ar = screener.screen("صدام حسين التكريتي", entity_type="individual")
    assert len(hits_ar) == 1
    assert hits_ar[0].entry_id == "6908048"
    assert hits_ar[0].score == 1.0

    hits_cyr = screener.screen("Иван Петров", entity_type="individual")
    assert len(hits_cyr) == 1
    assert hits_cyr[0].entry_id == "999001"
    assert hits_cyr[0].score == 1.0


def test_dob_range_in_bounds_not_penalized_and_out_of_bounds_penalized():
    entries = [
        {
            "list": "OFAC_SDN",
            "entry_id": "16540",
            "entity_type": "individual",
            "primary_name": "AL-TEST, Omar",
            "aliases": [],
            "dob": "1977-01-01..1985-12-31",
            "nationality": None,
            "programs": ["SDGT"],
        },
        {
            "list": "UN",
            "entry_id": "6909615",
            "entity_type": "individual",
            "primary_name": "MUHAMMED LUMISSA",
            "aliases": [],
            "dob": "1959..1965",
            "nationality": "DRC",
            "programs": ["DRC"],
        },
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))

    # In-range query DOB must NOT incur -0.08 dob_mismatch penalty
    hits_ofac = screener.screen("Omar Al-Test", entity_type="individual", dob="1981-06-15")
    assert len(hits_ofac) == 1
    assert hits_ofac[0].score == 1.0
    assert "dob_year_match" in hits_ofac[0].reasons
    assert "dob_mismatch" not in hits_ofac[0].reasons

    hits_un = screener.screen("Muhammed Lumissa", entity_type="individual", dob="1962-06-01")
    assert len(hits_un) == 1
    assert hits_un[0].score == 1.0
    assert "dob_year_match" in hits_un[0].reasons

    # Out-of-range query DOB beyond tolerance still incurs dob_mismatch penalty
    hits_oob = screener.screen(
        "Muhammed Lumissa", entity_type="individual", dob="1990-01-01", threshold=0.80
    )
    assert len(hits_oob) == 1
    assert "dob_mismatch" in hits_oob[0].reasons
    assert hits_oob[0].score < 0.93


def test_per_alias_dob_used_when_matching_alias():
    entries = [
        {
            "list": "UN",
            "entry_id": "112379",
            "entity_type": "individual",
            "primary_name": "DJAMEL MOSTAFA PRIMARY",
            "aliases": ["Djamal Mostafa"],
            "alias_dobs": ["1979-12-31; 1982-06-10"],
            "alias_qualities": ["good"],
            "dob": "1973-09-28",
            "nationality": "Algeria",
            "programs": ["Al-Qaida"],
        }
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))

    # Alias name + alias DOB (6+ years different from primary DOB) MUST match cleanly!
    hits = screener.screen("Djamal Mostafa", entity_type="individual", dob="1979-12-31")
    assert len(hits) == 1
    assert hits[0].score == 1.0
    assert "dob_exact_match" in hits[0].reasons
    assert "dob_mismatch" not in hits[0].reasons

    hits2 = screener.screen("Djamal Mostafa", entity_type="individual", dob="1982-06-10")
    assert len(hits2) == 1
    assert "dob_exact_match" in hits2[0].reasons


def test_per_entity_type_matching_and_sa_de_cv_and_low_quality_alias():
    entries = [
        {
            "list": "OFAC_SDN",
            "entry_id": "32794",
            "entity_type": "individual",
            "primary_name": "HITTA, Sidan Ag",
            "aliases": [],
            "dob": "1976",
            "nationality": "Mali",
            "programs": ["SDGT"],
        },
        {
            "list": "OFAC_SDN",
            "entry_id": "15832",
            "entity_type": "individual",
            "primary_name": "GHALI, Iyad ag",
            "aliases": [],
            "dob": "1954",
            "nationality": "Mali",
            "programs": ["SDGT"],
        },
        {
            "list": "OFAC_SDN",
            "entry_id": "26990",
            "entity_type": "individual",
            "primary_name": "MOUSSA, Bah Ag",
            "aliases": [],
            "dob": "1958",
            "nationality": "Mali",
            "programs": ["SDGT"],
        },
        {
            "list": "OFAC_SDN",
            "entry_id": "54664",
            "entity_type": "entity",
            "primary_name": "PROLIMPH QUIMICOS EN GENERAL, S.A. DE C.V.",
            "aliases": [],
            "dob": None,
            "nationality": "Mexico",
            "programs": ["SDGT"],
        },
        {
            "list": "UN",
            "entry_id": "2863393",
            "entity_type": "individual",
            "primary_name": "FAZEEL-A-TUL SHAYKH ABU MOHAMMED AMEEN AL-PESHAWARI",
            "aliases": ["Shaykh Aminullah"],
            "alias_dobs": [""],
            "alias_qualities": ["good"],
            "dob": "1967",
            "nationality": "Afghanistan",
            "programs": ["Al-Qaida"],
        },
        {
            "list": "UN",
            "entry_id": "2975590",
            "entity_type": "individual",
            "primary_name": "MALIK NOORZAI",
            "aliases": ["Haji Aminullah"],
            "alias_dobs": [""],
            "alias_qualities": ["low"],
            "dob": "1957",
            "nationality": "Afghanistan",
            "programs": ["Taliban"],
        },
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))

    for query, exp_id in [
        ("Sidan Ag Hitta", "32794"),
        ("IYAD AG GHALI", "15832"),
        ("BAH AG MOUSSA", "26990"),
    ]:
        hits = screener.screen(query, entity_type="individual")
        assert len(hits) == 1 and hits[0].entry_id == exp_id and hits[0].score == 1.0
        # Also works when entity_type=None
        hits_none = screener.screen(query)
        assert any(h.entry_id == exp_id and h.score == 1.0 for h in hits_none)

    # S.A. DE C.V. stripped cleanly for entity so typo query passes
    hits_mx = screener.screen("Prolimph Quimicos en Generl", entity_type="entity")
    assert len(hits_mx) == 1
    assert hits_mx[0].entry_id == "54664"
    assert hits_mx[0].score >= 0.93

    # Good alias ranks above / does not tie with weak single-token Low alias without DOB
    hits_amin = screener.screen("Shaykh Aminullah", entity_type="individual")
    assert hits_amin and hits_amin[0].entry_id == "2863393"
    assert hits_amin[0].alias_quality == "good"
    assert all(h.entry_id != "2975590" for h in hits_amin)


def test_initial_letter_transliteration_alignment_and_fuzzy_order_reason():
    entries = [
        {
            "list": "UN",
            "entry_id": "690775",
            "entity_type": "individual",
            "primary_name": "MUTASSIM QADHAFI",
            "aliases": [],
            "dob": None,
            "nationality": "Libya",
            "programs": ["Libya"],
        },
        {
            "list": "OFAC_SDN",
            "entry_id": "999002",
            "entity_type": "individual",
            "primary_name": "DIAZ, Camilo",
            "aliases": [],
            "dob": None,
            "nationality": "Colombia",
            "programs": ["SDNT"],
        },
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))

    # G vs Q changes alphabetical order; alignment must NOT collapse score to ~0.61
    hits_q = screener.screen("Mutassim Gadhafi", entity_type="individual", threshold=0.88)
    assert len(hits_q) == 1
    assert hits_q[0].score >= 0.90

    # K vs C + swapped token order ("Kamilo Diaz" vs "DIAZ, Camilo")
    hits_c = screener.screen("Kamilo Diaz", entity_type="individual", threshold=0.88)
    assert len(hits_c) == 1
    assert hits_c[0].score >= 0.89
    assert "token_order_invariant" in hits_c[0].reasons


def test_hit_score_is_full_precision_not_prematurely_rounded():
    entries = [
        {
            "list": "OFAC_SDN",
            "entry_id": "999003",
            "entity_type": "entity",
            "primary_name": "AEROCARIBBEAN AIRLINES",
            "aliases": [],
            "dob": None,
            "nationality": "Cuba",
            "programs": ["CUBA"],
        }
    ]
    screener = SanctionsScreener(entries, config=load_config(DEFAULT_CONFIG_PATH))
    hits = screener.screen("Aerocaribean Airlines", entity_type="entity", threshold=0.80)
    assert len(hits) == 1
    # Full precision float should not equal a 4-decimal truncated value when true score has more digits
    assert hits[0].score != round(hits[0].score, 4)


def test_blocking_recall_on_short_token_early_edits_and_vs_brute_force(full_screener: SanctionsScreener):
    """Verify blocking recalls short-token 1-char edits and matches brute-force scoring on snapshot."""
    screener = full_screener

    # Specific verified blocking-drop cases reported in review
    for query, etype, exp_id in [
        ("Muhammad Sori", "individual", "25490"),
        ("Zole Shipping", "entity", "54794"),
        ("Yog Shipping", "entity", "54792"),
        ("Alxa Trading", "entity", "55455"),
    ]:
        hits = screener.screen(query, entity_type=etype, threshold=0.90)
        assert any(h.list == "OFAC_SDN" and h.entry_id == exp_id for h in hits), (
            f"Blocking dropped {query!r} -> OFAC_SDN:{exp_id}; got {[(h.entry_id, h.score) for h in hits[:3]]}"
        )

    # Compare blocked candidates vs brute-force scoring on an independent set of fuzzy variants
    probe_queries = [
        ("Muhammad Sori", "individual"),
        ("Zole Shipping", "entity"),
        ("Yog Shipping", "entity"),
        ("Alxa Trading", "entity"),
        ("Aerocaribean Airlines", "entity"),
        ("Baikal Electornics JSC", "entity"),
        ("Nusret Imamovik", "individual"),
        ("Hoang Minh Queng", "individual"),
        ("Mirova Dynmic", "vessel"),
        ("Solise Enrgy FZE", "entity"),
    ]
    bf_hits_total = 0
    blocked_recalled = 0
    for q, etype in probe_queries:
        bf_top = screener.brute_force_screen(q, entity_type=etype, threshold=0.93)
        bl_hits = screener.screen(q, entity_type=etype, threshold=0.93)
        bl_ids = {(h.list, h.entry_id) for h in bl_hits}
        for h in bf_top:
            bf_hits_total += 1
            if (h.list, h.entry_id) in bl_ids:
                blocked_recalled += 1

    assert bf_hits_total >= len(probe_queries)
    blocking_recall = blocked_recalled / bf_hits_total
    assert blocking_recall >= 0.95, (
        f"Pre-scoring blocking recall too low: {blocked_recalled}/{bf_hits_total} ({blocking_recall:.1%})"
    )


def test_the_build_time_denominator_list_is_not_kept(fixture_screener: SanctionsScreener):
    assert not hasattr(fixture_screener, "_cand_norm_denom")
    assert len(fixture_screener._denom_arr) > 0


def _dob_screener() -> SanctionsScreener:
    return SanctionsScreener([{
        "list": "UN", "entry_id": "112379", "entity_type": "individual", "primary_name": "Primary Person Example",
        "aliases": ["Other Alias Sample"], "alias_dobs": ["1979; 1982-05-01"], "alias_qualities": ["good"],
        "dob": "1973-09-28", "nationality": None, "address_countries": [], "programs": [],
    }])


@pytest.mark.parametrize("dob, shown, reason, by_alias", [
    ("1973-09-28", "1973-09-28", "dob_exact_match", False),  # the entry's own date matched
    ("1982-05-01", "1979; 1982-05-01", "dob_exact_match", True),  # the alias's date matched
    ("1979", "1979; 1982-05-01", "dob_year_match", True),
    (None, "1979; 1982-05-01", None, False),
])
def test_an_alias_hit_shows_the_date_of_birth_that_matched(dob, shown, reason, by_alias):
    hit = _dob_screener().screen("Other Alias Sample", dob=dob)[0]
    assert hit.dob == shown
    assert reason is None or reason in hit.reasons
    assert ("alias_dob_match" in hit.reasons) is by_alias


def test_an_exact_entry_date_is_not_credited_to_an_alias_year():
    s = SanctionsScreener([{
        "list": "UN", "entry_id": "1", "entity_type": "individual", "primary_name": "Primary Person Example",
        "aliases": ["Other Alias Sample"], "alias_dobs": ["1973"], "alias_qualities": ["good"],
        "dob": "1973-09-28", "nationality": None, "address_countries": [], "programs": [],
    }])
    hit = s.screen("Other Alias Sample", dob="1973-09-28")[0]
    assert "dob_exact_match" in hit.reasons and "alias_dob_match" not in hit.reasons and hit.dob == "1973-09-28"


def test_the_default_screener_honours_the_config_env_like_from_parquet(tmp_path, monkeypatch):
    from aml_sanctions.config import DEFAULT_CONFIG_PATH

    custom = tmp_path / "sanctions.yml"
    text = DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")
    assert "  threshold: 0.93" in text
    custom.write_text(text.replace("  threshold: 0.93", "  threshold: 0.99"), encoding="utf-8")
    default = get_default_screener()
    assert default.config.matching.threshold == 0.93
    monkeypatch.setenv("AML_SANCTIONS_CONFIG", str(custom))
    assert get_default_screener().config.matching.threshold == 0.99
    monkeypatch.delenv("AML_SANCTIONS_CONFIG")
    assert get_default_screener() is default  # one cached screener per configuration

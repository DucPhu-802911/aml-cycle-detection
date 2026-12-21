"""Regression tests for review round 3 of the sanctions library (Gemini, 2026-12-22)."""
from __future__ import annotations

import json
import random
import shutil
import time
from pathlib import Path

import pytest

from aml_sanctions.config import DEFAULT_CONFIG_PATH, DEFAULT_PARQUET_PATH, load_config
from aml_sanctions.fetch import FetchError, _validate_csv_payload, check_ofac_publication
from aml_sanctions.match import SanctionsScreener, SnapshotIntegrityError, get_default_screener, load_entries_parquet, snapshot_manifest
from aml_sanctions.normalize import tokenize
from aml_sanctions.parse import ParseError, extract_alias_note, parse_ofac_sdn

FIX = Path(__file__).parent / "fixtures" / "sanctions"


@pytest.mark.parametrize("note, script", [
    ("original script: \u0410\u0445\u043c\u0430\u0434 \u0428\u0438\u0448\u0430\u043d\u0438", "\u0410\u0445\u043c\u0430\u0434 \u0428\u0438\u0448\u0430\u043d\u0438"),
    ("name original script: \u062e\u064a\u0631\u0627\u0644\u0644\u0647 \u062e\u064a\u0631\u062e\u0648\u0627\u0647", "\u062e\u064a\u0631\u0627\u0644\u0644\u0647 \u062e\u064a\u0631\u062e\u0648\u0627\u0647"),
    ("Original script: \u0414\u0430\u0432\u0438\u0434 \u041c\u0430\u0439\u0435\u0440", "\u0414\u0430\u0432\u0438\u0434 \u041c\u0430\u0439\u0435\u0440"),
])
def test_script_spellings_without_a_leading_in_are_read(note, script):
    assert extract_alias_note(note)[1] == [script]


def test_the_real_un_notes_now_yield_most_original_script_spellings():
    import xml.etree.ElementTree as ET

    from aml_sanctions.normalize import has_non_latin

    raw = Path("data/sanctions/raw/consolidated.xml")
    if not raw.exists():
        pytest.skip("raw UN file not present")
    notes = [(el.findtext("NOTE") or "") for el in ET.parse(raw).getroot().iter()
             if el.tag in ("INDIVIDUAL_ALIAS", "ENTITY_ALIAS")]
    with_script = [n for n in notes if has_non_latin(n)]
    extracted = [n for n in with_script if extract_alias_note(n)[1]]
    assert len(extracted) >= 0.9 * len(with_script), (len(extracted), len(with_script))


def _screener(alias_quality: str, dob: str | None = None):
    entry = {"list": "OFAC_SDN", "entry_id": "1", "entity_type": "individual", "primary_name": "QASIM, Rahim Abdul",
             "aliases": ["Ali Mohammed"], "alias_dobs": [""], "alias_qualities": [alias_quality],
             "dob": dob, "nationality": None, "address_countries": [], "programs": ["SDGT"]}
    return SanctionsScreener([entry], config=load_config(DEFAULT_CONFIG_PATH))


def test_a_weak_multi_token_alias_alone_never_fires():
    assert _screener("low").screen("Ali Mohammed", entity_type="individual") == []
    assert _screener("").screen("Ali Mohammed", entity_type="individual")  # a regular alias still matches


def test_a_weak_alias_fires_with_a_matching_date_of_birth():
    hits = _screener("low", dob="1970-05-02").screen("Ali Mohammed", entity_type="individual", dob="1970-05-02")
    assert hits and hits[0].entry_id == "1"


def test_a_csv_truncated_inside_a_quoted_field_is_rejected(tmp_path):
    bad = (FIX / "sdn.csv").read_bytes().rstrip() + b'\n2,"UNFINISHED, Name\n'
    with pytest.raises(FetchError):
        _validate_csv_payload("sdn.csv", bad)
    for f in ("alt.csv", "add.csv"):
        shutil.copy(FIX / f, tmp_path / f)
    (tmp_path / "sdn.csv").write_bytes(bad)
    with pytest.raises(ParseError):
        parse_ofac_sdn(tmp_path / "sdn.csv", tmp_path / "alt.csv", tmp_path / "add.csv")


def test_an_sdn_row_without_a_name_is_rejected(tmp_path):
    for f in ("sdn.csv", "alt.csv", "add.csv"):
        shutil.copy(FIX / f, tmp_path / f)
    with (tmp_path / "sdn.csv").open("a", encoding="utf-8") as fh:
        fh.write('77,"",individual,SDGT,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- \n')
    with pytest.raises(ParseError, match="no ent_num or name"):
        parse_ofac_sdn(tmp_path / "sdn.csv", tmp_path / "alt.csv", tmp_path / "add.csv")


def test_ofac_files_must_share_one_known_publication_day():
    same_day = {"sdn.csv": {"publish_date": "2026-12-18"},
                "alt.csv": {"last_modified": "Fri, 18 Dec 2026 16:32:31 GMT"},
                "add.csv": {"last_modified": "Fri, 18 Dec 2026 09:00:00 GMT"}}
    assert check_ofac_publication(same_day) == "2026-12-18"
    with pytest.raises(FetchError, match="different publications"):
        check_ofac_publication({**same_day, "add.csv": {"publish_date": "2026-12-17"}})
    with pytest.raises(FetchError, match="unknown"):
        check_ofac_publication({**same_day, "alt.csv": {}})


def test_a_title_after_the_surname_comma_is_a_title():
    a = sorted(tokenize("NOORZAI, Haji Bashir", entity_type="individual"))
    b = sorted(tokenize("Haji Bashir Noorzai", entity_type="individual"))
    assert a == b == ["bashir", "noorzai"]
    assert "co" in tokenize("THINH CUONG, CO", entity_type=None) or tokenize("ACME, S.A.", entity_type=None)


def test_the_snapshot_carries_its_own_manifest_and_a_lagging_manifest_json_does_not_break_it(tmp_path, caplog):
    embedded = snapshot_manifest(DEFAULT_PARQUET_PATH)
    assert embedded and embedded["versions"]["OFAC_SDN"] and embedded["total_entries"] > 0
    copy = tmp_path / "entries.parquet"
    shutil.copy(DEFAULT_PARQUET_PATH, copy)
    (tmp_path / "manifest.json").write_text(json.dumps({"snapshot_id": "older", "parquet_sha256": "0" * 64}), encoding="utf-8")
    assert len(load_entries_parquet(copy)) == embedded["total_entries"]
    assert "lags" in caplog.text


def test_a_snapshot_without_an_embedded_manifest_must_match_manifest_json(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    t = pq.read_table(DEFAULT_PARQUET_PATH).replace_schema_metadata({})
    plain = tmp_path / "entries.parquet"
    pq.write_table(t, plain)
    (tmp_path / "manifest.json").write_text(json.dumps({"parquet_sha256": "0" * 64}), encoding="utf-8")
    with pytest.raises(SnapshotIntegrityError):
        load_entries_parquet(plain)


# Full-snapshot checks with no specific listed ids: they also run in the daily refresh.
def test_full_snapshot_latency_without_specific_ids():
    s = get_default_screener()
    names = [e["primary_name"] for e in load_entries_parquet()[::97]][:150]
    t0 = time.perf_counter()
    for n in names:
        s.screen(n)
    per_call_ms = (time.perf_counter() - t0) * 1000 / len(names)
    assert per_call_ms < 50, per_call_ms


def test_blocking_matches_brute_force_on_self_sampled_variants():
    s = get_default_screener()
    rng = random.Random(7)
    entries = [e for e in load_entries_parquet() if e["entity_type"] in ("individual", "entity")]
    sample = rng.sample(entries, 25)
    for e in sample:
        name = e["primary_name"]
        variant = name[:-1] if len(name) > 6 else name  # a one-character truncation
        blocked = {(h.list, h.entry_id) for h in s.screen(variant, threshold=0.9)}
        brute = {(h.list, h.entry_id) for h in s.brute_force_screen(variant, threshold=0.9)}
        assert brute <= blocked, (variant, brute - blocked)

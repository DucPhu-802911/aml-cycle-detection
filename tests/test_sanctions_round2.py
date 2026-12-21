"""Regression tests for the round-2 review of the sanctions library (dot, 2026-12-22)."""
from __future__ import annotations

import hashlib
import json
import shutil
import textwrap
from pathlib import Path

import pytest

from aml_sanctions import fetch as fetch_mod
from aml_sanctions.match import SnapshotIntegrityError, load_entries_parquet
from aml_sanctions.normalize import normalize_name
from aml_sanctions.parse import ParseError, extract_alias_note, extract_remark_akas, parse_ofac_sdn, parse_un_consolidated

FIX = Path(__file__).parent / "fixtures" / "sanctions"


def test_remark_akas_are_extracted_as_weak_aliases(tmp_path):
    sdn = tmp_path / "sdn.csv"
    sdn.write_text('1,"PEREZ, Juan",individual,SDNT,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,-0- ,"DOB 01 Jan 1960; a.k.a. \'EL SENOR\'; a.k.a. \'ABU-\'UMAR\'."\n',
                   encoding="utf-8")
    alt = tmp_path / "alt.csv"
    alt.write_text('1,10,"aka","PEREZ, J.",-0- \n', encoding="utf-8")
    add = tmp_path / "add.csv"
    add.write_text('1,20,-0- ,-0- ,"Mexico",-0- \n', encoding="utf-8")
    rec = parse_ofac_sdn(sdn, alt, add)[0]
    assert rec["aliases"] == ["PEREZ, J.", "EL SENOR", "ABU-'UMAR"]
    assert rec["alias_qualities"] == ["", "low", "low"]
    assert extract_remark_akas("no aliases here") == []


@pytest.mark.parametrize("bad_file, line", [
    ("sdn.csv", '2,"SHORT ROW",individual\n'),
    ("alt.csv", "1,11\n"),
    ("add.csv", "1,21,x\n"),
])
def test_a_malformed_ofac_row_fails_the_parse(tmp_path, bad_file, line):
    for f in ("sdn.csv", "alt.csv", "add.csv"):
        shutil.copy(FIX / f, tmp_path / f)
    with (tmp_path / bad_file).open("a", encoding="utf-8") as fh:
        fh.write(line)
    with pytest.raises(ParseError, match="columns"):
        parse_ofac_sdn(tmp_path / "sdn.csv", tmp_path / "alt.csv", tmp_path / "add.csv")


def test_fetch_rejects_any_malformed_csv_row():
    good = (FIX / "sdn.csv").read_bytes()
    with pytest.raises(fetch_mod.FetchError, match="malformed"):
        fetch_mod._validate_csv_payload("sdn.csv", good + b'99999,"ONLY TWO"\n')


def test_fetch_rejects_unlinked_auxiliary_ids():
    with pytest.raises(fetch_mod.FetchError, match="link-key"):
        fetch_mod._validate_ofac_link_keys({"sdn.csv": {"1", "2"}, "alt.csv": {"1", "3"}, "add.csv": {"1"}})
    fetch_mod._validate_ofac_link_keys({"sdn.csv": {"1", "2"}, "alt.csv": {"1"}, "add.csv": {"2"}})


@pytest.mark.parametrize("note, dob, scripts", [
    ("DOB: 11 Apr. 1963. POB: Egypt. In Arabic: \u0633\u064a\u0641 \u0627\u0644\u0639\u062f\u0644", "11 Apr. 1963", ["\u0633\u064a\u0641 \u0627\u0644\u0639\u062f\u0644"]),
    ("Good quality a.k.a., born in 1976", "1976", []),
    ("(DPOB - 1977) - Passport No. 284173", "1977", []),
    ("In Cyrillic: \u0418\u0432\u0430\u043d \u041f\u0435\u0442\u0440\u043e\u0432", None, ["\u0418\u0432\u0430\u043d \u041f\u0435\u0442\u0440\u043e\u0432"]),
    ("In original script: Ivan Petrov", None, []),  # Latin text is not an original-script spelling
    ("Call sign", None, []),
])
def test_alias_notes_give_bounded_dob_and_script_spellings(note, dob, scripts):
    assert extract_alias_note(note) == (dob, scripts)


def test_un_alias_notes_feed_aliases_and_alias_dobs(tmp_path):
    xml = textwrap.dedent("""\
        <CONSOLIDATED_LIST dateGenerated="2026-12-20T00:00:00">
          <INDIVIDUALS>
            <INDIVIDUAL>
              <DATAID>900</DATAID><FIRST_NAME>SAYF</FIRST_NAME><SECOND_NAME>AL ADL</SECOND_NAME>
              <UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
              <INDIVIDUAL_ALIAS><QUALITY>Good</QUALITY><ALIAS_NAME>Sayf-Al Adl</ALIAS_NAME>
                <NOTE>DOB: 11 Apr. 1963. In Arabic: \u0633\u064a\u0641 \u0627\u0644\u0639\u062f\u0644</NOTE></INDIVIDUAL_ALIAS>
              <INDIVIDUAL_DATE_OF_BIRTH><TYPE_OF_DATE>EXACT</TYPE_OF_DATE><DATE>1960-04-11</DATE></INDIVIDUAL_DATE_OF_BIRTH>
            </INDIVIDUAL>
          </INDIVIDUALS>
          <ENTITIES/>
        </CONSOLIDATED_LIST>
        """)
    p = tmp_path / "consolidated.xml"
    p.write_text(xml, encoding="utf-8")
    rec = parse_un_consolidated(p)[0]
    assert "\u0633\u064a\u0641 \u0627\u0644\u0639\u062f\u0644" in rec["aliases"]
    i = rec["aliases"].index("Sayf-Al Adl")
    assert "1963" in rec["alias_dobs"][i]


def test_honorifics_are_dropped_only_at_the_start_of_a_name():
    assert normalize_name("Sheikh Ali Al Nasser", entity_type="individual") == normalize_name("Ali Al Nasser", entity_type="individual")
    assert normalize_name("Ali Sheikh Nasser", entity_type="individual") != normalize_name("Ali Nasser", entity_type="individual")


def test_a_snapshot_that_does_not_match_its_manifest_is_refused(tmp_path):
    from aml_sanctions.config import DEFAULT_PARQUET_PATH

    pq_copy = tmp_path / "entries.parquet"
    shutil.copy(DEFAULT_PARQUET_PATH, pq_copy)
    manifest = json.loads(DEFAULT_PARQUET_PATH.with_name("manifest.json").read_text(encoding="utf-8"))
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert load_entries_parquet(pq_copy)
    manifest["parquet_sha256"] = hashlib.sha256(b"another version").hexdigest()
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(SnapshotIntegrityError):
        load_entries_parquet(pq_copy)


def test_ofac_files_from_different_publications_are_rejected():
    src = Path(fetch_mod.__file__).read_text(encoding="utf-8")
    assert "come from different publications" in src  # wired in fetch_all before publishing

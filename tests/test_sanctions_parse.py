"""Unit tests for aml_sanctions.parse using small committed fixtures (no network)."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from aml_sanctions.match import load_entries_parquet
from aml_sanctions.parse import (
    SCHEMA_COLUMNS,
    ParseError,
    build_snapshot,
    parse_ofac_sdn,
    parse_un_consolidated,
)

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sanctions"


def test_parse_ofac_fixture():
    rows = parse_ofac_sdn(
        FIXTURE_DIR / "sdn.csv",
        FIXTURE_DIR / "alt.csv",
        FIXTURE_DIR / "add.csv",
        list_version="2026-12-17",
    )
    assert len(rows) == 5
    by_id = {r["entry_id"]: r for r in rows}

    # Individual with DOB, nationality, alias
    ind = by_id["1001"]
    assert ind["list"] == "OFAC_SDN"
    assert ind["entity_type"] == "individual"
    assert ind["primary_name"] == "HOANG, Minh Quang"
    assert ind["aliases"] == ["HOANG, Minh Quong"]
    assert ind["dob"] == "1993-11-16"
    assert ind["nationality"] == "Vietnam"
    assert ind["programs"] == ["DPRK4"]
    assert ind["list_version"] == "2026-12-17"

    # Entity with multi-program, add.csv fallback country, deduplicated aliases (excluding primary)
    ent = by_id["1003"]
    assert ent["entity_type"] == "entity"
    assert ent["programs"] == ["DPRK4", "IRAN-EO13846"]
    assert ent["nationality"] == "Vietnam"
    assert ent["aliases"] == ["CONG TY TNHH THINH CUONG", "THINH CUONG CO LTD"]

    # Vessel & aircraft types
    assert by_id["1004"]["entity_type"] == "vessel"
    assert by_id["1004"]["aliases"] == ["BLUE SEA"]
    assert by_id["1004"]["nationality"] == "Cuba"

    assert by_id["1005"]["entity_type"] == "aircraft"
    assert by_id["1005"]["nationality"] == "Iran"


def test_parse_un_fixture():
    rows = parse_un_consolidated(FIXTURE_DIR / "consolidated.xml")
    assert len(rows) == 2
    by_id = {r["entry_id"]: r for r in rows}

    ind = by_id["900001"]
    assert ind["list"] == "UN"
    assert ind["entity_type"] == "individual"
    assert ind["primary_name"] == "ERIC BADEGE"
    # Empty <ALIAS_NAME /> tag must be skipped
    assert ind["aliases"] == ["ERIC BADEGE MUKIZA"]
    assert ind["dob"] == "1971-05-14"
    assert ind["nationality"] == "Democratic Republic of the Congo"
    assert ind["programs"] == ["DRC"]
    assert ind["list_version"] == "2026-12-20"

    ent = by_id["900002"]
    assert ent["entity_type"] == "entity"
    assert ent["primary_name"] == "KOREA DAESONG BANK"
    assert ent["aliases"] == ["Choson Taesong Unhaeng"]
    assert ent["nationality"] == "Democratic People's Republic of Korea"
    assert ent["programs"] == ["DPRK"]


def test_build_snapshot_schema_manifest_and_idempotency(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)

    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"

    manifest, changed = build_snapshot(
        raw_dir=raw_dir,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
    )
    assert changed is True
    assert parquet_path.exists()
    assert manifest_path.exists()
    assert manifest["total_entries"] == 7
    assert manifest["counts_by_list"] == {"OFAC_SDN": 5, "UN": 2}
    assert set(manifest["raw_file_sha256"].keys()) == {
        "sdn.csv",
        "alt.csv",
        "add.csv",
        "consolidated.xml",
    }

    # Verify exact Parquet schema columns
    import pyarrow.parquet as pq

    table = pq.read_table(parquet_path)
    assert tuple(table.column_names) == SCHEMA_COLUMNS
    loaded = load_entries_parquet(parquet_path)
    assert len(loaded) == 7

    # Idempotent skip_if_unchanged leaves files untouched
    mtime_before = parquet_path.stat().st_mtime_ns
    manifest2, changed2 = build_snapshot(
        raw_dir=raw_dir,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        validate_against_existing=True,
        skip_if_unchanged=True,
    )
    assert changed2 is False
    assert manifest2["entries_content_sha256"] == manifest["entries_content_sha256"]
    assert parquet_path.stat().st_mtime_ns == mtime_before


def test_refuse_to_overwrite_with_empty_list(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)

    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"
    build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)

    good_parquet_bytes = parquet_path.read_bytes()
    good_manifest_text = manifest_path.read_text(encoding="utf-8")

    # Truncate sdn.csv to empty and verify build_snapshot refuses to overwrite
    (raw_dir / "sdn.csv").write_text("", encoding="utf-8")
    with pytest.raises(ParseError, match="OFAC_SDN has 0 entries"):
        build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)

    assert parquet_path.read_bytes() == good_parquet_bytes
    assert manifest_path.read_text(encoding="utf-8") == good_manifest_text


def test_count_drift_validation_fails_loudly(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)

    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"
    build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)
    good_parquet_bytes = parquet_path.read_bytes()

    # Drop 3 of 5 OFAC rows (60% drop > 20% tolerance)
    lines = (raw_dir / "sdn.csv").read_text(encoding="utf-8").splitlines()
    (raw_dir / "sdn.csv").write_text("\n".join(lines[:2]) + "\n", encoding="utf-8")

    with pytest.raises(ParseError, match="Count drift check failed for OFAC_SDN"):
        build_snapshot(
            raw_dir=raw_dir,
            parquet_path=parquet_path,
            manifest_path=manifest_path,
            validate_against_existing=True,
            max_count_drift=0.20,
        )

    assert parquet_path.read_bytes() == good_parquet_bytes
    saved_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved_manifest["counts_by_list"]["OFAC_SDN"] == 5


def test_parse_requires_alt_and_add_files_and_verifies_raw_sha256(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)

    # Missing alt.csv must fail loudly instead of silently dropping all OFAC aliases
    (raw_dir / "alt.csv").unlink()
    with pytest.raises(ParseError, match="alt.csv"):
        build_snapshot(
            raw_dir=raw_dir,
            parquet_path=tmp_path / "entries.parquet",
            manifest_path=tmp_path / "manifest.json",
        )

    # Restore alt.csv, write a raw manifest with a tampered sha256 -> must fail before parsing
    shutil.copy2(FIXTURE_DIR / "alt.csv", raw_dir / "alt.csv")
    raw_manifest = {
        "fetched_at": "2026-12-21T00:00:00Z",
        "files": {
            "sdn.csv": {"sha256": "0" * 64},
            "alt.csv": {"sha256": "0" * 64},
            "add.csv": {"sha256": "0" * 64},
            "consolidated.xml": {"sha256": "0" * 64},
        },
    }
    (raw_dir / "manifest.json").write_text(json.dumps(raw_manifest), encoding="utf-8")
    with pytest.raises(ParseError, match="SHA-256 mismatch"):
        build_snapshot(
            raw_dir=raw_dir,
            parquet_path=tmp_path / "entries.parquet",
            manifest_path=tmp_path / "manifest.json",
        )


def test_alias_drift_validation_catches_lost_aliases_when_primary_unchanged(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)
    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"
    build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)

    # Keep sdn.csv identical, but drop 4 of 5 rows from alt.csv (75%+ alias drop)
    alt_lines = (raw_dir / "alt.csv").read_text(encoding="utf-8").splitlines()
    (raw_dir / "alt.csv").write_text(alt_lines[0] + "\n", encoding="utf-8")

    with pytest.raises(ParseError, match="alias"):
        build_snapshot(
            raw_dir=raw_dir,
            parquet_path=parquet_path,
            manifest_path=manifest_path,
            validate_against_existing=True,
            max_count_drift=0.20,
        )


def test_content_hash_ignores_volatile_un_date_generated(tmp_path: Path):
    """Daily UN dateGenerated bump with identical entries must skip rewrite."""
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)
    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"

    m1, changed1 = build_snapshot(
        raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path
    )
    assert changed1 is True

    # Bump dateGenerated in consolidated.xml without changing any entry data
    xml_path = raw_dir / "consolidated.xml"
    xml_path.write_text(
        xml_path.read_text(encoding="utf-8").replace("2026-12-20", "2026-12-21"),
        encoding="utf-8",
    )

    m2, changed2 = build_snapshot(
        raw_dir=raw_dir,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        skip_if_unchanged=True,
    )
    assert changed2 is False
    assert m2["entries_content_sha256"] == m1["entries_content_sha256"]


def test_skip_if_unchanged_verifies_parquet_sha256_and_rolls_back_on_manifest_error(
    tmp_path: Path, monkeypatch
):
    from aml_sanctions import parse as parse_mod

    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)
    parquet_path = tmp_path / "entries.parquet"
    manifest_path = tmp_path / "manifest.json"

    m1, _ = build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)
    good_parquet = parquet_path.read_bytes()
    good_manifest = manifest_path.read_text(encoding="utf-8")

    # 1) Corrupt entries.parquet on disk: skip_if_unchanged must detect parquet_sha256 mismatch and repair!
    parquet_path.write_bytes(b"corrupted-parquet-bytes")
    m_repaired, changed = build_snapshot(
        raw_dir=raw_dir,
        parquet_path=parquet_path,
        manifest_path=manifest_path,
        skip_if_unchanged=True,
    )
    assert changed is True
    assert parquet_path.read_bytes() != b"corrupted-parquet-bytes"
    assert m_repaired["parquet_sha256"] == parse_mod._sha256_file(parquet_path)

    # Reset baseline bytes after repair
    good_parquet = parquet_path.read_bytes()
    good_manifest = manifest_path.read_text(encoding="utf-8")

    # 2) Simulate mid-write failure when writing manifest after parquet is updated -> must roll back parquet!
    (raw_dir / "sdn.csv").write_text(
        (raw_dir / "sdn.csv").read_text(encoding="utf-8").replace("HOANG, Minh Quang", "HOANG, Minh Quang V2"),
        encoding="utf-8",
    )

    def fail_manifest_write(dest: Path, payload: dict) -> None:
        raise OSError("simulated manifest write failure")

    monkeypatch.setattr(parse_mod, "_atomic_write_json", fail_manifest_write)
    with pytest.raises(OSError, match="simulated manifest write failure"):
        build_snapshot(raw_dir=raw_dir, parquet_path=parquet_path, manifest_path=manifest_path)

    # Parquet and manifest MUST remain in sync at the previous version
    assert parquet_path.read_bytes() == good_parquet
    assert manifest_path.read_text(encoding="utf-8") == good_manifest


def test_parse_ofac_dob_ranges_and_un_alias_dobs_qualities_and_multi_nationalities(tmp_path: Path):
    # OFAC CSV with DOB range and individual without nationality (only address country)
    sdn_csv = tmp_path / "sdn.csv"
    sdn_csv.write_text(
        '2001,"RANGE, Test One","individual","SDGT",-0-,-0-,-0-,-0-,-0-,-0-,-0-,'
        '"DOB 01 Jan 1977 to 31 Dec 1985; alt. DOB 1955 to 1957; alt. DOB circa 1979-1982."\n',
        encoding="utf-8",
    )
    alt_csv = tmp_path / "alt.csv"
    alt_csv.write_text('2001,1,"aka","RANGE, Alias",-0-\n', encoding="utf-8")
    add_csv = tmp_path / "add.csv"
    add_csv.write_text('2001,1,"Street","City","Syria",-0-\n', encoding="utf-8")

    ofac_rows = parse_ofac_sdn(sdn_csv, alt_csv, add_csv)
    assert len(ofac_rows) == 1
    rec = ofac_rows[0]
    assert rec["dob"] == "1977-01-01..1985-12-31; 1955..1957; 1979..1982"
    # Individual nationality must NOT be fabricated from address country
    assert rec["nationality"] is None
    assert rec["address_countries"] == ["Syria"]

    # UN XML with multi-VALUE nationality, BETWEEN DOB range, and alias DATE_OF_BIRTH + QUALITY
    un_xml = tmp_path / "consolidated.xml"
    un_xml.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<CONSOLIDATED_LIST dateGenerated="2026-12-20T00:00:00Z">
  <INDIVIDUALS>
    <INDIVIDUAL>
      <DATAID>700001</DATAID>
      <FIRST_NAME>TEST</FIRST_NAME>
      <SECOND_NAME>PERSON</SECOND_NAME>
      <UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE>
      <NATIONALITY>
        <VALUE>Chad</VALUE>
        <VALUE>Central African Republic</VALUE>
        <VALUE>Congo</VALUE>
      </NATIONALITY>
      <INDIVIDUAL_DATE_OF_BIRTH>
        <TYPE_OF_DATE>BETWEEN</TYPE_OF_DATE>
        <FROM_YEAR>1959</FROM_YEAR>
        <TO_YEAR>1965</TO_YEAR>
      </INDIVIDUAL_DATE_OF_BIRTH>
      <INDIVIDUAL_ALIAS>
        <QUALITY>Good</QUALITY>
        <ALIAS_NAME>Djamal Mostafa</ALIAS_NAME>
        <DATE_OF_BIRTH>1979-12-31</DATE_OF_BIRTH>
      </INDIVIDUAL_ALIAS>
      <INDIVIDUAL_ALIAS>
        <QUALITY>Good</QUALITY>
        <ALIAS_NAME>Djamal Mostafa</ALIAS_NAME>
        <DATE_OF_BIRTH>1982-06-10</DATE_OF_BIRTH>
      </INDIVIDUAL_ALIAS>
      <INDIVIDUAL_ALIAS>
        <QUALITY>Low</QUALITY>
        <ALIAS_NAME>Weak Alias</ALIAS_NAME>
      </INDIVIDUAL_ALIAS>
    </INDIVIDUAL>
  </INDIVIDUALS>
  <ENTITIES/>
</CONSOLIDATED_LIST>
""",
        encoding="utf-8",
    )
    un_rows = parse_un_consolidated(un_xml)
    assert len(un_rows) == 1
    urec = un_rows[0]
    assert urec["nationality"] == "Chad; Central African Republic; Congo"
    assert urec["dob"] == "1959..1965"
    assert urec["aliases"] == ["Djamal Mostafa", "Weak Alias"]
    assert urec["alias_dobs"] == ["1979-12-31; 1982-06-10", ""]
    assert urec["alias_qualities"] == ["good", "low"]


@pytest.mark.parametrize("name", ["sdn.csv", "alt.csv", "add.csv", "consolidated.xml"])
@pytest.mark.parametrize("damage", ["missing", "checksum"])
def test_each_raw_file_is_required_and_verified_on_its_own(tmp_path: Path, name: str, damage: str):
    raw_dir = tmp_path / "raw"
    shutil.copytree(FIXTURE_DIR, raw_dir)
    out, manifest = tmp_path / "entries.parquet", tmp_path / "manifest.json"
    build_snapshot(raw_dir=raw_dir, parquet_path=out, manifest_path=manifest)
    before = (out.read_bytes(), manifest.read_bytes())
    files = {f: {"sha256": hashlib.sha256((raw_dir / f).read_bytes()).hexdigest()}
             for f in ("sdn.csv", "alt.csv", "add.csv", "consolidated.xml")}
    (raw_dir / "manifest.json").write_text(json.dumps({"files": files}), encoding="utf-8")
    build_snapshot(raw_dir=raw_dir, parquet_path=tmp_path / "ok.parquet", manifest_path=tmp_path / "ok.json")
    if damage == "missing":
        (raw_dir / name).unlink()
    else:
        (raw_dir / name).write_bytes((raw_dir / name).read_bytes() + b"\n")
    with pytest.raises(ParseError, match=name if damage == "missing" else f"SHA-256 mismatch for raw file {name}"):
        build_snapshot(raw_dir=raw_dir, parquet_path=out, manifest_path=manifest)
    assert (out.read_bytes(), manifest.read_bytes()) == before


def test_versions_come_from_the_release_that_was_parsed(tmp_path: Path, monkeypatch):
    """A fetch that switches the raw release while a snapshot is built never relabels the parsed files."""
    from aml_sanctions import fetch, parse

    raw_dir = tmp_path / "raw"
    names = ("sdn.csv", "alt.csv", "add.csv", "consolidated.xml")

    def release(rel: str, day: str) -> str:
        shutil.copytree(FIXTURE_DIR, raw_dir / "releases" / rel)
        return json.dumps({"release_dir": f"releases/{rel}", "files": {
            f: {"sha256": hashlib.sha256((FIXTURE_DIR / f).read_bytes()).hexdigest(), "publish_date": day,
                "source_url": f"https://example.test/{rel}/{f}"} for f in names}})

    old, new = release("old", "2026-12-01"), release("new", "2026-12-02")
    pointer = raw_dir / "manifest.json"
    pointer.write_text(old, encoding="utf-8")
    real_sha = fetch._sha256_file

    def switch_after_the_last_check(path: Path) -> str:
        out = real_sha(path)
        if Path(path).name == "consolidated.xml":
            pointer.write_text(new, encoding="utf-8")
        return out

    monkeypatch.setattr(fetch, "_sha256_file", switch_after_the_last_check)
    manifest, _ = parse.build_snapshot(raw_dir=raw_dir, parquet_path=tmp_path / "e.parquet", manifest_path=tmp_path / "m.json")
    assert manifest["versions"] == {"OFAC_SDN": "2026-12-01", "UN": "2026-12-01"}
    assert "/old/" in manifest["source_urls"]["OFAC_SDN"]

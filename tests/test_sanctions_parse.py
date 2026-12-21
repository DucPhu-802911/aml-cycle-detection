"""Unit tests for aml_sanctions.parse using small committed fixtures (no network)."""

from __future__ import annotations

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

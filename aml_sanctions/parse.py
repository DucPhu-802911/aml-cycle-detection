"""Parse raw OFAC SDN CSVs and UN Security Council XML into a unified snapshot.

Output schema (``data/sanctions/entries.parquet``):
- ``list``: ``"OFAC_SDN"`` | ``"UN"``
- ``entry_id``: stable source identifier (OFAC ``ent_num``, UN ``DATAID``)
- ``entity_type``: ``"individual"`` | ``"entity"`` | ``"vessel"`` | ``"aircraft"``
- ``primary_name``: canonical display name from the source list
- ``aliases``: list of alternate names (excluding exact duplicates of ``primary_name``)
- ``dob``: normalised date(s) of birth where present (``YYYY-MM-DD``, ``YYYY-MM``, or ``YYYY``)
- ``nationality``: nationality / country where present
- ``programs``: list of sanctions programme codes
- ``list_version``: publish date or raw-file SHA-256 prefix
- ``source_url``: official public source URL

Safety guarantees:
- Refuses to overwrite an existing snapshot if parsed records are empty or if
  either source list produces zero rows.
- Optional drift validation (``--validate-against-existing``) fails loudly when
  per-list counts drift beyond ``±max_count_drift_ratio`` (default ±20% from
  ``config/sanctions.yml``).
- Atomic file replacement prevents partial/corrupt snapshots.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aml_sanctions.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_PARQUET_PATH,
    DEFAULT_RAW_DIR,
    VALID_ENTITY_TYPES,
    SanctionsConfig,
    load_config,
)
from aml_sanctions.normalize import normalize_date_text

OFAC_NULL = "-0-"

_DOB_SEGMENT_RE = re.compile(r"\b(?:alt\.\s*)?DOB\s+([^;.]+)", re.IGNORECASE)
_NATIONALITY_RE = re.compile(
    r"\b(?:nationality|citizen(?:ship)?)\s+(?:of\s+registration\s+)?([^;.]+)",
    re.IGNORECASE,
)
_PROGRAM_SPLIT_RE = re.compile(r"\]\s*\[|[;,]")

SCHEMA_COLUMNS: tuple[str, ...] = (
    "list",
    "entry_id",
    "entity_type",
    "primary_name",
    "aliases",
    "dob",
    "nationality",
    "programs",
    "list_version",
    "source_url",
)


class ParseError(RuntimeError):
    """Raised when parsing fails or snapshot validation rejects the result."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_ofac_field(value: str | None) -> str:
    if value is None:
        return ""
    cleaned = value.strip()
    if not cleaned or cleaned == OFAC_NULL:
        return ""
    return cleaned


def _normalize_date_text(raw: str) -> str | None:
    return normalize_date_text(raw)


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        s = " ".join(item.split()).strip()
        if not s:
            continue
        key = s.casefold()
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


def _map_ofac_entity_type(sdn_type: str) -> str:
    t = _clean_ofac_field(sdn_type).lower()
    if t in VALID_ENTITY_TYPES:
        return t
    return "entity"


def _parse_ofac_programs(raw_program: str) -> list[str]:
    cleaned = _clean_ofac_field(raw_program)
    if not cleaned:
        return []
    parts = [p.strip(" []") for p in _PROGRAM_SPLIT_RE.split(cleaned)]
    return _dedupe_preserve_order([p for p in parts if p])


def _extract_ofac_dobs(remarks: str) -> str | None:
    if not remarks:
        return None
    dobs: list[str] = []
    for match in _DOB_SEGMENT_RE.finditer(remarks):
        norm = _normalize_date_text(match.group(1))
        if norm:
            dobs.append(norm)
    deduped = _dedupe_preserve_order(dobs)
    return "; ".join(deduped) if deduped else None


def _extract_ofac_nationalities(remarks: str) -> list[str]:
    if not remarks:
        return []
    nats: list[str] = []
    for match in _NATIONALITY_RE.finditer(remarks):
        val = match.group(1).strip(" ,.;:")
        if val:
            nats.append(val)
    return _dedupe_preserve_order(nats)


def parse_ofac_sdn(
    sdn_csv_path: str | Path,
    alt_csv_path: str | Path | None = None,
    add_csv_path: str | Path | None = None,
    *,
    list_version: str | None = None,
    source_url: str = "https://www.treasury.gov/ofac/downloads/sdn.csv",
) -> list[dict[str, Any]]:
    """Parse OFAC ``sdn.csv``, ``alt.csv``, and ``add.csv`` into normalised dicts."""
    sdn_path = Path(sdn_csv_path)
    if not sdn_path.exists():
        raise ParseError(f"OFAC SDN file not found: {sdn_path}")

    version = list_version or _sha256_file(sdn_path)[:16]

    aliases_by_id: dict[str, list[str]] = defaultdict(list)
    if alt_csv_path is not None and Path(alt_csv_path).exists():
        with Path(alt_csv_path).open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 4:
                    continue
                ent_num = _clean_ofac_field(row[0])
                alt_name = _clean_ofac_field(row[3])
                if ent_num and alt_name:
                    aliases_by_id[ent_num].append(alt_name)

    countries_by_id: dict[str, list[str]] = defaultdict(list)
    if add_csv_path is not None and Path(add_csv_path).exists():
        with Path(add_csv_path).open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
            for row in csv.reader(f):
                if len(row) < 5:
                    continue
                ent_num = _clean_ofac_field(row[0])
                country = _clean_ofac_field(row[4])
                if ent_num and country:
                    countries_by_id[ent_num].append(country)

    records: list[dict[str, Any]] = []
    with sdn_path.open("r", encoding="utf-8-sig", errors="replace", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 12:
                continue
            ent_num = _clean_ofac_field(row[0])
            primary_name = _clean_ofac_field(row[1])
            if not ent_num or not primary_name:
                continue

            entity_type = _map_ofac_entity_type(row[2])
            programs = _parse_ofac_programs(row[3])
            vess_flag = _clean_ofac_field(row[9])
            remarks = _clean_ofac_field(row[11])

            dob = _extract_ofac_dobs(remarks)
            nats = _extract_ofac_nationalities(remarks)
            if not nats and entity_type == "vessel" and vess_flag:
                nats = [vess_flag]
            if not nats and ent_num in countries_by_id:
                nats = _dedupe_preserve_order(countries_by_id[ent_num])
            nationality = "; ".join(nats) if nats else None

            raw_aliases = aliases_by_id.get(ent_num, [])
            aliases = [
                a
                for a in _dedupe_preserve_order(raw_aliases)
                if a.casefold() != primary_name.casefold()
            ]

            records.append(
                {
                    "list": "OFAC_SDN",
                    "entry_id": ent_num,
                    "entity_type": entity_type,
                    "primary_name": primary_name,
                    "aliases": aliases,
                    "dob": dob,
                    "nationality": nationality,
                    "programs": programs,
                    "list_version": version,
                    "source_url": source_url,
                }
            )

    return records


def _xml_text(elem: ET.Element | None, tag: str) -> str:
    if elem is None:
        return ""
    child = elem.find(tag)
    if child is None or not child.text:
        return ""
    return " ".join(child.text.split()).strip()


def _parse_un_dobs(ind: ET.Element) -> str | None:
    dobs: list[str] = []
    for dob_el in ind.findall("INDIVIDUAL_DATE_OF_BIRTH"):
        date_str = _xml_text(dob_el, "DATE")
        year_str = _xml_text(dob_el, "YEAR")
        from_year = _xml_text(dob_el, "FROM_YEAR")
        to_year = _xml_text(dob_el, "TO_YEAR")
        note = _xml_text(dob_el, "NOTE")

        if date_str:
            norm = _normalize_date_text(date_str)
            if norm:
                dobs.append(norm)
        elif year_str:
            norm = _normalize_date_text(year_str)
            if norm:
                dobs.append(norm)
        elif from_year and to_year:
            dobs.append(f"{from_year}-{to_year}")
        elif from_year:
            dobs.append(from_year)
        elif note:
            norm = _normalize_date_text(note)
            if norm:
                dobs.append(norm)
    deduped = _dedupe_preserve_order(dobs)
    return "; ".join(deduped) if deduped else None


def parse_un_consolidated(
    xml_path: str | Path,
    *,
    list_version: str | None = None,
    source_url: str = "https://scsanctions.un.org/resources/xml/en/consolidated.xml",
) -> list[dict[str, Any]]:
    """Parse UN Security Council ``consolidated.xml`` into normalised dicts."""
    path = Path(xml_path)
    if not path.exists():
        raise ParseError(f"UN consolidated XML file not found: {path}")

    try:
        tree = ET.parse(path)
    except ET.ParseError as exc:
        raise ParseError(f"Invalid UN consolidated XML {path}: {exc}") from exc

    root = tree.getroot()
    date_generated = (root.attrib.get("dateGenerated") or "").strip()
    version = list_version or (date_generated[:10] if len(date_generated) >= 10 else date_generated)
    if not version:
        version = _sha256_file(path)[:16]

    records: list[dict[str, Any]] = []

    individuals = root.find("INDIVIDUALS")
    if individuals is not None:
        for ind in individuals.findall("INDIVIDUAL"):
            data_id = _xml_text(ind, "DATAID")
            name_parts = [
                _xml_text(ind, tag)
                for tag in ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME")
            ]
            primary_name = " ".join(p for p in name_parts if p).strip()
            if not data_id or not primary_name:
                continue

            raw_aliases: list[str] = []
            for alias_el in ind.findall("INDIVIDUAL_ALIAS"):
                alias_name = _xml_text(alias_el, "ALIAS_NAME")
                if alias_name:
                    raw_aliases.append(alias_name)
            orig_script = _xml_text(ind, "NAME_ORIGINAL_SCRIPT")
            if orig_script:
                raw_aliases.append(orig_script)

            aliases = [
                a
                for a in _dedupe_preserve_order(raw_aliases)
                if a.casefold() != primary_name.casefold()
            ]

            nats = [
                _xml_text(nat_el, "VALUE")
                for nat_el in ind.findall("NATIONALITY")
                if _xml_text(nat_el, "VALUE")
            ]
            if not nats:
                nats = [
                    _xml_text(addr_el, "COUNTRY")
                    for addr_el in ind.findall("INDIVIDUAL_ADDRESS")
                    if _xml_text(addr_el, "COUNTRY")
                ]
            nats = _dedupe_preserve_order(nats)
            nationality = "; ".join(nats) if nats else None

            dob = _parse_un_dobs(ind)
            un_list_type = _xml_text(ind, "UN_LIST_TYPE")
            programs = [un_list_type] if un_list_type else []

            records.append(
                {
                    "list": "UN",
                    "entry_id": data_id,
                    "entity_type": "individual",
                    "primary_name": primary_name,
                    "aliases": aliases,
                    "dob": dob,
                    "nationality": nationality,
                    "programs": programs,
                    "list_version": version,
                    "source_url": source_url,
                }
            )

    entities = root.find("ENTITIES")
    if entities is not None:
        for ent in entities.findall("ENTITY"):
            data_id = _xml_text(ent, "DATAID")
            primary_name = _xml_text(ent, "FIRST_NAME")
            if not data_id or not primary_name:
                continue

            raw_aliases = []
            for alias_el in ent.findall("ENTITY_ALIAS"):
                alias_name = _xml_text(alias_el, "ALIAS_NAME")
                if alias_name:
                    raw_aliases.append(alias_name)
            orig_script = _xml_text(ent, "NAME_ORIGINAL_SCRIPT")
            if orig_script:
                raw_aliases.append(orig_script)

            aliases = [
                a
                for a in _dedupe_preserve_order(raw_aliases)
                if a.casefold() != primary_name.casefold()
            ]

            countries = _dedupe_preserve_order(
                [
                    _xml_text(addr_el, "COUNTRY")
                    for addr_el in ent.findall("ENTITY_ADDRESS")
                    if _xml_text(addr_el, "COUNTRY")
                ]
            )
            nationality = "; ".join(countries) if countries else None

            un_list_type = _xml_text(ent, "UN_LIST_TYPE")
            programs = [un_list_type] if un_list_type else []

            records.append(
                {
                    "list": "UN",
                    "entry_id": data_id,
                    "entity_type": "entity",
                    "primary_name": primary_name,
                    "aliases": aliases,
                    "dob": None,
                    "nationality": nationality,
                    "programs": programs,
                    "list_version": version,
                    "source_url": source_url,
                }
            )

    return records


def compute_content_sha256(records: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 over canonicalised parsed records."""
    hasher = hashlib.sha256()
    for rec in records:
        line = json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        hasher.update(line.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def validate_counts(
    counts_by_list: dict[str, int],
    previous_manifest: dict[str, Any] | None = None,
    *,
    max_drift_ratio: float | None = None,
) -> None:
    """Verify parsed counts are non-empty and within allowed drift of prior snapshot."""
    total = sum(counts_by_list.values())
    if total == 0:
        raise ParseError("Parsed sanctions list is empty (0 total entries); refusing to write")

    for required_list in ("OFAC_SDN", "UN"):
        if counts_by_list.get(required_list, 0) == 0:
            raise ParseError(
                f"Parsed list {required_list} has 0 entries; refusing to overwrite snapshot"
            )

    if previous_manifest and max_drift_ratio is not None:
        prev_counts = previous_manifest.get("counts_by_list", {})
        for list_name, prev_count in prev_counts.items():
            if not prev_count or prev_count <= 0:
                continue
            new_count = counts_by_list.get(list_name, 0)
            drift = abs(new_count - prev_count) / prev_count
            if drift > max_drift_ratio:
                raise ParseError(
                    f"Count drift check failed for {list_name}: previous={prev_count}, "
                    f"new={new_count} (drift={drift:.1%}, allowed=±{max_drift_ratio:.0%})"
                )


def _write_parquet_atomic(records: list[dict[str, Any]], dest: Path) -> None:
    """Write normalised sanctions records to Parquet atomically using ZSTD compression."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq

            schema = pa.schema(
                [
                    ("list", pa.string()),
                    ("entry_id", pa.string()),
                    ("entity_type", pa.string()),
                    ("primary_name", pa.string()),
                    ("aliases", pa.list_(pa.string())),
                    ("dob", pa.string()),
                    ("nationality", pa.string()),
                    ("programs", pa.list_(pa.string())),
                    ("list_version", pa.string()),
                    ("source_url", pa.string()),
                ]
            )
            columns = {col: [rec[col] for rec in records] for col in SCHEMA_COLUMNS}
            table = pa.table(columns, schema=schema)
            pq.write_table(table, tmp_path, compression="zstd")
        except ImportError:
            import duckdb

            con = duckdb.connect(":memory:")
            try:
                con.execute(
                    """
                    CREATE TABLE entries (
                        list VARCHAR,
                        entry_id VARCHAR,
                        entity_type VARCHAR,
                        primary_name VARCHAR,
                        aliases VARCHAR[],
                        dob VARCHAR,
                        nationality VARCHAR,
                        programs VARCHAR[],
                        list_version VARCHAR,
                        source_url VARCHAR
                    )
                    """
                )
                con.executemany(
                    "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [tuple(rec[c] for c in SCHEMA_COLUMNS) for rec in records],
                )
                escaped = str(tmp_path).replace("'", "''")
                con.execute(
                    f"COPY entries TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD)"
                )
            finally:
                con.close()

        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_json(dest: Path, payload: dict[str, Any]) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def build_snapshot(
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    parquet_path: str | Path = DEFAULT_PARQUET_PATH,
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    *,
    config: SanctionsConfig | None = None,
    config_path: str | Path | None = None,
    validate_against_existing: bool = False,
    max_count_drift: float | None = None,
    skip_if_unchanged: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Parse raw OFAC SDN + UN files and write the snapshot + manifest.

    Returns ``(manifest, changed)`` where ``changed`` is False when
    ``skip_if_unchanged=True`` and the canonical content hash matches the
    existing manifest.
    """
    cfg = config or load_config(config_path)
    raw_root = Path(raw_dir)
    out_parquet = Path(parquet_path)
    out_manifest = Path(manifest_path)

    raw_manifest_path = raw_root / "manifest.json"
    raw_manifest: dict[str, Any] = {}
    if raw_manifest_path.exists():
        raw_manifest = json.loads(raw_manifest_path.read_text(encoding="utf-8"))
    raw_files_meta = raw_manifest.get("files", {})

    sdn_path = raw_root / "sdn.csv"
    alt_path = raw_root / "alt.csv"
    add_path = raw_root / "add.csv"
    un_path = raw_root / "consolidated.xml"

    ofac_source_url = (
        raw_files_meta.get("sdn.csv", {}).get("source_url")
        or cfg.sources["ofac_sdn"]["sdn_csv"]
    )
    ofac_version = raw_files_meta.get("sdn.csv", {}).get("publish_date")

    un_source_url = (
        raw_files_meta.get("consolidated.xml", {}).get("source_url")
        or cfg.sources["un_consolidated"]["xml_url"]
    )
    un_version = raw_files_meta.get("consolidated.xml", {}).get("publish_date")
    if un_version and len(un_version) >= 10:
        un_version = un_version[:10]

    ofac_records = parse_ofac_sdn(
        sdn_path,
        alt_path if alt_path.exists() else None,
        add_path if add_path.exists() else None,
        list_version=ofac_version,
        source_url=ofac_source_url,
    )
    un_records = parse_un_consolidated(
        un_path,
        list_version=un_version,
        source_url=un_source_url,
    )

    records = sorted(
        ofac_records + un_records,
        key=lambda r: (r["list"], str(r["entry_id"])),
    )

    counts_by_list = {
        "OFAC_SDN": len(ofac_records),
        "UN": len(un_records),
    }
    counts_by_entity_type: dict[str, int] = defaultdict(int)
    total_aliases = 0
    for rec in records:
        counts_by_entity_type[rec["entity_type"]] += 1
        total_aliases += len(rec["aliases"])

    previous_manifest: dict[str, Any] | None = None
    if out_manifest.exists():
        previous_manifest = json.loads(out_manifest.read_text(encoding="utf-8"))

    drift_limit = None
    if validate_against_existing:
        drift_limit = (
            max_count_drift if max_count_drift is not None else cfg.max_count_drift_ratio
        )
    validate_counts(counts_by_list, previous_manifest, max_drift_ratio=drift_limit)

    content_sha256 = compute_content_sha256(records)
    if (
        skip_if_unchanged
        and previous_manifest is not None
        and out_parquet.exists()
        and previous_manifest.get("entries_content_sha256") == content_sha256
    ):
        return previous_manifest, False

    _write_parquet_atomic(records, out_parquet)

    raw_hashes: dict[str, str] = {}
    for fname in ("sdn.csv", "alt.csv", "add.csv", "consolidated.xml"):
        fpath = raw_root / fname
        if fpath.exists():
            raw_hashes[fname] = _sha256_file(fpath)

    versions = {
        "OFAC_SDN": ofac_records[0]["list_version"] if ofac_records else None,
        "UN": un_records[0]["list_version"] if un_records else None,
    }

    manifest = {
        "built_at": _utc_now_iso(),
        "total_entries": len(records),
        "total_aliases": total_aliases,
        "counts_by_list": counts_by_list,
        "counts_by_entity_type": dict(sorted(counts_by_entity_type.items())),
        "versions": versions,
        "source_urls": {
            "OFAC_SDN": ofac_source_url,
            "UN": un_source_url,
        },
        "raw_file_sha256": raw_hashes,
        "entries_content_sha256": content_sha256,
        "parquet_sha256": _sha256_file(out_parquet),
        "parquet_size_bytes": out_parquet.stat().st_size,
    }
    _atomic_write_json(out_manifest, manifest)
    return manifest, True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Parse raw OFAC SDN + UN XML into data/sanctions/entries.parquet."
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST_PATH)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument(
        "--validate-against-existing",
        action="store_true",
        help="Fail loudly if per-list counts drift beyond allowed tolerance.",
    )
    parser.add_argument(
        "--max-count-drift",
        type=float,
        default=None,
        help="Override max_count_drift_ratio from config/sanctions.yml.",
    )
    parser.add_argument(
        "--skip-if-unchanged",
        action="store_true",
        help="Do not rewrite snapshot/manifest if parsed content hash is identical.",
    )
    args = parser.parse_args(argv)

    try:
        manifest, changed = build_snapshot(
            raw_dir=args.raw_dir,
            parquet_path=args.parquet,
            manifest_path=args.manifest,
            config_path=args.config,
            validate_against_existing=args.validate_against_existing,
            max_count_drift=args.max_count_drift,
            skip_if_unchanged=args.skip_if_unchanged,
        )
    except ParseError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    status = "UPDATED" if changed else "UNCHANGED"
    print(
        f"[{status}] total={manifest['total_entries']} "
        f"(OFAC_SDN={manifest['counts_by_list']['OFAC_SDN']}, "
        f"UN={manifest['counts_by_list']['UN']}), "
        f"aliases={manifest['total_aliases']}, "
        f"parquet={manifest['parquet_size_bytes']:,} bytes"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

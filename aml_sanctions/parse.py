"""Parse raw OFAC SDN CSVs and UN Security Council XML into a unified snapshot.

Output schema (``data/sanctions/entries.parquet``):
- ``list``: ``"OFAC_SDN"`` | ``"UN"``
- ``entry_id``: stable source identifier (OFAC ``ent_num``, UN ``DATAID``)
- ``entity_type``: ``"individual"`` | ``"entity"`` | ``"vessel"`` | ``"aircraft"``
- ``primary_name``: canonical display name from the source list
- ``aliases``: list of alternate names (excluding exact duplicates of ``primary_name``)
- ``alias_dobs``: parallel list of normalised alias-specific DOBs/ranges (``""`` if none)
- ``alias_qualities``: parallel list of alias qualities (``"good"``, ``"low"``, or ``""``)
- ``dob``: normalised date(s) or range(s) of birth (``YYYY-MM-DD``, ``YYYY-MM``, ``YYYY``, or ``start..end``)
- ``nationality``: nationality / country where present (not fabricated from address for individuals)
- ``address_countries``: list of countries from address records
- ``programs``: list of sanctions programme codes
- ``list_version``: publish date or raw-file SHA-256 prefix
- ``source_url``: official public source URL

Safety guarantees:
- Requires all four raw source files (``sdn.csv``, ``alt.csv``, ``add.csv``,
  ``consolidated.xml``) and verifies raw SHA-256s against ``raw/manifest.json``.
- Refuses to overwrite an existing snapshot if either list has zero entries or
  zero aliases, or if entry/alias/address counts drift beyond
  ``±max_count_drift_ratio``.
- Co-versioned publication with rollback ensures ``entries.parquet`` and
  ``manifest.json`` never drift out of sync on mid-write failure, and
  ``--skip-if-unchanged`` verifies ``parquet_sha256`` before skipping.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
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
from aml_sanctions.fetch import FetchError, resolve_raw_bundle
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
    "alias_dobs",
    "alias_qualities",
    "dob",
    "nationality",
    "address_countries",
    "programs",
    "list_version",
    "source_url",
)

# Semantic fields included in the content hash (excludes volatile list_version and source_url).
SEMANTIC_CONTENT_FIELDS: tuple[str, ...] = (
    "list",
    "entry_id",
    "entity_type",
    "primary_name",
    "aliases",
    "alias_dobs",
    "alias_qualities",
    "dob",
    "nationality",
    "address_countries",
    "programs",
)

_QUALITY_RANK: dict[str, int] = {
    "good": 2,
    "": 1,
    "low": 0,
}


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


def _read_strict_csv_rows(path: Path) -> list[list[str]]:
    try:
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise ParseError(f"Strict UTF-8 decoding failed for {path}: {exc}") from exc
    cleaned = text.rstrip("\x1a\r\n \t")
    if not cleaned:
        return []
    try:
        return list(csv.reader(io.StringIO(cleaned, newline=""), strict=True))
    except csv.Error as exc:  # e.g. a download truncated inside a quoted field
        raise ParseError(f"Malformed CSV in {path}: {exc}") from exc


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


_AKA_RE = re.compile(r"\ba\.k\.a\.,?\s+'((?:[^']|'(?=[A-Za-z]))+)'")
_NOTE_DOB_RE = re.compile(
    r"\b(?:DOB|D\.O\.B\.|DPOB|born(?:\s+on|\s+in)?)\s*[:\-]?\s*"
    r"(\d{1,2}\s+[A-Za-z]{3,9}\.?\s+\d{4}|\d{4})(?!\d)"
)
_NOTE_SCRIPT_RE = re.compile(
    r"(?:\b[Ii]n\s+)?(?:\b[Nn]ame\s+)?(?:\b(?:Arabic|Cyrillic|Russian|Ukrainian|Belarusian|Chinese|Persian|Farsi|"
    r"Pashto|Urdu|Korean|Hebrew)(?:\s+script)?|\b[Oo]riginal\s+script)\s*:\s*([^\n;,()]+)"
)


def extract_remark_akas(remarks: str) -> list[str]:
    """Quoted a.k.a. names inside OFAC Remarks (e.g. "a.k.a. 'EL SENOR'")."""
    out = []
    for m in _AKA_RE.finditer(remarks or ""):
        name = " ".join(m.group(1).split()).strip(" .")
        if 2 <= len(name) <= 200:
            out.append(name)
    return _dedupe_preserve_order(out)


def extract_alias_note(note: str) -> tuple[str | None, list[str]]:
    """Bounded patterns from a UN alias NOTE: a date of birth and original-script spellings.

    Only explicit forms are read ("DOB: 11 Apr. 1963", "born in 1976", "(DPOB - 1977)", "In Arabic: ...");
    a script spelling must contain non-Latin letters. Anything else in the note is ignored.
    """
    from .normalize import has_non_latin

    text = note or ""
    dob_m = _NOTE_DOB_RE.search(text)
    dob = dob_m.group(1).strip() if dob_m else None
    scripts = []
    for m in _NOTE_SCRIPT_RE.finditer(text):
        cand = " ".join(m.group(1).split()).strip(" .")
        if cand and has_non_latin(cand):
            scripts.append(cand)
    return dob, _dedupe_preserve_order(scripts)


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
    if alt_csv_path is not None:
        alt_p = Path(alt_csv_path)
        if not alt_p.exists():
            raise ParseError(f"OFAC alt.csv file not found: {alt_p}")
        for n, row in enumerate(_read_strict_csv_rows(alt_p), start=1):
            if not row or not any(c.strip() for c in row):
                continue
            if len(row) < 4:
                raise ParseError(f"OFAC alt.csv row {n} has {len(row)} columns (expected >= 4)")
            ent_num = _clean_ofac_field(row[0])
            alt_name = _clean_ofac_field(row[3])
            if ent_num and alt_name:
                aliases_by_id[ent_num].append(alt_name)

    countries_by_id: dict[str, list[str]] = defaultdict(list)
    if add_csv_path is not None:
        add_p = Path(add_csv_path)
        if not add_p.exists():
            raise ParseError(f"OFAC add.csv file not found: {add_p}")
        for n, row in enumerate(_read_strict_csv_rows(add_p), start=1):
            if not row or not any(c.strip() for c in row):
                continue
            if len(row) < 5:
                raise ParseError(f"OFAC add.csv row {n} has {len(row)} columns (expected >= 5)")
            ent_num = _clean_ofac_field(row[0])
            country = _clean_ofac_field(row[4])
            if ent_num and country:
                countries_by_id[ent_num].append(country)

    records: list[dict[str, Any]] = []
    for n, row in enumerate(_read_strict_csv_rows(sdn_path), start=1):
        if not row or not any(c.strip() for c in row):
            continue
        if len(row) < 12:
            raise ParseError(f"OFAC sdn.csv row {n} has {len(row)} columns (expected >= 12)")
        ent_num = _clean_ofac_field(row[0])
        primary_name = _clean_ofac_field(row[1])
        if not ent_num or not primary_name:
            raise ParseError(f"OFAC sdn.csv row {n} has no ent_num or name")

        entity_type = _map_ofac_entity_type(row[2])
        programs = _parse_ofac_programs(row[3])
        vess_flag = _clean_ofac_field(row[9])
        remarks = _clean_ofac_field(row[11])

        dob = _extract_ofac_dobs(remarks)
        nats = _extract_ofac_nationalities(remarks)
        addr_countries = _dedupe_preserve_order(countries_by_id.get(ent_num, []))

        if not nats and entity_type == "vessel" and vess_flag:
            nats = [vess_flag]
        # Only fall back to address countries for non-individual entities; never
        # fabricate personal nationality from an address country.
        if not nats and entity_type != "individual" and addr_countries:
            nats = list(addr_countries)
        nationality = "; ".join(nats) if nats else None

        raw_aliases = aliases_by_id.get(ent_num, [])
        aliases = [
            a
            for a in _dedupe_preserve_order(raw_aliases)
            if a.casefold() != primary_name.casefold()
        ]
        qualities = [""] * len(aliases)
        # a.k.a. names that OFAC gives only inside Remarks: kept as weak ("low") aliases, never as
        # strong ones, so a match on them alone is scored with the low-quality penalty.
        known = {a.casefold() for a in aliases} | {primary_name.casefold()}
        for weak in extract_remark_akas(remarks):
            if weak.casefold() not in known:
                known.add(weak.casefold())
                aliases.append(weak)
                qualities.append("low")

        records.append(
            {
                "list": "OFAC_SDN",
                "entry_id": ent_num,
                "entity_type": entity_type,
                "primary_name": primary_name,
                "aliases": aliases,
                "alias_dobs": [""] * len(aliases),
                "alias_qualities": qualities,
                "dob": dob,
                "nationality": nationality,
                "address_countries": addr_countries,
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


def _xml_texts_all(elem: ET.Element | None, tag: str) -> list[str]:
    if elem is None:
        return []
    out: list[str] = []
    for child in elem.findall(tag):
        if child.text:
            val = " ".join(child.text.split()).strip()
            if val:
                out.append(val)
    return out


def _normalize_alias_quality(raw_quality: str) -> str:
    q = raw_quality.strip().lower()
    if q in ("good", "low"):
        return q
    return ""


def _merge_un_aliases(
    raw_items: list[tuple[str, str | None, str]],
    primary_name: str,
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Deduplicate UN aliases while merging per-alias DOBs and keeping highest quality.

    Returns ``(aliases, alias_dobs, alias_qualities, primary_extra_dobs)``.
    """
    primary_key = primary_name.casefold()
    primary_extra_dobs: list[str] = []

    order: list[str] = []
    display_by_key: dict[str, str] = {}
    dobs_by_key: dict[str, list[str]] = defaultdict(list)
    quality_by_key: dict[str, str] = {}

    for raw_name, raw_dob, raw_quality in raw_items:
        cleaned_name = " ".join(raw_name.split()).strip()
        if not cleaned_name:
            continue
        norm_dob = _normalize_date_text(raw_dob) if raw_dob else None
        norm_q = _normalize_alias_quality(raw_quality)
        key = cleaned_name.casefold()

        if key == primary_key:
            if norm_dob:
                primary_extra_dobs.append(norm_dob)
            continue

        if key not in display_by_key:
            order.append(key)
            display_by_key[key] = cleaned_name
            quality_by_key[key] = norm_q
        else:
            if _QUALITY_RANK.get(norm_q, 1) > _QUALITY_RANK.get(quality_by_key[key], 1):
                quality_by_key[key] = norm_q

        if norm_dob:
            dobs_by_key[key].append(norm_dob)

    aliases: list[str] = []
    alias_dobs: list[str] = []
    alias_qualities: list[str] = []
    for key in order:
        aliases.append(display_by_key[key])
        merged_dobs = _dedupe_preserve_order(dobs_by_key.get(key, []))
        alias_dobs.append("; ".join(merged_dobs) if merged_dobs else "")
        alias_qualities.append(quality_by_key[key])

    return aliases, alias_dobs, alias_qualities, primary_extra_dobs


def _parse_un_dobs(ind: ET.Element, extra_dobs: list[str] | None = None) -> str | None:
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
            f_norm = _normalize_date_text(from_year) or from_year
            t_norm = _normalize_date_text(to_year) or to_year
            dobs.append(f"{f_norm}..{t_norm}" if f_norm != t_norm else f_norm)
        elif from_year:
            norm = _normalize_date_text(from_year)
            if norm:
                dobs.append(norm)
        elif note:
            norm = _normalize_date_text(note)
            if norm:
                dobs.append(norm)
    if extra_dobs:
        dobs.extend(extra_dobs)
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

            raw_alias_items: list[tuple[str, str | None, str]] = []
            for alias_el in ind.findall("INDIVIDUAL_ALIAS"):
                alias_name = _xml_text(alias_el, "ALIAS_NAME")
                note_dob, note_scripts = extract_alias_note(_xml_text(alias_el, "NOTE"))
                alias_dob = _xml_text(alias_el, "DATE_OF_BIRTH") or note_dob
                alias_quality = _xml_text(alias_el, "QUALITY")
                if alias_name:
                    raw_alias_items.append((alias_name, alias_dob, alias_quality))
                # Original-script spellings given in the alias NOTE ("In Arabic: ..."): same quality and DOB.
                for script_name in note_scripts:
                    raw_alias_items.append((script_name, alias_dob, alias_quality))
            orig_script = _xml_text(ind, "NAME_ORIGINAL_SCRIPT")
            if orig_script:
                raw_alias_items.append((orig_script, None, "good"))

            aliases, alias_dobs, alias_qualities, primary_extra_dobs = _merge_un_aliases(
                raw_alias_items, primary_name
            )

            nats_raw: list[str] = []
            for nat_el in ind.findall("NATIONALITY"):
                nats_raw.extend(_xml_texts_all(nat_el, "VALUE"))
            nats = _dedupe_preserve_order(nats_raw)
            nationality = "; ".join(nats) if nats else None

            addr_countries = _dedupe_preserve_order(
                [
                    _xml_text(addr_el, "COUNTRY")
                    for addr_el in ind.findall("INDIVIDUAL_ADDRESS")
                    if _xml_text(addr_el, "COUNTRY")
                ]
            )

            dob = _parse_un_dobs(ind, extra_dobs=primary_extra_dobs)
            un_list_type = _xml_text(ind, "UN_LIST_TYPE")
            programs = [un_list_type] if un_list_type else []

            records.append(
                {
                    "list": "UN",
                    "entry_id": data_id,
                    "entity_type": "individual",
                    "primary_name": primary_name,
                    "aliases": aliases,
                    "alias_dobs": alias_dobs,
                    "alias_qualities": alias_qualities,
                    "dob": dob,
                    "nationality": nationality,
                    "address_countries": addr_countries,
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

            raw_alias_items = []
            for alias_el in ent.findall("ENTITY_ALIAS"):
                alias_name = _xml_text(alias_el, "ALIAS_NAME")
                alias_quality = _xml_text(alias_el, "QUALITY")
                if alias_name:
                    raw_alias_items.append((alias_name, None, alias_quality))
                for script_name in extract_alias_note(_xml_text(alias_el, "NOTE"))[1]:
                    raw_alias_items.append((script_name, None, alias_quality))
            orig_script = _xml_text(ent, "NAME_ORIGINAL_SCRIPT")
            if orig_script:
                raw_alias_items.append((orig_script, None, "good"))

            aliases, alias_dobs, alias_qualities, _ = _merge_un_aliases(
                raw_alias_items, primary_name
            )

            addr_countries = _dedupe_preserve_order(
                [
                    _xml_text(addr_el, "COUNTRY")
                    for addr_el in ent.findall("ENTITY_ADDRESS")
                    if _xml_text(addr_el, "COUNTRY")
                ]
            )
            nationality = "; ".join(addr_countries) if addr_countries else None

            un_list_type = _xml_text(ent, "UN_LIST_TYPE")
            programs = [un_list_type] if un_list_type else []

            records.append(
                {
                    "list": "UN",
                    "entry_id": data_id,
                    "entity_type": "entity",
                    "primary_name": primary_name,
                    "aliases": aliases,
                    "alias_dobs": alias_dobs,
                    "alias_qualities": alias_qualities,
                    "dob": None,
                    "nationality": nationality,
                    "address_countries": addr_countries,
                    "programs": programs,
                    "list_version": version,
                    "source_url": source_url,
                }
            )

    return records


def compute_content_sha256(records: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 over semantic entry fields (excludes list_version/source_url)."""
    hasher = hashlib.sha256()
    for rec in records:
        semantic = {k: rec.get(k) for k in SEMANTIC_CONTENT_FIELDS}
        line = json.dumps(semantic, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        hasher.update(line.encode("utf-8"))
        hasher.update(b"\n")
    return hasher.hexdigest()


def _check_drift(label: str, prev_count: int, new_count: int, max_drift_ratio: float) -> None:
    if prev_count <= 0:
        return
    drift = abs(new_count - prev_count) / prev_count
    if drift > max_drift_ratio:
        raise ParseError(
            f"Count drift check failed for {label}: previous={prev_count}, "
            f"new={new_count} (drift={drift:.1%}, allowed=±{max_drift_ratio:.0%})"
        )


def validate_counts(
    counts_by_list: dict[str, int],
    previous_manifest: dict[str, Any] | None = None,
    *,
    max_drift_ratio: float | None = None,
    aliases_by_list: dict[str, int] | None = None,
    addresses_by_list: dict[str, int] | None = None,
) -> None:
    """Verify parsed counts (entries, aliases, addresses) are non-empty and within drift."""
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
            if prev_count and prev_count > 0:
                _check_drift(
                    list_name,
                    prev_count,
                    counts_by_list.get(list_name, 0),
                    max_drift_ratio,
                )

    if aliases_by_list is not None:
        for required_list in ("OFAC_SDN", "UN"):
            if aliases_by_list.get(required_list, 0) == 0:
                raise ParseError(
                    f"Parsed list {required_list} has 0 aliases; refusing to overwrite snapshot"
                )

    if previous_manifest and max_drift_ratio is not None and aliases_by_list is not None:
        prev_aliases = previous_manifest.get("aliases_by_list")
        if isinstance(prev_aliases, dict):
            for list_name, prev_count in prev_aliases.items():
                if prev_count and prev_count > 0:
                    _check_drift(
                        f"{list_name} aliases",
                        prev_count,
                        aliases_by_list.get(list_name, 0),
                        max_drift_ratio,
                    )
        else:
            prev_total_aliases = previous_manifest.get("total_aliases", 0)
            if prev_total_aliases > 0:
                _check_drift(
                    "total aliases",
                    prev_total_aliases,
                    sum(aliases_by_list.values()),
                    max_drift_ratio,
                )

    if addresses_by_list is not None:
        if addresses_by_list.get("OFAC_SDN", 0) == 0:
            raise ParseError(
                "Parsed list OFAC_SDN has 0 address records; refusing to overwrite snapshot"
            )

    if previous_manifest and max_drift_ratio is not None and addresses_by_list is not None:
        prev_addrs = previous_manifest.get("addresses_by_list")
        if isinstance(prev_addrs, dict):
            for list_name, prev_count in prev_addrs.items():
                if prev_count and prev_count > 0:
                    _check_drift(
                        f"{list_name} addresses",
                        prev_count,
                        addresses_by_list.get(list_name, 0),
                        max_drift_ratio,
                    )


def _write_parquet_file(
    records: list[dict[str, Any]],
    dest_path: Path,
    *,
    metadata: dict[str, str] | None = None,
) -> None:
    """Write normalised sanctions records to a Parquet file using ZSTD compression."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq

        arrow_meta = (
            {k.encode("utf-8"): v.encode("utf-8") for k, v in metadata.items()}
            if metadata
            else None
        )
        schema = pa.schema(
            [
                ("list", pa.string()),
                ("entry_id", pa.string()),
                ("entity_type", pa.string()),
                ("primary_name", pa.string()),
                ("aliases", pa.list_(pa.string())),
                ("alias_dobs", pa.list_(pa.string())),
                ("alias_qualities", pa.list_(pa.string())),
                ("dob", pa.string()),
                ("nationality", pa.string()),
                ("address_countries", pa.list_(pa.string())),
                ("programs", pa.list_(pa.string())),
                ("list_version", pa.string()),
                ("source_url", pa.string()),
            ],
            metadata=arrow_meta,
        )
        columns = {col: [rec[col] for rec in records] for col in SCHEMA_COLUMNS}
        table = pa.table(columns, schema=schema)
        pq.write_table(table, dest_path, compression="zstd")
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
                    alias_dobs VARCHAR[],
                    alias_qualities VARCHAR[],
                    dob VARCHAR,
                    nationality VARCHAR,
                    address_countries VARCHAR[],
                    programs VARCHAR[],
                    list_version VARCHAR,
                    source_url VARCHAR
                )
                """
            )
            con.executemany(
                "INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [tuple(rec[c] for c in SCHEMA_COLUMNS) for rec in records],
            )
            escaped = str(dest_path).replace("'", "''")
            con.execute(f"COPY entries TO '{escaped}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        finally:
            con.close()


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
    """Parse raw OFAC SDN + UN files and write the co-versioned snapshot + manifest.

    Returns ``(manifest, changed)`` where ``changed`` is False when
    ``skip_if_unchanged=True``, the semantic content hash matches the existing
    manifest, and the on-disk Parquet SHA-256 matches ``parquet_sha256``.
    """
    cfg = config or load_config(config_path)
    raw_root = Path(raw_dir)
    out_parquet = Path(parquet_path)
    out_manifest = Path(manifest_path)

    try:
        raw_paths = resolve_raw_bundle(raw_root, verify_sha256=True)
    except FetchError as exc:
        raise ParseError(str(exc)) from exc

    raw_manifest_path = raw_root / "manifest.json"
    raw_manifest: dict[str, Any] = {}
    if raw_manifest_path.exists():
        raw_manifest = json.loads(raw_manifest_path.read_text(encoding="utf-8"))
    raw_files_meta = raw_manifest.get("files", {})

    sdn_path = raw_paths["sdn.csv"]
    alt_path = raw_paths["alt.csv"]
    add_path = raw_paths["add.csv"]
    un_path = raw_paths["consolidated.xml"]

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
        alt_path,
        add_path,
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
    aliases_by_list = {
        "OFAC_SDN": sum(len(r["aliases"]) for r in ofac_records),
        "UN": sum(len(r["aliases"]) for r in un_records),
    }
    addresses_by_list = {
        "OFAC_SDN": sum(len(r["address_countries"]) for r in ofac_records),
        "UN": sum(len(r["address_countries"]) for r in un_records),
    }
    counts_by_entity_type: dict[str, int] = defaultdict(int)
    for rec in records:
        counts_by_entity_type[rec["entity_type"]] += 1
    total_aliases = sum(aliases_by_list.values())

    previous_manifest: dict[str, Any] | None = None
    if out_manifest.exists():
        previous_manifest = json.loads(out_manifest.read_text(encoding="utf-8"))

    drift_limit = None
    if validate_against_existing:
        drift_limit = (
            max_count_drift if max_count_drift is not None else cfg.max_count_drift_ratio
        )
    validate_counts(
        counts_by_list,
        previous_manifest,
        max_drift_ratio=drift_limit,
        aliases_by_list=aliases_by_list,
        addresses_by_list=addresses_by_list,
    )

    content_sha256 = compute_content_sha256(records)
    if (
        skip_if_unchanged
        and previous_manifest is not None
        and out_parquet.exists()
        and previous_manifest.get("entries_content_sha256") == content_sha256
        and previous_manifest.get("parquet_sha256") == _sha256_file(out_parquet)
    ):
        return previous_manifest, False

    built_at = _utc_now_iso()
    snapshot_id = f"{built_at.replace(':', '').replace('-', '')}_{content_sha256[:12]}"

    raw_hashes = {fname: _sha256_file(fpath) for fname, fpath in sorted(raw_paths.items())}
    versions = {
        "OFAC_SDN": ofac_records[0]["list_version"] if ofac_records else None,
        "UN": un_records[0]["list_version"] if un_records else None,
    }

    # Stage Parquet in out_parquet.parent, compute its SHA-256, then co-publish
    # Parquet + manifest with rollback so a mid-write error never desyncs them.
    out_parquet.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_pq_name = tempfile.mkstemp(
        prefix=f".{out_parquet.name}.", suffix=".tmp", dir=out_parquet.parent
    )
    os.close(fd)
    tmp_parquet = Path(tmp_pq_name)

    backup_parquet: Path | None = None
    parquet_replaced = False
    try:
        _write_parquet_file(
            records,
            tmp_parquet,
            metadata={
                "aml_sanctions_snapshot_id": snapshot_id,
                "aml_sanctions_content_sha256": content_sha256,
                # The Parquet file carries its own manifest, so one atomic file replace publishes data and
                # versions together; manifest.json is a convenience copy that readers never rely on.
                "aml_sanctions_manifest": json.dumps({
                    "snapshot_id": snapshot_id, "built_at": built_at, "versions": versions,
                    "counts_by_list": counts_by_list, "raw_file_sha256": raw_hashes,
                    "entries_content_sha256": content_sha256, "total_entries": len(records),
                }, sort_keys=True),
            },
        )
        parquet_sha256 = _sha256_file(tmp_parquet)
        parquet_size_bytes = tmp_parquet.stat().st_size

        manifest = {
            "snapshot_id": snapshot_id,
            "built_at": built_at,
            "total_entries": len(records),
            "total_aliases": total_aliases,
            "counts_by_list": counts_by_list,
            "aliases_by_list": aliases_by_list,
            "addresses_by_list": addresses_by_list,
            "counts_by_entity_type": dict(sorted(counts_by_entity_type.items())),
            "versions": versions,
            "source_urls": {
                "OFAC_SDN": ofac_source_url,
                "UN": un_source_url,
            },
            "raw_file_sha256": raw_hashes,
            "entries_content_sha256": content_sha256,
            "parquet_sha256": parquet_sha256,
            "parquet_size_bytes": parquet_size_bytes,
        }

        if out_parquet.exists():
            bfd, bak_name = tempfile.mkstemp(
                prefix=f".{out_parquet.name}.", suffix=".bak", dir=out_parquet.parent
            )
            os.close(bfd)
            backup_parquet = Path(bak_name)
            shutil.copy2(out_parquet, backup_parquet)

        os.replace(tmp_parquet, out_parquet)
        parquet_replaced = True
        _atomic_write_json(out_manifest, manifest)
        return manifest, True
    except Exception:
        if parquet_replaced:
            if backup_parquet is not None and backup_parquet.exists():
                os.replace(backup_parquet, out_parquet)
                backup_parquet = None
            elif out_parquet.exists():
                out_parquet.unlink(missing_ok=True)
        if tmp_parquet.exists():
            tmp_parquet.unlink(missing_ok=True)
        raise
    finally:
        if backup_parquet is not None and backup_parquet.exists():
            backup_parquet.unlink(missing_ok=True)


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
        help="Fail loudly if per-list entry/alias/address counts drift beyond allowed tolerance.",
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
        help="Do not rewrite snapshot/manifest if semantic content hash and parquet_sha256 match.",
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

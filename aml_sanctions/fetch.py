"""Download official OFAC SDN and UN Security Council consolidated lists.

Only official public sources allowing commercial use are fetched:
- OFAC SDN: ``sdn.csv``, ``alt.csv``, ``add.csv``
- UN Security Council consolidated list: ``consolidated.xml``

Safety guarantees:
- Timeouts and retries with exponential backoff, validating payloads inside the
  retry/failover loop so HTTP 200 HTML WAF pages or truncated/malformed files
  trigger retries and fail over to ``fallback_urls``.
- Strict UTF-8 decoding, HTML rejection, per-CSV column/structure checks,
  cross-file OFAC link-key validation (``alt.csv``/``add.csv`` -> ``sdn.csv``),
  and per-file drift checks (primary, aliases, addresses, UN) before replacing
  the active snapshot.
- Versioned bundle publication: all four files and the release manifest are
  written to ``releases/<release_id>/`` and published via a single atomic
  switch of ``manifest.json``, eliminating mixed-version reads on mid-write
  failures.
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
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from aml_sanctions.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_RAW_DIR,
    SanctionsConfig,
    load_config,
)

USER_AGENT = "aml-sanctions/1.0 (OFAC-UN-screening)"
_DATE_IN_PATH_RE = re.compile(r"/(20\d{2}-\d{2}-\d{2})/")
_RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_HTML_SNIPPET_RE = re.compile(
    rb"<!doctype\s+html|<html\b|<head\b|<body\b|<title\b",
    re.IGNORECASE,
)
# UN records have their own <TITLE> element: in an XML file only an HTML document's own markers count
# (the root element is checked after parsing).
_HTML_DOCUMENT_RE = re.compile(rb"<!doctype\s+html|<html\b", re.IGNORECASE)

REQUIRED_RAW_FILES: tuple[str, ...] = (
    "sdn.csv",
    "alt.csv",
    "add.csv",
    "consolidated.xml",
)

# Per-OFAC CSV structural contract: (minimum column count, required non-empty column index or None)
_OFAC_CSV_SPECS: dict[str, tuple[int, int | None]] = {
    "sdn.csv": (12, 1),
    "alt.csv": (4, 3),
    "add.csv": (5, None),
}


class FetchError(RuntimeError):
    """Raised when downloading or validating a sanctions source fails."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _extract_publish_date(final_url: str, last_modified: str | None) -> str | None:
    match = _DATE_IN_PATH_RE.search(final_url)
    if match:
        return match.group(1)
    if last_modified:
        return last_modified
    return None


def _looks_like_html(
    data: bytes, content_type: str | None = None, *, marker: re.Pattern[bytes] = _HTML_SNIPPET_RE
) -> bool:
    if content_type:
        ct_lower = content_type.lower()
        if "text/html" in ct_lower or "application/xhtml" in ct_lower:
            return True
    head = data[:2048]
    return bool(marker.search(head))


def _validate_csv_payload(
    filename: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> tuple[dict[str, Any], set[str]]:
    if _looks_like_html(data, content_type):
        raise FetchError(f"Rejected HTML payload received for {filename}")

    if b"\x00" in data:
        raise FetchError(f"CSV file {filename} contains unexpected NUL bytes")

    try:
        text = data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as exc:
        raise FetchError(f"Strict UTF-8 decoding failed for {filename}: {exc}") from exc

    # Strip OFAC's trailing DOS EOF marker (\x1a) and whitespace.
    cleaned_text = text.rstrip("\x1a\r\n \t")
    if not cleaned_text:
        raise FetchError(f"CSV file {filename} contains zero data rows after stripping EOF markers")

    min_cols, req_col = _OFAC_CSV_SPECS.get(filename, (1, None))
    valid_rows = 0
    malformed_rows = 0
    ent_nums: set[str] = set()

    try:
        reader = csv.reader(io.StringIO(cleaned_text, newline=""), strict=True)
        for row in reader:
            if not row or not any(cell.strip("\x1a \t\r\n") for cell in row):
                continue
            if len(row) < min_cols:
                malformed_rows += 1
                continue
            ent_num = row[0].strip()
            if filename in _OFAC_CSV_SPECS and not ent_num.isdigit():
                malformed_rows += 1
                continue
            if req_col is not None and not row[req_col].strip():
                malformed_rows += 1
                continue
            valid_rows += 1
            if ent_num:
                ent_nums.add(ent_num)
    except csv.Error as exc:
        raise FetchError(f"Failed to parse CSV payload for {filename}: {exc}") from exc

    if valid_rows == 0:
        raise FetchError(
            f"CSV file {filename} contains zero valid rows (expected >= {min_cols} columns)"
        )
    total_non_empty = valid_rows + malformed_rows
    if malformed_rows > 0:  # official files have none; any malformed row means a damaged download
        raise FetchError(
            f"CSV file {filename} has {malformed_rows}/{total_non_empty} malformed rows "
            f"(expected >= {min_cols} columns with numeric ent_num)"
        )

    return {"row_count": valid_rows, "unique_ent_nums": len(ent_nums)}, ent_nums


def _validate_payload_with_keys(
    filename: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> tuple[dict[str, Any], set[str]]:
    """Validate that a downloaded sanctions file is non-empty and structurally valid."""
    if not data or not data.strip(b" \t\r\n\x1a"):
        raise FetchError(f"Downloaded file {filename} is empty")

    if filename.endswith(".csv"):
        return _validate_csv_payload(filename, data, content_type=content_type)

    if filename.endswith(".xml"):
        if _looks_like_html(data, content_type, marker=_HTML_DOCUMENT_RE):
            raise FetchError(f"Rejected HTML payload received for {filename}")
        try:
            root = ET.fromstring(data)
        except ET.ParseError as exc:
            raise FetchError(f"Invalid XML payload for {filename}: {exc}") from exc
        tag = root.tag.split("}")[-1] if "}" in root.tag else root.tag
        if tag != "CONSOLIDATED_LIST":
            raise FetchError(
                f"Unexpected XML root tag in {filename}: expected CONSOLIDATED_LIST, got {tag}"
            )
        individuals = root.find("INDIVIDUALS")
        entities = root.find("ENTITIES")
        ind_count = len(list(individuals)) if individuals is not None else 0
        ent_count = len(list(entities)) if entities is not None else 0
        if ind_count + ent_count == 0:
            raise FetchError(f"UN consolidated XML {filename} contains zero records")
        meta: dict[str, Any] = {
            "xml_individuals": ind_count,
            "xml_entities": ent_count,
        }
        if root.attrib.get("dateGenerated"):
            meta["date_generated"] = root.attrib["dateGenerated"]
        return meta, set()

    return {}, set()


def _validate_payload(
    filename: str,
    data: bytes,
    *,
    content_type: str | None = None,
) -> dict[str, Any]:
    """Validate payload and return extracted metadata dict."""
    meta, _ = _validate_payload_with_keys(filename, data, content_type=content_type)
    return meta


def _publication_day(entry: dict[str, Any]) -> str | None:
    """YYYY-MM-DD of a file's publication: its publish_date, else its Last-Modified header."""
    from email.utils import parsedate_to_datetime

    for raw in (entry.get("publish_date"), entry.get("last_modified")):
        if not raw:
            continue
        s = str(raw).strip()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}.*", s):
            return s[:10]
        try:
            return parsedate_to_datetime(s).date().isoformat()
        except (TypeError, ValueError):
            continue
    return None


def check_ofac_publication(manifest_files: dict[str, dict[str, Any]]) -> str:
    """Require sdn.csv, alt.csv and add.csv to carry the same, known publication day; return it."""
    days = {f: _publication_day(manifest_files.get(f, {})) for f in ("sdn.csv", "alt.csv", "add.csv")}
    if any(d is None for d in days.values()):
        raise FetchError(f"OFAC publication day unknown for some files: {days}")
    if len(set(days.values())) != 1:
        raise FetchError(f"OFAC files come from different publications: {days}")
    return next(iter(days.values()))


def _validate_ofac_link_keys(
    ent_nums_by_file: dict[str, set[str]],
    *,
    min_link_ratio: float = 1.0,
) -> None:
    """Verify alt.csv and add.csv reference valid ent_num keys present in sdn.csv."""
    sdn_ids = ent_nums_by_file.get("sdn.csv", set())
    if not sdn_ids:
        raise FetchError("OFAC link-key validation failed: sdn.csv has no ent_num keys")

    for aux_file in ("alt.csv", "add.csv"):
        aux_ids = ent_nums_by_file.get(aux_file, set())
        if not aux_ids:
            raise FetchError(f"OFAC link-key validation failed: {aux_file} has no ent_num keys")
        linked = len(aux_ids & sdn_ids)
        ratio = linked / len(aux_ids)
        if linked == 0 or ratio < min_link_ratio:
            raise FetchError(
                f"OFAC link-key validation failed for {aux_file}: "
                f"only {linked}/{len(aux_ids)} ({ratio:.1%}) IDs exist in sdn.csv"
            )


def _validate_raw_drift(
    new_files_meta: dict[str, dict[str, Any]],
    prev_manifest: dict[str, Any],
    max_drift_ratio: float,
) -> None:
    """Check count drift separately for sdn.csv, alt.csv, add.csv, and UN XML."""
    prev_files = prev_manifest.get("files", {})
    if not isinstance(prev_files, dict):
        return

    for fname in ("sdn.csv", "alt.csv", "add.csv"):
        prev_count = prev_files.get(fname, {}).get("row_count")
        new_count = new_files_meta.get(fname, {}).get("row_count")
        if prev_count and prev_count > 0 and new_count is not None:
            drift = abs(new_count - prev_count) / prev_count
            if drift > max_drift_ratio:
                raise FetchError(
                    f"Raw file count drift check failed for {fname}: "
                    f"previous={prev_count}, new={new_count} "
                    f"(drift={drift:.1%}, allowed=±{max_drift_ratio:.0%})"
                )

    prev_un = prev_files.get("consolidated.xml", {})
    new_un = new_files_meta.get("consolidated.xml", {})
    prev_un_total = (prev_un.get("xml_individuals") or 0) + (prev_un.get("xml_entities") or 0)
    new_un_total = (new_un.get("xml_individuals") or 0) + (new_un.get("xml_entities") or 0)
    if prev_un_total > 0 and new_un_total >= 0:
        drift = abs(new_un_total - prev_un_total) / prev_un_total
        if drift > max_drift_ratio:
            raise FetchError(
                f"Raw file count drift check failed for consolidated.xml: "
                f"previous={prev_un_total}, new={new_un_total} "
                f"(drift={drift:.1%}, allowed=±{max_drift_ratio:.0%})"
            )


def _download_with_retries(
    client: httpx.Client,
    urls: list[str],
    *,
    filename: str,
    max_retries: int,
    backoff_seconds: float,
    sleep_fn=time.sleep,
) -> tuple[bytes, str, str, str | None, dict[str, Any], set[str]]:
    """Download and validate a file, trying primary and fallback URLs with retries.

    Returns ``(payload_bytes, configured_url, final_url, last_modified, meta, ent_nums)``.
    """
    errors: list[str] = []
    for url in urls:
        for attempt in range(1, max_retries + 1):
            try:
                response = client.get(url)
                if response.status_code == 200:
                    try:
                        meta, ent_nums = _validate_payload_with_keys(
                            filename,
                            response.content,
                            content_type=response.headers.get("content-type"),
                        )
                    except FetchError as exc:
                        errors.append(f"Invalid HTTP 200 payload from {url}: {exc}")
                    else:
                        return (
                            response.content,
                            url,
                            str(response.url),
                            response.headers.get("last-modified"),
                            meta,
                            ent_nums,
                        )
                else:
                    err_msg = f"HTTP {response.status_code} for {url}"
                    errors.append(err_msg)
                    if response.status_code not in _RETRYABLE_STATUS_CODES:
                        break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                errors.append(f"{type(exc).__name__} for {url}: {exc}")

            if attempt < max_retries and backoff_seconds > 0:
                sleep_fn(backoff_seconds * (2 ** (attempt - 1)))

    raise FetchError(
        f"Failed to download valid {filename} after trying {len(urls)} URL(s): "
        + "; ".join(errors[-4:])
    )


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=dest.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def resolve_raw_bundle(
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    *,
    verify_sha256: bool = True,
) -> dict[str, Path]:
    """The verified file paths of :func:`resolve_raw_release`."""
    return resolve_raw_release(raw_dir, verify_sha256=verify_sha256)[0]


def resolve_raw_release(
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    *,
    verify_sha256: bool = True,
) -> tuple[dict[str, Path], dict[str, Any]]:
    """Resolve the active raw file bundle in ``raw_dir`` and verify SHA-256 checksums.

    Returns the file paths together with the manifest they were verified against (``{}`` without one),
    so a caller never pairs the files of one release with the versions of a later one.

    Supports both versioned releases published via ``manifest.json``'s
    ``release_dir`` pointer and flat directories (such as test fixtures or
    legacy snapshots). Whenever ``manifest.json`` is present and
    ``verify_sha256=True``, every required file's SHA-256 must match the
    manifest or ``FetchError`` is raised.
    """
    root = Path(raw_dir)
    manifest_path = root / "manifest.json"
    manifest: dict[str, Any] | None = None
    bundle_dir = root

    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise FetchError(f"Failed to read raw manifest {manifest_path}: {exc}") from exc
        rel_dir = manifest.get("release_dir")
        if rel_dir:
            bundle_dir = (root / rel_dir).resolve()
            root_resolved = root.resolve()
            if not bundle_dir.is_relative_to(root_resolved):
                raise FetchError(f"Raw manifest release_dir escapes raw_dir: {rel_dir!r}")

    resolved: dict[str, Path] = {}
    manifest_files = manifest.get("files", {}) if isinstance(manifest, dict) else {}

    for fname in REQUIRED_RAW_FILES:
        fpath = bundle_dir / fname
        if not fpath.exists():
            raise FetchError(f"Required raw sanctions file missing: {fpath}")
        if verify_sha256 and manifest is not None:
            meta = manifest_files.get(fname)
            expected_sha = meta.get("sha256") if isinstance(meta, dict) else None
            if not expected_sha:
                raise FetchError(f"Raw manifest missing sha256 entry for {fname}")
            actual_sha = _sha256_file(fpath)
            if actual_sha != expected_sha:
                raise FetchError(
                    f"SHA-256 mismatch for raw file {fname}: "
                    f"expected {expected_sha}, got {actual_sha}"
                )
        resolved[fname] = fpath

    return resolved, manifest or {}


def _prune_old_releases(releases_dir: Path, keep_names: set[str]) -> None:
    if not releases_dir.exists():
        return
    try:
        entries = sorted(
            (p for p in releases_dir.iterdir() if p.is_dir()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for p in entries[2:]:
            if p.name not in keep_names:
                shutil.rmtree(p, ignore_errors=True)
    except OSError:
        pass


def fetch_all(
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    *,
    config: SanctionsConfig | None = None,
    config_path: str | Path | None = None,
    client: httpx.Client | None = None,
    sleep_fn=time.sleep,
    validate_drift: bool = True,
    max_count_drift: float | None = None,
) -> dict[str, Any]:
    """Fetch OFAC SDN and UN consolidated raw files into a versioned bundle.

    All four files are downloaded, validated (encoding, structure, link keys,
    and per-file drift against any existing raw manifest), written to
    ``raw_dir/releases/<release_id>/``, and published by a single atomic swap
    of ``raw_dir/manifest.json``. On any failure, the previous active bundle
    remains untouched and ``FetchError`` is raised.
    """
    cfg = config or load_config(config_path)
    out_dir = Path(raw_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    releases_dir = out_dir / "releases"
    releases_dir.mkdir(parents=True, exist_ok=True)

    ofac_cfg = cfg.sources["ofac_sdn"]
    ofac_fallbacks = ofac_cfg.get("fallback_urls", {})
    un_cfg = cfg.sources["un_consolidated"]

    targets: list[tuple[str, str, list[str]]] = [
        (
            "OFAC_SDN",
            "sdn.csv",
            [u for u in [ofac_cfg["sdn_csv"], ofac_fallbacks.get("sdn_csv")] if u],
        ),
        (
            "OFAC_SDN",
            "alt.csv",
            [u for u in [ofac_cfg["alt_csv"], ofac_fallbacks.get("alt_csv")] if u],
        ),
        (
            "OFAC_SDN",
            "add.csv",
            [u for u in [ofac_cfg["add_csv"], ofac_fallbacks.get("add_csv")] if u],
        ),
        (
            "UN",
            "consolidated.xml",
            [un_cfg["xml_url"]],
        ),
    ]

    fetched_at = _utc_now_iso()
    release_id = f"{fetched_at.replace(':', '').replace('-', '')}_{uuid.uuid4().hex[:8]}"
    release_dir = releases_dir / release_id
    release_dir.mkdir(parents=True, exist_ok=False)

    manifest_files: dict[str, dict[str, Any]] = {}
    ent_nums_by_file: dict[str, set[str]] = {}
    published = False

    owns_client = client is None
    http_client = client or httpx.Client(
        follow_redirects=True,
        timeout=cfg.fetch.timeout_seconds,
        headers={"User-Agent": USER_AGENT},
    )

    try:
        for list_name, filename, urls in targets:
            payload, source_url, final_url, last_modified, extra_meta, ent_nums = (
                _download_with_retries(
                    http_client,
                    urls,
                    filename=filename,
                    max_retries=cfg.fetch.max_retries,
                    backoff_seconds=cfg.fetch.backoff_seconds,
                    sleep_fn=sleep_fn,
                )
            )
            ent_nums_by_file[filename] = ent_nums

            dest_file = release_dir / filename
            with dest_file.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())

            publish_date = extra_meta.get("date_generated") or _extract_publish_date(
                final_url, last_modified
            )
            file_entry: dict[str, Any] = {
                "list": list_name,
                "filename": filename,
                "source_url": source_url,
                "sha256": _sha256_bytes(payload),
                "size_bytes": len(payload),
                "fetched_at": fetched_at,
            }
            if publish_date:
                file_entry["publish_date"] = publish_date
            if last_modified:
                file_entry["last_modified"] = last_modified
            file_entry.update(extra_meta)
            manifest_files[filename] = file_entry

        # Cross-file OFAC link-key integrity check before publishing.
        _validate_ofac_link_keys(ent_nums_by_file)
        # The three OFAC files must come from one publication.
        check_ofac_publication(manifest_files)

        # Separate drift checks (primary, aliases, addresses, UN) against previous raw snapshot.
        prev_manifest_path = out_dir / "manifest.json"
        if validate_drift and prev_manifest_path.exists():
            prev_manifest = json.loads(prev_manifest_path.read_text(encoding="utf-8"))
            drift_limit = (
                max_count_drift if max_count_drift is not None else cfg.max_count_drift_ratio
            )
            _validate_raw_drift(manifest_files, prev_manifest, drift_limit)

        manifest = {
            "fetched_at": fetched_at,
            "release_id": release_id,
            "release_dir": f"releases/{release_id}",
            "files": manifest_files,
        }
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

        # Write release-local manifest first, then atomically switch top-level pointer.
        _atomic_write_bytes(release_dir / "manifest.json", manifest_bytes)
        _atomic_write_bytes(out_dir / "manifest.json", manifest_bytes)
        published = True

        _prune_old_releases(releases_dir, {release_id})
        return manifest
    finally:
        if owns_client:
            http_client.close()
        if not published:
            shutil.rmtree(release_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch official OFAC SDN and UN consolidated sanctions lists."
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=DEFAULT_RAW_DIR,
        help=f"Output directory for raw files (default: {DEFAULT_RAW_DIR})",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help=f"Path to sanctions.yml (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--no-drift-check",
        action="store_true",
        help="Disable drift check against the previous raw manifest.",
    )
    args = parser.parse_args(argv)

    try:
        manifest = fetch_all(
            raw_dir=args.raw_dir,
            config_path=args.config,
            validate_drift=not args.no_drift_check,
        )
    except FetchError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    for fname, info in manifest["files"].items():
        print(
            f"Fetched {fname}: {info['size_bytes']:,} bytes, "
            f"sha256={info['sha256'][:12]}..., publish_date={info.get('publish_date')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

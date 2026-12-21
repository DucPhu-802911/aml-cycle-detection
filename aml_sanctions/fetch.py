"""Download official OFAC SDN and UN Security Council consolidated lists.

Only official public sources allowing commercial use are fetched:
- OFAC SDN: ``sdn.csv``, ``alt.csv``, ``add.csv``
- UN Security Council consolidated list: ``consolidated.xml``

Safety guarantees:
- Timeouts and retries with exponential backoff.
- All files are staged and validated non-empty before replacing any existing
  raw files. If any download fails or returns empty/invalid content, the
  previous snapshot is preserved untouched and ``FetchError`` is raised.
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


class FetchError(RuntimeError):
    """Raised when downloading or validating a sanctions source fails."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _extract_publish_date(final_url: str, last_modified: str | None) -> str | None:
    match = _DATE_IN_PATH_RE.search(final_url)
    if match:
        return match.group(1)
    if last_modified:
        return last_modified
    return None


def _validate_payload(filename: str, data: bytes) -> dict[str, Any]:
    """Validate that a downloaded sanctions file is non-empty and structurally valid."""
    if not data or not data.strip():
        raise FetchError(f"Downloaded file {filename} is empty")

    meta: dict[str, Any] = {}
    if filename.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig", errors="replace")
            reader = csv.reader(io.StringIO(text))
            row_count = sum(1 for row in reader if any(cell.strip() for cell in row))
        except Exception as exc:
            raise FetchError(f"Failed to parse CSV payload for {filename}: {exc}") from exc
        if row_count == 0:
            raise FetchError(f"CSV file {filename} contains zero data rows")
        meta["row_count"] = row_count
    elif filename.endswith(".xml"):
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
        meta["xml_individuals"] = ind_count
        meta["xml_entities"] = ent_count
        if root.attrib.get("dateGenerated"):
            meta["date_generated"] = root.attrib["dateGenerated"]

    return meta


def _download_with_retries(
    client: httpx.Client,
    urls: list[str],
    *,
    filename: str,
    max_retries: int,
    backoff_seconds: float,
    sleep_fn=time.sleep,
) -> tuple[bytes, str, str, str | None]:
    """Download a file trying primary and fallback URLs with retries.

    Returns ``(payload_bytes, configured_url, final_url, last_modified)``.
    """
    errors: list[str] = []
    for url in urls:
        for attempt in range(1, max_retries + 1):
            try:
                response = client.get(url)
                if response.status_code == 200:
                    return (
                        response.content,
                        url,
                        str(response.url),
                        response.headers.get("last-modified"),
                    )
                err_msg = f"HTTP {response.status_code} for {url}"
                errors.append(err_msg)
                if response.status_code not in _RETRYABLE_STATUS_CODES:
                    break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                errors.append(f"{type(exc).__name__} for {url}: {exc}")

            if attempt < max_retries and backoff_seconds > 0:
                sleep_fn(backoff_seconds * (2 ** (attempt - 1)))

    raise FetchError(
        f"Failed to download {filename} after trying {len(urls)} URL(s): "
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


def fetch_all(
    raw_dir: str | Path = DEFAULT_RAW_DIR,
    *,
    config: SanctionsConfig | None = None,
    config_path: str | Path | None = None,
    client: httpx.Client | None = None,
    sleep_fn=time.sleep,
) -> dict[str, Any]:
    """Fetch OFAC SDN and UN consolidated raw files into ``raw_dir``.

    On any failure (network error, HTTP error, empty or malformed payload),
    no existing files in ``raw_dir`` are modified and ``FetchError`` is raised.
    """
    cfg = config or load_config(config_path)
    out_dir = Path(raw_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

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

    staged_dir = Path(tempfile.mkdtemp(prefix=".fetch_staging_", dir=out_dir))
    staged_files: dict[str, Path] = {}
    manifest_files: dict[str, dict[str, Any]] = {}
    fetched_at = _utc_now_iso()

    owns_client = client is None
    http_client = client or httpx.Client(
        follow_redirects=True,
        timeout=cfg.fetch.timeout_seconds,
        headers={"User-Agent": USER_AGENT},
    )

    try:
        for list_name, filename, urls in targets:
            payload, source_url, final_url, last_modified = _download_with_retries(
                http_client,
                urls,
                filename=filename,
                max_retries=cfg.fetch.max_retries,
                backoff_seconds=cfg.fetch.backoff_seconds,
                sleep_fn=sleep_fn,
            )
            extra_meta = _validate_payload(filename, payload)

            staged_path = staged_dir / filename
            staged_path.write_bytes(payload)
            staged_files[filename] = staged_path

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

        # Commit all staged files only after every source succeeded and validated.
        for filename, staged_path in staged_files.items():
            os.replace(staged_path, out_dir / filename)

        manifest = {
            "fetched_at": fetched_at,
            "files": manifest_files,
        }
        _atomic_write_bytes(
            out_dir / "manifest.json",
            (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"),
        )
        return manifest
    finally:
        if owns_client:
            http_client.close()
        shutil.rmtree(staged_dir, ignore_errors=True)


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
    args = parser.parse_args(argv)

    try:
        manifest = fetch_all(raw_dir=args.raw_dir, config_path=args.config)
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

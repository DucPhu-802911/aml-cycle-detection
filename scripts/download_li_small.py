"""Download and safely extract IBM AML LI-Small (CDLA-Sharing-1.0) outside git.

Usage:
    python scripts/download_li_small.py --out-dir C:/Users/AD/Downloads/aml-data
"""
from __future__ import annotations

import argparse
from pathlib import Path, PurePosixPath
import stat
import sys
import urllib.request
import zipfile

HF_URL = "https://huggingface.co/datasets/LordNR/AMLGraphX-IBM-AML/resolve/main/IBM-AML-LI-Small.zip"
ZIP_NAME = "IBM-AML-LI-Small.zip"


def validate_zip_members(zf: zipfile.ZipFile, dest_dir: Path) -> list[zipfile.ZipInfo]:
    """Validate every zip entry against path traversal, absolute paths, and symlinks."""
    dest_root = dest_dir.resolve()
    safe_infos: list[zipfile.ZipInfo] = []
    for info in zf.infolist():
        raw_name = info.filename
        if not raw_name:
            raise ValueError("Empty zip member name")
        # Normalize separators and inspect components
        posix_name = raw_name.replace("\\", "/")
        if posix_name.startswith("/") or ":" in posix_name.split("/")[0]:
            raise ValueError(f"Unsafe absolute or drive-qualified zip entry: {raw_name!r}")
        parts = PurePosixPath(posix_name).parts
        if any(part in ("..", "") for part in parts):
            raise ValueError(f"Unsafe path traversal in zip entry: {raw_name!r}")
        # Reject Unix symlinks encoded in external_attr
        unix_mode = info.external_attr >> 16
        if stat.S_ISLNK(unix_mode):
            raise ValueError(f"Refusing symlink entry in zip: {raw_name!r}")
        target = (dest_root / Path(*parts)).resolve()
        try:
            target.relative_to(dest_root)
        except ValueError as exc:
            raise ValueError(f"Zip entry escapes destination directory: {raw_name!r}") from exc
        safe_infos.append(info)
    return safe_infos


def safe_extract_zip(zip_path: Path, dest_dir: Path) -> list[Path]:
    """Verify all entries first, then extract safely to dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = validate_zip_members(zf, dest_dir)
        dest_root = dest_dir.resolve()
        for info in infos:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            target = (dest_root / Path(*parts)).resolve()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, target.open("wb") as dst:
                while chunk := src.read(1024 * 1024):
                    dst.write(chunk)
            extracted.append(target)
    return extracted


def download_file(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "aml-cycle-detection/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        written = 0
        while chunk := resp.read(1024 * 1024):
            out.write(chunk)
            written += len(chunk)
            if total and written % (25 * 1024 * 1024) < len(chunk):
                print(f"  downloaded {written / 1e6:.1f} / {total / 1e6:.1f} MB", flush=True)
    tmp.replace(dest)
    print(f"Saved {dest} ({dest.stat().st_size:,} bytes)", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and safely extract IBM AML LI-Small")
    parser.add_argument("--out-dir", default="C:/Users/AD/Downloads/aml-data")
    parser.add_argument("--url", default=HF_URL)
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / ZIP_NAME

    existing_trans = list(out_dir.rglob("LI-Small_Trans.csv"))
    if existing_trans:
        print(f"Already extracted: {existing_trans[0]} ({existing_trans[0].stat().st_size:,} bytes)")
        return 0

    if not zip_path.exists():
        print(f"Downloading {args.url} -> {zip_path}", flush=True)
        download_file(args.url, zip_path)
    else:
        print(f"Using existing zip: {zip_path} ({zip_path.stat().st_size:,} bytes)", flush=True)

    print("Validating zip entries (path traversal check)...", flush=True)
    extracted = safe_extract_zip(zip_path, out_dir)
    print(f"Safely extracted {len(extracted)} files:")
    for p in extracted:
        print(f"  {p} ({p.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Reproducible sanctions screening throughput benchmark (one ingest-sized batch).

Screens 5,000 distinct synthetic counterparty names (fixed seed) against the committed OFAC SDN + UN
snapshot, the way ``api/aml_service/screening.py`` screens a 5,000-row ingest batch with 5,000 distinct
names, and writes ``data/sanctions/bench_screening.json``.

The names are generated from a fixed seed: Vietnamese individuals and companies, Western individuals and
companies, and a small share of typo/word-order variants of listed primary names (some are only
upper-cased, so already upper-case listed names can appear unchanged; picked by sorted
``(list, entry_id)``), so a run screens the same names and finds the same hits on any machine for a given
snapshot. Timings are wall-clock on one machine; the JSON records which fields are machine-independent.

Usage::

    python scripts/bench_screening.py                  # current screener, writes the JSON
    python scripts/bench_screening.py --reference      # also times the frozen pre-optimisation copy
                                                       # (tests/sanctions_reference) on the same names
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import random
import statistics
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from aml_sanctions.config import DEFAULT_PARQUET_PATH  # noqa: E402
from aml_sanctions.match import SanctionsScreener, load_entries_parquet, snapshot_manifest  # noqa: E402

DEFAULT_OUT = REPO_ROOT / "data" / "sanctions" / "bench_screening.json"
SEED = 20261222
N_NAMES = 5000
LISTED_SHARE = 0.04

_VN_FAMILY = ("Nguyen", "Tran", "Le", "Pham", "Hoang", "Huynh", "Phan", "Vu", "Vo", "Dang", "Bui", "Do",
              "Ho", "Ngo", "Duong", "Ly", "Trịnh", "Đinh", "Lâm", "Mai")
_VN_MIDDLE = ("Van", "Thi", "Huu", "Duc", "Minh", "Ngoc", "Thanh", "Quoc", "Gia", "Xuân", "Hồng", "Kim")
_VN_GIVEN = ("An", "Binh", "Cuong", "Dung", "Giang", "Hai", "Hanh", "Hieu", "Hoa", "Hung", "Khanh", "Lan",
             "Linh", "Long", "Mai", "Nam", "Nga", "Phong", "Phuong", "Quan", "Son", "Tam", "Thao", "Thu",
             "Trang", "Tuan", "Vy", "Yen", "Đức", "Hương", "Thủy", "Dũng")
_VN_BIZ = ("Banh Mi", "Ca Phe", "Thuc Pham", "Xay Dung", "Van Tai", "Thuong Mai", "Dich Vu", "Cong Nghe",
           "Du Lich", "Nong San", "Thuy San", "Det May", "Go", "Thep", "Dien Tu", "Bat Dong San")
_VN_FORM = ("Cong ty TNHH", "Cong ty Co Phan", "Cong ty TNHH MTV", "Doanh nghiep tu nhan", "Ho kinh doanh")
_W_GIVEN = ("James", "Maria", "John", "Anna", "Peter", "Elena", "David", "Sofia", "Michael", "Laura",
            "Thomas", "Olga", "Ahmed", "Fatima", "Wei", "Yuki", "Carlos", "Ines", "Ivan", "Hana")
_W_FAMILY = ("Smith", "Garcia", "Muller", "Rossi", "Kowalski", "Petrov", "Tanaka", "Kim", "Silva", "Dubois",
             "Jensen", "Novak", "Haddad", "Chen", "Lopez", "Schmidt", "Ivanova", "Moreau", "Costa", "Weber")
_W_BIZ_WORD = ("Global", "Pacific", "Northern", "Blue", "Star", "Delta", "Prime", "Union", "Atlas", "Green",
               "Harbor", "Summit", "Orient", "Eagle", "Crown", "Silver")
_W_BIZ_KIND = ("Trading", "Logistics", "Shipping", "Holdings", "Foods", "Textiles", "Energy", "Minerals",
               "Electronics", "Imports", "Capital", "Marine")
_W_FORM = ("Ltd", "LLC", "Inc", "GmbH", "S.A.", "Co., Ltd", "PLC", "Pte Ltd", "JSC")


def _mutate(rng: random.Random, name: str) -> str:
    """A typo or word-order variant of a listed name (deterministic for a given rng state)."""
    words = name.split()
    kind = rng.randrange(4)
    if kind == 0 and len(words) > 1:
        rng.shuffle(words)
        return " ".join(words)
    letters = [i for i, ch in enumerate(name) if ch.isalpha()]
    if not letters:
        return name
    i = rng.choice(letters)
    if kind == 1:
        return name[:i] + name[i + 1:]  # deletion
    if kind == 2:
        return name[:i] + rng.choice("aeiou") + name[i + 1:]  # substitution
    return name.upper()


def synthetic_names(entries: list[dict[str, Any]], n: int = N_NAMES, seed: int = SEED) -> list[str]:
    rng = random.Random(seed)
    listed = sorted((str(e["list"]), str(e["entry_id"]), str(e["primary_name"])) for e in entries)
    n_listed = int(n * LISTED_SHARE)
    out: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        if name not in seen:
            seen.add(name)
            out.append(name)

    while len(out) < n_listed:
        add(_mutate(rng, rng.choice(listed)[2]))
    while len(out) < n:
        kind = rng.randrange(5)
        if kind == 0:
            add(f"{rng.choice(_VN_FAMILY)} {rng.choice(_VN_MIDDLE)} {rng.choice(_VN_GIVEN)}")
        elif kind == 1:
            add(f"{rng.choice(_VN_FAMILY)} {rng.choice(_VN_MIDDLE)} {rng.choice(_VN_MIDDLE)} {rng.choice(_VN_GIVEN)}")
        elif kind == 2:
            add(f"{rng.choice(_VN_FORM)} {rng.choice(_VN_BIZ)} {rng.choice(_VN_GIVEN)} {rng.choice(_VN_FAMILY)}")
        elif kind == 3:
            add(f"{rng.choice(_W_GIVEN)} {rng.choice(_W_FAMILY)}")
        else:
            add(f"{rng.choice(_W_BIZ_WORD)} {rng.choice(_W_BIZ_KIND)} {rng.choice(_W_FORM)}")
    rng.shuffle(out)
    return out


def _time_per_name(screener: Any, names: list[str]) -> tuple[float, list[float], int]:
    per: list[float] = []
    hits = 0
    t0 = time.perf_counter()
    for name in names:
        t = time.perf_counter()
        hits += len(screener.screen(name))
        per.append(time.perf_counter() - t)
    return time.perf_counter() - t0, per, hits


def _summary(total: float, per: list[float], hits: int, n: int) -> dict[str, Any]:
    ms = sorted(x * 1000.0 for x in per)
    out: dict[str, Any] = {"total_seconds": round(total, 3), "hits": hits, "names_per_second": round(n / total, 1)}
    if ms:
        out.update(per_name_ms_mean=round(statistics.fmean(ms), 3),
                   per_name_ms_p50=round(ms[len(ms) // 2], 3),
                   per_name_ms_p95=round(ms[min(len(ms) - 1, int(0.95 * len(ms)))], 3),
                   per_name_ms_max=round(ms[-1], 3))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--parquet", type=Path, default=DEFAULT_PARQUET_PATH)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--reference", action="store_true",
                    help="also time the frozen pre-optimisation screener from tests/sanctions_reference")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)

    entries = load_entries_parquet(args.parquet)
    manifest = snapshot_manifest(Path(args.parquet)) or {}
    names = synthetic_names(entries)
    names_sha = hashlib.sha256("\n".join(names).encode("utf-8")).hexdigest()

    t = time.perf_counter()
    screener = SanctionsScreener(entries)
    build_s = time.perf_counter() - t
    screener.screen(names[0])  # warm-up (imports, first-call allocations)

    total, per, hits = _time_per_name(screener, names)
    current = _summary(total, per, hits, len(names))
    t = time.perf_counter()
    batch = screener.screen_many(names)
    many_s = time.perf_counter() - t
    many_hits = sum(len(h) for h in batch)
    current["screen_many_total_seconds"] = round(many_s, 3)
    current["screen_many_hits"] = many_hits

    report: dict[str, Any] = {
        "benchmark": "sanctions screening, one ingest batch of distinct counterparty names",
        "machine_independent": {
            "names": len(names),
            "distinct_names": len(set(names)),
            "seed": SEED,
            "listed_variant_share": LISTED_SHARE,
            "names_sha256": names_sha,
            "snapshot_id": manifest.get("snapshot_id"),
            "snapshot_entries": len(entries),
            "indexed_names": screener.indexed_name_count,
            "hits": hits,
            "screen_many_hits_equal": many_hits == hits,
            "config": {
                "threshold": screener.config.matching.threshold,
                "max_hits": screener.config.matching.max_hits,
                "max_candidates": screener.config.matching.blocking.max_candidates,
            },
        },
        "machine": {
            "note": "single machine, wall-clock; numbers move with CPU and load",
            "python_version": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.platform(),
            "processor": platform.processor() or platform.machine(),
        },
        "index_build_seconds": round(build_s, 3),
        "current": current,
    }

    if args.reference:
        from tests.sanctions_reference.match_v1 import SanctionsScreener as ReferenceScreener

        ref = ReferenceScreener(entries)
        ref.screen(names[0])
        r_total, r_per, r_hits = _time_per_name(ref, names)
        report["reference_before_optimisation"] = _summary(r_total, r_per, r_hits, len(names))
        report["machine_independent"]["reference_hits"] = r_hits
        report["speedup_per_name_loop"] = round(r_total / total, 2)
        report["speedup_screen_many"] = round(r_total / many_s, 2)

    text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    print(text)
    if not args.no_write:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Fast fuzzy sanctions screening against OFAC SDN and UN consolidated lists.

Exposes:
- ``Hit``: structured match result with list, entry_id, matched name/alias,
  full-precision score in ``[0.0, 1.0]``, alias quality, and analyst-readable
  reasons.
- ``SanctionsScreener``: in-memory blocked index + RapidFuzz scorer supporting
  entity-type-aware normalisation, Unicode original-script & Latin keys,
  DOB ranges, per-alias DOBs, and token-aligned fuzzy scoring.
- ``screen(name, *, entity_type=None, dob=None, threshold=None) -> list[Hit]``:
  module-level convenience wrapper backed by the default committed snapshot
  (``data/sanctions/entries.parquet``) and ``config/sanctions.yml``.
"""

from __future__ import annotations

import heapq
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from rapidfuzz import fuzz, process
from rapidfuzz.distance import JaroWinkler

from aml_sanctions.config import (
    DEFAULT_PARQUET_PATH,
    VALID_ENTITY_TYPES,
    MatchingConfig,
    SanctionsConfig,
    default_config_path,
    load_config,
)
from aml_sanctions.normalize import (
    has_non_latin,
    normalize_date_text,
    strip_diacritics,
    tokenize,
    tokenize_entity_types,
    tokenize_latin,
)

_YEAR_EXTRACT_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")
_LOW_QUALITY_SINGLE_TOKEN_PENALTY = 0.08
_LOW_QUALITY_MULTI_TOKEN_PENALTY = 0.015
_QUERY_ENTITY_TYPES = ("individual", "entity", "vessel", "aircraft")


@dataclass(frozen=True)
class Hit:
    """Single sanctions match returned to callers and analysts."""

    list: str
    entry_id: str
    entity_type: str
    primary_name: str
    matched_name: str
    is_alias: bool
    score: float
    reasons: tuple[str, ...]
    dob: str | None = None
    nationality: str | None = None
    programs: tuple[str, ...] = ()
    alias_quality: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "list": self.list,
            "entry_id": self.entry_id,
            "entity_type": self.entity_type,
            "primary_name": self.primary_name,
            "matched_name": self.matched_name,
            "is_alias": self.is_alias,
            "alias_quality": self.alias_quality,
            "score": self.score,
            "reasons": list(self.reasons),
            "dob": self.dob,
            "nationality": self.nationality,
            "programs": list(self.programs),
        }


@dataclass(frozen=True)
class _EntryRecord:
    list: str
    entry_id: str
    entity_type: str
    primary_name: str
    dob: str | None
    dob_dates: tuple[str, ...]
    dob_year_ranges: tuple[tuple[int, int], ...]
    nationality: str | None
    programs: tuple[str, ...]


@dataclass(frozen=True)
class _IndexedName:
    entry_idx: int
    raw_name: str
    is_alias: bool
    tokens: tuple[str, ...]
    norm_name: str
    sorted_name: str
    has_diacritics: bool
    alias_dob: str | None = None
    alias_dob_dates: tuple[str, ...] = ()
    alias_dob_year_ranges: tuple[tuple[int, int], ...] = ()
    alias_quality: str = ""


def _parse_dob_parts(
    dob_text: str | None,
) -> tuple[tuple[str, ...], tuple[tuple[int, int], ...]]:
    """Parse DOB string into exact ``YYYY-MM-DD`` dates and ``(start_year, end_year)`` ranges.

    Explicit ranges (``start..end`` or ``YYYY-YYYY``) populate ``year_ranges``
    without fabricating exact single dates from their endpoints.
    """
    if not dob_text:
        return (), ()
    exact_dates: list[str] = []
    year_ranges: list[tuple[int, int]] = []
    seen_dates: set[str] = set()
    seen_ranges: set[tuple[int, int]] = set()

    for raw_part in str(dob_text).split(";"):
        part = raw_part.strip()
        if not part:
            continue
        norm = normalize_date_text(part)
        if not norm:
            for m in _YEAR_EXTRACT_RE.finditer(part):
                yr = int(m.group(1))
                rng = (yr, yr)
                if rng not in seen_ranges:
                    seen_ranges.add(rng)
                    year_ranges.append(rng)
            continue

        if ".." in norm:
            start_s, end_s = norm.split("..", 1)
            m1 = _YEAR_EXTRACT_RE.search(start_s)
            m2 = _YEAR_EXTRACT_RE.search(end_s)
            if m1 and m2:
                y1, y2 = int(m1.group(1)), int(m2.group(1))
                rng = (min(y1, y2), max(y1, y2))
                if rng not in seen_ranges:
                    seen_ranges.add(rng)
                    year_ranges.append(rng)
        else:
            if len(norm) == 10 and norm not in seen_dates:
                seen_dates.add(norm)
                exact_dates.append(norm)
            m = _YEAR_EXTRACT_RE.search(norm)
            if m:
                yr = int(m.group(1))
                rng = (yr, yr)
                if rng not in seen_ranges:
                    seen_ranges.add(rng)
                    year_ranges.append(rng)

    return tuple(exact_dates), tuple(year_ranges)


def _extract_trigrams(tokens: list[str] | tuple[str, ...]) -> set[str]:
    """Extract blocking character grams including boundary & skip-bigrams for short tokens."""
    grams: set[str] = set()
    for tok in tokens:
        n = len(tok)
        if n < 2:
            continue
        if n == 2:
            grams.add(f"^{tok}")
            grams.add(f"{tok}$")
            continue
        grams.add(f"^{tok[:2]}")
        grams.add(f"{tok[-2:]}$")
        if n <= 4:
            # First+last char skip-bigram catches 1-char interior edits in 3-4 char tokens
            # (e.g. suri/sori -> s_i, zale/zole -> z_e, yug/yog -> y_g, alpa/alxa -> a_a).
            grams.add(f"{tok[0]}_{tok[-1]}")
        for i in range(n - 2):
            grams.add(tok[i : i + 3])
    return grams


def _align_token_strings(
    q_tokens: list[str] | tuple[str, ...],
    c_tokens: list[str] | tuple[str, ...],
) -> tuple[str, str, bool]:
    """Align query and candidate tokens so 1-char initial-letter differences don't flip order.

    Returns ``(aligned_q_str, aligned_c_str, order_swapped)``.
    """
    q_len = len(q_tokens)
    c_len = len(c_tokens)
    if q_len <= 1 or c_len <= 1:
        return " ".join(q_tokens), " ".join(c_tokens), False

    used_c: set[int] = set()
    matched_pairs: list[tuple[int, int]] = []
    unmatched_q: list[int] = []

    # Step 1: exact token matches first
    c_positions: dict[str, list[int]] = defaultdict(list)
    for ci, ctok in enumerate(c_tokens):
        c_positions[ctok].append(ci)

    for qi, qtok in enumerate(q_tokens):
        pos_list = c_positions.get(qtok)
        if pos_list:
            ci = pos_list.pop(0)
            used_c.add(ci)
            matched_pairs.append((qi, ci))
        else:
            unmatched_q.append(qi)

    unmatched_c = [ci for ci in range(c_len) if ci not in used_c]

    # Step 2: pair remaining unmatched tokens by best edit similarity
    if len(unmatched_q) == 1 and len(unmatched_c) == 1:
        matched_pairs.append((unmatched_q[0], unmatched_c[0]))
        unmatched_q = []
        unmatched_c = []
    elif unmatched_q and unmatched_c and len(unmatched_q) <= 6 and len(unmatched_c) <= 6:
        scored: list[tuple[float, int, int]] = []
        for qi in unmatched_q:
            qtok = q_tokens[qi]
            for ci in unmatched_c:
                scored.append((fuzz.ratio(qtok, c_tokens[ci]), qi, ci))
        scored.sort(key=lambda item: item[0], reverse=True)
        paired_q: set[int] = set()
        paired_c: set[int] = set()
        for _, qi, ci in scored:
            if qi in paired_q or ci in paired_c:
                continue
            paired_q.add(qi)
            paired_c.add(ci)
            matched_pairs.append((qi, ci))
        unmatched_q = [qi for qi in unmatched_q if qi not in paired_q]
        unmatched_c = [ci for ci in unmatched_c if ci not in paired_c]

    matched_pairs.sort(key=lambda pair: pair[0])
    # Detect whether matched candidate tokens appear in a different relative order than query tokens
    c_order = [ci for _, ci in matched_pairs]
    order_swapped = any(c_order[i] > c_order[i + 1] for i in range(len(c_order) - 1))

    q_aligned = [q_tokens[qi] for qi, _ in matched_pairs]
    c_aligned = [c_tokens[ci] for _, ci in matched_pairs]
    if unmatched_q:
        q_aligned.extend(sorted(q_tokens[qi] for qi in unmatched_q))
    if unmatched_c:
        c_aligned.extend(sorted(c_tokens[ci] for ci in unmatched_c))

    return " ".join(q_aligned), " ".join(c_aligned), order_swapped


class SnapshotIntegrityError(RuntimeError):
    """The Parquet snapshot and its manifest are not the same published version."""


def snapshot_manifest(path: Path) -> dict[str, Any] | None:
    """The manifest embedded in the Parquet file itself (None for snapshots built before it existed)."""
    import json

    try:
        import pyarrow.parquet as pq
    except ImportError:
        import duckdb

        con = duckdb.connect(":memory:")
        try:
            rows = con.execute("select key, value from parquet_kv_metadata(?)", [str(path)]).fetchall()
        finally:
            con.close()
        meta = {bytes(k).decode() if isinstance(k, (bytes, bytearray)) else str(k):
                bytes(v).decode() if isinstance(v, (bytes, bytearray)) else str(v) for k, v in rows}
        raw = meta.get("aml_sanctions_manifest")
        return json.loads(raw) if raw else None
    meta = pq.ParquetFile(path).schema_arrow.metadata or {}
    raw = meta.get(b"aml_sanctions_manifest")
    return json.loads(raw.decode()) if raw else None


def verify_snapshot(path: Path) -> None:
    """Fail closed when a snapshot is inconsistent.

    The Parquet file is replaced atomically and carries its own manifest (snapshot id, versions, counts),
    so it is consistent by itself: readers use the embedded manifest and a lagging manifest.json (an
    interrupted refresh) never breaks screening. A snapshot without an embedded manifest falls back to
    the manifest.json SHA-256 check.
    """
    import hashlib
    import json
    import logging

    embedded = snapshot_manifest(path)
    manifest_path = path.with_name("manifest.json")
    if embedded is not None:
        if manifest_path.exists():
            on_disk = json.loads(manifest_path.read_text(encoding="utf-8"))
            if on_disk.get("snapshot_id") != embedded.get("snapshot_id"):
                logging.getLogger(__name__).warning(
                    "manifest.json (%s) lags the Parquet snapshot (%s); using the embedded manifest",
                    on_disk.get("snapshot_id"), embedded.get("snapshot_id"))
        return
    if not manifest_path.exists():
        return
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = manifest.get("parquet_sha256")
    actual = hashlib.sha256(path.read_bytes()).hexdigest()
    if expected and expected != actual:
        raise SnapshotIntegrityError(
            f"{path.name} (sha256 {actual[:12]}) does not match manifest.json ({str(expected)[:12]}); "
            "the snapshot is mid-update or damaged"
        )


def load_entries_parquet(parquet_path: str | Path = DEFAULT_PARQUET_PATH) -> list[dict[str, Any]]:
    """Load normalised sanctions entries from Parquet without pandas/Spark."""
    path = Path(parquet_path)
    if not path.exists():
        raise FileNotFoundError(f"Sanctions snapshot not found: {path}")
    verify_snapshot(path)
    embedded = snapshot_manifest(path)

    desired_cols = [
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
    ]

    try:
        import pyarrow.parquet as pq

        pf = pq.ParquetFile(path)
        available = set(pf.schema_arrow.names)
        cols_to_read = [c for c in desired_cols if c in available]
        table = pq.read_table(path, columns=cols_to_read)
        rows = table.to_pylist()
        if embedded and embedded.get("total_entries") not in (None, len(rows)):
            raise SnapshotIntegrityError(f"{path.name} has {len(rows)} rows, its manifest says {embedded['total_entries']}")
        return rows
    except ImportError:
        import duckdb

        con = duckdb.connect(":memory:")
        try:
            escaped = str(path).replace("'", "''")
            schema_rows = con.execute(
                f"DESCRIBE SELECT * FROM '{escaped}'"
            ).fetchall()
            available = {row[0] for row in schema_rows}
            cols_to_read = [c for c in desired_cols if c in available]
            col_sql = ", ".join(cols_to_read)
            cur = con.execute(f"SELECT {col_sql} FROM '{escaped}'")
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            con.close()


class SanctionsScreener:
    """In-memory blocked fuzzy matcher over OFAC SDN and UN sanctions lists."""

    def __init__(
        self,
        entries: Iterable[dict[str, Any]],
        *,
        config: SanctionsConfig | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self._config = config or load_config(config_path)
        self._mcfg: MatchingConfig = self._config.matching

        self._entries: list[_EntryRecord] = []
        self._names: list[_IndexedName] = []
        self._name_entity_types: list[str] = []
        # Build-time only: becomes self._denom_arr, so it is a local and not kept for the screener's life.
        cand_norm_denom: list[float] = []

        self._exact_sorted_index: dict[str, list[int]] = defaultdict(list)
        raw_token_index: dict[str, list[int]] = defaultdict(list)
        raw_trigram_index: dict[str, list[int]] = defaultdict(list)

        for raw in entries:
            entry_idx = len(self._entries)
            dob_str = raw.get("dob")
            dob_dates, dob_year_ranges = _parse_dob_parts(dob_str)
            programs_raw = raw.get("programs") or ()
            rec = _EntryRecord(
                list=str(raw["list"]),
                entry_id=str(raw["entry_id"]),
                entity_type=str(raw["entity_type"]).lower(),
                primary_name=str(raw["primary_name"]),
                dob=str(dob_str) if dob_str else None,
                dob_dates=dob_dates,
                dob_year_ranges=dob_year_ranges,
                nationality=str(raw["nationality"]) if raw.get("nationality") else None,
                programs=tuple(str(p) for p in programs_raw if p),
            )
            self._entries.append(rec)

            # Collect (raw_name, is_alias, alias_dob, alias_quality)
            candidates_for_entry: list[tuple[str, bool, str | None, str]] = [
                (rec.primary_name, False, None, "")
            ]
            raw_aliases = list(raw.get("aliases") or ())
            raw_alias_dobs = list(raw.get("alias_dobs") or ())
            raw_alias_quals = list(raw.get("alias_qualities") or ())

            for i, alias in enumerate(raw_aliases):
                if not alias or not str(alias).strip():
                    continue
                adob = str(raw_alias_dobs[i]).strip() if i < len(raw_alias_dobs) and raw_alias_dobs[i] else None
                aqual = str(raw_alias_quals[i]).strip().lower() if i < len(raw_alias_quals) and raw_alias_quals[i] else ""
                candidates_for_entry.append((str(alias), True, adob, aqual))

            for raw_name, is_alias, adob, aqual in candidates_for_entry:
                tokens = tokenize(raw_name, strip_affixes=True, entity_type=rec.entity_type)
                if not tokens:
                    continue

                token_variants: list[list[str]] = [tokens]
                # For mixed-script names (e.g. Arabic + parenthetical Latin), also index
                # the separate Latin-only and non-Latin-only keys so queries in either script match.
                if has_non_latin(raw_name):
                    latin_toks = tokenize_latin(
                        raw_name, strip_affixes=True, entity_type=rec.entity_type
                    )
                    if latin_toks and latin_toks != tokens:
                        token_variants.append(latin_toks)
                        non_latin_toks = [
                            t for t in tokens if any(ord(ch) >= 128 for ch in t)
                        ]
                        if non_latin_toks and non_latin_toks != tokens:
                            token_variants.append(non_latin_toks)

                adob_dates, adob_ranges = _parse_dob_parts(adob) if adob else ((), ())
                has_diac = strip_diacritics(raw_name) != raw_name

                for toks in token_variants:
                    norm_name = " ".join(toks)
                    sorted_name = " ".join(sorted(toks))
                    grams = _extract_trigrams(toks)
                    name_idx = len(self._names)
                    self._names.append(
                        _IndexedName(
                            entry_idx=entry_idx,
                            raw_name=raw_name,
                            is_alias=is_alias,
                            tokens=tuple(toks),
                            norm_name=norm_name,
                            sorted_name=sorted_name,
                            has_diacritics=has_diac,
                            alias_dob=adob,
                            alias_dob_dates=adob_dates,
                            alias_dob_year_ranges=adob_ranges,
                            alias_quality=aqual,
                        )
                    )
                    self._name_entity_types.append(rec.entity_type)
                    cand_norm_denom.append(
                        math.sqrt(max(1.0, len(toks) + 0.35 * len(grams)))
                    )
                    self._exact_sorted_index[sorted_name].append(name_idx)

                    for tok in set(toks):
                        raw_token_index[tok].append(name_idx)
                    for tg in grams:
                        raw_trigram_index[tg].append(name_idx)

        max_tok_df = self._mcfg.blocking.max_token_df
        max_tg_df = self._mcfg.blocking.max_trigram_df

        # Blocking index: weight and postings (name indices, ascending, as intp arrays) per token / gram,
        # plus the entity type of every indexed name as a small code and the normalisation denominators.
        self._token_postings: dict[str, tuple[float, np.ndarray]] = {
            tok: (3.0 / math.log2(2.0 + len(postings)), np.asarray(postings, dtype=np.intp))
            for tok, postings in raw_token_index.items()
            if len(postings) <= max_tok_df
        }
        self._trigram_postings: dict[str, tuple[float, np.ndarray]] = {
            tg: (1.0 / math.log2(2.0 + len(postings)), np.asarray(postings, dtype=np.intp))
            for tg, postings in raw_trigram_index.items()
            if len(postings) <= max_tg_df
        }
        self._type_codes = {t: i for i, t in enumerate(sorted(set(self._name_entity_types)))}
        self._name_type_arr = np.asarray(
            [self._type_codes[t] for t in self._name_entity_types], dtype=np.int8
        )
        self._denom_arr = np.asarray(cand_norm_denom, dtype=np.float64)
        self._sorted_len_arr = np.asarray([len(n.sorted_name) for n in self._names], dtype=np.float64)

    @classmethod
    def from_parquet(
        cls,
        parquet_path: str | Path = DEFAULT_PARQUET_PATH,
        *,
        config: SanctionsConfig | None = None,
        config_path: str | Path | None = None,
    ) -> "SanctionsScreener":
        entries = load_entries_parquet(parquet_path)
        return cls(entries, config=config, config_path=config_path)

    @property
    def entry_count(self) -> int:
        return len(self._entries)

    @property
    def indexed_name_count(self) -> int:
        return len(self._names)

    @property
    def config(self) -> SanctionsConfig:
        return self._config

    def _block_candidates(
        self,
        q_token_variants: list[tuple[list[str], str]],
        target_entity_type: str | None,
    ) -> list[int]:
        """Pre-filter candidate name indices using exact + token + length-normalised gram blocking.

        Every candidate's blocking score is the sum, in posting order, of the weights of the query tokens
        and grams whose postings hold it (exact sorted-name hits start at 100). The sums are formed with
        ``np.bincount`` over the concatenated postings, which adds in that same order, so each score is
        bit-identical to accumulating them one by one in a dict. Candidates keep the order in which they
        first appear in the postings, and the ``max_candidates`` cut keeps the highest normalised scores
        with ties broken by that order (as ``heapq.nlargest`` does); exact hits are always kept.
        """
        name_types = self._name_entity_types
        exact_order: list[int] = []
        exact_set: set[int] = set()

        all_unique_tokens: set[str] = set()
        all_unique_grams: set[str] = set()

        for q_tokens, q_sorted in q_token_variants:
            exact_hits = self._exact_sorted_index.get(q_sorted)
            if exact_hits:
                for idx in exact_hits:
                    if target_entity_type is None or name_types[idx] == target_entity_type:
                        if idx not in exact_set:
                            exact_order.append(idx)
                        exact_set.add(idx)
            all_unique_tokens.update(q_tokens)
            all_unique_grams.update(_extract_trigrams(q_tokens))

        parts: list[np.ndarray] = []
        weights: list[float] = []
        lengths: list[int] = []
        if exact_order:
            parts.append(np.asarray(exact_order, dtype=np.intp))
            weights.append(100.0)
            lengths.append(len(exact_order))
        for index, keys in ((self._token_postings, all_unique_tokens), (self._trigram_postings, all_unique_grams)):
            for key in keys:
                entry = index.get(key)
                if entry is None:
                    continue
                weight, postings = entry
                parts.append(postings)
                weights.append(weight)
                lengths.append(len(postings))
        if not parts:
            return []

        idx_all = np.concatenate(parts) if len(parts) > 1 else parts[0]
        w_all = np.repeat(np.asarray(weights, dtype=np.float64), lengths)
        if target_entity_type is not None:
            code = self._type_codes.get(target_entity_type)
            if code is None:
                return []
            keep = self._name_type_arr[idx_all] == code
            idx_all = idx_all[keep]
            w_all = w_all[keep]
        if idx_all.size == 0:
            return []

        max_cands = self._mcfg.blocking.max_candidates
        scores = np.bincount(idx_all, weights=w_all)
        present = np.flatnonzero(scores > 0.0)  # every weight is positive, so held == positive sum
        if present.size <= max_cands:
            uniq, first_pos = np.unique(idx_all, return_index=True)
            return uniq[np.argsort(first_pos)].tolist()  # first-appearance order (positions are distinct)

        # Only candidates whose normalised score reaches the max_cands-th largest can be selected; order
        # those by (score desc, first appearance) and keep max_cands.
        if max_cands <= 0:
            selected = []  # as heapq.nlargest(0, ...): only the exact matches below are kept
        else:
            norm = scores[present] / self._denom_arr[present]
            kth = np.partition(norm, present.size - max_cands)[present.size - max_cands]
            reach = norm >= kth
            subset = present[reach]
            marker = np.zeros(scores.size, dtype=bool)
            marker[subset] = True
            occ = np.flatnonzero(marker[idx_all])
            sub_uniq, sub_first = np.unique(idx_all[occ], return_index=True)  # sub_uniq == subset (sorted)
            order = np.lexsort((occ[sub_first], -norm[reach]))
            selected = subset[order[:max_cands]].tolist()
        if exact_set:
            selected_set = set(selected)
            for idx in exact_set:
                if idx not in selected_set:
                    selected.append(idx)
        return selected

    def _score_dob_against(
        self,
        q_dates: tuple[str, ...],
        q_ranges: tuple[tuple[int, int], ...],
        cand_dates: tuple[str, ...],
        cand_ranges: tuple[tuple[int, int], ...],
    ) -> tuple[float, str | None]:
        if not (q_dates or q_ranges) or not (cand_dates or cand_ranges):
            return 0.0, None

        dob_cfg = self._mcfg.dob
        for qd in q_dates:
            if len(qd) == 10 and qd in cand_dates:
                return dob_cfg.exact_match_bonus, "dob_exact_match"

        if q_ranges and cand_ranges:
            min_diff: int | None = None
            for qlo, qhi in q_ranges:
                for clo, chi in cand_ranges:
                    if max(qlo, clo) <= min(qhi, chi):
                        diff = 0
                    else:
                        diff = max(clo - qhi, qlo - chi)
                    if min_diff is None or diff < min_diff:
                        min_diff = diff
                        if min_diff == 0:
                            break
                if min_diff == 0:
                    break
            if min_diff == 0:
                return dob_cfg.year_match_bonus, "dob_year_match"
            if min_diff is not None and min_diff > dob_cfg.year_tolerance:
                return -dob_cfg.mismatch_penalty, "dob_mismatch"

        return 0.0, None

    def _score_dob(
        self,
        q_dates: tuple[str, ...],
        q_ranges: tuple[tuple[int, int], ...],
        rec: _EntryRecord,
        cand: _IndexedName,
    ) -> tuple[float, str | None, bool]:
        """Score DOB using both entry DOBs and per-alias DOBs when present.

        Returns ``(adjustment, reason, used_alias_dob)``; the alias is credited only when its own date
        gives the full adjustment (not when the entry's date matched better).
        """
        if cand.is_alias and (cand.alias_dob_dates or cand.alias_dob_year_ranges):
            combined_dates = cand.alias_dob_dates + rec.dob_dates
            combined_ranges = cand.alias_dob_year_ranges + rec.dob_year_ranges
            adj, reason = self._score_dob_against(
                q_dates, q_ranges, combined_dates, combined_ranges
            )
            alias_only_adj, _ = self._score_dob_against(
                q_dates, q_ranges, cand.alias_dob_dates, cand.alias_dob_year_ranges
            )
            return adj, reason, alias_only_adj > 0.0 and alias_only_adj >= adj

        adj, reason = self._score_dob_against(
            q_dates, q_ranges, rec.dob_dates, rec.dob_year_ranges
        )
        return adj, reason, False

    def _prepare_query_forms(
        self,
        name: str,
        target_type: str | None,
        *,
        folded: str | None = None,
    ) -> tuple[dict[str, tuple[list[str], str, str]], list[tuple[list[str], str]]]:
        """Build entity-type-aware normalised query forms (the name is normalised once for all types)."""
        if target_type is not None:
            q_tokens = tokenize_entity_types(name, (target_type,), folded=folded)[target_type]
            if not q_tokens:
                return {}, []
            q_norm = " ".join(q_tokens)
            q_sorted = " ".join(sorted(q_tokens))
            forms = {target_type: (q_tokens, q_norm, q_sorted)}
            return forms, [(q_tokens, q_sorted)]

        forms: dict[str, tuple[list[str], str, str]] = {}
        unique_variants: list[tuple[list[str], str]] = []
        seen_sorted: set[str] = set()

        by_type = tokenize_entity_types(name, _QUERY_ENTITY_TYPES, folded=folded)
        for etype in _QUERY_ENTITY_TYPES:
            toks = by_type[etype]
            if not toks:
                continue
            q_norm = " ".join(toks)
            q_sorted = " ".join(sorted(toks))
            forms[etype] = (toks, q_norm, q_sorted)
            if q_sorted not in seen_sorted:
                seen_sorted.add(q_sorted)
                unique_variants.append((toks, q_sorted))

        return forms, unique_variants

    def _prefilter_by_length_bound(
        self,
        candidate_indices: Iterable[int],
        query_forms: dict[str, tuple[list[str], str, str]],
        *,
        need: float,
        w_sort: float,
        w_set: float,
        w_jw: float,
    ) -> list[int]:
        """Drop, in vectorised passes, exactly the candidates the scoring loop's pruning would skip.

        The loop skips a candidate whose entity type has no query form, and a non-exact candidate when
        ``partial_ub + w_set < need`` or ``partial_ub + w_set * token_set < need``, where ``partial_ub`` is
        the token-sort plus Jaro-Winkler upper bound from the two sorted-name lengths. Both checks are
        repeated here with the same float operations in the same order (and the same RapidFuzz
        ``token_set_ratio``, computed in one ``cdist`` call per entity type), so the candidates dropped are
        exactly those the loop would skip, and the loop sees the others in their original order. Exact
        sorted-name matches are never dropped.
        """
        if isinstance(candidate_indices, range):
            cand = np.arange(candidate_indices.start, candidate_indices.stop, candidate_indices.step, dtype=np.intp)
        else:
            cand = np.asarray(list(candidate_indices), dtype=np.intp)
        if cand.size == 0:
            return []
        q_len_by_code = np.full(len(self._type_codes), -1.0, dtype=np.float64)
        for etype, code in self._type_codes.items():
            form = query_forms.get(etype)
            if form is not None:
                q_len_by_code[code] = float(len(form[2]))
        codes = self._name_type_arr[cand]
        q_len = q_len_by_code[codes]
        c_len = self._sorted_len_arr[cand]
        short = np.minimum(q_len, c_len)
        long_ = np.maximum(q_len, c_len)
        with np.errstate(divide="ignore", invalid="ignore"):
            tsort_ub = 2.0 * short / (short + long_)
            j_ub = (2.0 + short / long_) / 3.0
        jw_ub = j_ub + 0.4 * (1.0 - j_ub)
        partial_ub = w_sort * tsort_ub + w_jw * jw_ub
        # Only a candidate whose sorted name differs from the query's may be dropped; a different length
        # proves that, and equal-length candidates (every exact match among them) are left to the loop.
        differs = q_len != c_len
        keep = (q_len >= 0.0) & ~(differs & (partial_ub + w_set < need))
        cand, codes, partial_ub, differs = cand[keep], codes[keep], partial_ub[keep], differs[keep]
        if cand.size == 0:
            return []

        names = self._names
        drop = np.zeros(cand.size, dtype=bool)
        for etype, code in self._type_codes.items():
            form = query_forms.get(etype)
            if form is None:
                continue
            pos = np.flatnonzero((codes == code) & differs)
            if pos.size == 0:
                continue
            q_norm = form[1]
            tset = process.cdist([q_norm], [names[i].norm_name for i in cand[pos].tolist()],
                                 scorer=fuzz.token_set_ratio, dtype=np.float64)[0] / 100.0
            drop[pos] = partial_ub[pos] + w_set * tset < need
        return cand[~drop].tolist()

    def _score_candidates(
        self,
        candidate_indices: Iterable[int],
        query_forms: dict[str, tuple[list[str], str, str]],
        *,
        q_has_diacritics: bool,
        target_type: str | None,
        dob: str | None,
        q_dates: tuple[str, ...],
        q_ranges: tuple[tuple[int, int], ...],
        cutoff: float,
        limit: int,
    ) -> list[Hit]:
        weights = self._mcfg.weights
        w_sort = weights.token_sort
        w_set = weights.token_set
        w_jw = weights.jaro_winkler
        min_len_ratio = self._mcfg.token_set_min_length_ratio
        max_tset_lift = self._mcfg.token_set_max_lift

        best_by_entry: dict[int, Hit] = {}
        names = self._names
        entries = self._entries
        # Sound pruning: token-sort and Jaro-Winkler are at most 1, the DOB adjustment at most its largest
        # bonus and the alias-quality adjustment never positive. A candidate whose exact token-set score
        # cannot lift that upper bound to the cutoff can never be a hit, so the expensive alignment is
        # skipped for it. Results are identical; only the work changes.
        dob_cfg = self._mcfg.dob
        max_dob_bonus = max(0.0, dob_cfg.exact_match_bonus, dob_cfg.year_match_bonus) if dob else 0.0
        need = cutoff - max_dob_bonus

        candidate_indices = self._prefilter_by_length_bound(
            candidate_indices, query_forms, need=need, w_sort=w_sort, w_set=w_set, w_jw=w_jw
        )

        for idx in candidate_indices:
            cand = names[idx]
            rec = entries[cand.entry_idx]
            q_form = query_forms.get(rec.entity_type)
            if q_form is None:
                continue
            q_tokens, q_norm, q_sorted = q_form
            q_len = len(q_sorted)

            c_norm = cand.norm_name
            c_sorted = cand.sorted_name
            order_swapped = False

            if q_sorted == c_sorted:
                tsort = 1.0
                tset = 1.0
                jw = 1.0
                base_score = 1.0
                order_swapped = q_norm != c_norm
            else:
                # The aligned strings hold the same tokens as the sorted ones, so both have the sorted
                # lengths: an Indel ratio is at most 2*min/(a+b), and Jaro at most (2 + min/max)/3, which
                # Winkler's prefix boost (<= 4 * 0.1) lifts to at most j + 0.4 * (1 - j).
                c_len_s = len(c_sorted)
                short, long_ = (q_len, c_len_s) if q_len <= c_len_s else (c_len_s, q_len)
                tsort_ub = 2.0 * short / (short + long_) if long_ else 1.0
                j_ub = (2.0 + short / long_) / 3.0 if long_ else 1.0
                jw_ub = j_ub + 0.4 * (1.0 - j_ub)
                partial_ub = w_sort * tsort_ub + w_jw * jw_ub
                if partial_ub + w_set < need:
                    continue
                tset_raw = fuzz.token_set_ratio(q_norm, c_norm) / 100.0
                if partial_ub + w_set * tset_raw < need:
                    continue
                q_aligned, c_aligned, order_swapped = _align_token_strings(
                    q_tokens, cand.tokens
                )
                tsort_sorted = fuzz.ratio(q_sorted, c_sorted) / 100.0
                tsort_aligned = fuzz.ratio(q_aligned, c_aligned) / 100.0
                tsort = max(tsort_sorted, tsort_aligned)

                jw_sorted = JaroWinkler.normalized_similarity(q_sorted, c_sorted)
                jw_aligned = JaroWinkler.normalized_similarity(q_aligned, c_aligned)
                jw = max(jw_sorted, jw_aligned)

                c_len = len(c_sorted)
                len_ratio = min(q_len, c_len) / max(q_len, c_len)
                if len_ratio < min_len_ratio:
                    tset = min(tset_raw, tsort + max_tset_lift)
                else:
                    tset = tset_raw

                base_score = (w_sort * tsort) + (w_set * tset) + (w_jw * jw)

            dob_adj, dob_reason, used_alias_dob = (
                self._score_dob(q_dates, q_ranges, rec, cand) if dob else (0.0, None, False)
            )

            quality_adj = 0.0
            if cand.is_alias and cand.alias_quality == "low":
                # A low-quality alias (UN "Low", OFAC Remarks a.k.a.) alone never reaches the threshold:
                # without a matching date of birth it takes the full penalty, whatever its length, so
                # common names such as "Ali Mohammed" do not fire on a weak alias.
                if dob_reason not in ("dob_exact_match", "dob_year_match"):
                    quality_adj = -_LOW_QUALITY_SINGLE_TOKEN_PENALTY
                else:
                    quality_adj = -_LOW_QUALITY_MULTI_TOKEN_PENALTY

            final_score = max(0.0, min(1.0, base_score + dob_adj + quality_adj))

            if final_score < cutoff:
                continue

            prev = best_by_entry.get(cand.entry_idx)
            if prev is not None:
                if prev.score > final_score:
                    continue
                if prev.score == final_score and not prev.is_alias and cand.is_alias:
                    continue

            reasons: list[str] = []
            if q_sorted == c_sorted:
                reasons.append("exact_normalized_match")
            else:
                reasons.append("fuzzy_match")
            if order_swapped:
                reasons.append("token_order_invariant")

            reasons.append("alias_match" if cand.is_alias else "primary_name_match")
            if cand.is_alias and cand.alias_quality:
                reasons.append(f"alias_quality={cand.alias_quality}")
            if q_has_diacritics or cand.has_diacritics:
                reasons.append("diacritics_normalized")
            if target_type is not None:
                reasons.append(f"entity_type_filter={target_type}")
            if dob_reason is not None:
                reasons.append(dob_reason)
            if used_alias_dob:
                reasons.append("alias_dob_match")

            reasons.append(f"token_sort={tsort:.3f}")
            reasons.append(f"token_set={tset:.3f}")
            reasons.append(f"jaro_winkler={jw:.3f}")

            # Show the date that matched: the entry's own when it did, otherwise the alias's (if any).
            entry_dob_matched = not used_alias_dob and dob_reason in ("dob_exact_match", "dob_year_match")

            best_by_entry[cand.entry_idx] = Hit(
                list=rec.list,
                entry_id=rec.entry_id,
                entity_type=rec.entity_type,
                primary_name=rec.primary_name,
                matched_name=cand.raw_name,
                is_alias=cand.is_alias,
                score=final_score,
                reasons=tuple(reasons),
                dob=rec.dob if entry_dob_matched else (cand.alias_dob or rec.dob),
                nationality=rec.nationality,
                programs=rec.programs,
                alias_quality=cand.alias_quality or None,
            )

        hits = sorted(
            best_by_entry.values(),
            key=lambda h: (
                -h.score,
                h.is_alias,
                h.alias_quality == "low",
                h.list,
                h.entry_id,
            ),
        )
        return hits[:limit]

    def screen(
        self,
        name: str,
        *,
        entity_type: str | None = None,
        dob: str | None = None,
        threshold: float | None = None,
        max_hits: int | None = None,
    ) -> list[Hit]:
        """Screen ``name`` against OFAC SDN and UN lists."""
        if not name or not name.strip():
            return []

        target_type: str | None = None
        if entity_type is not None:
            target_type = entity_type.strip().lower()
            if target_type not in VALID_ENTITY_TYPES:
                raise ValueError(
                    f"Unsupported entity_type {entity_type!r}; expected one of {sorted(VALID_ENTITY_TYPES)}"
                )

        cutoff = self._mcfg.threshold if threshold is None else float(threshold)
        limit = self._mcfg.max_hits if max_hits is None else int(max_hits)

        q_dates, q_ranges = _parse_dob_parts(dob) if dob else ((), ())
        return self._screen_prepared(name, target_type, dob, q_dates, q_ranges, cutoff, limit)

    def _screen_prepared(
        self,
        name: str,
        target_type: str | None,
        dob: str | None,
        q_dates: tuple[str, ...],
        q_ranges: tuple[tuple[int, int], ...],
        cutoff: float,
        limit: int,
    ) -> list[Hit]:
        folded = strip_diacritics(name)
        query_forms, unique_variants = self._prepare_query_forms(name, target_type, folded=folded)
        if not unique_variants:
            return []

        q_has_diacritics = folded != name

        candidate_indices = self._block_candidates(unique_variants, target_type)
        if not candidate_indices:
            return []

        return self._score_candidates(
            candidate_indices,
            query_forms,
            q_has_diacritics=q_has_diacritics,
            target_type=target_type,
            dob=dob,
            q_dates=q_dates,
            q_ranges=q_ranges,
            cutoff=cutoff,
            limit=limit,
        )

    def screen_many(
        self,
        names: Iterable[str],
        *,
        entity_type: str | None = None,
        dob: str | None = None,
        threshold: float | None = None,
        max_hits: int | None = None,
    ) -> list[list[Hit]]:
        """Screen many names with the same options; ``result[i]`` equals ``screen(names[i], ...)``.

        Each distinct name is screened once through ``screen`` (a name repeated in ``names`` shares its
        hits). The per-name work has no batch-level sharing worth the complexity: the blocking index is
        already precomputed, and normalisation is per name.
        """
        done: dict[str, list[Hit]] = {}
        out: list[list[Hit]] = []
        for name in names:
            hits = done.get(name)
            if hits is None:
                hits = self.screen(name, entity_type=entity_type, dob=dob, threshold=threshold, max_hits=max_hits)
                done[name] = hits
            out.append(list(hits))
        return out

    def brute_force_screen(
        self,
        name: str,
        *,
        entity_type: str | None = None,
        dob: str | None = None,
        threshold: float | None = None,
        max_hits: int | None = None,
    ) -> list[Hit]:
        """Score every indexed name matching ``entity_type`` without blocking (for recall auditing)."""
        if not name or not name.strip():
            return []

        target_type: str | None = None
        if entity_type is not None:
            target_type = entity_type.strip().lower()
            if target_type not in VALID_ENTITY_TYPES:
                raise ValueError(
                    f"Unsupported entity_type {entity_type!r}; expected one of {sorted(VALID_ENTITY_TYPES)}"
                )

        cutoff = self._mcfg.threshold if threshold is None else float(threshold)
        limit = self._mcfg.max_hits if max_hits is None else int(max_hits)

        folded = strip_diacritics(name)
        query_forms, unique_variants = self._prepare_query_forms(name, target_type, folded=folded)
        if not unique_variants:
            return []

        q_has_diacritics = folded != name
        q_dates, q_ranges = _parse_dob_parts(dob) if dob else ((), ())

        if target_type is None:
            all_indices: Iterable[int] = range(len(self._names))
        else:
            name_types = self._name_entity_types
            all_indices = [i for i, et in enumerate(name_types) if et == target_type]

        return self._score_candidates(
            all_indices,
            query_forms,
            q_has_diacritics=q_has_diacritics,
            target_type=target_type,
            dob=dob,
            q_dates=q_dates,
            q_ranges=q_ranges,
            cutoff=cutoff,
            limit=limit,
        )


@lru_cache(maxsize=4)
def _cached_screener(parquet_path: str, config_path: str) -> SanctionsScreener:
    return SanctionsScreener.from_parquet(parquet_path, config_path=config_path)


def get_default_screener(
    parquet_path: str | None = None,
    config_path: str | None = None,
) -> SanctionsScreener:
    """Return a cached ``SanctionsScreener`` for the committed snapshot.

    Without ``config_path`` the configuration is the one ``load_config()`` uses (``AML_SANCTIONS_CONFIG``,
    else ``config/sanctions.yml``), as for ``SanctionsScreener.from_parquet``.
    """
    return _cached_screener(
        str(parquet_path or DEFAULT_PARQUET_PATH), str(config_path or default_config_path())
    )


def screen(
    name: str,
    *,
    entity_type: str | None = None,
    dob: str | None = None,
    threshold: float | None = None,
) -> list[Hit]:
    """Screen ``name`` against the committed OFAC SDN + UN snapshot."""
    return get_default_screener().screen(
        name,
        entity_type=entity_type,
        dob=dob,
        threshold=threshold,
    )

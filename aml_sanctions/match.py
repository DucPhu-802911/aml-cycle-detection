"""Fast fuzzy sanctions screening against OFAC SDN and UN consolidated lists.

Exposes:
- ``Hit``: structured match result with list, entry_id, matched name/alias,
  score in ``[0.0, 1.0]``, and analyst-readable reasons.
- ``SanctionsScreener``: in-memory blocked index + RapidFuzz scorer.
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

from rapidfuzz import fuzz
from rapidfuzz.distance import JaroWinkler

from aml_sanctions.config import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_PARQUET_PATH,
    VALID_ENTITY_TYPES,
    MatchingConfig,
    SanctionsConfig,
    load_config,
)
from aml_sanctions.normalize import (
    normalize_date_text,
    strip_diacritics,
    tokenize,
)

_YEAR_EXTRACT_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")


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

    def to_dict(self) -> dict[str, Any]:
        return {
            "list": self.list,
            "entry_id": self.entry_id,
            "entity_type": self.entity_type,
            "primary_name": self.primary_name,
            "matched_name": self.matched_name,
            "is_alias": self.is_alias,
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
    dob_years: tuple[int, ...]
    nationality: str | None
    programs: tuple[str, ...]


@dataclass(frozen=True)
class _IndexedName:
    entry_idx: int
    raw_name: str
    is_alias: bool
    norm_name: str
    sorted_name: str
    has_diacritics: bool


def _parse_dob_parts(dob_text: str | None) -> tuple[tuple[str, ...], tuple[int, ...]]:
    if not dob_text:
        return (), ()
    dates: list[str] = []
    years: list[int] = []
    for part in str(dob_text).split(";"):
        norm = normalize_date_text(part)
        if norm:
            dates.append(norm)
        for m in _YEAR_EXTRACT_RE.finditer(part):
            yr = int(m.group(1))
            if yr not in years:
                years.append(yr)
    return tuple(dates), tuple(years)


def _extract_trigrams(tokens: list[str]) -> set[str]:
    grams: set[str] = set()
    for tok in tokens:
        n = len(tok)
        if n < 2:
            continue
        if n == 2:
            grams.add(f"^{tok}")
            continue
        grams.add(f"^{tok[:2]}")
        for i in range(n - 2):
            grams.add(tok[i : i + 3])
    return grams


def load_entries_parquet(parquet_path: str | Path = DEFAULT_PARQUET_PATH) -> list[dict[str, Any]]:
    """Load normalised sanctions entries from Parquet without pandas/Spark."""
    path = Path(parquet_path)
    if not path.exists():
        raise FileNotFoundError(f"Sanctions snapshot not found: {path}")

    try:
        import duckdb

        con = duckdb.connect(":memory:")
        try:
            escaped = str(path).replace("'", "''")
            cur = con.execute(
                f"""
                SELECT list, entry_id, entity_type, primary_name, aliases,
                       dob, nationality, programs
                FROM '{escaped}'
                """
            )
            cols = [desc[0] for desc in cur.description]
            return [dict(zip(cols, row)) for row in cur.fetchall()]
        finally:
            con.close()
    except ImportError:
        import pyarrow.parquet as pq

        table = pq.read_table(
            path,
            columns=[
                "list",
                "entry_id",
                "entity_type",
                "primary_name",
                "aliases",
                "dob",
                "nationality",
                "programs",
            ],
        )
        return table.to_pylist()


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

        self._exact_sorted_index: dict[str, list[int]] = defaultdict(list)
        raw_token_index: dict[str, list[int]] = defaultdict(list)
        raw_trigram_index: dict[str, list[int]] = defaultdict(list)

        for raw in entries:
            entry_idx = len(self._entries)
            dob_str = raw.get("dob")
            dob_dates, dob_years = _parse_dob_parts(dob_str)
            programs_raw = raw.get("programs") or ()
            rec = _EntryRecord(
                list=str(raw["list"]),
                entry_id=str(raw["entry_id"]),
                entity_type=str(raw["entity_type"]).lower(),
                primary_name=str(raw["primary_name"]),
                dob=str(dob_str) if dob_str else None,
                dob_dates=dob_dates,
                dob_years=dob_years,
                nationality=str(raw["nationality"]) if raw.get("nationality") else None,
                programs=tuple(str(p) for p in programs_raw if p),
            )
            self._entries.append(rec)

            candidates_for_entry: list[tuple[str, bool]] = [(rec.primary_name, False)]
            for alias in raw.get("aliases") or ():
                if alias and str(alias).strip():
                    candidates_for_entry.append((str(alias), True))

            for raw_name, is_alias in candidates_for_entry:
                tokens = tokenize(raw_name, strip_affixes=True)
                if not tokens:
                    continue
                norm_name = " ".join(tokens)
                sorted_name = " ".join(sorted(tokens))
                name_idx = len(self._names)
                self._names.append(
                    _IndexedName(
                        entry_idx=entry_idx,
                        raw_name=raw_name,
                        is_alias=is_alias,
                        norm_name=norm_name,
                        sorted_name=sorted_name,
                        has_diacritics=(strip_diacritics(raw_name) != raw_name),
                    )
                )
                self._name_entity_types.append(rec.entity_type)
                self._exact_sorted_index[sorted_name].append(name_idx)

                for tok in set(tokens):
                    raw_token_index[tok].append(name_idx)
                for tg in _extract_trigrams(tokens):
                    raw_trigram_index[tg].append(name_idx)

        max_tok_df = self._mcfg.blocking.max_token_df
        max_tg_df = self._mcfg.blocking.max_trigram_df

        self._token_index: dict[str, tuple[float, tuple[int, ...]]] = {
            tok: (3.0 / math.log2(2.0 + len(postings)), tuple(postings))
            for tok, postings in raw_token_index.items()
            if len(postings) <= max_tok_df
        }
        self._trigram_index: dict[str, tuple[float, tuple[int, ...]]] = {
            tg: (1.0 / math.log2(2.0 + len(postings)), tuple(postings))
            for tg, postings in raw_trigram_index.items()
            if len(postings) <= max_tg_df
        }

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
        q_tokens: list[str],
        q_sorted: str,
        target_entity_type: str | None,
    ) -> list[int]:
        """Pre-filter candidate name indices using exact + token + trigram blocking."""
        exact_hits = self._exact_sorted_index.get(q_sorted)
        name_types = self._name_entity_types

        cand_scores: dict[int, float] = {}
        exact_set: set[int] = set()
        if exact_hits:
            for idx in exact_hits:
                if target_entity_type is None or name_types[idx] == target_entity_type:
                    cand_scores[idx] = 100.0
                    exact_set.add(idx)

        token_index = self._token_index
        for tok in set(q_tokens):
            entry = token_index.get(tok)
            if entry is None:
                continue
            weight, postings = entry
            if target_entity_type is None:
                for idx in postings:
                    cand_scores[idx] = cand_scores.get(idx, 0.0) + weight
            else:
                for idx in postings:
                    if name_types[idx] == target_entity_type:
                        cand_scores[idx] = cand_scores.get(idx, 0.0) + weight

        trigram_index = self._trigram_index
        for tg in _extract_trigrams(q_tokens):
            entry = trigram_index.get(tg)
            if entry is None:
                continue
            weight, postings = entry
            if target_entity_type is None:
                for idx in postings:
                    cand_scores[idx] = cand_scores.get(idx, 0.0) + weight
            else:
                for idx in postings:
                    if name_types[idx] == target_entity_type:
                        cand_scores[idx] = cand_scores.get(idx, 0.0) + weight

        max_cands = self._mcfg.blocking.max_candidates
        if len(cand_scores) <= max_cands:
            return list(cand_scores.keys())

        top = heapq.nlargest(max_cands, cand_scores.items(), key=lambda kv: kv[1])
        selected = [idx for idx, _ in top]
        if exact_set:
            selected_set = set(selected)
            for idx in exact_set:
                if idx not in selected_set:
                    selected.append(idx)
        return selected

    def _score_dob(
        self,
        q_dates: tuple[str, ...],
        q_years: tuple[int, ...],
        rec: _EntryRecord,
    ) -> tuple[float, str | None]:
        if not (q_dates or q_years) or not (rec.dob_dates or rec.dob_years):
            return 0.0, None

        dob_cfg = self._mcfg.dob
        # Exact YYYY-MM-DD match
        for qd in q_dates:
            if len(qd) == 10 and qd in rec.dob_dates:
                return dob_cfg.exact_match_bonus, "dob_exact_match"

        # Year comparison
        if q_years and rec.dob_years:
            min_diff = min(abs(qy - ey) for qy in q_years for ey in rec.dob_years)
            if min_diff == 0:
                return dob_cfg.year_match_bonus, "dob_year_match"
            if min_diff > dob_cfg.year_tolerance:
                return -dob_cfg.mismatch_penalty, "dob_mismatch"

        return 0.0, None

    def screen(
        self,
        name: str,
        *,
        entity_type: str | None = None,
        dob: str | None = None,
        threshold: float | None = None,
        max_hits: int | None = None,
    ) -> list[Hit]:
        """Screen ``name`` against OFAC SDN and UN lists.

        Parameters
        ----------
        name:
            Personal, company, vessel, or aircraft name to screen.
        entity_type:
            Optional filter (``"individual"`` | ``"entity"`` | ``"vessel"`` | ``"aircraft"``).
        dob:
            Optional date of birth string (e.g. ``"1975-03-14"`` or ``"1975"``).
        threshold:
            Optional score cutoff in ``[0.0, 1.0]`` overriding ``config/sanctions.yml``.
        max_hits:
            Optional maximum number of hits to return overriding ``config/sanctions.yml``.
        """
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

        q_tokens = tokenize(name, strip_affixes=True)
        if not q_tokens:
            return []

        q_norm = " ".join(q_tokens)
        q_sorted = " ".join(sorted(q_tokens))
        q_has_diacritics = strip_diacritics(name) != name
        q_dates, q_years = _parse_dob_parts(dob) if dob else ((), ())

        candidate_indices = self._block_candidates(q_tokens, q_sorted, target_type)
        if not candidate_indices:
            return []

        weights = self._mcfg.weights
        w_sort = weights.token_sort
        w_set = weights.token_set
        w_jw = weights.jaro_winkler
        min_len_ratio = self._mcfg.token_set_min_length_ratio
        max_tset_lift = self._mcfg.token_set_max_lift
        q_len = len(q_sorted)

        best_by_entry: dict[int, Hit] = {}
        names = self._names
        entries = self._entries

        for idx in candidate_indices:
            cand = names[idx]
            c_norm = cand.norm_name
            c_sorted = cand.sorted_name

            if q_sorted == c_sorted:
                tsort = 1.0
                tset = 1.0
                jw = 1.0
                base_score = 1.0
            else:
                tsort = fuzz.token_sort_ratio(q_norm, c_norm) / 100.0
                tset_raw = fuzz.token_set_ratio(q_norm, c_norm) / 100.0
                jw = JaroWinkler.normalized_similarity(q_sorted, c_sorted)

                c_len = len(c_sorted)
                len_ratio = min(q_len, c_len) / max(q_len, c_len)
                if len_ratio < min_len_ratio:
                    tset = min(tset_raw, tsort + max_tset_lift)
                else:
                    tset = tset_raw

                base_score = (w_sort * tsort) + (w_set * tset) + (w_jw * jw)

            rec = entries[cand.entry_idx]
            dob_adj, dob_reason = self._score_dob(q_dates, q_years, rec) if dob else (0.0, None)
            final_score = max(0.0, min(1.0, base_score + dob_adj))

            if final_score < cutoff:
                continue

            score_rounded = round(final_score, 4)
            prev = best_by_entry.get(cand.entry_idx)
            if prev is not None:
                if prev.score > score_rounded:
                    continue
                if prev.score == score_rounded and not prev.is_alias and cand.is_alias:
                    continue

            reasons: list[str] = []
            if q_sorted == c_sorted:
                reasons.append("exact_normalized_match")
                if q_norm != c_norm:
                    reasons.append("token_order_invariant")
            else:
                reasons.append("fuzzy_match")
                if q_norm != c_norm and sorted(q_norm.split()) == sorted(c_norm.split()):
                    reasons.append("token_order_invariant")

            reasons.append("alias_match" if cand.is_alias else "primary_name_match")
            if q_has_diacritics or cand.has_diacritics:
                reasons.append("diacritics_normalized")
            if target_type is not None:
                reasons.append(f"entity_type_filter={target_type}")
            if dob_reason is not None:
                reasons.append(dob_reason)

            reasons.append(f"token_sort={tsort:.3f}")
            reasons.append(f"token_set={tset:.3f}")
            reasons.append(f"jaro_winkler={jw:.3f}")

            best_by_entry[cand.entry_idx] = Hit(
                list=rec.list,
                entry_id=rec.entry_id,
                entity_type=rec.entity_type,
                primary_name=rec.primary_name,
                matched_name=cand.raw_name,
                is_alias=cand.is_alias,
                score=score_rounded,
                reasons=tuple(reasons),
                dob=rec.dob,
                nationality=rec.nationality,
                programs=rec.programs,
            )

        hits = sorted(
            best_by_entry.values(),
            key=lambda h: (-h.score, h.is_alias, h.list, h.entry_id),
        )
        return hits[:limit]


@lru_cache(maxsize=4)
def get_default_screener(
    parquet_path: str | None = None,
    config_path: str | None = None,
) -> SanctionsScreener:
    """Return a cached ``SanctionsScreener`` for the committed snapshot."""
    p_path = Path(parquet_path) if parquet_path else DEFAULT_PARQUET_PATH
    c_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    return SanctionsScreener.from_parquet(p_path, config_path=c_path)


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

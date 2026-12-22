"""Configuration loader for aml_sanctions.

All screening thresholds, scoring weights, blocking bounds, and official source
URLs are read from ``config/sanctions.yml`` rather than hardcoded in code.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "sanctions.yml"
DEFAULT_DATA_DIR = REPO_ROOT / "data" / "sanctions"
DEFAULT_RAW_DIR = DEFAULT_DATA_DIR / "raw"
DEFAULT_PARQUET_PATH = DEFAULT_DATA_DIR / "entries.parquet"
DEFAULT_MANIFEST_PATH = DEFAULT_DATA_DIR / "manifest.json"
VALID_ENTITY_TYPES = frozenset({"individual", "entity", "vessel", "aircraft"})


@dataclass(frozen=True)
class MatchingWeights:
    token_sort: float
    token_set: float
    jaro_winkler: float


@dataclass(frozen=True)
class DobConfig:
    exact_match_bonus: float
    year_match_bonus: float
    mismatch_penalty: float
    year_tolerance: int


@dataclass(frozen=True)
class BlockingConfig:
    max_candidates: int
    max_token_df: int
    max_trigram_df: int


@dataclass(frozen=True)
class MatchingConfig:
    threshold: float
    max_hits: int
    weights: MatchingWeights
    token_set_min_length_ratio: float
    token_set_max_lift: float
    dob: DobConfig
    blocking: BlockingConfig


@dataclass(frozen=True)
class FetchConfig:
    timeout_seconds: float
    max_retries: int
    backoff_seconds: float


@dataclass(frozen=True)
class SanctionsConfig:
    sources: dict[str, Any]
    fetch: FetchConfig
    max_count_drift_ratio: float
    matching: MatchingConfig
    config_path: Path


def default_config_path() -> Path:
    """The configuration used when none is given: ``AML_SANCTIONS_CONFIG``, else ``config/sanctions.yml``."""
    env_path = os.environ.get("AML_SANCTIONS_CONFIG")
    return Path(env_path) if env_path else DEFAULT_CONFIG_PATH


def load_config(path: str | Path | None = None) -> SanctionsConfig:
    """Load and validate ``config/sanctions.yml``."""
    cfg_path = default_config_path() if path is None else Path(path)

    if not cfg_path.exists():
        raise FileNotFoundError(f"Sanctions config not found: {cfg_path}")

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid YAML structure in {cfg_path}")

    fetch_raw = raw["fetch"]
    match_raw = raw["matching"]
    weights_raw = match_raw["weights"]
    dob_raw = match_raw["dob"]
    block_raw = match_raw["blocking"]

    weights = MatchingWeights(
        token_sort=float(weights_raw["token_sort"]),
        token_set=float(weights_raw["token_set"]),
        jaro_winkler=float(weights_raw["jaro_winkler"]),
    )
    weight_sum = weights.token_sort + weights.token_set + weights.jaro_winkler
    if abs(weight_sum - 1.0) > 1e-6:
        raise ValueError(f"matching.weights must sum to 1.0, got {weight_sum:.6f}")

    threshold = float(match_raw["threshold"])
    if not (0.0 <= threshold <= 1.0):
        raise ValueError(f"matching.threshold must be in [0.0, 1.0], got {threshold}")

    return SanctionsConfig(
        sources=raw["sources"],
        fetch=FetchConfig(
            timeout_seconds=float(fetch_raw["timeout_seconds"]),
            max_retries=int(fetch_raw["max_retries"]),
            backoff_seconds=float(fetch_raw["backoff_seconds"]),
        ),
        max_count_drift_ratio=float(raw["refresh_validation"]["max_count_drift_ratio"]),
        matching=MatchingConfig(
            threshold=threshold,
            max_hits=int(match_raw["max_hits"]),
            weights=weights,
            token_set_min_length_ratio=float(match_raw["token_set_min_length_ratio"]),
            token_set_max_lift=float(match_raw["token_set_max_lift"]),
            dob=DobConfig(
                exact_match_bonus=float(dob_raw["exact_match_bonus"]),
                year_match_bonus=float(dob_raw["year_match_bonus"]),
                mismatch_penalty=float(dob_raw["mismatch_penalty"]),
                year_tolerance=int(dob_raw["year_tolerance"]),
            ),
            blocking=BlockingConfig(
                max_candidates=int(block_raw["max_candidates"]),
                max_token_df=int(block_raw["max_token_df"]),
                max_trigram_df=int(block_raw["max_trigram_df"]),
            ),
        ),
        config_path=cfg_path,
    )

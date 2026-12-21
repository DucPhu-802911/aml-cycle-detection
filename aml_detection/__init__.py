"""Continuous AML typology detection library (in-memory DuckDB, zero Spark/Java).

Re-implements the three label-free research detectors (round-trip 2/3-hop cycles, ACH fan-out,
and ACH gather-scatter pass-through) for scheduled tenant monitoring.
"""
from .alerts import build_alerts
from .config import (
    DEFAULT_CONFIG_PATH,
    ISO_TO_MODEL_CURRENCY,
    DetectionConfig,
    currency_to_usd_rate,
    load_config,
    normalize_payment_format,
    resolve_local_tz,
)
from .detectors import (
    CycleDetection,
    DetectionResult,
    DetectionStats,
    FanOutDetection,
    PassThroughDetection,
    detect_all,
    detect_cycles,
    detect_typologies,
)
from .repo import PostgrestRepo, PsycopgRepo, Repo, RepoError, get_repo
from .runner import run_all_tenants, run_for_tenant

__all__ = [
    "CycleDetection",
    "DEFAULT_CONFIG_PATH",
    "DetectionConfig",
    "DetectionResult",
    "DetectionStats",
    "FanOutDetection",
    "ISO_TO_MODEL_CURRENCY",
    "PassThroughDetection",
    "PostgrestRepo",
    "PsycopgRepo",
    "Repo",
    "RepoError",
    "build_alerts",
    "currency_to_usd_rate",
    "detect_all",
    "detect_cycles",
    "detect_typologies",
    "get_repo",
    "load_config",
    "normalize_payment_format",
    "resolve_local_tz",
    "run_all_tenants",
    "run_for_tenant",
]

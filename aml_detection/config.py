"""Configuration, currency lookup, payment-format validation, and timezone helpers.

All USD conversion rates come strictly from ``pipeline.config.FX_TO_USD`` (never a 1.0 fallback).
Accepted payment formats come from ``pipeline.tx_features.PAYMENT_FORMATS``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from pipeline.config import FX_TO_USD
from pipeline.tx_features import PAYMENT_FORMATS

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "detection.yml"
MAX_WINDOW_HOURS = 31 * 24  # 744 hours (matches the 31-day RPC cap)

# ISO 4217 (and XBT for Bitcoin) -> canonical keys in pipeline.config.FX_TO_USD.
ISO_TO_MODEL_CURRENCY: dict[str, str] = {
    "USD": "US Dollar",
    "EUR": "Euro",
    "GBP": "UK Pound",
    "CHF": "Swiss Franc",
    "CAD": "Canadian Dollar",
    "AUD": "Australian Dollar",
    "ILS": "Shekel",
    "SAR": "Saudi Riyal",
    "BRL": "Brazil Real",
    "CNY": "Yuan",
    "MXN": "Mexican Peso",
    "INR": "Rupee",
    "RUB": "Ruble",
    "JPY": "Yen",
    "XBT": "Bitcoin",
    "VND": "VND",
}
assert set(ISO_TO_MODEL_CURRENCY.values()) <= set(FX_TO_USD), (
    "Every ISO currency alias must map to a key in pipeline.config.FX_TO_USD"
)

_FORMAT_BY_LOWER: dict[str, str] = {fmt.lower(): fmt for fmt in PAYMENT_FORMATS}


def currency_to_usd_rate(currency: str | None) -> float | None:
    """Return the fixed USD conversion rate from pipeline.config.FX_TO_USD, or None if unknown.

    Accepts either canonical FX_TO_USD names (e.g. 'US Dollar', 'VND') or ISO 4217 codes stored
    in PostgreSQL (e.g. 'USD', 'EUR', 'VND', 'XBT'). Never falls back to 1.0.
    """
    if not currency or not isinstance(currency, str):
        return None
    cur = currency.strip()
    if not cur:
        return None
    if cur in FX_TO_USD:
        return FX_TO_USD[cur]
    canonical = ISO_TO_MODEL_CURRENCY.get(cur)
    if canonical is not None:
        return FX_TO_USD[canonical]
    return None


def normalize_payment_format(payment_format: str | None) -> str | None:
    """Return the canonical payment format from pipeline.tx_features.PAYMENT_FORMATS, or None."""
    if not payment_format or not isinstance(payment_format, str):
        return None
    return _FORMAT_BY_LOWER.get(payment_format.strip().lower())


def resolve_local_tz(name: str | None = None) -> ZoneInfo:
    """Resolve a fixed-offset IANA time zone (no DST transitions).

    An explicit ``name`` wins. ``AML_LOCAL_TZ`` is only a fallback when no name is given: the env
    override is applied once, in :func:`load_config`, so a ``DetectionConfig`` carries the one zone
    that day grouping, dedupe keys and alert evidence all use.
    """
    tz_name = (name or os.environ.get("AML_LOCAL_TZ") or "Asia/Ho_Chi_Minh").strip()
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown time zone {tz_name!r}") from exc
    year = datetime.now(timezone.utc).year
    offsets = {
        datetime(year, month, 1, tzinfo=timezone.utc).astimezone(tz).utcoffset()
        for month in (1, 4, 7, 10)
    }
    if len(offsets) != 1:
        raise ValueError(
            f"Time zone {tz_name!r} observes daylight saving; use a fixed-offset zone."
        )
    return tz


@dataclass(frozen=True)
class DetectionConfig:
    """Thresholds and runtime parameters for continuous typology detection."""

    window_hours: int = 24
    fan_out_min_peers: int = 5
    pass_through_min_in: int = 3
    pass_through_min_out: int = 2
    hub_threshold: int | None = 1000
    since_hours: int = 72
    local_tz: str = "Asia/Ho_Chi_Minh"

    def __post_init__(self) -> None:
        if self.window_hours <= 0:
            raise ValueError("window_hours must be positive")
        if self.fan_out_min_peers < 1:
            raise ValueError("fan_out_min_peers must be >= 1")
        if self.pass_through_min_in < 1 or self.pass_through_min_out < 1:
            raise ValueError("pass_through thresholds must be >= 1")
        # 0 used to disable the hub filter silently; None is the only way to disable it.
        if self.hub_threshold is not None and (isinstance(self.hub_threshold, bool) or self.hub_threshold <= 0):
            raise ValueError("hub_threshold must be a positive integer, or None to disable the hub filter")
        if self.since_hours <= 0 or self.since_hours > MAX_WINDOW_HOURS:
            raise ValueError(f"since_hours must be between 1 and {MAX_WINDOW_HOURS}")
        resolve_local_tz(self.local_tz)


def load_config(path: str | Path | None = None) -> DetectionConfig:
    """Load DetectionConfig from a YAML file (default: config/detection.yml)."""
    cfg_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        loaded = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ValueError(f"{cfg_path} must contain a YAML mapping")
        raw = loaded

    tz_override = os.environ.get("AML_LOCAL_TZ", "").strip()
    local_tz = tz_override or str(raw.get("local_tz", "Asia/Ho_Chi_Minh"))
    hub_raw = raw.get("hub_threshold", 1000)
    hub_threshold = None if hub_raw is None else int(hub_raw)

    return DetectionConfig(
        window_hours=int(raw.get("window_hours", 24)),
        fan_out_min_peers=int(raw.get("fan_out_min_peers", 5)),
        pass_through_min_in=int(raw.get("pass_through_min_in", 3)),
        pass_through_min_out=int(raw.get("pass_through_min_out", 2)),
        hub_threshold=hub_threshold,
        since_hours=int(raw.get("since_hours", 72)),
        local_tz=local_tz,
    )

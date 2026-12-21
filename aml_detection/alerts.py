"""Format typology detections into deduplicated alert payloads for aml_upsert_alerts.

Dedupe keys are stable across overlapping trailing windows:
  - Cycle: sorted transaction external IDs (SHA-256 digest fallback if joined IDs exceed 256 chars).
  - Fan-out: account + local day.
  - Pass-through: account + local day.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from .config import DetectionConfig
from .detectors import DetectionResult

MAX_DEDUPE_KEY_LEN = 256


def cycle_dedupe_key(tx_ids: tuple[str, ...] | list[str]) -> str:
    """Stable dedupe key for a cycle, derived solely from its sorted transaction external IDs."""
    sorted_ids = sorted(str(t) for t in tx_ids)
    key = f"typology:cycle:{','.join(sorted_ids)}"
    # Joining with commas is only unambiguous when no id contains one ("a,b"+"c" vs "a"+"b,c").
    if len(key) <= MAX_DEDUPE_KEY_LEN and not any("," in t for t in sorted_ids):
        return key
    digest = hashlib.sha256(json.dumps(sorted_ids, separators=(",", ":")).encode("utf-8")).hexdigest()
    return f"typology:cycle:sha256:{digest}"


def fan_out_dedupe_key(account: str, day: str) -> str:
    """Stable dedupe key for an ACH fan-out alert: account + local day."""
    return f"typology:fan_out:{account}:{day}"


def pass_through_dedupe_key(account: str, day: str) -> str:
    """Stable dedupe key for an ACH pass-through alert: account + local day."""
    return f"typology:pass_through:{account}:{day}"


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("Timestamps must be timezone-aware")
    return dt.astimezone(timezone.utc).isoformat()


def build_alerts(
    result: DetectionResult,
    *,
    as_of: datetime,
    window_since: datetime,
    window_until: datetime,
    config: DetectionConfig,
) -> list[dict[str, Any]]:
    """Build aml_upsert_alerts payloads (source='typology') from a DetectionResult."""
    as_of_iso = _iso_utc(as_of)
    window_info = {
        "since": _iso_utc(window_since),
        "until": _iso_utc(window_until),
        "as_of": as_of_iso,
    }
    alerts: list[dict[str, Any]] = []

    for c in result.cycles:
        tx_ids = list(c.tx_ids)
        alerts.append(
            {
                "source": "typology",
                "dedupe_key": cycle_dedupe_key(tx_ids),
                "account": c.origin_account,
                "tx_external_ids": tx_ids,
                "score": None,
                "severity": "high",
                "reasons": [
                    f"{c.hops}-hop round-trip cycle returning to {c.origin_account} "
                    f"with max step gap {c.max_gap_hours:.2f}h (threshold <= {config.window_hours}h), "
                    f"total ${c.total_amount_usd:,.2f} USD across {len(tx_ids)} transactions"
                ],
                "evidence": {
                    "typology": f"ROUND_TRIP_{c.hops}HOP",
                    "hops": c.hops,
                    "accounts": list(c.accounts),
                    "tx_external_ids": tx_ids,
                    "tx_amounts_usd": c.tx_amounts_usd,
                    "total_amount_usd": c.total_amount_usd,
                    "max_gap_hours": c.max_gap_hours,
                    "start_ts": c.start_ts,
                    "end_ts": c.end_ts,
                    "thresholds": {
                        "window_hours": config.window_hours,
                        "hub_threshold": config.hub_threshold,
                    },
                    "window": window_info,
                },
                "as_of": as_of_iso,
            }
        )

    for fo in result.fan_out:
        tx_ids = list(fo.tx_ids)
        severity = "high" if fo.out_peers >= config.fan_out_min_peers * 2 else "medium"
        alerts.append(
            {
                "source": "typology",
                "dedupe_key": fan_out_dedupe_key(fo.account, fo.day),
                "account": fo.account,
                "tx_external_ids": tx_ids,
                "score": None,
                "severity": severity,
                "reasons": [
                    f"ACH fan-out from {fo.account} to {fo.out_peers} distinct recipients on {fo.day} "
                    f"(threshold >= {config.fan_out_min_peers}), "
                    f"total ${fo.amount_usd:,.2f} USD across {fo.tx_count} transactions"
                ],
                "evidence": {
                    "typology": "FAN_OUT",
                    "account": fo.account,
                    "day": fo.day,
                    "local_tz": config.local_tz,
                    "out_peers": fo.out_peers,
                    "tx_count": fo.tx_count,
                    "tx_external_ids": tx_ids,
                    "tx_amounts_usd": fo.tx_amounts_usd,
                    "total_amount_usd": fo.amount_usd,
                    "start_ts": fo.start_ts,
                    "end_ts": fo.end_ts,
                    "thresholds": {
                        "fan_out_min_peers": config.fan_out_min_peers,
                        "payment_format": "ACH",
                    },
                    "window": window_info,
                },
                "as_of": as_of_iso,
            }
        )

    for pt in result.pass_through:
        tx_ids = list(pt.tx_ids)
        alerts.append(
            {
                "source": "typology",
                "dedupe_key": pass_through_dedupe_key(pt.account, pt.day),
                "account": pt.account,
                "tx_external_ids": tx_ids,
                "score": None,
                "severity": "high",
                "reasons": [
                    f"ACH pass-through (gather-scatter) via {pt.account} on {pt.day}: "
                    f"{pt.in_peers} distinct senders (threshold >= {config.pass_through_min_in}) and "
                    f"{pt.out_peers} distinct recipients (threshold >= {config.pass_through_min_out}), "
                    f"total ${pt.amount_usd:,.2f} USD across {pt.tx_count} transactions"
                ],
                "evidence": {
                    "typology": "PASS_THROUGH",
                    "account": pt.account,
                    "day": pt.day,
                    "local_tz": config.local_tz,
                    "in_peers": pt.in_peers,
                    "out_peers": pt.out_peers,
                    "in_tx_count": pt.in_tx_count,
                    "out_tx_count": pt.out_tx_count,
                    "tx_count": pt.tx_count,
                    "in_amount_usd": pt.in_amount_usd,
                    "out_amount_usd": pt.out_amount_usd,
                    "total_amount_usd": pt.amount_usd,
                    "tx_external_ids": tx_ids,
                    "tx_amounts_usd": pt.tx_amounts_usd,
                    "start_ts": pt.start_ts,
                    "end_ts": pt.end_ts,
                    "thresholds": {
                        "pass_through_min_in": config.pass_through_min_in,
                        "pass_through_min_out": config.pass_through_min_out,
                        "payment_format": "ACH",
                    },
                    "window": window_info,
                },
                "as_of": as_of_iso,
            }
        )

    return alerts

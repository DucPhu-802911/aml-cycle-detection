"""Scheduled per-tenant continuous typology detection runner.

Point-in-time invariant:
  ``as_of`` is captured once at run start (UTC). Only transactions with
  ``window_since <= ts <= as_of`` AND ``received_at <= as_of`` are read, and every alert
  carries ``as_of`` as its point-in-time timestamp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from .alerts import build_alerts
from .config import MAX_WINDOW_HOURS, DetectionConfig, load_config
from .detectors import detect_all
from .repo import Repo

WINDOW_PAGE_SIZE = 1000  # <= PostgREST's 1000-row cap and RPC limit
ALERT_UPSERT_CHUNK = 500  # well within aml_upsert_alerts's 5000-alert limit


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        raise ValueError("as_of must be timezone-aware (UTC)")
    return dt.astimezone(timezone.utc)


def read_tenant_window(
    repo: Repo,
    tenant_id: str,
    window_since: datetime,
    window_until: datetime,
    received_by: datetime,
    page_size: int = WINDOW_PAGE_SIZE,
) -> list[dict[str, Any]]:
    """Fetch all transactions for a tenant in [window_since, window_until] with received_at <= received_by."""
    limit = max(1, min(int(page_size), WINDOW_PAGE_SIZE))
    rows: list[dict[str, Any]] = []
    before_ts: Any = None
    before_id: Any = None

    while True:
        page = (
            repo.call(
                "aml_read_tenant_window",
                {
                    "p_tenant_id": str(tenant_id),
                    "p_since": window_since,
                    "p_until": window_until,
                    "p_received_by": received_by,
                    "p_before_ts": before_ts,
                    "p_before_id": before_id,
                    "p_limit": limit,
                },
            )
            or []
        )
        if not page:
            break
        rows.extend(page)
        if len(page) < limit:
            break
        last = page[-1]
        before_ts = last["ts"]
        before_id = str(last["id"])

    return rows


def list_active_tenants(repo: Repo) -> list[str]:
    """Return active (non-disabled) tenant IDs via aml_list_active_tenants."""
    tenant_ids: list[str] = []
    after = None
    while True:  # keyset pages: PostgREST returns at most 1000 rows per call
        rows = repo.call("aml_list_active_tenants", {"p_after": after, "p_limit": 1000}) or []
        page = [str(r["id"]) if isinstance(r, dict) else str(r) for r in rows]
        tenant_ids.extend(page)
        if len(page) < 1000:
            return tenant_ids
        after = page[-1]


def _db_now(repo: Any) -> datetime:
    value = repo.call("aml_db_now", {})
    if isinstance(value, list):  # PostgREST may wrap a scalar
        value = value[0] if value else None
    if isinstance(value, dict):
        value = next(iter(value.values()))
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def run_for_tenant(
    repo: Repo,
    tenant_id: str,
    as_of: datetime | None = None,
    *,
    since_hours: int | None = None,
    config: DetectionConfig | None = None,
) -> dict[str, Any]:
    """Run all typology detectors for one tenant over the trailing window ending at ``as_of``.

    Persists deduplicated alerts via ``aml_upsert_alerts`` and logs one append-only run record
    via ``aml_record_detection_run``.
    """
    cfg = config or load_config()
    lookback_hours = cfg.since_hours if since_hours is None else int(since_hours)
    if lookback_hours <= 0 or lookback_hours > MAX_WINDOW_HOURS:
        raise ValueError(f"since_hours must be between 1 and {MAX_WINDOW_HOURS}")

    as_of_utc = _ensure_utc(as_of if as_of is not None else _db_now(repo))  # database clock, not the host clock
    window_until = as_of_utc
    window_since = as_of_utc - timedelta(hours=lookback_hours)
    tid = str(tenant_id)

    rows_read = 0
    rows_skipped = 0
    detections = 0
    alerts_created = 0
    alerts_existing = 0
    alerts_escalated = 0  # existing open alerts whose severity rose

    try:
        rows = read_tenant_window(
            repo,
            tenant_id=tid,
            window_since=window_since,
            window_until=window_until,
            received_by=as_of_utc,
        )
        rows_read = len(rows)

        result = detect_all(rows, cfg)
        rows_skipped = result.stats.rows_skipped
        detections = result.total_detections

        alert_payloads = build_alerts(
            result,
            as_of=as_of_utc,
            window_since=window_since,
            window_until=window_until,
            config=cfg,
        )

        created_ids: list[str] = []
        for i in range(0, len(alert_payloads), ALERT_UPSERT_CHUNK):
            chunk = alert_payloads[i : i + ALERT_UPSERT_CHUNK]
            res = repo.call(
                "aml_upsert_alerts",
                {"p_tenant_id": tid, "p_alerts": chunk},
            ) or {}
            created_ids.extend(str(aid) for aid in (res.get("created") or []))
            alerts_existing += int(res.get("existing") or 0)
            alerts_escalated += len(res.get("escalated") or [])
            # Each chunk commits on its own: keep the counters true even if a later chunk fails.
            alerts_created = len(created_ids)

        detections_by_typology = {
            "cycles_2hop": sum(1 for c in result.cycles if c.hops == 2),
            "cycles_3hop": sum(1 for c in result.cycles if c.hops == 3),
            "fan_out": len(result.fan_out),
            "pass_through": len(result.pass_through),
        }
        details = {
            **result.stats.to_dict(),
            "detections_by_typology": detections_by_typology,
            "alerts_existing": alerts_existing,
            "alerts_escalated": alerts_escalated,
            "thresholds": {
                "window_hours": cfg.window_hours,
                "fan_out_min_peers": cfg.fan_out_min_peers,
                "pass_through_min_in": cfg.pass_through_min_in,
                "pass_through_min_out": cfg.pass_through_min_out,
                "hub_threshold": cfg.hub_threshold,
            },
        }
        run_id = repo.call(
            "aml_record_detection_run",
            {
                "p_tenant_id": tid,
                "p_window_since": window_since,
                "p_window_until": window_until,
                "p_as_of": as_of_utc,
                "p_rows_read": rows_read,
                "p_rows_skipped": rows_skipped,
                "p_detections": detections,
                "p_alerts_created": alerts_created,
                "p_status": "ok",
                "p_details": details,
            },
        )
        return {
            "run_id": run_id,
            "tenant_id": tid,
            "window_since": window_since.isoformat(),
            "window_until": window_until.isoformat(),
            "as_of": as_of_utc.isoformat(),
            "rows_read": rows_read,
            "rows_skipped": rows_skipped,
            "skipped_unknown_currency": result.stats.skipped_unknown_currency,
            "skipped_non_ach": result.stats.skipped_non_ach,
            "skipped_unsupported_format": result.stats.skipped_unsupported_format,
            "skipped_self_transfer": result.stats.skipped_self_transfer,
            "skipped_hub_rows": result.stats.skipped_hub_rows,
            "detections": detections,
            "detections_by_typology": detections_by_typology,
            "alerts_created": alerts_created,
            "alerts_existing": alerts_existing,
            "alerts_escalated": alerts_escalated,
            "alert_ids": created_ids,
            "status": "ok",
            "elapsed_ms": round(result.stats.elapsed_ms, 2),
        }
    except Exception as exc:
        try:
            repo.call(
                "aml_record_detection_run",
                {
                    "p_tenant_id": tid,
                    "p_window_since": window_since,
                    "p_window_until": window_until,
                    "p_as_of": as_of_utc,
                    "p_rows_read": rows_read,
                    "p_rows_skipped": min(rows_skipped, rows_read),
                    "p_detections": detections,
                    "p_alerts_created": alerts_created,
                    "p_status": "error",
                    "p_details": {"error_type": type(exc).__name__},
                },
            )
        except Exception:
            pass
        raise


def run_all_tenants(
    repo: Repo,
    as_of: datetime | None = None,
    *,
    since_hours: int | None = None,
    config: DetectionConfig | None = None,
) -> list[dict[str, Any]]:
    """Run detection across every active tenant; returns per-tenant summaries."""
    as_of_utc = _ensure_utc(as_of if as_of is not None else _db_now(repo))  # database clock, not the host clock
    tenants = list_active_tenants(repo)
    summaries: list[dict[str, Any]] = []
    for tid in tenants:
        try:
            summaries.append(
                run_for_tenant(
                    repo,
                    tid,
                    as_of=as_of_utc,
                    since_hours=since_hours,
                    config=config,
                )
            )
        except Exception as exc:
            summaries.append(
                {
                    "tenant_id": tid,
                    "as_of": as_of_utc.isoformat(),
                    "status": "error",
                    "error_type": type(exc).__name__,
                }
            )
    return summaries

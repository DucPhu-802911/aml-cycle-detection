"""Scheduled continuous AML typology detection job.

Usage:
    python scripts/run_detection.py --since-hours 72
    python scripts/run_detection.py --since-hours 72 --tenant-id <uuid>

Reads configuration from config/detection.yml (override with --config).
Connects via AML_SUPABASE_URL + AML_SUPABASE_SERVICE_ROLE_KEY (PostgREST) or
AML_DATABASE_URL (direct PostgreSQL). Never prints credentials or secrets.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

# Ensure repository root is importable when invoked as `python scripts/run_detection.py`.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from aml_detection.config import DEFAULT_CONFIG_PATH, load_config  # noqa: E402
from aml_detection.repo import get_repo  # noqa: E402
from aml_detection.runner import _db_now, run_all_tenants, run_for_tenant  # noqa: E402


def _parse_as_of(value: str | None) -> datetime | None:
    # Omitted: None, so the runner takes as_of from the database clock (aml_db_now), never this host's.
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("--as-of must include a UTC offset (e.g. 2026-12-22T00:00:00Z)")
    return dt.astimezone(timezone.utc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run continuous AML typology detectors over trailing tenant windows."
    )
    parser.add_argument(
        "--since-hours",
        type=int,
        default=None,
        help="Trailing lookback window in hours (default from config/detection.yml, max 744).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        help="Path to YAML detection config (default: config/detection.yml).",
    )
    parser.add_argument(
        "--tenant-id",
        type=str,
        default=None,
        help="Optional single tenant UUID to run; runs all active tenants when omitted.",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Optional ISO-8601 UTC timestamp for point-in-time cutoff (defaults to the database clock, aml_db_now()).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = load_config(args.config)
    as_of = _parse_as_of(args.as_of)
    repo = get_repo()
    try:
        if as_of is None:
            as_of = _db_now(repo)  # one database-clock read shared by every tenant run and the output
        if args.tenant_id:
            summaries = [
                run_for_tenant(
                    repo,
                    args.tenant_id,
                    as_of=as_of,
                    since_hours=args.since_hours,
                    config=config,
                )
            ]
        else:
            summaries = run_all_tenants(
                repo,
                as_of=as_of,
                since_hours=args.since_hours,
                config=config,
            )
    finally:
        close = getattr(repo, "close", None)
        if callable(close):
            close()

    had_error = any(s.get("status") != "ok" for s in summaries)
    output = {
        "as_of": as_of.isoformat(),
        "since_hours": config.since_hours if args.since_hours is None else args.since_hours,
        "tenants_processed": len(summaries),
        "total_rows_read": sum(int(s.get("rows_read", 0)) for s in summaries),
        "total_rows_skipped": sum(int(s.get("rows_skipped", 0)) for s in summaries),
        "total_detections": sum(int(s.get("detections", 0)) for s in summaries),
        "total_alerts_created": sum(int(s.get("alerts_created", 0)) for s in summaries),
        "status": "error" if had_error else "ok",
        "runs": summaries,
    }
    print(json.dumps(output, indent=2, default=str))
    for s in summaries:
        if s.get("late_days_skipped"):
            print(f"::warning::tenant {s['tenant_id']}: {s['late_days_skipped']} older days of late transactions were "
                  "not swept (too many in one run); see docs/MONITORING.md section 4.")
    return 1 if had_error else 0


if __name__ == "__main__":
    raise SystemExit(main())

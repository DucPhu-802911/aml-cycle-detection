"""Screen the batches that the ingest queued for background sanctions screening.

Usage:
    python scripts/run_screening.py
    python scripts/run_screening.py --max-batches 20 --time-budget-seconds 600

Batches with more distinct counterparty names than AML_INLINE_SCREEN_MAX_NAMES are queued by the ingest
(sanctions.status = "pending"). This job claims them with a lease, screens them with the committed snapshot
(same code path as inline screening) and commits alerts and list versions. Safe to run repeatedly and from
several hosts at once. The hourly detection workflow runs it before detection.

Connects via AML_SUPABASE_URL + AML_SUPABASE_SERVICE_ROLE_KEY (PostgREST) or AML_DATABASE_URL (direct
PostgreSQL). Never prints credentials. Exit code 1 when any batch failed (it is retried by a later run).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from api.aml_service import screening_worker  # noqa: E402
from api.aml_service.repo import get_repo  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Screen batches queued for background sanctions screening.")
    p.add_argument("--max-batches", type=int, default=screening_worker.DEFAULT_MAX_BATCHES,
                   help=f"Stop after this many batches (default {screening_worker.DEFAULT_MAX_BATCHES}).")
    p.add_argument("--time-budget-seconds", type=float, default=screening_worker.DEFAULT_TIME_BUDGET_S,
                   help="Claim no new batch after this many seconds (default 1200).")
    p.add_argument("--lease-seconds", type=int, default=screening_worker.DEFAULT_LEASE_S,
                   help="Lease on a claimed batch; another worker may take it over after this (30-3600, default 900).")
    p.add_argument("--worker", type=str, default=None, help="Label recorded on claims (default: run id or host-pid).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.max_batches < 1:
        raise SystemExit("--max-batches must be at least 1")
    if not 30 <= args.lease_seconds <= 3600:
        raise SystemExit("--lease-seconds must be between 30 and 3600")
    repo = get_repo()
    try:
        summary = screening_worker.run(repo, max_batches=args.max_batches, time_budget_s=args.time_budget_seconds,
                                       lease_s=args.lease_seconds, worker=args.worker)
    finally:
        close = getattr(repo, "close", None)
        if callable(close):
            close()
    print(json.dumps(summary, indent=2, default=str))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())

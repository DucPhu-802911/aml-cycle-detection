"""Exit 1 when the scheduled jobs are failing silently, so that this workflow run turns red.

pg_cron starts the workflows on time, but when GitHub refuses (for example because the token expired) nothing in
GitHub shows it. GitHub's own late schedule still runs the hourly workflow, which ends with this check.
The same answer is served by GET /api/v1/health/jobs. See docs/MONITORING.md section 6.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from aml_detection.repo import get_repo  # noqa: E402
from api.aml_service.screening import with_snapshot_age  # noqa: E402


def main() -> int:
    repo = get_repo()
    try:
        health = with_snapshot_age(repo.call("aml_read_job_health", {}))
    finally:
        repo.close()
    for message in health["warnings"]:
        print(f"::warning::{message}")
    for message in health["failing"]:
        print(f"::error::{message}")
    print(f"Scheduled jobs: {health['status']}")
    return 1 if health["status"] == "failing" else 0


if __name__ == "__main__":
    raise SystemExit(main())

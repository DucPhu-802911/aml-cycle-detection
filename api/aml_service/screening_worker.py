"""Background sanctions screening of batches queued by the ingest (aml_defer_screening).

The worker claims one queued batch at a time with a lease (aml_claim_pending_screening), reads the rows the
batch stored, screens them with screening.screen_targets (the code path of inline screening: same snapshot
handling, dedupe keys and version record) and commits with aml_screen_commit, which also marks the batch
done. It stops after ``max_batches`` batches or ``time_budget_s`` seconds, whichever comes first.

Safe to run repeatedly and concurrently: a claimed batch is invisible to other workers until its lease
expires, a worker that dies leaves a lease that expires, and the first commit of a batch wins (a late
commit reports the recorded screening). A failure is recorded on the batch, which keeps its lease until it
expires, so the next run retries it.
"""
from __future__ import annotations

import os
import socket
import time
from typing import Any, Callable

from . import screening
from .repo import Repo

PAGE = 1_000  # <= PostgREST's default row cap
DEFAULT_MAX_BATCHES = 50
DEFAULT_TIME_BUDGET_S = 20 * 60
DEFAULT_LEASE_S = 15 * 60


def default_worker_label() -> str:
    run = os.environ.get("GITHUB_RUN_ID")
    return (f"gha-{run}" if run else f"{socket.gethostname()}-{os.getpid()}")[:128]


def batch_rows(repo: Repo, tenant_id: str, batch_id: str) -> list[dict[str, Any]]:
    """The batch's stored rows with a counterparty name, paged by external id."""
    out: list[dict[str, Any]] = []
    after = None
    while True:
        page = repo.call("aml_read_batch_names", {"p_tenant_id": tenant_id, "p_batch_id": batch_id,
                                                  "p_after": after, "p_limit": PAGE}) or []
        out.extend(page)
        if len(page) < PAGE:
            return out
        after = page[-1]["external_id"]


def screen_claimed(repo: Repo, tenant_id: str, batch_id: str) -> dict[str, Any]:
    """Screen one claimed batch exactly as the ingest request would have, and commit."""
    targets = batch_rows(repo, tenant_id, batch_id)
    received_at = repo.call("aml_batch_received_at", {"p_tenant_id": tenant_id, "p_batch_id": batch_id})
    as_of = received_at.isoformat() if hasattr(received_at, "isoformat") else str(received_at)
    return screening.screen_targets(repo, tenant_id, batch_id, targets, as_of)


def run(repo: Repo, *, max_batches: int = DEFAULT_MAX_BATCHES, time_budget_s: float = DEFAULT_TIME_BUDGET_S,
        lease_s: int = DEFAULT_LEASE_S, worker: str | None = None,
        clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    if max_batches < 1:
        raise ValueError("max_batches must be at least 1")
    if not 30 <= lease_s <= 3600:
        raise ValueError("lease_s must be between 30 and 3600")
    worker = worker or default_worker_label()
    started = clock()
    runs: list[dict[str, Any]] = []
    stopped = "queue_empty"
    while True:
        if len(runs) >= max_batches:
            stopped = "max_batches"
            break
        if clock() - started >= time_budget_s:
            stopped = "time_budget"
            break
        claimed = repo.call("aml_claim_pending_screening", {"p_limit": 1, "p_lease_seconds": lease_s,
                                                            "p_worker": worker}) or []
        if not claimed:
            break
        c = claimed[0]
        batch_id, tenant_id = str(c["batch_id"]), str(c["tenant_id"])
        t0 = clock()
        try:
            res = screen_claimed(repo, tenant_id, batch_id)
        except Exception as exc:  # noqa: BLE001 - recorded on the batch, retried by a later run
            message = f"{type(exc).__name__}: {exc}"[:500]
            try:
                repo.call("aml_record_screening_failure", {"p_batch_id": batch_id, "p_lease_token": str(c["lease_token"]),
                                                           "p_error": message})
            except Exception:  # noqa: BLE001 - the lease still expires
                pass
            runs.append({"batch_id": batch_id, "tenant_id": tenant_id, "status": "error",
                         "attempt": int(c["attempts"]), "error": type(exc).__name__})
            continue
        runs.append({"batch_id": batch_id, "tenant_id": tenant_id, "status": "ok", "attempt": int(c["attempts"]),
                     "names_screened": res.get("names_screened"), "hits": res.get("hits"),
                     "alerts_created": res.get("alerts_created"), "already_screened": res.get("already_screened"),
                     "list_versions": res.get("list_versions"), "seconds": round(clock() - t0, 3)})
    return {"worker": worker, "batches": len(runs), "screened": sum(r["status"] == "ok" for r in runs),
            "errors": sum(r["status"] == "error" for r in runs), "stopped": stopped,
            "seconds": round(clock() - started, 3), "runs": runs}

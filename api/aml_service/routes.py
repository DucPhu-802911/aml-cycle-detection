"""/api/v1 monitoring-service routes (tenant API keys)."""
from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from api.client_ip import limit_v1_calls
from api.scorer import SlidingWindowRateLimiter

from . import ingest as ingest_mod
from .repo import RepoError, get_repo

router = APIRouter(prefix="/api/v1", tags=["monitoring service"], dependencies=[Depends(limit_v1_calls)])

MAX_BODY_BYTES = 5 * 1024 * 1024
_KEY_RE = re.compile(r"^amlk_[A-Za-z0-9_]{6,16}_[A-Za-z0-9_-]{24,128}$")
_limiter = SlidingWindowRateLimiter(max_requests=60, window_seconds=60)


def _api_key(authorization: str | None, x_api_key: str | None) -> str:
    key = (x_api_key or "").strip()
    if not key and authorization and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    if not _KEY_RE.match(key):
        raise HTTPException(status_code=401, detail="A valid tenant API key is required (X-API-Key or Bearer).")
    return key


def _tenant_for(key: str) -> str:
    rows = get_repo().call("aml_resolve_api_key", {"p_key_sha256": hashlib.sha256(key.encode()).hexdigest()})
    if isinstance(rows, dict):
        rows = [rows]
    if not rows:
        raise HTTPException(status_code=401, detail="Unknown, revoked or disabled API key.")
    return str(rows[0]["tenant_id"])


async def _bounded_body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Body exceeds 5 MB.")
    total, chunks = 0, []
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Body exceeds 5 MB.")
        chunks.append(chunk)
    return b"".join(chunks)


async def _handle(request: Request, source: str, authorization: str | None, x_api_key: str | None,
                  idempotency_key: str | None) -> JSONResponse:
    key = _api_key(authorization, x_api_key)
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency-Key header is required.")
    # Authenticate before reading (up to 5 MB of) the body, then rate-limit the resolved key.
    try:
        tenant = await run_in_threadpool(_tenant_for, key)
    except RepoError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    allowed, retry_after = _limiter.check(hashlib.sha256(key.encode()).hexdigest()[:16])
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded.", headers={"Retry-After": str(retry_after)})
    raw = await _bounded_body(request)

    def work():
        rows = ingest_mod.parse_csv_payload(raw) if source == "csv" else ingest_mod.parse_json_payload(raw)
        return ingest_mod.ingest(get_repo(), tenant, idempotency_key, source, rows, datetime.now(timezone.utc))

    try:
        # Storage and model scoring are blocking: keep them off the event loop.
        status, body = await run_in_threadpool(work)
    except ingest_mod.IngestError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    except RepoError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return JSONResponse(status_code=status, content=body)


@router.get("/health/jobs")
def get_job_health():
    """Whether the scheduled jobs start and finish: 503 when they are failing, for uptime monitors. No tenant data."""
    from . import screening

    try:
        health = screening.with_snapshot_age(get_repo().call("aml_read_job_health", {}))
    except RepoError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return JSONResponse(status_code=503 if health["status"] == "failing" else 200, content=health,
                        headers={"Cache-Control": "no-store"})


@router.post("/transactions", status_code=201)
async def post_transactions(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None),
):
    """Ingest a JSON batch: a list of transactions or {"transactions": [...]}."""
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in ("application/json", ""):
        raise HTTPException(status_code=415, detail="Use application/json, or POST CSV to /api/v1/transactions/csv.")
    return await _handle(request, "api", authorization, x_api_key, idempotency_key)


@router.post("/transactions/csv", status_code=201)
async def post_transactions_csv(
    request: Request,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None),
):
    """Ingest a CSV batch (header row with the same field names as the JSON API)."""
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype not in ("text/csv", "application/csv", "text/plain"):
        raise HTTPException(status_code=415, detail="Use text/csv.")
    return await _handle(request, "csv", authorization, x_api_key, idempotency_key)


@router.get("/batches/{batch_id}/screening")
async def get_batch_screening(
    batch_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None),
):
    """Sanctions screening of one of the caller's batches: the recorded result, or "pending" while a large
    batch waits for the background worker."""
    from . import screening

    key = _api_key(authorization, x_api_key)
    try:
        batch = str(uuid.UUID(batch_id))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="batch not found for this tenant") from exc

    def work():
        tenant = _tenant_for(key)
        allowed, retry_after = _limiter.check(hashlib.sha256(key.encode()).hexdigest()[:16])
        if not allowed:
            raise HTTPException(status_code=429, detail="Rate limit exceeded.", headers={"Retry-After": str(retry_after)})
        return screening.screening_status(get_repo(), tenant, batch)

    try:
        body = await run_in_threadpool(work)
    except RepoError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
    return JSONResponse(status_code=200, content={"batch_id": batch, "sanctions": body})

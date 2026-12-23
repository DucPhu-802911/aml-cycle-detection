"""FastAPI app serving the cycle-detection results.

    uvicorn api.main:app --reload
"""
import csv
import io
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import db, scorer, service
from .client_ip import client_ip
from .http_headers import CorsByPath, SecurityHeaders


@asynccontextmanager
async def lifespan(_app):
    db.init()
    scorer.init_model(db.DATA_DIR)
    yield


app = FastAPI(title="AML Round-Trip Detection API", version="1.1.0", lifespan=lifespan)

# Monitoring service (tenant API keys, persistent ingestion): /api/v1/*
from .aml_service.routes import router as _service_router  # noqa: E402

app.include_router(_service_router)
from .aml_service.cases import router as _cases_router  # noqa: E402

app.include_router(_cases_router)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(CorsByPath)
app.add_middleware(SecurityHeaders)

# service.SORTS; Literal makes an unknown value a 422 and documents the choices in OpenAPI.
CycleSort = Literal["risk_score_pit", "risk_score_batch", "start_ts", "end_ts", "duration_h", "amount_usd", "hops",
                    "account_cycles_pit", "account_cycles_batch", "max_gap_h"]
Window = Query(24, ge=1, le=72, description="Max hours between two consecutive steps")


@app.get("/api/health")
def health():
    return {"status": "ok", "cycles": db.scalar("SELECT count(*) FROM cycles")}


@app.get("/api/overview")
def overview(window: float = Window):
    return service.overview(window)


@app.get("/api/sensitivity")
def sensitivity():
    return service.sensitivity()


def _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount_usd, day, laundering, q):
    return {"window": window, "hops": hops, "min_score": min_score, "score_mode": score_mode,
            "payment_format": payment_format, "currency": currency, "min_amount_usd": min_amount_usd,
            "day": day, "laundering": laundering, "q": q}


@app.get("/api/cycles")
def cycles(window: float = Window, hops: int | None = Query(None, ge=2, le=3),
           min_score: int | None = Query(None, ge=0, le=100), score_mode: str = Query("pit", pattern="^(pit|batch)$"),
           payment_format: str | None = None, currency: str | None = None,
           min_amount_usd: float | None = Query(None, ge=0), day: date | None = None,
           laundering: Literal["true", "false"] | None = None,
           q: str | None = None, page: int = Query(1, ge=1, le=1_000_000), page_size: int = Query(20, ge=1, le=200),
           sort: CycleSort = "risk_score_pit", order: Literal["asc", "desc"] = "desc"):
    f = _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount_usd, day, laundering, q)
    return service.list_cycles(f, page, page_size, sort, order)


@app.get("/api/cycles/export.csv")
def cycles_csv(window: float = Window, hops: int | None = Query(None, ge=2, le=3),
               min_score: int | None = Query(None, ge=0, le=100), score_mode: str = Query("pit", pattern="^(pit|batch)$"),
               payment_format: str | None = None, currency: str | None = None,
               min_amount_usd: float | None = Query(None, ge=0), day: date | None = None,
               laundering: Literal["true", "false"] | None = None,
               q: str | None = None, sort: CycleSort = "risk_score_pit", order: Literal["asc", "desc"] = "desc"):
    f = _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount_usd, day, laundering, q)
    data = service.list_cycles(f, 1, 100_000, sort, order)["rows"]
    buf = io.StringIO()
    if data:
        w = csv.DictWriter(buf, fieldnames=list(data[0].keys()))
        w.writeheader()
        for r in data:
            w.writerow({k: (" > ".join(v) if isinstance(v, list) else v) for k, v in r.items()})
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f"attachment; filename=cycles_{int(window)}h.csv"})


@app.get("/api/cycles/facets")
def facets():
    return service.cycle_facets()


@app.get("/api/cycles/{cycle_id}")
def cycle(cycle_id: str):
    r = service.cycle_detail(cycle_id)
    if r is None:
        raise HTTPException(404, "cycle not found")
    return r


@app.get("/api/accounts/search")
def account_search(q: str = Query(..., min_length=2), limit: int = Query(20, ge=1, le=200),
                   offset: int = Query(0, ge=0, le=1_000_000)):
    return service.search_accounts(q, limit, offset)


@app.get("/api/accounts/top")
def account_top():
    return service.top_accounts()


@app.get("/api/accounts/{account}")
def account(account: str, window: float = Window):
    r = service.account_detail(account, window)
    if r is None:
        raise HTTPException(404, "account not found (only accounts that appear in a cycle are published)")
    return r


@app.get("/api/alerts")
def alerts(window: float = Window, limit: int = Query(300, ge=1, le=2000)):
    return service.alert_queue(window, limit)


@app.get("/api/pipeline")
def pipeline():
    return service.pipeline_info()


@app.get("/api/patterns/coverage")
def patterns():
    return service.pattern_coverage()


@app.get("/api/typologies")
def typologies(typology: Literal["FAN_OUT", "PASS_THROUGH"] | None = None, limit: int = Query(150, ge=1, le=500),
               offset: int = Query(0, ge=0, le=1_000_000)):
    return service.typologies(typology, limit, offset)


@app.get("/api/model/eval")
def model_eval():
    if not db.MODEL_EVAL:
        raise HTTPException(404, "model evaluation report not available")
    return db.MODEL_EVAL


_SCORE_TEMPLATE_CSV = """timestamp,from_bank,from_account,to_bank,to_account,amount_paid,payment_currency,amount_received,receiving_currency,payment_format,tx_id,is_history
2022-09-08 09:00,010,80001001,020,80002001,4500.00,US Dollar,4500.00,US Dollar,ACH,HIST-001,true
2022-09-08 10:15,020,80002001,030,80003001,4450.00,US Dollar,4450.00,US Dollar,ACH,HIST-002,true
2022-09-09 08:30,010,80001001,020,80002001,9800.00,US Dollar,9800.00,US Dollar,ACH,TX-1001,false
2022-09-09 09:05,020,80002001,010,80001001,9650.00,US Dollar,9650.00,US Dollar,ACH,TX-1002,false
2022-09-09 09:40,020,80002001,040,80004001,3100.00,US Dollar,3100.00,US Dollar,ACH,TX-1003,false
2022-09-09 11:20,050,80005001,050,80005002,125.50,Euro,125.50,Euro,Credit Card,TX-1004,false
2022-09-05 08:00,070,80007001,060,80006001,14000.00,US Dollar,14000.00,US Dollar,ACH,HIST-003,true
2022-09-05 18:00,060,80006001,170,80017001,13300.00,US Dollar,13300.00,US Dollar,ACH,HIST-004,true
2022-09-05 19:40,071,80007002,060,80006001,14182.00,US Dollar,14182.00,US Dollar,ACH,HIST-005,true
2022-09-06 05:40,060,80006001,171,80017002,13446.30,US Dollar,13446.30,US Dollar,ACH,HIST-006,true
2022-09-06 07:20,072,80007003,060,80006001,14364.00,US Dollar,14364.00,US Dollar,ACH,HIST-007,true
2022-09-06 17:20,060,80006001,172,80017003,13592.60,US Dollar,13592.60,US Dollar,ACH,HIST-008,true
2022-09-06 19:00,073,80007004,060,80006001,14546.00,US Dollar,14546.00,US Dollar,ACH,HIST-009,true
2022-09-07 05:00,060,80006001,173,80017004,13738.90,US Dollar,13738.90,US Dollar,ACH,HIST-010,true
2022-09-07 06:40,074,80007005,060,80006001,14728.00,US Dollar,14728.00,US Dollar,ACH,HIST-011,true
2022-09-07 16:40,060,80006001,174,80017005,13885.20,US Dollar,13885.20,US Dollar,ACH,HIST-012,true
2022-09-07 18:20,075,80007006,060,80006001,14910.00,US Dollar,14910.00,US Dollar,ACH,HIST-013,true
2022-09-08 04:20,060,80006001,175,80017006,14031.50,US Dollar,14031.50,US Dollar,ACH,HIST-014,true
2022-09-08 06:00,076,80007007,060,80006001,15092.00,US Dollar,15092.00,US Dollar,ACH,HIST-015,true
2022-09-08 16:00,060,80006001,176,80017007,14177.80,US Dollar,14177.80,US Dollar,ACH,HIST-016,true
2022-09-08 17:40,077,80007008,060,80006001,15274.00,US Dollar,15274.00,US Dollar,ACH,HIST-017,true
2022-09-09 03:40,060,80006001,177,80017008,14324.10,US Dollar,14324.10,US Dollar,ACH,HIST-018,true
2022-09-09 15:20,060,80006001,199,80019001,13300.00,US Dollar,13300.00,US Dollar,ACH,TX-1005,false
"""


@app.get("/api/score/template.csv")
def score_template_csv():
    return Response(
        content=_SCORE_TEMPLATE_CSV,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=aml_score_template.csv"},
    )


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Payload exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
                )
        except ValueError:
            pass

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"Payload exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/api/score")
async def score_endpoint(request: Request):
    """Stateless transaction scoring (JSON array/object or CSV, <= 5 MB, <= 20,000 rows)."""
    allowed, retry_after = scorer.rate_limiter.check(client_ip(request))
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded for /api/score. Please retry shortly.",
            headers={"Retry-After": str(retry_after)},
        )

    model = scorer.get_model(db.DATA_DIR)
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()

    if ctype == "multipart/form-data":
        # Enforce MAX_UPLOAD_BYTES + 64 KiB on raw body stream (including chunked requests) before form()
        raw_body = await _read_bounded_body(request, scorer.MAX_UPLOAD_BYTES + 65_536)
        body_sent = False

        async def _bounded_receive():
            nonlocal body_sent, raw_body
            if not body_sent:
                body_sent = True
                data = raw_body
                raw_body = b""
                return {"type": "http.request", "body": data, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        bounded_request = Request(request.scope, _bounded_receive)
        form = await bounded_request.form()
        try:
            up_file = form.get("file")
            if up_file is None or not hasattr(up_file, "read"):
                raise HTTPException(status_code=422, detail="Multipart upload must include a 'file' CSV field.")
            raw_main = await up_file.read(scorer.MAX_UPLOAD_BYTES + 1)
            if len(raw_main) > scorer.MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail="Uploaded CSV exceeds 5 MB limit.")
            hist_rows: list[dict] = []
            up_hist = form.get("history_file")
            if up_hist is not None and hasattr(up_hist, "read"):
                remaining = scorer.MAX_UPLOAD_BYTES - len(raw_main)
                raw_hist = await up_hist.read(remaining + 1)
                if len(raw_hist) > remaining:
                    raise HTTPException(status_code=413, detail="Combined CSV files exceed 5 MB limit.")
                if raw_hist.strip():
                    hist_rows = scorer.parse_csv_bytes(raw_hist, "history")
            tx_rows = scorer.parse_csv_bytes(raw_main)
        finally:
            await form.close()
    elif ctype in ("text/csv", "text/plain", "application/csv", "application/vnd.ms-excel"):
        raw = await _read_bounded_body(request, scorer.MAX_UPLOAD_BYTES)
        tx_rows = scorer.parse_csv_bytes(raw)
        hist_rows = []
    elif ctype == "application/json" or ctype == "":
        raw = await _read_bounded_body(request, scorer.MAX_UPLOAD_BYTES)
        tx_rows, hist_rows = scorer.parse_json_bytes(raw)
    else:
        raise HTTPException(
            status_code=415,
            detail=f"Unsupported Content-Type {ctype!r}. Use application/json, text/csv, or multipart/form-data.",
        )

    payload = scorer.score_transactions(tx_rows, hist_rows, model)
    return JSONResponse(content=payload, headers={"Cache-Control": "no-store"})


# JSON encoder fallbacks for DuckDB values
from fastapi.encoders import ENCODERS_BY_TYPE  # noqa: E402

ENCODERS_BY_TYPE[datetime] = lambda v: v.strftime("%Y-%m-%d %H:%M")
ENCODERS_BY_TYPE[date] = lambda v: v.isoformat()

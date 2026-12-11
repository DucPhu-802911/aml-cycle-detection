"""FastAPI app serving the cycle-detection results.

    uvicorn api.main:app --reload
"""
import csv
import io
import os
from contextlib import asynccontextmanager
from datetime import date, datetime

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import StreamingResponse

from . import db, service


@asynccontextmanager
async def lifespan(_app):
    db.init()
    yield


app = FastAPI(title="AML Round-Trip Detection API", version="1.0.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["GET"], allow_headers=["*"],
)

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


def _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount, day, laundering, q):
    return {"window": window, "hops": hops, "min_score": min_score, "score_mode": score_mode,
            "payment_format": payment_format, "currency": currency, "min_amount": min_amount,
            "day": day, "laundering": laundering, "q": q}


@app.get("/api/cycles")
def cycles(window: float = Window, hops: int | None = Query(None, ge=2, le=3),
           min_score: int | None = None, score_mode: str = Query("pit", pattern="^(pit|batch)$"),
           payment_format: str | None = None, currency: str | None = None,
           min_amount: float | None = None, day: str | None = None, laundering: str | None = None,
           q: str | None = None, page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=200),
           sort: str = "risk_score_pit", order: str = "desc"):
    f = _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount, day, laundering, q)
    return service.list_cycles(f, page, page_size, sort, order)


@app.get("/api/cycles/export.csv")
def cycles_csv(window: float = Window, hops: int | None = Query(None, ge=2, le=3),
               min_score: int | None = None, score_mode: str = Query("pit", pattern="^(pit|batch)$"),
               payment_format: str | None = None, currency: str | None = None,
               min_amount: float | None = None, day: str | None = None, laundering: str | None = None,
               q: str | None = None, sort: str = "risk_score_pit", order: str = "desc"):
    f = _filters(window, hops, min_score, score_mode, payment_format, currency, min_amount, day, laundering, q)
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
def account_search(q: str = Query(..., min_length=2)):
    return service.search_accounts(q)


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
def typologies(typology: str | None = None, limit: int = Query(150, ge=1, le=500)):
    return service.typologies(typology, limit)


# JSON encoder fallbacks for DuckDB values
from fastapi.encoders import ENCODERS_BY_TYPE  # noqa: E402

ENCODERS_BY_TYPE[datetime] = lambda v: v.strftime("%Y-%m-%d %H:%M")
ENCODERS_BY_TYPE[date] = lambda v: v.isoformat()

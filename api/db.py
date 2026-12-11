"""DuckDB access layer. The processed Parquet files (~3.5 MB) are loaded into an in-memory database at
start-up, so every request is a local SQL query (no Spark, no network)."""
import json
import os
import threading

import duckdb

DATA_DIR = os.environ.get("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data", "processed"))
TABLES = [
    "cycles",
    "cycle_edges",
    "account_transactions",
    "accounts",
    "baseline_rank",
    "daily",
    "payment_formats",
    "patterns",
    "typology_alerts",
    "typology_summary",
]

_con: duckdb.DuckDBPyConnection | None = None
_lock = threading.Lock()
META: dict = {}
BENCHMARK: dict = {}
MODEL_EVAL: dict = {}


def init():
    global _con, META, BENCHMARK, MODEL_EVAL
    d = os.path.abspath(DATA_DIR).replace("\\", "/")
    con = duckdb.connect(":memory:")
    loaded: set[str] = set()
    for t in TABLES:
        p = f"{d}/{t}.parquet"
        if os.path.exists(p):
            con.execute(f"CREATE TABLE {t} AS SELECT * FROM read_parquet('{p}')")
            loaded.add(t)
    if "cycle_edges" in loaded:
        con.execute("CREATE INDEX idx_ce_key ON cycle_edges(cycle_key)")
    if "account_transactions" in loaded:
        con.execute("CREATE INDEX idx_at_src ON account_transactions(src)")
        con.execute("CREATE INDEX idx_at_dst ON account_transactions(dst)")
    _con = con
    with open(f"{d}/pipeline_meta.json", encoding="utf-8") as f:
        META = json.load(f)
    bench = f"{d}/benchmark.json"
    if os.path.exists(bench):
        with open(bench, encoding="utf-8") as f:
            BENCHMARK = json.load(f)
    model_eval_path = f"{d}/model_eval.json"
    if os.path.exists(model_eval_path):
        with open(model_eval_path, encoding="utf-8") as f:
            MODEL_EVAL = json.load(f)
    else:
        MODEL_EVAL = {}


def query(sql: str, params: list | None = None) -> list[dict]:
    """Run a parameterized query and return rows as dicts (one cursor per call: thread safe)."""
    with _lock:
        cur = _con.cursor()
    cur.execute(sql, params or [])
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def scalar(sql: str, params: list | None = None):
    rows = query(sql, params)
    return next(iter(rows[0].values())) if rows else None

"""Analytics served by the API. All functions are pure SQL over the in-memory DuckDB tables.

Key idea: cycles were searched once at 72h and store their largest step gap, so the cycle set of
any window W (1..72h) is `max_gap_h <= W` and every metric below is recomputed live for W.
"""
from pipeline.config import fx_case_sql
from pipeline.scoring import (
    BAND_HIGH,
    BAND_MEDIUM,
    DEFAULT_SCORE_MODE,
    REPEAT_MIN_CYCLES,
    score_column,
    scoring_rules_metadata,
)

from . import db

LABEL_NOTE = "Labels come from the synthetic dataset and are used only to evaluate the rule."


# USD value of one cycle_edges row `e`, as in pipeline/run.py::round_trip_transactions.
_EDGE_USD = f"e.amount_paid * ({fx_case_sql('e.currency_paid')})"


def _base_rate():
    m = db.META
    return m["clean_laundering"] / m["clean_rows"]


def window_metrics(w: float) -> dict:
    """Transaction-level evaluation of the cycle rule at window w vs. the amount baseline."""
    m = db.META
    r = db.query("""
        WITH c AS (SELECT cycle_key, hops, is_laundering FROM cycles WHERE max_gap_h <= ?),
        tx AS (SELECT DISTINCT e.tx_id, e.label FROM cycle_edges e JOIN c USING (cycle_key))
        SELECT
          (SELECT count(*) FROM c WHERE hops = 2)                         AS cycles2,
          (SELECT count(*) FROM c WHERE hops = 3)                         AS cycles3,
          (SELECT count(*) FROM c WHERE hops = 2 AND is_laundering)       AS laundering2,
          (SELECT count(*) FROM c WHERE hops = 3 AND is_laundering)       AS laundering3,
          (SELECT count(*) FROM tx)                                       AS flagged,
          (SELECT coalesce(sum(label), 0) FROM tx)                        AS true_pos
    """, [w])[0]
    flagged, tp = r["flagged"], int(r["true_pos"])
    base_tp = int(db.scalar("SELECT coalesce(sum(label), 0) FROM baseline_rank WHERE rank <= ?", [flagged]) or 0)
    prec = tp / flagged if flagged else 0.0
    base_prec = base_tp / flagged if flagged else 0.0
    return {
        "window_hours": w, **{k: int(v) for k, v in r.items()},
        "precision": prec, "recall": tp / m["clean_laundering"], "lift": prec / _base_rate(),
        "baseline_true_pos": base_tp, "baseline_precision": base_prec,
        "baseline_recall": base_tp / m["clean_laundering"],
        "vs_baseline": prec / base_prec if base_prec else None,
    }


def overview(w: float) -> dict:
    m = db.META
    daily = db.query("""
        SELECT d.day, d.transactions, d.laundering,
               count(c.cycle_key) AS cycles,
               coalesce(sum(c.is_laundering::INT), 0) AS laundering_cycles
        FROM daily d LEFT JOIN cycles c ON c.start_day = d.day AND c.max_gap_h <= ?
        GROUP BY ALL ORDER BY d.day
    """, [w])
    formats = db.query("SELECT * FROM payment_formats ORDER BY transactions DESC")
    patterns = db.query("""
        SELECT pt AS pattern_type, count(*) AS cycles
        FROM (SELECT unnest(pattern_types) AS pt FROM cycles WHERE max_gap_h <= ? AND is_laundering)
        GROUP BY 1 ORDER BY 2 DESC, 1
    """, [w])
    featured = db.scalar("""
        SELECT cycle_id FROM cycles
        WHERE max_gap_h <= ? AND hops = 3 AND is_laundering
        ORDER BY risk_score_pit DESC, risk_score_batch DESC, duration_h ASC, cycle_id
        LIMIT 1
    """, [w]) or db.scalar(
        "SELECT cycle_id FROM cycles WHERE max_gap_h <= ? ORDER BY risk_score_pit DESC, cycle_id LIMIT 1", [w]
    )
    typology_rows = db.query("SELECT * FROM typology_summary")
    pit_holdout = db.query("""
        WITH c AS (SELECT cycle_id, is_laundering, risk_score_batch, risk_score_pit, end_ts
                   FROM cycles WHERE max_gap_h <= ? AND start_day <> ?),
        rb AS (SELECT is_laundering, row_number() OVER (ORDER BY risk_score_batch DESC, end_ts, cycle_id) AS k FROM c),
        rp AS (SELECT is_laundering, row_number() OVER (ORDER BY risk_score_pit DESC, end_ts, cycle_id) AS k FROM c)
        SELECT
            (SELECT avg(is_laundering::INT) FROM rb WHERE k <= 200) AS batch_p200,
            (SELECT avg(is_laundering::INT) FROM rp WHERE k <= 200) AS pit_p200,
            (SELECT avg(is_laundering::INT) FROM c) AS random_base,
            (SELECT least(200, count(*)) FROM c) AS top_k
    """, [w, m["params"]["dev_day"]])[0]
    # Cycles share transactions, so money is summed over distinct transactions, never over cycles.
    pit_holdout |= db.query(f"""
        WITH tx AS (SELECT DISTINCT e.tx_id, e.label, {_EDGE_USD} AS usd
                    FROM cycle_edges e JOIN cycles c USING (cycle_key) WHERE c.max_gap_h <= ?)
        SELECT coalesce(sum(usd), 0) AS usd_flagged,
               coalesce(sum(usd) FILTER (WHERE label = 1), 0) AS usd_laundering FROM tx
    """, [w])[0]
    return {
        "dataset": m["dataset"], "time_range": m["time_range"], "params": m["params"],
        "raw_rows": m["raw_rows"], "clean_rows": m["clean_rows"], "clean_laundering": m["clean_laundering"],
        "accounts": m["accounts_in_clean_data"], "base_rate": _base_rate(),
        "metrics": window_metrics(w), "daily": daily, "payment_formats": formats,
        "laundering_cycle_patterns": patterns, "featured_cycle_id": featured,
        "typologies": typology_rows, "pit_summary": pit_holdout,
        "note": LABEL_NOTE,
    }


def sensitivity() -> list[dict]:
    hours = [1, 2, 3, 4, 6, 8, 10, 12, 16, 20, 24, 30, 36, 42, 48, 54, 60, 66, 72]
    return [window_metrics(h) for h in hours]


SORTS = {
    "risk_score_pit", "risk_score_batch", "start_ts", "end_ts", "duration_h",
    "amount_usd", "hops", "account_cycles_pit", "account_cycles_batch", "max_gap_h",
}


def _account_key(q: str) -> str:
    """The graphs label accounts "number\u00b7bank"; turn that back into the key bank_number."""
    number, dot, bank = q.strip().partition("\u00b7")
    return f"{bank.strip()}_{number.strip()}" if dot else q.strip()


def _cycle_filters(f: dict) -> tuple[str, list]:
    where, params = ["max_gap_h <= ?"], [f.get("window", 24)]
    score_col = score_column(f.get("score_mode") or DEFAULT_SCORE_MODE)
    if f.get("hops"):
        where.append("hops = ?"); params.append(int(f["hops"]))
    if f.get("min_score") is not None:
        where.append(f"{score_col} >= ?"); params.append(int(f["min_score"]))
    if f.get("payment_format"):
        where.append("list_contains(payment_formats, ?)"); params.append(f["payment_format"])
    if f.get("currency"):
        where.append("currency_out = ?"); params.append(f["currency"])
    if f.get("min_amount_usd") is not None:  # amounts are in 15 currencies: only their USD value compares
        where.append("amount_usd >= ?"); params.append(float(f["min_amount_usd"]))
    if f.get("day"):
        where.append("start_day = ?"); params.append(f["day"])
    if f.get("laundering") in ("true", "false"):
        where.append("is_laundering = ?"); params.append(f["laundering"] == "true")
    if f.get("q"):  # an account matches by its key (bank_number) or by the number alone, as tables show it
        q = _account_key(f["q"])
        where.append("(cycle_id ILIKE ? OR len(list_filter(path, "
                     "lambda a: upper(a) = upper(?) OR upper(split_part(a, '_', 2)) = upper(?))) > 0)")
        params += [f"%{q}%", q, q]
    return " AND ".join(where), params


def list_cycles(f: dict, page: int, page_size: int, sort: str, order: str) -> dict:
    where, params = _cycle_filters(f)
    default_sort = score_column(DEFAULT_SCORE_MODE)
    sort = sort if sort in SORTS else default_sort
    order = "ASC" if order == "asc" else "DESC"
    total = db.scalar(f"SELECT count(*) FROM cycles WHERE {where}", params)
    rows = db.query(f"""
        SELECT cycle_id, hops, origin, path, start_ts, end_ts, duration_h, max_gap_h, amount_out,
               currency_out, amount_usd, amount_back, currency_back, return_ratio, payment_formats,
               account_cycles_pit, account_cycles_batch, risk_score_pit, risk_score_batch,
               is_laundering, pattern_types
        FROM cycles WHERE {where}
        ORDER BY {sort} {order}, end_ts, cycle_id LIMIT ? OFFSET ?
    """, params + [page_size, (page - 1) * page_size])
    return {"total": total, "page": page, "page_size": page_size, "rows": rows}


def cycle_facets() -> dict:
    return {
        "payment_formats": [r["f"] for r in db.query(
            "SELECT DISTINCT unnest(payment_formats) AS f FROM cycles ORDER BY 1")],
        "currencies": [r["c"] for r in db.query(
            "SELECT currency_out AS c, count(*) n FROM cycles GROUP BY 1 ORDER BY 2 DESC, 1")],
        "days": [r["d"] for r in db.query("SELECT DISTINCT start_day AS d FROM cycles ORDER BY 1")],
    }


def cycle_detail(cycle_id: str) -> dict | None:
    rows = db.query("SELECT * FROM cycles WHERE cycle_id = ?", [cycle_id])
    if not rows:
        return None
    c = rows[0]
    steps = db.query("""
        SELECT e.step, e.tx_id::VARCHAR AS tx_id, e.src, e.dst, e.ts, e.gap_h, e.amount_paid,
               e.currency_paid, e.amount_received, e.currency_received, e.payment_format, e.label,
               s.bank_name AS src_bank, s.entity_name AS src_entity,
               d.bank_name AS dst_bank, d.entity_name AS dst_entity
        FROM cycle_edges e
        LEFT JOIN accounts s ON s.account = e.src
        LEFT JOIN accounts d ON d.account = e.dst
        WHERE e.cycle_key = ? ORDER BY e.step
    """, [c["cycle_key"]])
    related = db.query("""
        SELECT cycle_id, hops, start_ts, end_ts, risk_score_pit, risk_score_batch, is_laundering, max_gap_h
        FROM cycles WHERE cycle_id <> ? AND len(list_intersect(path, ?)) > 0
        ORDER BY end_ts, cycle_id LIMIT 50
    """, [cycle_id, c["path"]])
    return {"cycle": c, "steps": steps, "related": related}


def search_accounts(q: str, limit: int = 20, offset: int = 0) -> list[dict]:
    """One page of matches; every row carries `total_matches`, so the UI can say when there are more."""
    q = _account_key(q)
    primary_col = score_column(DEFAULT_SCORE_MODE)
    return db.query(f"""
        SELECT a.account, a.bank_name, a.entity_name, a.out_degree, a.in_degree,
               (SELECT count(*) FROM cycles c WHERE list_contains(c.path, a.account) AND c.max_gap_h <= 24) AS cycles_24h,
               (SELECT max({primary_col}) FROM cycles c WHERE list_contains(c.path, a.account) AND c.max_gap_h <= 24) AS max_risk,
               (SELECT max(risk_score_pit) FROM cycles c WHERE list_contains(c.path, a.account) AND c.max_gap_h <= 24) AS max_risk_pit,
               (SELECT max(risk_score_batch) FROM cycles c WHERE list_contains(c.path, a.account) AND c.max_gap_h <= 24) AS max_risk_batch,
               count(*) OVER () AS total_matches
        FROM accounts a
        WHERE a.account ILIKE ? OR a.entity_name ILIKE ? OR a.bank_name ILIKE ?
        ORDER BY max_risk_pit DESC NULLS LAST, cycles_24h DESC, a.account LIMIT ? OFFSET ?
    """, [f"%{q}%"] * 3 + [limit, offset])


def top_accounts(limit: int = 12) -> list[dict]:
    primary_col = score_column(DEFAULT_SCORE_MODE)
    return db.query(f"""
        WITH x AS (
            SELECT unnest(path) AS account, {primary_col} AS primary_risk,
                   risk_score_pit, risk_score_batch, is_laundering
            FROM cycles WHERE max_gap_h <= 24
        )
        SELECT x.account, a.bank_name, a.entity_name, count(*) AS cycles_24h,
               max(primary_risk) AS max_risk,
               max(risk_score_pit) AS max_risk_pit,
               max(risk_score_batch) AS max_risk_batch
        FROM x JOIN accounts a USING (account) GROUP BY ALL
        ORDER BY cycles_24h DESC, max_risk_pit DESC, x.account LIMIT ?
    """, [limit])


def account_detail(account: str, w: float) -> dict | None:
    info = db.query("SELECT * FROM accounts WHERE account = ?", [account])
    if not info:
        return None
    primary_col = score_column(DEFAULT_SCORE_MODE)
    cycles = db.query("""
        SELECT cycle_id, hops, path, start_ts, end_ts, duration_h, max_gap_h, amount_out, currency_out,
               amount_usd, account_cycles_pit, account_cycles_batch,
               risk_score_pit, risk_score_batch, is_laundering, pattern_types
        FROM cycles WHERE list_contains(path, ?) AND max_gap_h <= ? ORDER BY end_ts, cycle_id
    """, [account, w])
    tx = db.query("""
        SELECT tx_id::VARCHAR AS tx_id, ts, src, dst, amount_paid, currency_paid, payment_format, label,
               CASE WHEN src = ? THEN 'out' ELSE 'in' END AS direction
        FROM account_transactions WHERE src = ? OR dst = ? ORDER BY ts, account_transactions.tx_id
    """, [account] * 3)
    keys = [c["cycle_id"] for c in cycles]
    in_cycle = db.query("""
        SELECT DISTINCT e.tx_id::VARCHAR AS tx_id FROM cycle_edges e JOIN cycles c USING (cycle_key)
        WHERE list_contains(c.path, ?) AND c.max_gap_h <= ?
    """, [account, w])
    cycle_tx = {r["tx_id"] for r in in_cycle}
    edges = db.query("""
        SELECT src, dst, count(*) AS n, sum(label) AS laundering, list(tx_id::VARCHAR) AS tx_ids
        FROM account_transactions WHERE src = ? OR dst = ? GROUP BY src, dst
    """, [account, account])
    cyc_edges = db.query("""
        SELECT e.src, e.dst, count(*) AS n, sum(e.label) AS laundering, list(e.tx_id::VARCHAR) AS tx_ids
        FROM cycle_edges e JOIN cycles c USING (cycle_key)
        WHERE list_contains(c.path, ?) AND c.max_gap_h <= ? GROUP BY e.src, e.dst
    """, [account, w])
    net = {}
    for e in edges + cyc_edges:
        k = (e["src"], e["dst"])
        net[k] = {"source": e["src"], "target": e["dst"], "transactions": int(e["n"]),
                  "laundering": int(e["laundering"] or 0),
                  "in_cycle": any(t in cycle_tx for t in e["tx_ids"])}
    nodes = sorted({n for k in net for n in k})
    # Only accounts that appear in a cycle have a profile; counterparties outside that set must not be linked.
    published = {r["account"] for r in db.query(
        "SELECT account FROM accounts WHERE list_contains(?, account)", [nodes])}
    for t in tx:
        t["counterparty_published"] = (t["dst"] if t["direction"] == "out" else t["src"]) in published
    summary = {
        "transactions": len(tx), "cycles": len(cycles), "cycles_3hop": sum(c["hops"] == 3 for c in cycles),
        "max_risk": max((c[primary_col] for c in cycles), default=None),
        "max_risk_pit": max((c["risk_score_pit"] for c in cycles), default=None),
        "max_risk_batch": max((c["risk_score_batch"] for c in cycles), default=None),
        "counterparties": len(nodes) - 1,
        "laundering_transactions": sum(int(t["label"]) for t in tx),
    }
    return {"account": info[0], "summary": summary, "cycles": cycles, "transactions": tx[:500],
            "network": {"nodes": [{"id": n, "focus": n == account, "published": n in published} for n in nodes], "edges": list(net.values())},
            "cycle_ids": keys}


def alert_queue(w: float, limit: int) -> dict:
    """`rows` is the union of the top `limit` by each score, so the UI can show either queue in full."""
    rows = db.query("""
        SELECT cycle_id, hops, origin, path, start_ts, end_ts, start_day, duration_h, amount_out, currency_out,
               amount_usd, payment_formats, account_cycles_pit, account_cycles_batch,
               pts_repeat_pit, pts_repeat_batch, pts_ach, pts_three_hops, pts_fast,
               risk_score_pit, risk_score_batch, is_laundering
        FROM cycles WHERE max_gap_h <= ?
        QUALIFY row_number() OVER (ORDER BY risk_score_pit DESC, risk_score_batch DESC, end_ts, cycle_id) <= ?
             OR row_number() OVER (ORDER BY risk_score_batch DESC, risk_score_pit DESC, end_ts, cycle_id) <= ?
        ORDER BY risk_score_pit DESC, risk_score_batch DESC, end_ts, cycle_id
    """, [w, limit, limit])
    dev_day = db.META["params"]["dev_day"]
    # Precision curves on the 17 hold-out days: BOTH whole-period batch AND point-in-time trailing 7d (closed cycles)
    curve = db.query("""
        WITH rb AS (
          SELECT is_laundering, row_number() OVER (ORDER BY risk_score_batch DESC, end_ts, cycle_id) AS k
          FROM cycles WHERE max_gap_h <= ? AND start_day <> ?
        ),
        rp AS (
          SELECT is_laundering, row_number() OVER (ORDER BY risk_score_pit DESC, end_ts, cycle_id) AS k
          FROM cycles WHERE max_gap_h <= ? AND start_day <> ?
        ),
        cb AS (
          SELECT k, avg(is_laundering::INT) OVER (ORDER BY k) AS precision_at_k,
                 avg(is_laundering::INT) OVER () AS base
          FROM rb QUALIFY k IN (10, 25, 50, 100, 150, 200, 300, 400, 600, 800, 1000) OR k = max(k) OVER ()
        ),
        cp AS (
          SELECT k, avg(is_laundering::INT) OVER (ORDER BY k) AS precision_at_k_pit
          FROM rp QUALIFY k IN (10, 25, 50, 100, 150, 200, 300, 400, 600, 800, 1000) OR k = max(k) OVER ()
        )
        SELECT cb.k, cb.precision_at_k, cp.precision_at_k_pit, cb.base
        FROM cb JOIN cp USING (k) ORDER BY cb.k
    """, [w, dev_day, w, dev_day])
    bands = db.query(f"""
        SELECT CASE WHEN risk_score_batch >= {BAND_HIGH} THEN 'High' WHEN risk_score_batch >= {BAND_MEDIUM} THEN 'Medium' ELSE 'Low' END AS band,
               count(*) AS cycles, avg(is_laundering::INT) AS precision
        FROM cycles WHERE max_gap_h <= ? GROUP BY 1 ORDER BY 1
    """, [w])
    bands_pit = db.query(f"""
        SELECT CASE WHEN risk_score_pit >= {BAND_HIGH} THEN 'High' WHEN risk_score_pit >= {BAND_MEDIUM} THEN 'Medium' ELSE 'Low' END AS band,
               count(*) AS cycles, avg(is_laundering::INT) AS precision
        FROM cycles WHERE max_gap_h <= ? GROUP BY 1 ORDER BY 1
    """, [w])
    # Compact simulation pool (hold-out days) so the UI What-If Simulator recomputes custom weights & USD impact instantaneously.
    # `tx` holds the case's labelled transactions as positions in `sim_tx_usd`: cases share transactions, so the
    # USD captured is the sum over the distinct ones. `usd` (first transfer of the case) must not be added up.
    laundering_tx = db.query(f"""
        SELECT e.tx_id, any_value({_EDGE_USD}) AS usd, list(DISTINCT c.cycle_id) AS cycle_ids
        FROM cycle_edges e JOIN cycles c USING (cycle_key)
        WHERE c.max_gap_h <= ? AND c.start_day <> ? AND e.label = 1
        GROUP BY e.tx_id ORDER BY e.tx_id
    """, [w, dev_day])
    tx_by_cycle: dict[str, list[int]] = {}
    for i, t in enumerate(laundering_tx):
        for cycle_id in t["cycle_ids"]:
            tx_by_cycle.setdefault(cycle_id, []).append(i)
    sim_pool = db.query(f"""
        SELECT cycle_id,
               (account_cycles_batch >= {REPEAT_MIN_CYCLES})::INT AS rep_batch,
               (account_cycles_pit >= {REPEAT_MIN_CYCLES})::INT AS rep_pit,
               (pts_ach > 0)::INT AS ach,
               (hops = 3)::INT AS h3,
               (duration_h < 8)::INT AS fast,
               round(amount_usd, 2) AS usd,
               is_laundering::INT AS laund
        FROM cycles WHERE max_gap_h <= ? AND start_day <> ?
        ORDER BY end_ts, cycle_id
    """, [w, dev_day])
    for r in sim_pool:
        r["tx"] = tx_by_cycle.get(r["cycle_id"], [])
    total = db.scalar("SELECT count(*) FROM cycles WHERE max_gap_h <= ?", [w])
    return {
        "total": total, "limit": limit, "rows": rows, "precision_curve": curve,
        "bands": bands, "bands_pit": bands_pit, "sim_pool": sim_pool,
        "sim_tx_usd": [round(t["usd"], 2) for t in laundering_tx],
        "scoring": scoring_rules_metadata("pit"),
        "scoring_batch": scoring_rules_metadata("batch"),
    }


def typologies(typology: str | None = None, limit: int = 150, offset: int = 0) -> dict:
    """The rule comparison and one page of alerts. The order uses only what the rule saw, never the label;
    the full number of alerts per typology is `alerts` in `summary`."""
    summary = db.query("SELECT * FROM typology_summary")
    alerts = db.query("""
        SELECT alert_id, typology, account, day, in_peers, out_peers, tx_count,
               amount_usd, start_ts, end_ts, laundering_tx, is_laundering, precision_tx,
               account IN (SELECT a.account FROM accounts a) AS account_published
        FROM typology_alerts WHERE typology = coalesce(?, typology)
        ORDER BY tx_count DESC, amount_usd DESC, day, alert_id LIMIT ? OFFSET ?
    """, [typology, limit, offset])
    return {
        "summary": summary,
        "alerts": alerts,
        "offset": offset,
        "params": {
            "fan_out_min_peers": db.META["params"].get("fan_out_min_peers", 5),
            "pass_through_min_in": db.META["params"].get("pass_through_min_in", 3),
            "pass_through_min_out": db.META["params"].get("pass_through_min_out", 2),
            "dev_day": db.META["params"].get("dev_day", "2022-09-05"),
        },
    }


def pipeline_info() -> dict:
    m = db.META
    return {
        "funnel": m["funnel"], "checks": m["checks"], "orphan_accounts": m["orphan_accounts"],
        "hubs": m["hubs"], "cycle_search": m["cycle_search"],
        "typology_counts": m.get("typology_counts", {}),
        "runtime": m["runtime"], "params": m["params"],
        "generated_at": m["generated_at"], "benchmark": db.BENCHMARK,
        "dbt_models": [  # test counts are checked against dbt/ by tests/test_research_api.py
            {"layer": "Silver", "name": "stg_cycle_edges", "tests": 11, "desc": "Cleaned 2-3 hop edges + simulator USD FX rates"},
            {"layer": "Silver", "name": "stg_accounts", "tests": 3, "desc": "Account directory & transaction degrees"},
            {"layer": "Silver", "name": "stg_typology_alerts", "tests": 6, "desc": "Fan-Out & Gather-Scatter Pass-Through alerts"},
            {"layer": "Gold", "name": "mart_cycles", "tests": 12, "desc": "Cycle features + batch & point-in-time (7d closed-cycle end_ts <= t) risk scores (incl. singular PIT integrity test)"},
            {"layer": "Gold", "name": "mart_typology_summary", "tests": 6, "desc": "Multi-typology ensemble precision/recall/USD summary"},
        ],
    }


def pattern_coverage() -> list[dict]:
    """Labelled CYCLE patterns of 2-3 hops: are they found by the rule (at 72h)?"""
    return db.query("""
        WITH p AS (
          SELECT pattern_id, any_value(pattern_desc) AS pattern_desc, count(*) AS n_tx,
                 bool_and(in_clean_data) AS complete, list_sort(list(tx_id)) AS txs
          FROM patterns WHERE pattern_type = 'CYCLE' AND pattern_desc IN ('Max 2 hops', 'Max 3 hops')
          GROUP BY pattern_id
        ),
        c AS (SELECT cycle_key, cycle_id, max_gap_h FROM cycles)
        SELECT p.pattern_id, p.pattern_desc, p.n_tx, p.complete,
               c.cycle_id, c.max_gap_h
        FROM p LEFT JOIN c ON c.cycle_key = array_to_string(list_transform(p.txs, lambda x: x::VARCHAR), '-')
        ORDER BY p.pattern_id
    """)

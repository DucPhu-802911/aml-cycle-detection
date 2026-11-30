"""Correctness of the cycle search on a tiny hand-built graph where the answer is known.

    pytest -q

Graph (times in hours from 2022-09-01 00:00):
    A -> B (0h), B -> A (5h)                      : 2-hop cycle, gap 5h          (expected)
    C -> D (0h), D -> E (10h), E -> C (20h)       : 3-hop cycle, max gap 10h     (expected)
    F -> G (0h), G -> F (30h)                     : 2-hop, gap 30h -> only for windows >= 30h
    P -> Q (5h), Q -> R (1h), R -> P (6h)         : no rotation is in time order -> never a cycle
    J -> K (0h), K -> L (1h)                      : open path, no return       -> never a cycle
"""
import datetime as dt

import pandas as pd
import pytest

from pipeline.cycles import find_cycles
from pipeline.spark import get_spark

T0 = dt.datetime(2022, 9, 1)
EDGES = [
    ("A", "B", 0), ("B", "A", 5),
    ("C", "D", 0), ("D", "E", 10), ("E", "C", 20),
    ("F", "G", 0), ("G", "F", 30),
    ("P", "Q", 5), ("Q", "R", 1), ("R", "P", 6),
    ("J", "K", 0), ("K", "L", 1),
]


@pytest.fixture(scope="module")
def edges():
    spark = get_spark(driver_memory="1g", shuffle_partitions=2)
    # pandas + Arrow: no Python worker process needed (those are fragile on Windows)
    pdf = pd.DataFrame([
        dict(tx_id=i, src=s, dst=d, ts=T0 + dt.timedelta(hours=h), amount_paid=100.0,
             currency_paid="US Dollar", amount_received=100.0, currency_received="US Dollar",
             payment_format="ACH", label=0)
        for i, (s, d, h) in enumerate(EDGES)
    ])
    df = spark.createDataFrame(pdf).cache()
    yield df
    spark.stop()


def paths(df):
    return sorted(tuple(r) for r in df.select("src1", "dst1").collect())


def test_24h_window(edges):
    c2, c3, counts = find_cycles(edges, 24)
    assert paths(c2) == [("A", "B")]                 # F-G-F excluded: 30h gap
    assert [r.src1 for r in c3.collect()] in (["C"], ["D"], ["E"])
    assert counts["cycles2"] == 1 and counts["cycles3"] == 1


def test_wider_window_adds_slow_cycle(edges):
    c2, _, counts = find_cycles(edges, 48)
    assert paths(c2) == [("A", "B"), ("F", "G")]
    assert counts["cycles3"] == 1


def test_no_time_travel_and_no_open_paths(edges):
    c2, c3, _ = find_cycles(edges, 72)
    found = {r.src1 for r in c2.collect()} | {r.src1 for r in c3.collect()}
    assert not found & {"P", "Q", "R", "J", "K"}


def test_each_cycle_reported_once(edges):
    c2, c3, _ = find_cycles(edges, 72)
    assert c2.count() == c2.select("cycle_key").distinct().count()
    assert c3.count() == 1                            # not once per rotation (C, D, E)

"""The optimised screener returns exactly what the pre-optimisation scoring path returned.

``tests/sanctions_reference`` holds a frozen copy of ``aml_sanctions/match.py`` and ``normalize.py`` as they
were before the blocking / normalisation / pruning speed-up. Both screeners are built from the committed
snapshot and must agree, hit for hit (list, entry id, matched name, full-precision score, reasons and every
other field, in order), on:

(a) every query of ``data/sanctions/eval_pairs.jsonl`` with its own entity type and DOB, without them, and at
    the configured and the lowest sweep threshold (as ``scripts/eval_sanctions.py`` screens them);
(b) listed primary names (fixed seed) and typo / word-order / diacritics / affix variants of them;
(c) random names that are not on the lists (fixed seed), Latin and non-Latin.

``screen_many`` must equal one ``screen`` call per name.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from aml_sanctions.config import DEFAULT_PARQUET_PATH
from aml_sanctions.match import SanctionsScreener, load_entries_parquet
from tests.sanctions_reference.match_v1 import SanctionsScreener as ReferenceScreener

REPO_ROOT = Path(__file__).resolve().parent.parent
PAIRS_PATH = REPO_ROOT / "data" / "sanctions" / "eval_pairs.jsonl"
SEED = 8_802_911
N_LISTED = 200
N_RANDOM = 250
LOW_THRESHOLD = 0.70  # lowest threshold of the eval sweep

pytestmark = pytest.mark.skipif(not Path(DEFAULT_PARQUET_PATH).exists(), reason="no committed snapshot")


@pytest.fixture(scope="module")
def entries():
    return load_entries_parquet(DEFAULT_PARQUET_PATH)


@pytest.fixture(scope="module")
def screeners(entries):
    return SanctionsScreener(entries), ReferenceScreener(entries)


def _key(hits) -> list[tuple]:
    out = []
    for h in hits:
        d = h.to_dict()
        out.append((d["list"], d["entry_id"], round(d["score"], 9), tuple(d["reasons"]), d["score"],
                    d["matched_name"], d["primary_name"], d["is_alias"], d["alias_quality"], d["entity_type"],
                    d["dob"], d["nationality"], tuple(d["programs"])))
    return out


def _compare(screeners, queries: list[tuple[str, dict]]) -> tuple[int, int, list]:
    """Hits must be equal; so must the intermediate steps: the query forms and the blocked candidate list
    (same indices in the same order, which decides ties between names of one entry)."""
    new, ref = screeners
    diffs = []
    hits = 0
    for name, kw in queries:
        a, b = _key(new.screen(name, **kw)), _key(ref.screen(name, **kw))
        hits += len(b)
        if a != b:
            diffs.append(("hits", name, kw, a, b))
        if not name.strip():
            continue
        target = kw["entity_type"].strip().lower() if kw.get("entity_type") else None
        forms_new, variants_new = new._prepare_query_forms(name, target)
        forms_ref, variants_ref = ref._prepare_query_forms(name, target)
        if (forms_new, variants_new) != (forms_ref, variants_ref):
            diffs.append(("forms", name, kw))
        elif variants_ref and new._block_candidates(variants_new, target) != ref._block_candidates(variants_ref, target):
            diffs.append(("candidates", name, kw))
    return len(queries), hits, diffs


def _mutations(rng: random.Random, name: str) -> list[str]:
    out = []
    letters = [i for i, ch in enumerate(name) if ch.isalpha()]
    if letters:
        i = rng.choice(letters)
        out.append(name[:i] + name[i + 1:])  # deletion
        out.append(name[:i] + rng.choice("aeiouy") + name[i + 1:])  # substitution
        if i + 1 < len(name):
            out.append(name[:i] + name[i + 1] + name[i] + name[i + 2:])  # transposition
    words = name.split()
    if len(words) > 1:
        shuffled = words[:]
        rng.shuffle(shuffled)
        out.append(" ".join(shuffled))  # word order
        out.append(f"{words[-1]}, {' '.join(words[:-1])}")  # SURNAME, Given
    out.append(name.lower().replace("a", "á").replace("o", "ô").replace("d", "đ"))  # diacritics
    out.append(rng.choice(("Mr ", "Dr. ", "Sheikh ")) + name)
    out.append(name + rng.choice((" Co., Ltd", " LLC", " S.A.", " JSC")))
    return out


_SYLLABLES = ("an", "ba", "cor", "del", "fen", "gu", "hor", "ix", "jan", "ka", "lum", "mor", "nex", "op",
              "pra", "qui", "ros", "sel", "tav", "ur", "vel", "wen", "xa", "yor", "zul")
_NON_LATIN = ("абвгдежзиклмнопрстуф", "ابتثجحخدذرزسشصضطظعغفقكلمنهوي", "李王张刘陈杨黄赵吴周")


def _random_names(rng: random.Random, listed: set[str], n: int) -> list[str]:
    out: list[str] = []
    while len(out) < n:
        kind = rng.randrange(4)
        if kind == 3:
            alphabet = rng.choice(_NON_LATIN)
            name = " ".join("".join(rng.choice(alphabet) for _ in range(rng.randint(2, 6)))
                            for _ in range(rng.randint(1, 3)))
        else:
            name = " ".join("".join(rng.choice(_SYLLABLES) for _ in range(rng.randint(1, 3))).capitalize()
                            for _ in range(rng.randint(1, 4)))
        if name.upper() not in listed:
            out.append(name)
    return out


def test_eval_pair_queries_are_screened_identically(screeners):
    pairs = [json.loads(line) for line in PAIRS_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    queries = []
    for p in pairs:
        own = {"entity_type": p.get("entity_type"), "dob": p.get("dob")}
        queries += [(p["query"], own), (p["query"], {**own, "threshold": LOW_THRESHOLD}),
                    (p["query"], {}), (p["query"], {"threshold": LOW_THRESHOLD})]
    n, hits, diffs = _compare(screeners, queries)
    assert n == 4 * len(pairs) and hits > 0
    assert diffs == [], f"{len(diffs)} of {n} differ, first: {diffs[:2]}"


def test_listed_names_and_their_variants_are_screened_identically(screeners, entries):
    rng = random.Random(SEED)
    ordered = sorted(entries, key=lambda e: (str(e["list"]), str(e["entry_id"])))
    picked = rng.sample(ordered, N_LISTED)
    queries = []
    for e in picked:
        name = str(e["primary_name"])
        queries.append((name, {}))
        queries.append((name, {"entity_type": str(e["entity_type"]), "threshold": LOW_THRESHOLD}))
        for j, variant in enumerate(_mutations(rng, name)):
            queries.append((variant, {"threshold": LOW_THRESHOLD} if j % 2 else {}))
        if e.get("dob"):
            queries.append((name, {"dob": str(e["dob"]).split(";")[0]}))
            queries.append((name, {"dob": "1900-01-01"}))
    n, hits, diffs = _compare(screeners, queries)
    assert n > 8 * N_LISTED and hits > N_LISTED
    assert diffs == [], f"{len(diffs)} of {n} differ, first: {diffs[:2]}"


def test_random_unlisted_names_are_screened_identically(screeners, entries):
    rng = random.Random(SEED + 1)
    listed = {str(e["primary_name"]).upper() for e in entries}
    names = _random_names(rng, listed, N_RANDOM)
    queries = [(nm, {}) for nm in names] + [(nm, {"threshold": LOW_THRESHOLD}) for nm in names]
    queries += [(nm, {"entity_type": rng.choice(("individual", "entity", "vessel", "aircraft"))}) for nm in names[:60]]
    n, _, diffs = _compare(screeners, queries)
    assert n == 2 * N_RANDOM + 60
    assert diffs == [], f"{len(diffs)} of {n} differ, first: {diffs[:2]}"


def test_brute_force_screen_is_unchanged(screeners, entries):
    new, ref = screeners
    rng = random.Random(SEED + 2)
    names = [str(e["primary_name"]) for e in rng.sample(entries, 4)] + ["Nguyen Van An", "Gulf Carte"]
    for name in names:
        assert _key(new.brute_force_screen(name, threshold=0.85)) == _key(ref.brute_force_screen(name, threshold=0.85))


def test_screen_many_equals_one_screen_per_name(screeners, entries):
    new, _ = screeners
    rng = random.Random(SEED + 3)
    names = [str(e["primary_name"]) for e in rng.sample(entries, 80)]
    names += _random_names(rng, set(), 80) + ["", "   ", names[0], names[1]]  # blanks and repeats
    many = new.screen_many(names)
    assert len(many) == len(names)
    assert [_key(h) for h in many] == [_key(new.screen(nm)) for nm in names]
    many_low = new.screen_many(names, entity_type="individual", threshold=LOW_THRESHOLD, dob="1970")
    assert [_key(h) for h in many_low] == [
        _key(new.screen(nm, entity_type="individual", threshold=LOW_THRESHOLD, dob="1970")) for nm in names]
    with pytest.raises(ValueError):
        new.screen_many(["x"], entity_type="ship")


def test_zero_max_candidates_keeps_only_exact_matches_like_the_old_matcher():
    import copy
    from aml_sanctions.match import load_entries_parquet, SanctionsScreener
    from tests.sanctions_reference import match_v1

    entries = load_entries_parquet()
    new = SanctionsScreener(entries)
    old = match_v1.SanctionsScreener(entries)
    for s in (new, old):
        s._mcfg = copy.deepcopy(s._mcfg)
        object.__setattr__(s._mcfg.blocking, "max_candidates", 0) if hasattr(s._mcfg.blocking, "__dataclass_fields__") else setattr(s._mcfg.blocking, "max_candidates", 0)
    name = entries[0]["primary_name"]
    for q in (name, name.lower(), "Nguyen Van An"):
        a = [(h.list, h.entry_id, round(h.score, 9)) for h in new.screen(q)]
        b = [(h.list, h.entry_id, round(h.score, 9)) for h in old.screen(q)]
        assert a == b
